import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
import httpx
from uvicorn.server import ServerState

from foodtech_business_api import serve_identity_link as listener
from foodtech_business_api.identity_link_service import CLIENT_URI, PEER_STATE, ROUTE, build_app
from foodtech_business_api.identity_vault import IdentityVaultConflict


PIN = "a" * 64


class IdentityLinkServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vault = Mock()
        self.app = build_app(pin=PIN, identity=self.vault)
        self.peer = PIN

        async def scope_app(scope, receive, send):
            scope = {**scope, "state": {PEER_STATE: self.peer}}
            await self.app(scope, receive, send)

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=scope_app),
                                        base_url="https://identity-link.ai-claim.foodtech.internal")

        async def call(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        # Native server jobs exercise the actual thread dispatch. Keep these
        # ASGI contract tests independent of local worker scheduling.
        dispatch = patch("foodtech_business_api.identity_link_service.asyncio.to_thread", new=call)
        dispatch.start()
        self.addCleanup(dispatch.stop)

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_exact_peer_returns_empty_success_from_the_linking_service(self):
        response = await self.client.post(ROUTE, json={"subject": "Opaque_Cognito-Subject", "epoch": 8})
        self.assertEqual((response.status_code, response.content, response.headers["cache-control"]),
                         (204, b"", "no-store"))
        self.vault.ensure_linked.assert_called_once_with(authenticated_subject="Opaque_Cognito-Subject",
                                                       expected_epoch=8)

    async def test_peer_header_cannot_replace_tls_state(self):
        self.peer = "b" * 64
        response = await self.client.post(ROUTE, json={"subject": "opaque", "epoch": 1},
                                          headers={"x-client-cert-sha256": PIN})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.vault.ensure_linked.assert_not_called()

    async def test_wrong_route_and_ambiguous_input_never_provision(self):
        for path in (ROUTE + "/", ROUTE + "?subject=other", ROUTE.replace("/link", "/%6Cink"),
                     "/docs", "/openapi.json"):
            response = await self.client.post(path, json={"subject": "opaque", "epoch": 1})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers["cache-control"], "no-store")
        invalid = (
            b'{"subject":"opaque","epoch":-0}',
            b'{"subject":"opaque","epoch":true}',
            b'{"subject":"opaque","epoch":1.0}',
            b'{"subject":"opaque","epoch":1e0}',
            b'{"subject":"opaque","epoch":9223372036854775807}',
            b'{"subject":"opaque","epoch":1,"epoch":2}',
            b'{"subject":"opaque","epoch":1,"extra":"private"}',
            b'{"subject":"USER#forbidden","epoch":1}',
            b'{"subject":"private","epoch":1}' + b' ' * 512,
        )
        for content in invalid:
            response = await self.client.post(ROUTE, content=content, headers={"content-type": "application/json"})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json(), {"detail": "IDENTITY_LINK_REQUEST_INVALID"})
        self.vault.ensure_linked.assert_not_called()

    async def test_failures_return_only_static_status(self):
        for error, expected in (
            (IdentityVaultConflict("synthetic-private-value"), (409, "IDENTITY_LINK_CONFLICT")),
            (ClientError({"Error": {"Code": "AccessDeniedException", "Message": "synthetic-private-value"}},
                         "GetItem"), (503, "IDENTITY_LINK_UNAVAILABLE")),
        ):
            self.vault.ensure_linked.side_effect = error
            response = await self.client.post(ROUTE, json={"subject": "opaque", "epoch": 2})
            self.assertEqual(response.status_code, expected[0])
            self.assertEqual(response.json(), {"detail": expected[1]})
            self.assertEqual(response.headers["cache-control"], "no-store")


