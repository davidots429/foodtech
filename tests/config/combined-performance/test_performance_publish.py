from base64 import urlsafe_b64encode
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
from unittest import TestCase, main
from unittest.mock import patch


root = Path(__file__).resolve().parents[3]
path = root / "infra/scripts/performance_publish.py"
spec = spec_from_file_location("performance_publish", path)
module = module_from_spec(spec)
with patch.object(sys, "path", [str(path.parent), *sys.path]):
    spec.loader.exec_module(module)


class PublicationTest(TestCase):
    def env(self, kind):
        return {
            "GITHUB_REPOSITORY": module.common.REPOSITORY,
            "GITHUB_REPOSITORY_ID": module.common.REPOSITORY_ID,
            "GITHUB_REPOSITORY_OWNER_ID": module.common.OWNER_ID,
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_WORKFLOW_REF": module.WORKFLOW, "GITHUB_SHA": "a" * 40,
            "EXPECTED_SOURCE_SHA": "a" * 40, "GITHUB_RUN_ID": "12", "GITHUB_RUN_ATTEMPT": "1",
            "PUBLISH_ACCOUNT_ID": "123456789012", "EXPECTED_WORKLOAD_SHA256": "b" * 64,
            "PUBLISH_ROLE_ARN": "arn:aws:iam::123456789012:role/" + module.TARGETS[kind][1],
            "PERFORMANCE_TARGET": kind,
        }

    def test_exact_targets_and_distinct_immutable_tags(self):
        targets = [module.target(self.env(kind)) for kind in module.TARGETS]
        self.assertEqual(len({t["tag"] for t in targets}), 3)
        self.assertEqual([t["repository_name"] for t in targets],
                         ["foodtech/mock-dev", "foodtech/maintenance-dev", "foodtech/maintenance-dev"])
        self.assertTrue(all(t["registry"] == "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com" for t in targets))

    def test_oidc_ref_is_bound_to_the_actual_workflow(self):
        workflows = [p for p in (root / ".github/workflows").glob("*.yml")
                     if "infra/scripts/performance_publish.py inspect" in p.read_text()]
        self.assertEqual(len(workflows), 1)
        expected = module.common.REPOSITORY + "/" + workflows[0].relative_to(root).as_posix() + "@refs/heads/main"
        self.assertEqual(module.WORKFLOW, expected)
        claims = {
            "iss": "https://token.actions.githubusercontent.com", "aud": "sts.amazonaws.com",
            "repository": module.common.REPOSITORY, "repository_id": module.common.REPOSITORY_ID,
            "repository_owner_id": module.common.OWNER_ID, "ref": "refs/heads/main", "sha": "a" * 40,
            "event_name": "workflow_dispatch", "workflow_ref": expected, "nbf": 10, "exp": 20,
            "sub": f"repo:davidots429@{module.common.OWNER_ID}/foodtech@{module.common.REPOSITORY_ID}:ref:refs/heads/main",
        }
        def token(payload):
            encoded = urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
            return f"not-a-signature.{encoded}.mock"
        ok = module.common.inspect_claims(token(claims), self.env("trial-mock"), now=15,
                                          expected_workflow=module.WORKFLOW)
        self.assertEqual(ok["sha"], "a" * 40)
        with self.assertRaises(ValueError):
            module.common.inspect_claims(token(claims | {"workflow_ref": expected.replace("combined-", "")}),
                                         self.env("trial-mock"), now=15, expected_workflow=module.WORKFLOW)

    def test_refuses_incorrect_identity_context_or_frozen_corpus(self):
        for name, value in [
            ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_EVENT_NAME", "pull_request"),
            ("GITHUB_WORKFLOW_REF", "unexpected"), ("EXPECTED_SOURCE_SHA", "b" * 40),
            ("PUBLISH_ROLE_ARN", "arn:aws:iam::123456789012:role/foodtech-mock-publish-dev"),
            ("PUBLISH_ACCOUNT_ID", "123456789023"), ("EXPECTED_WORKLOAD_SHA256", "latest"),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                module.target(self.env("trial-python") | {name: value})

    def test_repository_and_digest_readback(self):
        t = module.target(self.env("trial-mock"))
        good = {"registryId": t["account"], "repositoryName": t["repository_name"], "repositoryUri": t["repository"],
                "repositoryArn": f"arn:aws:ecr:ap-southeast-2:{t['account']}:repository/{t['repository_name']}",
                "imageTagMutability": "IMMUTABLE", "imageScanningConfiguration": {"scanOnPush": True}}
        module.verify_repository(t, {"repositories": [good]})
        with self.assertRaises(ValueError):
            module.verify_repository(t, {"repositories": [good | {"imageTagMutability": "MUTABLE"}]})
        image = good | {"imageDigest": "sha256:" + "c" * 64, "imageTags": [t["tag"]], "imageSizeInBytes": 250}
        self.assertEqual(module.receipt(t, {"imageDetails": [image]})["compressed_bytes"], 250)
        for fields in ({"registryId": "123456789023"}, {"imageTags": ["latest"]}, {"imageSizeInBytes": True}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                module.receipt(t, {"imageDetails": [image | fields]})


if __name__ == "__main__":
    main()
