"""Issue the separate bundles for a short development AI claim intake trial."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from tonkatsu_trial_tls_material import _matching_pair, verify_tls_lanes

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

def verify_bundles(intake, business):
    fields = (
        (intake, {"server_cert_pem", "server_key_pem", "business_ca_pem"}),
        (business, {"server_cert_pem", "client_cert_pem", "client_key_pem"}),
    )
    if any(type(bundle) is not dict or set(bundle) != expected or
           any(type(value) is not str or not 1 <= len(value) <= 65536 for value in bundle.values())
           for bundle, expected in fields):
        raise ValueError("unexpected TLS bundle fields")
    if intake["server_cert_pem"] != business["server_cert_pem"]:
        raise ValueError("TLS server pin differs")
    return verify_tls_lanes((
        (intake["business_ca_pem"], INTAKE_HOST, BUSINESS_ID,
         intake["server_cert_pem"], intake["server_key_pem"],
         business["client_cert_pem"], business["client_key_pem"]),
    ))
