"""Build two independent mTLS pairs for a bounded customer chat trial."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from tonkatsu_trial_tls_material import _matching_pair, verify_tls_lanes


GATEWAY_HOST = "chat-gateway.ai-claim.foodtech.internal"
CORE_IDENTITY = "urn:foodtech:service:customer-core-local-chat"
INFERENCE_HOST = "chat-inference.ai-claim.foodtech.internal"
INFERENCE_CLIENT_IDENTITY = "urn:foodtech:service:customer-chat-gateway-inference"

CLIENT_FIELDS = {"server_cert_pem", "client_cert_pem", "client_key_pem"}
SERVER_FIELDS = {"server_cert_pem", "server_key_pem", "client_ca_pem", "client_cert_pem"}


@dataclass(frozen=True, repr=False)
class CustomerChatTlsMaterial:
    core: dict[str, str]
    gateway: dict[str, str]
    gateway_inference: dict[str, str]
    inference: dict[str, str]
    expires_at: datetime


def _paired_bundles(label, host, identity, starts, expires):
    ca, (server_cert, server_key), (client_cert, client_key) = _matching_pair(
        label, host, identity, starts, expires,
    )
    client = {"server_cert_pem": server_cert, "client_cert_pem": client_cert, "client_key_pem": client_key}
    server = {"server_cert_pem": server_cert, "server_key_pem": server_key, "client_ca_pem": ca,
              "client_cert_pem": client_cert}
    return client, server


def generate(*, now: datetime | None = None) -> CustomerChatTlsMaterial:
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware clock is required")
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    starts, expires = now - timedelta(minutes=5), now + timedelta(hours=3)
    core, gateway = _paired_bundles("Foodtech customer chat Gateway trial", GATEWAY_HOST, CORE_IDENTITY, starts, expires)
    gateway_inference, inference = _paired_bundles(
        "Foodtech customer chat inference trial", INFERENCE_HOST, INFERENCE_CLIENT_IDENTITY, starts, expires,
    )
    return CustomerChatTlsMaterial(core, gateway, gateway_inference, inference, expires)


def verify_bundles(core, gateway, gateway_inference, inference):
    lanes = []
    for client, server, host, identity in (
        (core, gateway, GATEWAY_HOST, CORE_IDENTITY),
        (gateway_inference, inference, INFERENCE_HOST, INFERENCE_CLIENT_IDENTITY),
    ):
        for bundle, fields in ((client, CLIENT_FIELDS), (server, SERVER_FIELDS)):
            if (type(bundle) is not dict or set(bundle) != fields or
                    any(type(value) is not str or not 1 <= len(value) <= 65536 for value in bundle.values())):
                raise ValueError("unexpected customer chat TLS bundle fields")
        if (client["server_cert_pem"] != server["server_cert_pem"] or
                client["client_cert_pem"] != server["client_cert_pem"]):
            raise ValueError("customer chat TLS pins differ")
        lanes.append((server["client_ca_pem"], host, identity, server["server_cert_pem"],
                      server["server_key_pem"], client["client_cert_pem"], client["client_key_pem"]))
    return verify_tls_lanes(lanes)
