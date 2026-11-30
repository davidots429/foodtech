import json
import ssl
import unittest
from uuid import uuid4

from fastapi import HTTPException
import httpx

from foodtech_business_api.customer_identity_link import ORIGIN, CustomerIdentityLink


class CustomerIdentityLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_fixed_destination_and_server_derived_fields_are_sent(self):
        subject = str(uuid4())
        seen = []

        def respond(request):
            seen.append(request)
            return httpx.Response(204, headers={"Cache-Control": "no-store"})

        link = CustomerIdentityLink(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        await link.ensure(subject=subject, epoch=3, transport=httpx.MockTransport(respond))
        self.assertEqual(len(seen), 1)
        self.assertEqual(str(seen[0].url), ORIGIN + "/internal/identity/link")
        self.assertEqual(json.loads(seen[0].content), {"subject": subject, "epoch": 3})
        self.assertEqual(seen[0].headers["Cache-Control"], "no-store")

    async def test_untrusted_status_redirect_and_transport_failure_are_unavailable(self):
        subject = str(uuid4())
        link = CustomerIdentityLink(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        replies = ((409, {"Cache-Control": "no-store"}, 409), (204, {}, 503),
                   (307, {"Location": "https://other.example.invalid", "Cache-Control": "no-store"}, 503))
        for status, headers, expected in replies:
            with self.subTest(status=status), self.assertRaises(HTTPException) as caught:
                await link.ensure(subject=subject, epoch=3, transport=httpx.MockTransport(
                    lambda request: httpx.Response(status, headers=headers)))
            self.assertEqual(caught.exception.status_code, expected)

        def fail(request):
            raise httpx.ConnectError("unavailable")

        with self.assertRaises(HTTPException) as caught:
            await link.ensure(subject=subject, epoch=3, transport=httpx.MockTransport(fail))
        self.assertEqual(caught.exception.status_code, 503)

    def test_configuration_rejects_other_https_destinations(self):
        with self.assertRaises(ValueError):
            CustomerIdentityLink.configured({"FOODTECH_CUSTOMER_IDENTITY_LINK_ENABLED": "true",
                                             "FOODTECH_CUSTOMER_IDENTITY_LINK_URL": "https://elsewhere.example"})
