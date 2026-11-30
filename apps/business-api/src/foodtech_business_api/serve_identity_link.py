"""Native mTLS listener for the isolated development identity linkage role."""

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import ssl

import boto3
from botocore.config import Config
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID
import uvicorn

from .combi_broker_tls import _pinned_protocol
from .identity_link_service import CLIENT_URI, PEER_STATE, build_app
from .identity_vault import IdentityVault


PREFIX = "FOODTECH_IDENTITY_LINK_"
HOSTNAME = "identity-link.ai-claim.foodtech.internal"
PORT = 8451
REGION = "ap-southeast-2"
ACCOUNT = "573693340100"
ROLE_NAME = "foodtech-identity-link-task-dev"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{ROLE_NAME}"


def _leaf(path, *, name, usage):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        cert, = x509.load_pem_x509_certificates(raw)
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        usages = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if (constraints.ca or list(usages) != [usage] or list(names) != [name]
                or not cert.not_valid_before_utc <= datetime.now(timezone.utc) < cert.not_valid_after_utc):
            raise ValueError
        return cert
    except (ValueError, TypeError, OSError, x509.ExtensionNotFound, x509.DuplicateExtension, UnsupportedAlgorithm):
        raise ValueError("identity link certificate is unavailable") from None


def server_config(*, server_cert, server_key, client_ca, client_certificate, identity, host="127.0.0.1", port=PORT):
    if host not in {"127.0.0.1", "0.0.0.0"} or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("identity link requires a private listener address")
    _leaf(server_cert, name=x509.DNSName(HOSTNAME), usage=ExtendedKeyUsageOID.SERVER_AUTH)
    client = _leaf(client_certificate, name=x509.UniformResourceIdentifier(CLIENT_URI),
                   usage=ExtendedKeyUsageOID.CLIENT_AUTH)
    pin = hashlib.sha256(client.public_bytes(serialization.Encoding.DER)).hexdigest()
    config = uvicorn.Config(
        build_app(pin=pin, identity=identity), host=host, port=port,
        http=_pinned_protocol(pin, peer_state=PEER_STATE), ws="none", ssl_version=ssl.PROTOCOL_TLS_SERVER,
        ssl_certfile=server_cert, ssl_keyfile=server_key, ssl_ca_certs=client_ca,
        ssl_cert_reqs=ssl.CERT_REQUIRED, proxy_headers=False, access_log=False, log_level="error",
        limit_concurrency=8, timeout_keep_alive=3,
    )
    config.load()
    if config.ssl is None or config.ssl.verify_mode != ssl.CERT_REQUIRED or config.ssl.keylog_filename is not None:
        raise ValueError("identity link requires native mutual TLS")
    config.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
    return config


def _identity_vault(role_id):
    if not re.fullmatch(r"AROA[A-Z0-9]{17}", role_id):
        raise ValueError("identity link requires the reviewed role ID")
    session = boto3.Session(region_name=REGION)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("identity link requires ECS task credentials")
    config = Config(retries={"total_max_attempts": 1}, connect_timeout=3, read_timeout=5,
                    ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")
    caller = session.client("sts", config=config).get_caller_identity()
    assumed = re.fullmatch(rf"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE_NAME}/([A-Za-z0-9+=,.@_-]{{2,64}})",
                           caller.get("Arn", ""))
    if caller.get("Account") != ACCOUNT or not assumed or caller.get("UserId") != f"{role_id}:{assumed[1]}":
        raise ValueError("unexpected identity link role")
    return IdentityVault(
        auth_table="foodtech-auth-sessions-dev", vault_table="foodtech-identity-vault-dev",
        capsule_table="foodtech-link-capsule-dev", approved_purposes=frozenset({"BILLING"}),
        client=session.client("dynamodb", config=config),
    )


def main():
    if (os.getenv(PREFIX + "ENABLED") != "true" or os.getenv("FOODTECH_STAGE") != "dev"
            or os.getenv("AWS_REGION") != REGION or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE"
            or os.getenv(PREFIX + "ROLE_ARN") != ROLE_ARN):
        raise ValueError("identity link requires explicit development task configuration")
    config = server_config(
        server_cert=os.environ[PREFIX + "SERVER_CERT"], server_key=os.environ[PREFIX + "SERVER_KEY"],
        client_ca=os.environ[PREFIX + "CLIENT_CA"], client_certificate=os.environ[PREFIX + "CLIENT_CERT"],
        host=os.getenv(PREFIX + "BIND_HOST", "127.0.0.1"),
        identity=_identity_vault(os.environ[PREFIX + "ROLE_ID"]),
    )
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
