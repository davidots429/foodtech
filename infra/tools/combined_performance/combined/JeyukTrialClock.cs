using System.Diagnostics;
using System.Text.Json;
using System.Text.RegularExpressions;

internal static partial class JeyukTrialClock
{
    [GeneratedRegex(@"\A/v4/[a-zA-Z0-9_-]{4,180}\z")]
    private static partial Regex MetadataPath();
    [GeneratedRegex(@"\Aarn:aws:ecs:ap-southeast-2:[0-9]{12}:task/[^/]+/[a-f0-9]{32}\z")]
    private static partial Regex TaskArn();

    internal static async Task Run(string run, string account, string url, CancellationToken stop, TaskCompletionSource ready)
    {
        if (!Regex.IsMatch(account, @"\A[0-9]{12}\z") || !Uri.TryCreate(url, UriKind.Absolute, out var input) || input.Scheme != "http" ||
            input.Authority != "169.254.170.2" || input.UserInfo.Length != 0 || input.Query.Length != 0 ||
            input.Fragment.Length != 0 || !MetadataPath().IsMatch(input.AbsolutePath))
        {
            ready.TrySetException(new InvalidOperationException("Invalid trial metadata endpoint."));
            return;
        }
        using var http = new HttpClient(new HttpClientHandler{AllowAutoRedirect=false,UseProxy=false});
        http.Timeout = TimeSpan.FromMilliseconds(250);
        http.MaxResponseContentBufferSize = 65536;
        var endpoint = new Uri(url + "/task");
        var wantedFamily = "ft-sdf-" + run.Replace("-", "")[..16] + "-mock";
        var baseTick = Stopwatch.GetTimestamp();
        var task = "";
        for (var i = 0; i < 650 && !stop.IsCancellationRequested; ++i)
        {
            try
            {
                var wb = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                var mb = (long)Stopwatch.GetElapsedTime(baseTick).TotalMilliseconds + 1;
                using var result = await http.GetAsync(endpoint, stop);
                var data = await result.EnsureSuccessStatusCode().Content.ReadAsByteArrayAsync(stop);
                var wa = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                var ma = (long)Stopwatch.GetElapsedTime(baseTick).TotalMilliseconds + 1;
                using var d = JsonDocument.Parse(data);
                var json = d.RootElement;
                var id = json.GetProperty("TaskARN").GetString() ?? "";
                if (json.GetProperty("LaunchType").GetString() != "FARGATE" ||
                    json.GetProperty("Family").GetString() != wantedFamily || !TaskArn().IsMatch(id) ||
                    !id.StartsWith($"arn:aws:ecs:ap-southeast-2:{account}:task/", StringComparison.Ordinal) ||
                    (task.Length != 0 && task != id))
                    throw new InvalidDataException("Trial task identity is not valid.");
                task = id;
                var raw = json.TryGetProperty("ClockDrift", out var c) ? c : default;
                JsonElement? Read(string k) => raw.ValueKind == JsonValueKind.Object &&
                    raw.TryGetProperty(k, out var f) ? f : null;
                var reference = Read("ReferenceTime");
                var alternate = Read("ReferenceTimestamp");
                if (reference is { ValueKind: not (JsonValueKind.String or JsonValueKind.Null) } ||
                    alternate is { ValueKind: not (JsonValueKind.String or JsonValueKind.Null) })
                    throw new InvalidDataException("Invalid task clock reference.");
                var first = reference?.GetString();
                var second = alternate?.GetString();
                if (first is not null && second is not null && first != second)
                    throw new InvalidDataException("Conflicting task clock references.");
                Write(new { kind="CLOCK", role="mock", run, wallBeforeMs=wb, monotonicBeforeMs=mb,
                    wallAfterMs=wa, monotonicAfterMs=ma, family=wantedFamily,
                    taskMetadata=new {TaskARN=task, ClockDrift=new {ReferenceTime=first ?? second,
                        ClockErrorBound=Read("ClockErrorBound"), ClockSynchronizationStatus=Read("ClockSynchronizationStatus")}}});
                ready.TrySetResult();
            }
            catch (Exception e) when (e is HttpRequestException or OperationCanceledException or JsonException or InvalidDataException or KeyNotFoundException)
            {
                if (stop.IsCancellationRequested) break;
                if (!ready.Task.IsCompleted)
                {
                    ready.TrySetException(new InvalidOperationException("Trial clock metadata unavailable."));
                    break;
                }
                Write(new {kind="CLOCK_GAP",role="mock",run,taskArn=task});
            }
            try { await Task.Delay(600,stop); } catch (OperationCanceledException) { break; }
        }
    }

    private static void Write<T>(T frame) => Console.WriteLine(JsonSerializer.Serialize(frame));
}
