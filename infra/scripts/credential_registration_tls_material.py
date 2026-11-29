"""Issue separate TLS bundles for a short private credential registration trial."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from tonkatsu_trial_tls_material import _matching_pair, verify_tls_lanes


REGISTRATION_HOST = "registration.ai-claim.foodtech.internal"
CORE_IDENTITY = "urn:foodtech:service:customer-core-registration"


@dataclass(frozen=True, repr=False)
class RegistrationTlsMaterial:
    server: dict[str, str]
    core: dict[str, str]
    expires_at: datetime


def generate(*, now: datetime | None = None) -> RegistrationTlsMaterial:
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware clock is required")
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    expires = now + timedelta(hours=3)
    ca, (server_cert, server_key), (client_cert, client_key) = _matching_pair(
        "Foodtech credential registration trial", REGISTRATION_HOST, CORE_IDENTITY,
        now - timedelta(minutes=5), expires,
    )
    return RegistrationTlsMaterial(
        server={"server_cert_pem": server_cert, "server_key_pem": server_key, "business_ca_pem": ca},
        core={"server_cert_pem": server_cert, "client_cert_pem": client_cert, "client_key_pem": client_key},
        expires_at=expires,
    )


def verify_bundles(server, core):
    for bundle, fields in (
        (server, {"server_cert_pem", "server_key_pem", "business_ca_pem"}),
        (core, {"server_cert_pem", "client_cert_pem", "client_key_pem"}),
    ):
        if (type(bundle) is not dict or set(bundle) != fields
                or any(type(value) is not str or not 1 <= len(value) <= 65536 for value in bundle.values())):
            raise ValueError("unexpected registration TLS bundle fields")
    if server["server_cert_pem"] != core["server_cert_pem"]:
        raise ValueError("registration TLS server pin differs")
    return verify_tls_lanes((
        (server["business_ca_pem"], REGISTRATION_HOST, CORE_IDENTITY,
         server["server_cert_pem"], server["server_key_pem"],
         core["client_cert_pem"], core["client_key_pem"]),
    ))
