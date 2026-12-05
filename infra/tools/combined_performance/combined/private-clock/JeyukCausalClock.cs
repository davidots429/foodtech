using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;

internal static class JeyukCausalClock
{
    private static long Ns() => checked((long)((Int128)Stopwatch.GetTimestamp()*1_000_000_000/Stopwatch.Frequency));
    private static bool ExactId(string? value) =>
        Guid.TryParseExact(value, "N", out var x) && x != Guid.Empty && x.ToString("N") == value;

    internal static Task RunLocal(string trial, TaskCompletionSource ready, CancellationToken stop) =>
        Run(trial,ready,stop,false);

    internal static Task RunPrivate(string trial, TaskCompletionSource ready, CancellationToken stop) =>
        Run(trial,ready,stop,true);

    private static string Take(string key)
    {
        var raw=Environment.GetEnvironmentVariable(key);
        Environment.SetEnvironmentVariable(key,null);
        if (string.IsNullOrEmpty(raw)||raw.Length>16384)throw new InvalidDataException("Invalid clock configuration.");
        return raw;
    }

    private sealed record ClockFrame(string run,string client,string reference_epoch,string nonce,
        long send,long ref_receive,long ref_send,long receive);

    private static async Task Run(string trial, TaskCompletionSource ready, CancellationToken stop, bool deployed)
    {
        var frames=new List<ClockFrame>();
        string? epoch=null;
        bool healthy=false;
        try
        {
            var run=Guid.ParseExact(trial, "D").ToString("N");
            var ip=IPAddress.Loopback;
            int port;
            X509Certificate2 authority;
            X509Certificate2 client;
            if (deployed)
            {
                if (Environment.GetEnvironmentVariable("AWS_EXECUTION_ENV")!="AWS_ECS_FARGATE")
                    throw new InvalidDataException("Private clock is only available to a scoped trial task.");
                ip=IPAddress.Parse(Take("TRIAL_CLOCK_IPV4"));
                var bytes=ip.GetAddressBytes();
                if (bytes.Length!=4 || bytes[0]!=10 || bytes[1]!=42 || bytes[2]!=0 || bytes[3] is <36 or >62)
                    throw new InvalidDataException("Invalid private clock destination.");
                port=9443;
                epoch=Take("TRIAL_CLOCK_EPOCH");
                if (!ExactId(epoch) || Take("TRIAL_CLOCK_ROLE")!="mock")
                    throw new InvalidDataException("Invalid private clock identity.");
                authority=X509Certificate2.CreateFromPem(Take("TRIAL_CLOCK_CA_PEM"));
                client=X509Certificate2.CreateFromPem(Take("TRIAL_CLOCK_CLIENT_CERT"),Take("TRIAL_CLOCK_CLIENT_KEY"));
            }
            else
            {
                port=int.Parse(Take("FT_CLOCK_LOOPBACK_PORT"),NumberStyles.None,CultureInfo.InvariantCulture);
                if (port is <1024 or >65535) throw new InvalidDataException("Invalid local reference port.");
                authority=X509CertificateLoader.LoadCertificateFromFile(Take("FT_CLOCK_CA_PATH"));
                client=X509CertificateLoader.LoadPkcs12FromFile(Take("FT_CLOCK_CLIENT_PFX"), null,
                    X509KeyStorageFlags.EphemeralKeySet);
            }
            using var ca=authority;
            using var cert=client;
            var chain=new X509ChainPolicy{TrustMode=X509ChainTrustMode.CustomRootTrust,
                RevocationMode=X509RevocationMode.NoCheck};
            chain.CustomTrustStore.Add(ca);
            using var tcp=new TcpClient(AddressFamily.InterNetwork){NoDelay=true};
            await tcp.ConnectAsync(ip,port,stop);
            using var tls=new SslStream(tcp.GetStream(),false);
            await tls.AuthenticateAsClientAsync(new SslClientAuthenticationOptions{
                TargetHost="clock.test",EnabledSslProtocols=SslProtocols.Tls13,
                ClientCertificates=new X509CertificateCollection{cert},CertificateChainPolicy=chain},stop);
            var line=new byte[256];
            for (int seq=1; seq<=22000 && !stop.IsCancellationRequested; seq++)
            {
                using var one=CancellationTokenSource.CreateLinkedTokenSource(stop);
                one.CancelAfter(TimeSpan.FromMilliseconds(300));
                var nonce=Guid.NewGuid().ToString("N");
                var input=JsonSerializer.SerializeToUtf8Bytes(new {run,seq,nonce});
                var outgoing=new byte[input.Length+1];
                input.CopyTo(outgoing,0);outgoing[^1]=(byte)'\n';
                var send=Ns();
                await tls.WriteAsync(outgoing,one.Token);
                int n=0;
                for (;n<line.Length;n++)
                {
                    if (await tls.ReadAsync(line.AsMemory(n,1),one.Token)!=1) throw new EndOfStreamException();
                    if (line[n]==(byte)'\n')break;
                }
                var receive=Ns();
                if (n==line.Length) throw new InvalidDataException("long reference frame");
                using var decoded=JsonDocument.Parse(line.AsMemory(0,n));
                var reply=decoded.RootElement;
                var e=reply.GetProperty("epoch").GetString();
                if (reply.EnumerateObject().Count()!=6 || reply.GetProperty("run").GetString()!=run ||
                    reply.GetProperty("seq").GetInt32()!=seq || reply.GetProperty("nonce").GetString()!=nonce ||
                    !ExactId(e) || (epoch is not null && e!=epoch))
                    throw new InvalidDataException("reference exchange correlation changed");
                epoch=e;
                var refReceive=reply.GetProperty("observed").GetInt64();
                var refSend=reply.GetProperty("sent").GetInt64();
                if (!(send<receive && refReceive>0 && refReceive<=refSend))
                    throw new InvalidDataException("invalid reference chronology");
                if (deployed)
                    frames.Add(new(run,"mock",epoch!,nonce,send,refReceive,refSend,receive));
                else Console.WriteLine(JsonSerializer.Serialize(new {kind="LOCAL_CAUSAL_CLOCK",run,client="mock",
                    referenceEpoch=epoch,nonce,send,refReceive,refSend,receive}));
                ready.TrySetResult();
                await Task.Delay(20,stop);
            }
            if (!stop.IsCancellationRequested) throw new InvalidDataException("clock probe budget consumed");
            healthy=true;
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { healthy=true; }
        catch (Exception)
        {
            ready.TrySetException(new InvalidDataException("Clock reference is not available."));
            throw new InvalidDataException("Clock reference became invalid.");
        }
        finally
        {
            if (deployed && healthy && frames.Count>=2)
            {
                int seq=1;
                foreach (var part in frames.Chunk(24))
                {
                    Console.WriteLine(JsonSerializer.Serialize(new {kind="CAUSAL_CLOCK_BATCH",run=trial,clockRole="mock",
                        epoch,sequenceStart=seq,exchanges=part}));
                    seq+=part.Length;
                }
                Console.WriteLine(JsonSerializer.Serialize(new {kind="CAUSAL_CLOCK_DONE",run=trial,
                    clockRole="mock",epoch,exchangeCount=frames.Count}));
            }
        }
    }
}
