"""Exercise both private chat TLS connections without storing private keys."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "infra/scripts"), *sys.path]):
    import customer_chat_tls_material as material


class CustomerChatTlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.now = datetime.now(timezone.utc).replace(microsecond=0)
        cls.pair = material.generate(now=cls.now)

    def test_balanced_expiry_and_independent_pins(self):
        pair = self.pair
        observation = material.verify_bundles(pair.core, pair.gateway, pair.gateway_inference, pair.inference)
        self.assertEqual(observation["expires_at"], (self.now + timedelta(hours=3)).isoformat())
        self.assertEqual(len(observation["leaf_fingerprints_sha256"]), 4)
        self.assertEqual(len(set(observation["leaf_fingerprints_sha256"])), 4)
        self.assertNotEqual(pair.gateway["client_ca_pem"], pair.inference["client_ca_pem"])
        self.assertNotIn("PRIVATE KEY", repr(pair))

    def test_crossed_or_changed_bundles_fail(self):
        pair = self.pair
        with self.assertRaises(ValueError):
            material.verify_bundles(pair.core, pair.inference, pair.gateway_inference, pair.gateway)
        broken_key = {**pair.gateway_inference, "client_key_pem": pair.core["client_key_pem"]}
        with self.assertRaises(ValueError):
            material.verify_bundles(pair.core, pair.gateway, broken_key, pair.inference)
        with self.assertRaises(ValueError):
            material.verify_bundles(pair.core, {**pair.gateway, "external_key": "unexpected"},
                                    pair.gateway_inference, pair.inference)

    def test_naive_clock_is_rejected(self):
        with self.assertRaises(ValueError):
            material.generate(now=self.now.replace(tzinfo=None))
