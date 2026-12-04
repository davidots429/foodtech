"""Observe the actual RestMockClient without altering its OAuth or response parser."""

from hashlib import sha256


def require(ok, why):
    if not ok:
        raise ValueError(why)


class PollEvidence:
    def __init__(self, *, run, fixture, rest, now, sink):
        require(rest.profile_id == "mockprofile-110", "only the reviewed Jeyuk transport")
        self.run, self.fixture, self.rest, self.now, self.sink = run, fixture, rest, now, sink

    def poll_and_ingest(self, cursor, *, wait_seconds, observer, ingestor):
        require(observer.run == self.run, "foreign collector run")
        valid = []

        def receive(response):
            if response.request.url.path != "/v1/records" or response.status_code != 200:
                return
            body = response.read()
            at = self.now()
            require(response.headers.get("Content-Encoding", "identity") == "identity"
                    and response.headers.get("Content-Type", "").split(";")[0] == "application/x-ndjson"
                    and len(body) <= 2_000_000, "unexpected wire body")
            if body:
                require(body.endswith(b"\n") and b"\r" not in body, "wire bytes are not canonical NDJSON")
            valid.append((body, at))

        hooks = self.rest.client.event_hooks["response"]
        hooks.append(receive)
        try:
            result = self.rest.poll(cursor, wait_seconds=wait_seconds)
        finally:
            hooks.remove(receive)
        require(len(valid) == 1 and result.completion_explicit, "ambiguous successful poll")
        body, received = valid[0]
        require(all(type(x) is str for x in result.records)
                and body == b"".join(x.encode("utf-8") + b"\n" for x in result.records),
                "collector parser did not retain the full body bytes")
        for second, record in enumerate(result.records, cursor + 1):
            row = observer.entries.get((self.fixture, second))
            require(row is not None and row["rawSha256"] == sha256(record.encode("utf-8")).hexdigest(),
                    "collector body does not match the frozen fixture")
        if body:
            self.sink({"run": self.run, "fixture": self.fixture, "startCursor": cursor,
                       "nextCursor": result.next_cursor, "responseSha256": sha256(body).hexdigest(),
                       "receivedMs": received})
        for record in result.records:
            observer.ingest(ingestor, record, received_ms=received)
        return result
