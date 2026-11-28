import os
import ssl
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

from foodtech_business_api.combi_read_delivery import CombiDeliverySettings, _context

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra" / "scripts"))
from ai_claim_intake_tls_material import BUSINESS_ID, INTAKE_HOST, generate


def verify_handshake(server_context, client_context, hostname):
    client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(client_in, client_out, server_hostname=hostname)
    server = server_context.wrap_bio(server_in, server_out, server_side=True)
    finished = set()
    for _ in range(20):
        for peer, outgoing, target in ((client, client_out, server_in), (server, server_out, client_in)):
            if peer in finished:
                continue
            try:
                peer.do_handshake()
                finished.add(peer)
            except ssl.SSLWantReadError:
                pass
            if outgoing.pending:
                target.write(outgoing.read())
        if len(finished) == 2:
            return
    raise AssertionError("TLS peers did not finish the handshake")


class ClaimIntakeTlsTests(unittest.TestCase):
    def test_role_bundles_and_exact_peer_authentication(self):
        pair, other_pair = generate(), generate()
        self.assertEqual(set(pair.intake), {"server_cert_pem", "server_key_pem", "business_ca_pem"})
        self.assertEqual(set(pair.business_api), {"server_cert_pem", "client_cert_pem", "client_key_pem"})
        self.assertNotEqual(pair.intake["server_key_pem"], pair.business_api["client_key_pem"])
        self.assertNotIn("PRIVATE KEY", repr(pair))
        leaf = x509.load_pem_x509_certificate(pair.intake["server_cert_pem"].encode("ascii"))
        client = x509.load_pem_x509_certificate(pair.business_api["client_cert_pem"].encode("ascii"))
        self.assertEqual(leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
            x509.DNSName), [INTAKE_HOST])
        self.assertEqual(client.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
            x509.UniformResourceIdentifier), [BUSINESS_ID])
        self.assertEqual(list(client.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value),
                         [ExtendedKeyUsageOID.CLIENT_AUTH])
        self.assertEqual(leaf.not_valid_after_utc, pair.expires_at)
        self.assertEqual(leaf.not_valid_after_utc - leaf.not_valid_before_utc, timedelta(hours=3, minutes=5))

        with tempfile.TemporaryDirectory() as directory:
            def write(name, contents):
                path = Path(directory) / name
                with open(path, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                    output.write(contents)
                return str(path)

            pinned = write("server.pem", pair.intake["server_cert_pem"])
            key = write("server.key", pair.intake["server_key_pem"])
            ca = write("client-ca.pem", pair.intake["business_ca_pem"])
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(pinned, key)
            context.load_verify_locations(cafile=ca)
            context.verify_mode = ssl.CERT_REQUIRED

            def connection(bundle, label):
                return _context(CombiDeliverySettings(
                    f"https://{INTAKE_HOST}:8443", pinned,
                    write(label + ".pem", bundle["client_cert_pem"]),
                    write(label + ".key", bundle["client_key_pem"]),
                ))

            client_context = connection(pair.business_api, "valid")
            verify_handshake(context, client_context, INTAKE_HOST)
            with self.assertRaises(ssl.SSLCertVerificationError):
                verify_handshake(context, client_context, "other.ai-claim.foodtech.internal")
            with self.assertRaises(ssl.SSLError):
                verify_handshake(context, connection(other_pair.business_api, "wrong"), INTAKE_HOST)


if __name__ == "__main__":
    unittest.main()
