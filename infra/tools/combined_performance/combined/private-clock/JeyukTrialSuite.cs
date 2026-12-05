using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;

internal static class JeyukTrialSuite
{
    private static readonly (string Phase, int Offset, int Port)[] Phases =
        [("normal", 0, 8443), ("sustained", 75000, 8444), ("burst", 150000, 8445)];

    internal static async Task Run(string fixtureDirectory)
    {
        string Read(string key, int max)
        {
            var value = Environment.GetEnvironmentVariable(key);
            if (string.IsNullOrWhiteSpace(value) || value.Length > max)
                throw new InvalidOperationException("Trial configuration is missing or out of bounds.");
            return value;
        }

        var run = Read("FOODTECH_TRIAL_RUN", 36);
        if (!Guid.TryParseExact(run, "D", out var trial) || trial == Guid.Empty || trial.ToString("D") != run)
            throw new InvalidOperationException("An exact trial run ID is required.");
        var at = long.Parse(Read("TRIAL_PHASE_BASE_MS", 16), NumberStyles.None, CultureInfo.InvariantCulture);
        static bool IsTrialSubnet(System.Net.IPAddress addr)
        {
            var b = addr.GetAddressBytes();
            return b.Length == 4 && b[0] == 10 && b[1] == 42 && b[2] == 0 && b[3] is >= 32 and <= 63;
        }
        var testingBind = Environment.GetEnvironmentVariable("TRIAL_BIND_IPV4");
        if (testingBind is not (null or "127.0.0.1"))
            throw new InvalidOperationException("Only explicit loopback override is accepted.");
        var bind = testingBind ?? System.Net.NetworkInformation.NetworkInterface.GetAllNetworkInterfaces()
            .SelectMany(n => n.GetIPProperties().UnicastAddresses)
            .Select(u => u.Address).Where(IsTrialSubnet).Distinct().Single().ToString();
        var wait = at - DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        if (wait is < 10000 or > 180000)
            throw new InvalidOperationException("Trial replay start is not in the allowed readiness window.");
        var inputs = new Dictionary<string,string> {
            ["FOODTECH_MOCK_SERVER_CERT_PEM"] = Read("TRIAL_TLS_CERT", 65536),
            ["FOODTECH_MOCK_SERVER_KEY_PEM"] = Read("TRIAL_TLS_KEY", 65536),
            ["FOODTECH_MOCK_CLIENT_ID"] = Read("TRIAL_CLIENT_ID", 128),
            ["FOODTECH_MOCK_CLIENT_SECRET"] = Read("TRIAL_CLIENT_SECRET", 512),
        };
        foreach (var key in new[] {"TRIAL_TLS_CERT","TRIAL_TLS_KEY","TRIAL_CLIENT_ID","TRIAL_CLIENT_SECRET"})
            Environment.SetEnvironmentVariable(key, null);
        var executable = Environment.ProcessPath ?? throw new InvalidOperationException("Missing executable path.");
        var assembly = typeof(JeyukTrialSuite).Assembly.Location;
        var children = new List<Process>(3);
        using var stop = new CancellationTokenSource();
        using var term = PosixSignalRegistration.Create(PosixSignal.SIGTERM, x => { x.Cancel = true; stop.Cancel(); });
        using var interrupt = PosixSignalRegistration.Create(PosixSignal.SIGINT, x => { x.Cancel = true; stop.Cancel(); });
        Task? clock = null;
        var mode=Environment.GetEnvironmentVariable("TRIAL_CLOCK_MODE");
        var privateClock=testingBind is null;
        if ((privateClock && mode!="private-v1") || (!privateClock && mode is not null))
            throw new InvalidOperationException("The candidate requires its frozen private clock mode outside local tests.");
        try
        {
            if (testingBind is null)
            {
                var ready = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                clock = JeyukCausalClock.RunPrivate(run,ready,stop.Token);
                await ready.Task.WaitAsync(TimeSpan.FromSeconds(2), stop.Token);
            }
            foreach (var phase in Phases)
            {
                var path = Path.Combine(fixtureDirectory, phase.Phase+".json");
                using var doc = JsonDocument.Parse(File.ReadAllBytes(path));
                if (doc.RootElement.GetProperty("fixtureId").GetString() != $"ft-combined-{run}-{phase.Phase}" ||
                    doc.RootElement.GetProperty("provenance").GetString() != "SYNTHETIC")
                    throw new InvalidDataException("Fixture is not part of the frozen trial.");
                var cmd = new ProcessStartInfo(executable){UseShellExecute=false};
                if (Path.GetFileNameWithoutExtension(executable) == "dotnet")
                    cmd.ArgumentList.Add(assembly);
                foreach (var arg in new[] {"serve","--fixture",path,"--bind-address",bind,"--realtime",
                    "--port",phase.Port.ToString(CultureInfo.InvariantCulture),"--certificate-source","injected",
                    "--max-runtime","450","--trial-wire-observation-run",run,
                    "--trial-replay-start-unix-ms",(at+phase.Offset).ToString(CultureInfo.InvariantCulture)})
                    cmd.ArgumentList.Add(arg);
                foreach (var item in inputs) cmd.Environment[item.Key] = item.Value;
                cmd.Environment["Logging__LogLevel__Default"]="Warning";
                children.Add(Process.Start(cmd) ?? throw new InvalidOperationException("Could not start a trial listener."));
            }
            var planned = Task.Delay(TimeSpan.FromMilliseconds(wait+220000), stop.Token);
            var monitor = children.Select(x=>x.WaitForExitAsync()).Append(planned).ToArray();
            if (privateClock && clock is not null)
                monitor=monitor.Append(clock).ToArray();
            var completed = await Task.WhenAny(monitor);
            if (completed != planned && !stop.IsCancellationRequested)
                throw new InvalidOperationException("A trial listener ended before the observation window.");
        }
        finally
        {
            stop.Cancel();
            foreach (var child in children)
            {
                try { if (!child.HasExited) child.Kill(entireProcessTree:true); }
                catch (InvalidOperationException) { }
                await child.WaitForExitAsync();
                child.Dispose();
            }
            if (clock is not null) await clock.WaitAsync(TimeSpan.FromSeconds(2));
        }
    }
}