class IdentityLinkListenerTests(unittest.TestCase):
    def material(self, directory):
        when = datetime.now(timezone.utc)

        def issue(filename, *, name=None, usage=None, issuer=None, issuer_key=None):
            key = ec.generate_private_key(ec.SECP256R1())
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, filename)])
            builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer or subject)
                       .public_key(key.public_key()).serial_number(x509.random_serial_number())
                       .not_valid_before(when - timedelta(minutes=5)).not_valid_after(when + timedelta(hours=1))
                       .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True))
            if issuer is not None:
                builder = (builder.add_extension(x509.SubjectAlternativeName([name]), critical=False)
                           .add_extension(x509.ExtendedKeyUsage([usage]), critical=True))
            certificate = builder.sign(issuer_key or key, hashes.SHA256())
            cert_path = directory / f"{filename}.pem"
            cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
            key_path = directory / f"{filename}.key"
            key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
            return certificate, key, str(cert_path), str(key_path)

        ca, ca_key, ca_path, _ = issue("test-ca")
        signed = {"issuer": ca.subject, "issuer_key": ca_key}
        _, _, server, server_key = issue("server", name=x509.DNSName(listener.HOSTNAME),
                                         usage=ExtendedKeyUsageOID.SERVER_AUTH, **signed)
        _, _, client, client_key = issue("client", name=x509.UniformResourceIdentifier(CLIENT_URI),
                                         usage=ExtendedKeyUsageOID.CLIENT_AUTH, **signed)
        _, _, other, other_key = issue("other-client", name=x509.UniformResourceIdentifier(CLIENT_URI),
                                       usage=ExtendedKeyUsageOID.CLIENT_AUTH, **signed)
        return {"server_cert": server, "server_key": server_key, "client_ca": ca_path, "client_certificate": client,
                "client_key": client_key, "other": (other, other_key)}

    def test_listener_requires_native_tls_and_fixed_peer_certificate(self):
        with tempfile.TemporaryDirectory() as directory:
            material = self.material(Path(directory))
            paths = {key: material[key] for key in ("server_cert", "server_key", "client_ca", "client_certificate")}
            keylog = str(Path(directory) / "forbidden-keylog")
            with patch.dict(os.environ, {"SSLKEYLOGFILE": keylog}):
                config = listener.server_config(**paths, identity=Mock())
            self.assertEqual((config.host, config.port, config.ssl.verify_mode), ("127.0.0.1", 8451, ssl.CERT_REQUIRED))
            self.assertIsNone(config.ssl.keylog_filename)
            self.assertFalse(config.proxy_headers)
            self.assertFalse(config.access_log)
            paths["client_certificate"] = material["server_cert"]
            with self.assertRaises(ValueError):
                listener.server_config(**paths, identity=Mock())

    def test_disabled_launch_and_wrong_role_cannot_construct_dynamo_client(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(listener.boto3, "Session") as factory:
            with self.assertRaisesRegex(ValueError, "explicit development task"):
                listener.main()
            factory.assert_not_called()

        role_id = "AROA" + "T" * 17
        session = Mock()
        session.get_credentials.return_value = SimpleNamespace(method="container-role")
        session.client.return_value.get_caller_identity.return_value = {
            "Account": listener.ACCOUNT, "Arn": f"arn:aws:sts::{listener.ACCOUNT}:assumed-role/{listener.ROLE_NAME}/task",
            "UserId": "not-the-review-role:task",
        }
        with patch.object(listener.boto3, "Session", return_value=session):
            with self.assertRaisesRegex(ValueError, "unexpected identity link role"):
                listener._identity_vault(role_id)
        self.assertEqual([call.args[0] for call in session.client.call_args_list], ["sts"])


    def test_exact_leaf_required_before_asgi_dispatch(self):
        def handshake(configuration, material, leaf):
            client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            client_context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            client_context.load_verify_locations(cafile=material["server_cert"])
            if leaf is not None:
                client_context.load_cert_chain(*leaf)
            client_in, client_out, server_in, server_out = (ssl.MemoryBIO() for _ in range(4))
            client = client_context.wrap_bio(client_in, client_out, server_hostname=listener.HOSTNAME)
            server = configuration.ssl.wrap_bio(server_in, server_out, server_side=True)
            client_ready, server_ready = False, False
            for _ in range(10):
                if not client_ready:
                    try:
                        client.do_handshake()
                        client_ready = True
                    except ssl.SSLWantReadError:
                        pass
                server_in.write(client_out.read())
                if not server_ready:
                    try:
                        server.do_handshake()
                        server_ready = True
                    except ssl.SSLWantReadError:
                        pass
                client_in.write(server_out.read())
                if client_ready and server_ready:
                    return server
            self.fail("TLS handshake did not complete")

        async def verify():
            with tempfile.TemporaryDirectory() as directory:
                material = self.material(Path(directory))
                paths = {key: material[key] for key in ("server_cert", "server_key", "client_ca", "client_certificate")}
                identity = Mock()
                config = listener.server_config(**paths, identity=identity)
                state = ServerState()

                def connection(leaf):
                    connection_ssl = handshake(config, material, leaf)
                    transport = Mock()
                    transport.get_extra_info.side_effect = {
                        "ssl_object": connection_ssl, "sslcontext": config.ssl,
                    }.get
                    transport.is_closing.return_value = False
                    protocol = config.http_protocol_class(config, state, {})
                    protocol.connection_made(transport)
                    return protocol, transport

                body = b'{"subject":"synthetic","epoch":4}'
                packet = (b"POST /internal/identity/link HTTP/1.1\r\nHost: " + listener.HOSTNAME.encode("ascii")
                          + b"\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                          + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
                with self.assertRaises(ssl.SSLError):
                    connection(None)
                denied, denied_transport = connection(material["other"])
                denied.data_received(packet)
                denied_transport.close.assert_called()
                denied_transport.write.assert_not_called()
                identity.ensure_linked.assert_not_called()
                denied.connection_lost(None)

                async def call(fn, *args, **kwargs):
                    return fn(*args, **kwargs)

                accepted, accepted_transport = connection((material["client_certificate"], material["client_key"]))
                with patch("foodtech_business_api.identity_link_service.asyncio.to_thread", new=call):
                    accepted.data_received(packet)
                    await asyncio.wait_for(asyncio.gather(*state.tasks), timeout=3)
                accepted.connection_lost(None)
                response = b"".join(write.args[0] for write in accepted_transport.write.call_args_list)
                self.assertIn(b"204 No Content", response)
                self.assertIn(b"cache-control: no-store", response)
                self.assertTrue(response.endswith(b"\r\n\r\n"))
                identity.ensure_linked.assert_called_once_with(authenticated_subject="synthetic", expected_epoch=4)

        asyncio.run(verify())
