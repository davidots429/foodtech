using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

internal sealed class JeyukWireReceipt
{
    private readonly Guid _run;
    private readonly string _fixture;
    private readonly Action<string> _sink;

    internal JeyukWireReceipt(string run, string fixture, Action<string> sink)
    {
        if (!Guid.TryParseExact(run, "D", out _run) || _run == Guid.Empty || string.IsNullOrEmpty(fixture))
            throw new ArgumentException("An exact synthetic test run and fixture are required.");
        _fixture = fixture;
        _sink = sink;
    }

    internal IResult Observe(HttpContext context, string[] lines, int start, int end, string body)
    {
        if (start == end) return Results.Text(body, "application/x-ndjson", Encoding.UTF8);
        if (start < 0 || end > lines.Length || start >= end || end - start > 600) throw new ArgumentOutOfRangeException(nameof(end));
        var samples = lines[start..end].Select((line, i) =>
        {
            using var doc = JsonDocument.Parse(line);
            var row = doc.RootElement;
            var second = row.GetProperty("second").GetInt32();
            if (row.GetProperty("fixtureId").GetString() != _fixture ||
                row.GetProperty("provenance").GetString() != "SYNTHETIC" || second != start + i + 1)
                throw new InvalidDataException("Unexpected synthetic response row.");
            return new { second, rawSha256 = Hex(line) };
        }).ToArray();
        var responseSha256 = Hex(body);
        var expectedLength = Encoding.UTF8.GetByteCount(body);
        var responseId = Guid.NewGuid();
        long? sendStart = null;
        long earliestSendTicks = 0;
        long latestSendStartTicks = 0;
        // OnStarting brackets the first response write; it is not a first-byte wire timestamp.
        context.Response.OnStarting(() =>
        {
            earliestSendTicks = Stopwatch.GetTimestamp();
            sendStart = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
            latestSendStartTicks = Stopwatch.GetTimestamp();
            return Task.CompletedTask;
        });
        // This callback is server completion, not delivery to or acceptance by the collector.
        context.Response.OnCompleted(() =>
        {
            var earliestCompletionTicks = Stopwatch.GetTimestamp();
            var now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
            var latestCompletionTicks = Stopwatch.GetTimestamp();
            if (sendStart is long lower && lower <= now && !context.RequestAborted.IsCancellationRequested &&
                context.Response.StatusCode == 200 && context.Response.ContentLength == expectedLength)
                _sink(JsonSerializer.Serialize(new { kind="JEYUK_HTTPS_RESPONSE_COMPLETED", run=_run, fixture=_fixture,
                    responseId, startCursor=start, nextCursor=end, responseSha256, samples,
                    earliestSendMs=lower, latestServerCompletionMs=now,
                    monotonicElapsedMs=Stopwatch.GetElapsedTime(earliestSendTicks, latestCompletionTicks).TotalMilliseconds,
                    clockFrequencyHz=Stopwatch.Frequency, earliestSendTicks, latestSendStartTicks,
                    earliestCompletionTicks, latestCompletionTicks }));
            return Task.CompletedTask;
        });
        return Results.Bytes(Encoding.UTF8.GetBytes(body), "application/x-ndjson; charset=utf-8");
    }

    private static string Hex(string text) => Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(text)));
}
