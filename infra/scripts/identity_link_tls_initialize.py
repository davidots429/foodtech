"""Inspect or initialize the reviewed, development-only identity link TLS pair."""

from datetime import datetime, timedelta, timezone

import paired_tls_initialize as paired
from private_rest_initialize import expected_policy
from tonkatsu_trial_tls_material import _matching_pair, verify_tls_lanes


HOST = "identity-link.ai-claim.foodtech.internal"
CLIENT_IDENTITY = "urn:foodtech:service:customer-core-identity-link"
SERVER_FIELDS = {"server_cert_pem", "server_key_pem", "client_ca_pem", "client_cert_pem"}
CLIENT_FIELDS = {"server_cert_pem", "client_cert_pem", "client_key_pem"}


def generate():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ca, (server_cert, server_key), (client_cert, client_key) = _matching_pair(
        "Foodtech private identity link trial", HOST, CLIENT_IDENTITY,
        now - timedelta(minutes=5), now + timedelta(hours=3),
    )
    return (
        {"server_cert_pem": server_cert, "server_key_pem": server_key,
         "client_ca_pem": ca, "client_cert_pem": client_cert},
        {"server_cert_pem": server_cert, "client_cert_pem": client_cert, "client_key_pem": client_key},
    )


def verify_bundles(server, client):
    for bundle, fields in ((server, SERVER_FIELDS), (client, CLIENT_FIELDS)):
        if (type(bundle) is not dict or set(bundle) != fields
                or any(type(value) is not str or not 1 <= len(value) <= 65536 for value in bundle.values())):
            raise ValueError("unexpected identity link TLS bundle fields")
    if any(server[field] != client[field] for field in ("server_cert_pem", "client_cert_pem")):
        raise ValueError("identity link TLS pins differ")
    return verify_tls_lanes((
        (server["client_ca_pem"], HOST, CLIENT_IDENTITY, server["server_cert_pem"],
         server["server_key_pem"], client["client_cert_pem"], client["client_key_pem"]),
    ))


def identity_policy(store):
    policy = expected_policy(store)
    condition = policy["Statement"][1]["Condition"]
    key = "kms:EncryptionContext:SecretARN"
    prefix = condition["StringLike"][key].removesuffix("*")
    condition["StringNotLike"] = {key: prefix + "???????*"}
    return policy


PAIR = paired.Pair(
    "FoodtechIdentityLinkTls-dev",
    (
        ("identity-link", "IdentityLink", "foodtech/identity-link-dev/tls"),
        ("customer-core", "CustomerCoreIdentityLink", "foodtech/customer-core-identity-link-dev/tls"),
    ),
    "foodtech-identity-link-tls-trial-",
    generate,
    verify_bundles,
    identity_policy,
)


if __name__ == "__main__":
    raise SystemExit(paired.run_cli(PAIR, None, description=__doc__))
