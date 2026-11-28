"""Issue the separate bundles for a short development AI claim intake trial."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from tonkatsu_trial_tls_material import _matching_pair

INTAKE_HOST = "intake.ai-claim.foodtech.internal"
BUSINESS_ID = "urn:foodtech:service:business-api"


@dataclass(frozen=True, repr=False)
class ClaimIntakeTlsMaterial:
    intake: dict[str, str]
    business_api: dict[str, str]
    expires_at: datetime


def generate(*, now: datetime | None = None) -> ClaimIntakeTlsMaterial:
    """Return material in memory. No CA private key is returned or persisted."""
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware clock is required")
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    expires = now + timedelta(hours=3)
    ca, (server_cert, server_key), (client_cert, client_key) = _matching_pair(
        "Foodtech external AI claim intake trial", INTAKE_HOST, BUSINESS_ID,
        now - timedelta(minutes=5), expires,
    )
    return ClaimIntakeTlsMaterial(
        intake={"server_cert_pem": server_cert, "server_key_pem": server_key, "business_ca_pem": ca},
        business_api={"server_cert_pem": server_cert, "client_cert_pem": client_cert, "client_key_pem": client_key},
        expires_at=expires,
    )
