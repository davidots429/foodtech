"""Private client for verifying the authenticated customer's deletion linkage."""

import asyncio
from dataclasses import dataclass
import ssl

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from fastapi import HTTPException
import httpx

from .combi_read_delivery import CombiDeliverySettings, _context
from .subject_identity import valid_subject


ORIGIN = "https://identity-link.ai-claim.foodtech.internal:8451"
PREFIX = "FOODTECH_CUSTOMER_IDENTITY_LINK_"


@dataclass(frozen=True, repr=False)
class CustomerIdentityLink:
    tls: ssl.SSLContext

    @classmethod
    def configured(cls, env):
        if env.get(PREFIX + "ENABLED", "false") == "false":
            return None
        if env.get(PREFIX + "ENABLED") != "true" or env.get(PREFIX + "URL") != ORIGIN:
            raise ValueError("customer identity link requires the dedicated origin")
        try:
            material = CombiDeliverySettings(
                ORIGIN, env[PREFIX + "SERVER_CERT"], env[PREFIX + "CLIENT_CERT"], env[PREFIX + "CLIENT_KEY"])
            return cls(_context(material))
        except (KeyError, ValueError, OSError, x509.ExtensionNotFound, x509.DuplicateExtension, UnsupportedAlgorithm):
            raise ValueError("customer identity link TLS material unavailable") from None

    async def ensure(self, *, subject, epoch, transport=None):
        if not valid_subject(subject) or type(epoch) is not int or not 0 <= epoch < 2**63 - 1:
            raise HTTPException(503, "계정 연결을 확인할 수 없습니다.")
        try:
            async with asyncio.timeout(8), httpx.AsyncClient(
                verify=self.tls, timeout=httpx.Timeout(6, connect=2), trust_env=False,
                follow_redirects=False, transport=transport,
            ) as client:
                async with client.stream("POST", ORIGIN + "/internal/identity/link",
                                         json={"subject": subject, "epoch": epoch},
                                         headers={"Cache-Control": "no-store"}) as response:
                    if response.headers.get("Cache-Control") == "no-store":
                        if response.status_code == 204:
                            return
                        if response.status_code == 409:
                            raise HTTPException(409, "계정 상태가 변경되었거나 연결을 확인할 수 없습니다.")
        except (TimeoutError, httpx.HTTPError, OSError):
            pass
        raise HTTPException(503, "계정 연결을 확인할 수 없습니다.")
