from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main


ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "infra/tools/combined_performance/combined/task-clock-capture.py"
spec = spec_from_file_location("task_clock_capture", PATH)
clock = module_from_spec(spec)
spec.loader.exec_module(clock)
ACCOUNT = "123456789012"
STAMP = "2026-12-05T00:00:00Z"


def read(fields):
    drift = {"ClockErrorBound": 0.45, "ClockSynchronizationStatus": "SYNCHRONIZED", **fields}
    payload = json.dumps({"TaskARN": f"arn:aws:ecs:ap-southeast-2:{ACCOUNT}:task/test/" + "a"*32,
                          "Family": "ft-sdf-1234567890abcdef-worker", "LaunchType": "FARGATE", "ClockDrift": drift}).encode()
    response = SimpleNamespace(status=200, read=lambda limit: payload)
    connection = lambda host,port,timeout: SimpleNamespace(request=lambda *a,**k:None,
                        getresponse=lambda:response, close=lambda:None)
    return clock.read("http://169.254.170.2/v4/test",account=ACCOUNT,connection=connection)


class ClockTest(TestCase):
    def test_documented_field_and_public_response_example_agree(self):
        one = {"ReferenceTime": STAMP}
        two = {"ReferenceTimestamp": STAMP}
        for fields in (one,two,one|two):
            self.assertEqual(read(fields)["taskMetadata"]["ClockDrift"]["ReferenceTime"], STAMP)

    def test_conflicting_aliases_do_not_create_a_sample(self):
        with self.assertRaisesRegex(ValueError, "conflicting"):
            read({"ReferenceTime": STAMP,"ReferenceTimestamp": "2026-12-05T00:01:00Z"})


if __name__ == "__main__":
    main()
