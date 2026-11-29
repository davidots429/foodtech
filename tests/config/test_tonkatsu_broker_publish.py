import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, 'path', [str(ROOT / 'infra/scripts'), *sys.path]):
    spec = importlib.util.spec_from_file_location('tonkatsu_broker_publish', ROOT / 'infra/scripts/tonkatsu_broker_publish.py')
    publish = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(publish)


class TonkatsuBrokerPublisherTests(unittest.TestCase):
    def setUp(self):
        self.env = {'GITHUB_REPOSITORY': publish.common.REPOSITORY, 'GITHUB_REPOSITORY_ID': publish.common.REPOSITORY_ID,
            'GITHUB_REPOSITORY_OWNER_ID': publish.common.OWNER_ID, 'GITHUB_REF': 'refs/heads/main',
            'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '1',
            'PUBLISH_ROLE_ARN': 'arn:aws:iam::123456789012:role/foodtech-tonkatsu-broker-publish-dev',
            'PUBLISH_ACCOUNT_ID': '123456789012', 'EXPECTED_SOURCE_SHA': 'a' * 40}
        self.repository = {'registryId': '123456789012', 'repositoryName': 'foodtech/tonkatsu-broker-dev',
            'repositoryUri': '123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/tonkatsu-broker-dev',
            'repositoryArn': 'arn:aws:ecr:ap-southeast-2:123456789012:repository/foodtech/tonkatsu-broker-dev',
            'imageTagMutability': 'IMMUTABLE', 'encryptionConfiguration': {'encryptionType': 'AES256'},
            'imageScanningConfiguration': {'scanOnPush': True}}

    def test_target_manifest_and_retry_bind_the_broker_destination(self):
        values = publish.target(self.env)
        self.assertEqual(values['repository_name'], 'foodtech/tonkatsu-broker-dev')
        self.assertEqual(values['workload'], 'tonkatsu-broker')
        digest = 'sha256:' + 'b' * 64
        first = publish.manifest(self.env, digest)
        self.assertEqual(first['image_uri'], values['repository'] + '@' + digest)
        second = publish.manifest({**self.env, 'GITHUB_RUN_ATTEMPT': '2'}, digest)
        self.assertNotEqual(first['image_tag'], second['image_tag'])
        for invalid in ('latest', digest + '\n', 'sha256:bad'):
            with self.assertRaises(ValueError): publish.manifest(self.env, invalid)

    def test_foreign_role_branch_account_or_injected_tag_is_rejected(self):
        for key, value in [('PUBLISH_ROLE_ARN', 'arn:aws:iam::123456789012:role/foodtech-maintenance-publish-dev'),
                ('EXPECTED_SOURCE_SHA', 'b' * 40), ('EXPECTED_SOURCE_SHA', ''),
                ('PUBLISH_ACCOUNT_ID', '000000000000'), ('GITHUB_REF', 'refs/heads/feature'),
                ('GITHUB_SHA', 'a' * 40 + '\ncommand'), ('GITHUB_RUN_ID', '42;command')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                publish.target({**self.env, key: value})

    def test_repository_requires_the_only_reviewed_immutable_destination(self):
        verify = publish.verify_repository
        self.assertEqual(verify(self.env, {"repositories": [self.repository]}), {"repository_verified": True})
        for field, replacement in (("repositoryArn", "another"), ("imageTagMutability", "MUTABLE"),
                                   ("imageScanningConfiguration", {"scanOnPush": False})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify(self.env, {"repositories": [{**self.repository, field: replacement}]})

    def test_gateway_destination_rejects_broker_identity_and_repository(self):
        gateway_env = {**self.env, "PUBLISH_ROLE_ARN": self.env["PUBLISH_ROLE_ARN"].replace("broker", "gateway")}
        gateway_repo = {key: value.replace("tonkatsu-broker", "tonkatsu-gateway") if isinstance(value, str) else value
                        for key, value in self.repository.items()}
        self.assertEqual(publish.manifest(gateway_env, "sha256:" + "f" * 64, service="gateway")["workload"],
                         "tonkatsu-gateway")
        self.assertEqual(publish.verify_repository(gateway_env, {"repositories": [gateway_repo]}, service="gateway"),
                         {"repository_verified": True})
        for environment, repository in ((self.env, gateway_repo), (gateway_env, self.repository)):
            with self.assertRaises(ValueError):
                publish.verify_repository(environment, {"repositories": [repository]}, service="gateway")
        self.assertNotEqual(publish.WORKFLOW, publish.workflow("gateway"))

    def test_withdrawal_publisher_matches_the_worker_repository_and_rejects_tonkatsu(self):
        env = {**self.env, "PUBLISH_ROLE_ARN":
               "arn:aws:iam::123456789012:role/foodtech-withdrawal-gateway-publish-dev"}
        repository = {key: value.replace("tonkatsu-broker-dev", "ai-gateway") if isinstance(value, str) else value
                      for key, value in self.repository.items()}
        manifest = publish.manifest(env, "sha256:" + "f" * 64, service="withdrawal")
        self.assertIn("/foodtech/ai-gateway@sha256:", manifest["image_uri"])
        self.assertEqual(publish.verify_repository(env, {"repositories": [repository]}, service="withdrawal"),
                         {"repository_verified": True})
        for candidate_env, candidate_repo in ((self.env, repository), (env, self.repository)):
            with self.assertRaises(ValueError):
                publish.verify_repository(candidate_env, {"repositories": [candidate_repo]}, service="withdrawal")

        workflow_path = ".github/workflows/publish-withdrawal-gateway-image.yml"
        self.assertEqual(publish.workflow("withdrawal"),
                         f"{publish.common.REPOSITORY}/{workflow_path}@refs/heads/main")
        workflow = yaml.load((ROOT / workflow_path).read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["operation"]["default"], "inspect")
        job, = workflow["jobs"].values()
        steps = job["steps"]
        smoke = next(i for i, step in enumerate(steps)
                     if "-m foodtech_ai_gateway.withdrawal_reservation_worker" in step.get("run", ""))
        credentials = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("aws-actions/"))
        self.assertLess(smoke, credentials)
        self.assertIn('--network none --read-only', steps[smoke]["run"])
        self.assertIn('test "$status" -eq 2', steps[smoke]["run"])
        for step in steps:
            if "aws " in step.get("run", "") or step.get("uses", "").startswith(("aws-actions/", "docker/")):
                self.assertEqual(step["if"], "inputs.operation == 'publish'")
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)

    def test_claim_business_publisher_targets_only_its_immutable_repository(self):
        env = {**self.env, "PUBLISH_ROLE_ARN":
               "arn:aws:iam::123456789012:role/foodtech-claim-business-api-publish-dev"}
        repo = {key: value.replace("tonkatsu-broker-dev", "business-api") if isinstance(value, str) else value
                for key, value in self.repository.items()}
        manifest = publish.manifest(env, "sha256:" + "f" * 64, service="business-api")
        self.assertIn("/foodtech/business-api@sha256:", manifest["image_uri"])
        self.assertEqual(publish.verify_repository(env, {"repositories": [repo]}, service="business-api"),
                         {"repository_verified": True})
        for candidate_env, candidate_repo in ((self.env, repo), (env, self.repository)):
            with self.assertRaises(ValueError):
                publish.verify_repository(candidate_env, {"repositories": [candidate_repo]}, service="business-api")

        workflow_path = ".github/workflows/publish-claim-business-api-image.yml"
        self.assertEqual(publish.workflow("business-api"),
                         f"{publish.common.REPOSITORY}/{workflow_path}@refs/heads/main")
        workflow = yaml.load((ROOT / workflow_path).read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["operation"]["default"], "inspect")
        job, = workflow["jobs"].values()
        steps = job["steps"]
        smoke, = [i for i, step in enumerate(steps) if "serve_claim_business_api" in step.get("run", "")]
        credentials, = [i for i, step in enumerate(steps) if step.get("uses", "").startswith("aws-actions/")]
        self.assertLess(smoke, credentials)
        self.assertIn("--network none --read-only", steps[smoke]["run"])
        for step in steps:
            if "aws " in step.get("run", "") or step.get("uses", "").startswith(("aws-actions/", "docker/")):
                self.assertEqual(step["if"], "inputs.operation == 'publish'")
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)

    def test_web_publishers_use_only_their_reviewed_targets(self):
        for service, peer in (("customer-web", "admin-web"), ("admin-web", "customer-web")):
            with self.subTest(service=service):
                self.verify_web_publisher(service, peer)

    def verify_web_publisher(self, service, peer):
        env = {**self.env, "PUBLISH_ROLE_ARN": f"arn:aws:iam::123456789012:role/foodtech-{service}-publish-dev"}
        repository = {key: value.replace("tonkatsu-broker-dev", f"{service}-dev") if isinstance(value, str) else value
                      for key, value in self.repository.items()}
        candidate = publish.manifest(env, "sha256:" + "a" * 64, service=service)
        self.assertEqual(candidate["workload"], service)
        self.assertIn(f"/foodtech/{service}-dev@sha256:", candidate["image_uri"])
        self.assertEqual(publish.verify_repository(env, {"repositories": [repository]}, service=service),
                         {"repository_verified": True})
        peer_role = env["PUBLISH_ROLE_ARN"].replace(service, peer)
        peer_repo = {key: value.replace(service, peer) if isinstance(value, str) else value
                     for key, value in repository.items()}
        for candidate_env, candidate_repo in (
            (self.env, repository),
            (env, self.repository),
            ({**env, "PUBLISH_ROLE_ARN": peer_role}, repository),
            (env, peer_repo),
            ({**env, "EXPECTED_SOURCE_SHA": "b" * 40}, repository),
            ({**env, "GITHUB_REF": "refs/heads/feature"}, repository),
        ):
            with self.assertRaises(ValueError):
                publish.verify_repository(candidate_env, {"repositories": [candidate_repo]}, service=service)

        path = f".github/workflows/publish-{service}-image.yml"
        self.assertEqual(publish.workflow(service), f"{publish.common.REPOSITORY}/{path}@refs/heads/main")
        workflow = yaml.load((ROOT / path).read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["operation"]["default"], "inspect")
        job, = workflow["jobs"].values()
        steps = job["steps"]
        inspect, = [index for index, step in enumerate(steps) if " inspect --service " in step.get("run", "")]
        target, = [index for index, step in enumerate(steps) if step.get("id") == "target"]
        build, = [index for index, step in enumerate(steps) if step.get("uses", "").startswith("docker/build-push-")]
        smoke_file = service.replace("-", "_") + "_proxy_smoke.py"
        smoke, = [index for index, step in enumerate(steps) if smoke_file in step.get("run", "")]
        auth, = [index for index, step in enumerate(steps) if step.get("uses", "").startswith("aws-actions/")]
        verification, = [index for index, step in enumerate(steps) if " verify-repository " in step.get("run", "")]
        push, = [index for index, step in enumerate(steps) if "docker push" in step.get("run", "")]
        self.assertEqual(sorted((inspect, target, build, smoke, auth, verification, push)),
                         [inspect, target, build, smoke, auth, verification, push])
        self.assertEqual(steps[build]["with"]["file"], f"infra/containers/{service}.Dockerfile")
        self.assertEqual(steps[build]["with"]["push"], "false")
        self.assertEqual(steps[auth]["with"]["role-duration-seconds"], "900")
        self.assertIn(f"foodtech/{service}-dev", steps[verification]["run"])
        self.assertIn("describe-images", steps[push]["run"])
        self.assertIn(f"manifest --service {service}", steps[push]["run"])
        for step in steps:
            if "aws " in step.get("run", "") or step.get("uses", "").startswith(("aws-actions/", "docker/")):
                self.assertEqual(step["if"], "inputs.operation == 'publish'")
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)

    def test_credential_registration_publisher_isolated_from_gateway_and_deployment(self):
        service = "credential-registration"
        env = {**self.env, "PUBLISH_ROLE_ARN": "arn:aws:iam::123456789012:role/foodtech-credential-registration-publish-dev"}
        repository = {key: value.replace("tonkatsu-broker-dev", service) if isinstance(value, str) else value
                      for key, value in self.repository.items()}
        manifest = publish.manifest(env, "sha256:" + "f" * 64, service=service)
        self.assertEqual(manifest["workload"], service)
        self.assertEqual(manifest["image_uri"], repository["repositoryUri"] + "@" + manifest["digest"])
        self.assertEqual(manifest["source_sha"], env["EXPECTED_SOURCE_SHA"])
        self.assertEqual(publish.verify_repository(env, {"repositories": [repository]}, service=service),
                         {"repository_verified": True})
        gateway = {**env, "PUBLISH_ROLE_ARN": env["PUBLISH_ROLE_ARN"].replace(service, "withdrawal-gateway")}
        for rejected_env, rejected_repository in ((gateway, repository), (env, self.repository)):
            with self.assertRaises(ValueError):
                publish.verify_repository(rejected_env, {"repositories": [rejected_repository]}, service=service)

        path = ".github/workflows/publish-credential-registration-image.yml"
        self.assertEqual(publish.workflow(service), f"{publish.common.REPOSITORY}/{path}@refs/heads/main")
        source = (ROOT / path).read_text()
        workflow = yaml.load(source, Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["operation"]["default"], "inspect")
        job, = workflow["jobs"].values()
        self.assertEqual(job["env"]["PUBLISH_ROLE_ARN"], "${{ vars.FOODTECH_CREDENTIAL_REGISTRATION_PUBLISH_ROLE_ARN }}")
        steps = job["steps"]
        build, = [i for i, step in enumerate(steps) if step.get("uses", "").startswith("docker/build-push-")]
        smoke, = [i for i, step in enumerate(steps) if "foodtech_credential_registration.serve" in step.get("run", "")]
        auth, = [i for i, step in enumerate(steps) if step.get("uses", "").startswith("aws-actions/")]
        inspect, = [i for i, step in enumerate(steps) if "tonkatsu_broker_publish.py inspect" in step.get("run", "")]
        self.assertLess(inspect, build)
        self.assertLess(build, smoke)
        self.assertLess(smoke, auth)
        self.assertEqual(steps[build]["with"]["build-args"], "FOODTECH_PACKAGE=foodtech-credential-registration")
        self.assertEqual(steps[build]["with"]["push"], "false")
        self.assertIn("--network none --read-only", steps[smoke]["run"])
        for mode in ("inspect", "target", "verify-repository", "manifest"):
            self.assertIn(f"tonkatsu_broker_publish.py {mode} --service {service}", source)
        for step in steps:
            if "aws " in step.get("run", "") or step.get("uses", "").startswith(("aws-actions/", "docker/")):
                self.assertEqual(step["if"], "inputs.operation == 'publish'")
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)

    def test_ollama_build_does_not_authenticate_to_aws_or_upload_model_layers(self):
        source = (ROOT / ".github/workflows/publish-tonkatsu-ollama-image.yml").read_text()
        workflow = yaml.load(source, Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        operation = workflow["on"]["workflow_dispatch"]["inputs"]["operation"]
        self.assertEqual(operation["options"], ["inspect", "build", "publish"])
        self.assertEqual(operation["default"], "inspect")
        job, = workflow["jobs"].values()
        steps = job["steps"]
        build, = [i for i, step in enumerate(steps) if "docker build" in step.get("run", "")]
        smoke, = [i for i, step in enumerate(steps) if "docker run" in step.get("run", "")]
        credentials, = [i for i, step in enumerate(steps) if "aws-actions/" in step.get("uses", "")]
        self.assertLess(build, smoke)
        self.assertLess(smoke, credentials)
        self.assertIn("--from-registry", steps[build]["run"])
        self.assertIn("--network none --read-only", steps[smoke]["run"])
        for step in steps:
            if "aws " in step.get("run", "") or "aws-actions/" in step.get("uses", ""):
                self.assertEqual(step["if"], "inputs.operation == 'publish'")
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
            if "actions/upload-artifact" in step.get("uses", ""):
                self.assertTrue(step["with"]["path"].endswith(".json"))
        ollama_env = {**self.env, "PUBLISH_ROLE_ARN": self.env["PUBLISH_ROLE_ARN"].replace("broker", "ollama")}
        self.assertEqual(publish.target(ollama_env, service="ollama")["repository_name"],
                         "foodtech/tonkatsu-ollama-dev")
        with self.assertRaises(ValueError):
            publish.target(self.env, service="ollama")

    def test_gateway_workflow_has_no_broker_role_or_destination(self):
        source = (ROOT / ".github/workflows/publish-tonkatsu-gateway-image.yml").read_text()
        self.assertNotIn("TONKATSU_BROKER", source)
        self.assertNotIn("foodtech/tonkatsu-broker-dev", source)
        workflow = yaml.load(source, Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["operation"]["default"], "inspect")
        job, = workflow["jobs"].values()
        build = next(step for step in job["steps"] if step.get("uses", "").startswith("docker/build-push-action"))
        self.assertEqual(build["with"]["build-args"], "FOODTECH_PACKAGE=foodtech-ai-gateway")
        for entrypoint in ("serve_tonkatsu", "serve_tonkatsu_business", "serve_tonkatsu_inference"):
            self.assertIn(f"import foodtech_ai_gateway.{entrypoint};", source)
        for step in job["steps"]:
            if "aws " in step.get("run", "") or step.get("uses", "").startswith(("aws-actions/", "docker/")):
                self.assertEqual(step["if"], "inputs.operation == 'publish'")
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
        for mode in ("inspect", "target", "verify-repository", "manifest"):
            self.assertIn(f"tonkatsu_broker_publish.py {mode} --service gateway", source)

    def test_workflow_guards_and_build_precede_credentials_and_login(self):
        workflow = yaml.load((ROOT / '.github/workflows/publish-tonkatsu-broker-image.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow['on']), {'workflow_dispatch'})
        self.assertEqual(workflow['on']['workflow_dispatch']['inputs']['operation']['default'], 'inspect')
        self.assertEqual(workflow['permissions'], {'contents': 'read'})
        job, = workflow['jobs'].values()
        self.assertEqual(job['permissions'], {'contents': 'read', 'id-token': 'write'})
        steps = job['steps']
        build = next(i for i, s in enumerate(steps) if s.get('uses', '').startswith('docker/build-push-action@'))
        guards = next(i for i, s in enumerate(steps) if s.get('name', '').startswith('Verify broker entry point'))
        credentials = next(i for i, s in enumerate(steps) if s.get('uses', '').startswith('aws-actions/configure-aws-credentials@'))
        verify_repo = next(i for i, s in enumerate(steps) if s.get('name', '').startswith('Verify reviewed repository'))
        push = next(i for i, s in enumerate(steps) if s.get('name', '').startswith('Publish immutable'))
        self.assertLess(build, guards);self.assertLess(guards, credentials)
        self.assertLess(credentials, verify_repo);self.assertLess(verify_repo, push)
        self.assertEqual(steps[build]['with']['push'], 'false')
        self.assertEqual(steps[build]['with']['platforms'], 'linux/amd64')
        for s in steps:
            if 'aws ' in s.get('run', '') or s.get('uses', '').startswith(('aws-actions/', 'docker/')):
                self.assertEqual(s['if'], "inputs.operation == 'publish'")
            if 'run' in s:subprocess.run(['bash', '-n'], input=s['run'], text=True, check=True)
        for value in ("foodtech_business_api.serve_tonkatsu_broker",
                      "foodtech_business_api.serve_tonkatsu_business_api", "/run/foodtech-tls",
                      "--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges"):
            self.assertIn(value, steps[guards]["run"])
        self.assertEqual(steps[build]["with"]["build-args"], "FOODTECH_PACKAGE=foodtech-business-api")
        self.assertEqual(job["env"]["EXPECTED_SOURCE_SHA"], "${{ inputs.expected_sha }}")
        checkout = next(s for s in steps if s.get('uses', '').startswith('actions/checkout@'))
        self.assertEqual(checkout['with'], {'ref': '${{ github.sha }}', 'persist-credentials': 'false'})


if __name__ == '__main__':
    unittest.main()
