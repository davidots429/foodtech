"""Verify the private identity link TLS pair and dedicated KMS policy."""

from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "infra/scripts"), *sys.path]):
    import identity_link_tls_initialize as identity


class IdentityLinkTlsTests(unittest.TestCase):
    def test_bundles_pin_both_leaf_certificates(self):
        server, client = identity.generate()
        pins = identity.verify_bundles(server, client)["leaf_fingerprints_sha256"]
        self.assertEqual(len(set(pins)), 2)
        self.assertNotIn("client_key_pem", server)
        self.assertNotIn("server_key_pem", client)

        other_server, _ = identity.generate()
        with self.assertRaisesRegex(ValueError, "pins differ"):
            identity.verify_bundles(other_server, client)

    def test_policy_bounds_the_identity_link_secret_suffix(self):
        context = "kms:EncryptionContext:SecretARN"
        for _, _, name in identity.PAIR.stores:
            store = SimpleNamespace(name=name)
            condition = identity.identity_policy(store)["Statement"][1]["Condition"]
            prefix = f"arn:aws:secretsmanager:ap-southeast-2:573693340100:secret:{name}-"
            self.assertEqual(condition["StringLike"][context], prefix + "*")
            self.assertEqual(condition["StringNotLike"], {context: prefix + "???????*"})
