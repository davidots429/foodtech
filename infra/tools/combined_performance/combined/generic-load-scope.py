"""Generate the reviewed synthetic input without loading the local SDK rehearsal."""
from hashlib import sha256
import json
from uuid import UUID, uuid5
from foodtech_contracts import decode_record, legacy_dedup_key, stream_key

KEYS = {"a": ("deviceId", "batchId", "recordId", "sequenceNumber"), "b": ("device_id", "batch_id", "record_id", "sequence_number"),
        "c": ("DeviceId", "BatchId", "RecId", "SeqNo")}


PATHS = {"a": ("measurements", "temperatureCelsius"), "b": ("temperature_f",), "c": ("Readings", "TempC")}


def fixture_record(templates, stream, ordinal, sequence, bad):
    vendor = "abc"[stream % 3]
    r = json.loads(templates[vendor])
    device, batch, record, number = KEYS[vendor]
    r[batch], r[record], r[number] = f"batch-{vendor}-load-{stream}", f"rec-{vendor}-load-{ordinal}", sequence
    if bad:
        path = PATHS[vendor]
        target = r if len(path) == 1 else r[path[0]]
        target[path[-1]] = -500 if vendor != "b" else -868
    return r[device], r[batch], json.dumps(r, separators=(",", ":"))


def make_inputs(run, fixtures):
    root = UUID(run)
    if root.version != 4 or str(root) != run:
        raise ValueError("canonical random run ID required")
    templates = {v: json.dumps(json.loads((fixtures / f"mockprofile-100-{v}-001.json").read_text())["records"][0])
                 for v in "abc"}
    for phase, rate, size in (("normal", 13, 130), ("sustained", 26, 260), ("burst", 100, 100)):
        for i in range(size):
            sequence = i // 63 + 1
            device, _, wire = fixture_record(templates, i % 63, i, sequence, i % 37 == 0)
            raw = wire.replace("-load-", f"-load-{root.hex}-{rate}-")
            record = decode_record(raw)
            assert record["deviceId"] == device and record["sequenceNumber"] == sequence
            yield dict(event=str(uuid5(root, f"generic/{phase}/{i}")), phase=phase, idx=i,
                       offeredMicros=0 if phase == "burst" else i * 1_000_000 // rate, raw=raw,
                       rawSha256=sha256(raw.encode()).hexdigest(), pk=stream_key(record),
                       device=device, second=sequence, quality="QUARANTINED" if i % 37 == 0 else "VALID",
                       legacyPk="DEDUP#" + sha256(legacy_dedup_key(record).encode()).hexdigest())
