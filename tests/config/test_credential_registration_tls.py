"""Verify the Core registration client with native TLS and a synthetic peer."""

import asyncio
import os
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

import anyio
import httpx
from foodtech_business_api import credentials

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra" / "scripts"))
from credential_registration_tls_material import REGISTRATION_HOST, generate, verify_bundles


class RegistrationTlsTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_private_origin_pins_server_and_requires_matching_client(self):
        approved, unrelated = await asyncio.to_thread(lambda: (generate(), generate()))
        verify_bundles(approved.server, approved.core)
        with self.assertRaises(ValueError):
            verify_bundles(approved.server, unrelated.core)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def pem(name, value):
                path = root / name
                path.touch(mode=0o600)
                path.write_text(value, encoding="ascii")
                return str(path)

            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(pem("server-cert", approved.server["server_cert_pem"]),
                                   pem("server-key", approved.server["server_key_pem"]))
            server.load_verify_locations(cadata=approved.server["business_ca_pem"])
            server.verify_mode = ssl.CERT_REQUIRED
            requests = []

            async def respond(reader, writer):
                try:
                    message = await reader.readuntil(b"\r\n\r\n")
                    requests.append(message.split(b"\r\n", 1)[0])
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()

            async with await asyncio.start_server(respond, "127.0.0.1", 0, ssl=server) as listener:
                port = listener.sockets[0].getsockname()[1]
                connect = anyio.connect_tcp

                async def loopback(remote_host, remote_port, **kwargs):
                    if remote_host != REGISTRATION_HOST or remote_port != 8444:
                        raise AssertionError("unexpected registration destination")
                    return await connect("127.0.0.1", port, **kwargs)

                env = {
                    "FOODTECH_PRIVATE_REGISTRATION_ENABLED": "true",
                    "FOODTECH_SERVICE": "customer-core-business-api",
                    "FOODTECH_STAGE": "dev",
                    "FOODTECH_REGISTRATION_PINNED_SERVER_CERT": pem("approved-pin", approved.core["server_cert_pem"]),
                    "FOODTECH_REGISTRATION_CORE_CLIENT_CERT": pem("approved-client", approved.core["client_cert_pem"]),
                    "FOODTECH_REGISTRATION_CORE_CLIENT_KEY": pem("approved-key", approved.core["client_key_pem"]),
                }
                with patch("anyio.connect_tcp", side_effect=loopback):
                    async def request(overrides):
                        with patch.dict(os.environ, env | overrides, clear=True):
                            origin, connection = credentials._connection()
                            async with connection:
                                return await connection.get(f"{origin}/internal/credentials/transfer-key", timeout=5)

                    self.assertEqual((await request({})).status_code, 200)
                    with self.assertRaises(httpx.TransportError):
                        await request({
                            "FOODTECH_REGISTRATION_PINNED_SERVER_CERT": pem("other-pin", unrelated.core["server_cert_pem"]),
                        })
                    with self.assertRaises(httpx.TransportError):
                        await request({
                            "FOODTECH_REGISTRATION_CORE_CLIENT_CERT": pem("other-client", unrelated.core["client_cert_pem"]),
                            "FOODTECH_REGISTRATION_CORE_CLIENT_KEY": pem("other-key", unrelated.core["client_key_pem"]),
                        })

            self.assertEqual(requests, [b"GET /internal/credentials/transfer-key HTTP/1.1"])
