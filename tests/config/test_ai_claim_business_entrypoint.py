import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from foodtech_business_api import serve_claim_business_api as serve

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("service_entrypoint", ROOT / "infra/containers/ai_service_entrypoint.py")
entrypoint = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(entrypoint)


class ClaimBusinessEntrypointTests(unittest.TestCase):
    def test_private_mode_requires_the_reviewed_origin_and_three_tls_files(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(serve.uvicorn, "run") as run:
            env = {"FOODTECH_EXTERNAL_GATEWAY_ENABLED": "true", "FOODTECH_EXTERNAL_GATEWAY_URL": serve.INTAKE_ORIGIN}
            for name in serve.TLS_PATHS:
                path = Path(directory, name)
                path.touch()
                env[name] = str(path)
            for changes in (
                {"FOODTECH_EXTERNAL_GATEWAY_ENABLED": "false"},
                {"FOODTECH_EXTERNAL_GATEWAY_URL": "https://other.internal:8443"},
                {"FOODTECH_EXTERNAL_GATEWAY_URL": serve.INTAKE_ORIGIN + "/"},
                {serve.TLS_PATHS[2]: ""},
            ):
                with self.subTest(changes=changes), patch.dict(os.environ, env | changes, clear=True):
                    with self.assertRaises(SystemExit):
                        serve.main()
            run.assert_not_called()
            with patch.dict(os.environ, env, clear=True):
                serve.main()
            run.assert_called_once_with("foodtech_business_api.main:app", host="0.0.0.0", port=8080,
                                        proxy_headers=False)

    def test_container_maps_the_three_injected_pems_to_private_files(self):
        service = "claim-business-api"
        with tempfile.TemporaryDirectory() as directory:
            material = {"FOODTECH_CLAIM_INTAKE_SERVER_CERT_PEM": "-----BEGIN server",
                        "FOODTECH_CLAIM_INTAKE_CLIENT_CERT_PEM": "-----BEGIN client",
                        "FOODTECH_CLAIM_INTAKE_CLIENT_KEY_PEM": "-----BEGIN key"}
            with patch.dict(os.environ, {"FOODTECH_SERVICE": service, **material}, clear=True), \
                    patch.object(entrypoint.tempfile, "mkdtemp", return_value=directory) as create_directory, \
                    patch.object(entrypoint.os, "execvpe") as execute:
                entrypoint.main()
                create_directory.assert_called_once_with(prefix="foodtech-tls-", dir="/run/foodtech-tls")
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[1],
                                 ["python", "-m", "foodtech_business_api.serve_claim_business_api"])
                for name, expected in zip(serve.TLS_PATHS, material.values(), strict=True):
                    path = Path(os.environ[name])
                    self.assertEqual(path.parent, Path(directory))
                    self.assertEqual(path.read_text(), expected)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertTrue(material.keys().isdisjoint(os.environ))
