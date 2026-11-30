"""Materialize ECS-injected TLS material as private files, then start one service."""

import os
import tempfile


def service_settings():
    legacy_inputs = (
        "FOODTECH_TLS_SERVER_CERT_PEM",
        "FOODTECH_TLS_SERVER_KEY_PEM",
        "FOODTECH_TLS_BUSINESS_CA_PEM",
    )
    return {
        "credential-registration": (
            "foodtech_credential_registration.serve",
            dict(zip(legacy_inputs, (
                "FOODTECH_REGISTRATION_SERVER_CERT",
                "FOODTECH_REGISTRATION_SERVER_KEY",
                "FOODTECH_REGISTRATION_BUSINESS_CA",
            ), strict=True)),
        ),
        "ai-gateway": (
            "foodtech_ai_gateway.serve",
            dict(zip(legacy_inputs, (
                "FOODTECH_GATEWAY_SERVER_CERT",
                "FOODTECH_GATEWAY_SERVER_KEY",
                "FOODTECH_GATEWAY_BUSINESS_CA",
            ), strict=True)),
        ),
        "customer-chat-gateway": (
            "foodtech_ai_gateway.serve_customer_chat",
            chat_tls_paths("SERVER_CERT", "SERVER_KEY", "CLIENT_CA", "CLIENT_CERT"),
        ),
        "customer-chat-inference": (
            "foodtech_ai_gateway.serve_customer_chat_inference",
            chat_tls_paths("INFERENCE_SERVER_CERT", "INFERENCE_SERVER_KEY", "INFERENCE_CLIENT_CA", "INFERENCE_CLIENT_CERT"),
        ),
        "ai-claim-worker": ("foodtech_ai_gateway.run_claim_worker", {}),
        "ai-claim-sweeper": ("foodtech_ai_gateway.run_claim_sweeper", {}),
        "customer-core-business-api": ("foodtech_business_api.serve_customer_core_api", {}),
        "identity-link": (
            "foodtech_business_api.serve_identity_link",
            tls_paths("FOODTECH_IDENTITY_LINK_", "SERVER_CERT", "SERVER_KEY", "CLIENT_CA", "CLIENT_CERT"),
        ),
        "admin-business-api": ("foodtech_business_api.serve_admin_business_api", {}),
        "tonkatsu-gateway": (
            "foodtech_ai_gateway.serve_tonkatsu",
            tonkatsu_tls_paths("SERVER_CERT", "SERVER_KEY", "BROKER_CA", "BROKER_CERT"),
        ),
        "tonkatsu-inference": (
            "foodtech_ai_gateway.serve_tonkatsu_inference",
            tonkatsu_tls_paths("INFERENCE_SERVER_CERT", "INFERENCE_SERVER_KEY",
                               "INFERENCE_CLIENT_CA", "INFERENCE_CLIENT_CERT"),
        ),
        "claim-business-api": (
            "foodtech_business_api.serve_claim_business_api",
            {
                "FOODTECH_CLAIM_INTAKE_SERVER_CERT_PEM": "FOODTECH_EXTERNAL_GATEWAY_SERVER_CERT",
                "FOODTECH_CLAIM_INTAKE_CLIENT_CERT_PEM": "FOODTECH_EXTERNAL_GATEWAY_CLIENT_CERT",
                "FOODTECH_CLAIM_INTAKE_CLIENT_KEY_PEM": "FOODTECH_EXTERNAL_GATEWAY_CLIENT_KEY",
            },
        ),
        "tonkatsu-business-api": (
            "foodtech_business_api.serve_tonkatsu_business_api",
            {
                **tonkatsu_tls_paths("BROKER_SERVER_CERT", "BFF_CERT", "BFF_KEY"),
                **tonkatsu_tls_paths("GATEWAY_RECORDS_SERVER_CERT", "GATEWAY_RECORDS_CLIENT_CERT",
                                     "GATEWAY_RECORDS_CLIENT_KEY"),
            },
        ),
        "tonkatsu-business-gateway": (
            "foodtech_ai_gateway.serve_tonkatsu_business",
            tonkatsu_tls_paths(
                "BUSINESS_GATEWAY_SERVER_CERT", "BUSINESS_GATEWAY_SERVER_KEY",
                "BUSINESS_GATEWAY_CLIENT_CA", "BUSINESS_GATEWAY_CLIENT_CERT",
            ),
        ),
        "tonkatsu-broker": (
            "foodtech_business_api.serve_tonkatsu_broker",
            tonkatsu_tls_paths(
                "BROKER_SERVER_CERT", "BROKER_SERVER_KEY", "BFF_CA", "BFF_CERT",
                "GATEWAY_SERVER_CERT", "BROKER_CLIENT_CERT", "BROKER_CLIENT_KEY",
            ),
        ),
    }


def tonkatsu_tls_paths(*names: str) -> dict[str, str]:
    return {f"FOODTECH_TONKATSU_{name}_PEM": f"FOODTECH_TONKATSU_{name}" for name in names}


def chat_tls_paths(*names: str) -> dict[str, str]:
    return {f"FOODTECH_CUSTOMER_CHAT_{name}_PEM": f"FOODTECH_CUSTOMER_CHAT_{name}" for name in names}


def tls_paths(prefix: str, *names: str) -> dict[str, str]:
    return {f"{prefix}{name}_PEM": f"{prefix}{name}" for name in names}


def main() -> None:
    service = os.environ["FOODTECH_SERVICE"]
    module, paths = service_settings()[service]
    probe = os.environ.pop("FOODTECH_TONKATSU_TRANSPORT_PROBE", "false")
    if probe not in ("false", "true") or (
        probe == "true" and service not in {"tonkatsu-business-api", "tonkatsu-broker", "tonkatsu-gateway"}
    ):
        raise ValueError("Invalid transport probe mode")
    if service == "tonkatsu-gateway" and "FOODTECH_TONKATSU_OLLAMA_PRIVATE_ORIGIN" in os.environ:
        paths.update(tonkatsu_tls_paths("OLLAMA_SERVER_CERT", "OLLAMA_CLIENT_CERT", "OLLAMA_CLIENT_KEY"))
    if service == "customer-core-business-api":
        registration = os.environ.get("FOODTECH_PRIVATE_REGISTRATION_ENABLED", "false")
        if registration not in ("false", "true"):
            raise ValueError("Invalid private credential registration mode")
        chat = os.environ.get("FOODTECH_CUSTOMER_CHAT_ENABLED", "false")
        if chat not in ("false", "true"):
            raise ValueError("Invalid customer chat mode")
        if chat == "true":
            paths.update(chat_tls_paths("SERVER_CERT", "CLIENT_CERT", "CLIENT_KEY"))
        link = os.environ.get("FOODTECH_CUSTOMER_IDENTITY_LINK_ENABLED", "false")
        if link not in ("false", "true"):
            raise ValueError("Invalid customer identity link mode")
        if link == "true":
            paths.update(tls_paths("FOODTECH_CUSTOMER_IDENTITY_LINK_", "SERVER_CERT", "CLIENT_CERT", "CLIENT_KEY"))
        if registration == "true":
            paths.update({f"{name}_PEM": name for name in (
                "FOODTECH_REGISTRATION_PINNED_SERVER_CERT",
                "FOODTECH_REGISTRATION_CORE_CLIENT_CERT",
                "FOODTECH_REGISTRATION_CORE_CLIENT_KEY",
            )})
    if service == "customer-chat-gateway" and os.environ.get("FOODTECH_CUSTOMER_CHAT_ENABLED") != "true":
        raise ValueError("Customer chat Gateway disabled")
    if service == "customer-chat-gateway" and "FOODTECH_CUSTOMER_CHAT_INFERENCE_ORIGIN" in os.environ:
        paths.update(chat_tls_paths("INFERENCE_SERVER_CERT", "INFERENCE_CLIENT_CERT", "INFERENCE_CLIENT_KEY"))
    if service == "customer-chat-inference" and os.environ.get("FOODTECH_CUSTOMER_CHAT_INFERENCE_ENABLED") != "true":
        raise ValueError("Customer chat inference disabled")
    if probe == "true":
        needed = {
            "tonkatsu-business-api": ("BROKER_SERVER_CERT", "BFF_CERT", "BFF_KEY", "GATEWAY_RECORDS_SERVER_CERT",
                                      "GATEWAY_RECORDS_CLIENT_CERT", "GATEWAY_RECORDS_CLIENT_KEY"),
            "tonkatsu-broker": ("GATEWAY_SERVER_CERT", "BROKER_CLIENT_CERT", "BROKER_CLIENT_KEY"),
            "tonkatsu-gateway": ("OLLAMA_SERVER_CERT", "OLLAMA_CLIENT_CERT", "OLLAMA_CLIENT_KEY"),
        }
        required = tonkatsu_tls_paths(*needed[service])
        for unused in paths.keys() - required.keys():
            os.environ.pop(unused, None)
        paths = required
    materials = {}
    for secret_name, path_name in paths.items():
        material = os.environ.pop(secret_name).encode("utf-8")
        if not material.startswith(b"-----BEGIN "):
            raise ValueError(f"Invalid TLS material: {secret_name}")
        materials[path_name] = material

    if materials:
        volume = "/run/foodtech-tls" if service in {
            "claim-business-api", "customer-core-business-api", "customer-chat-gateway", "customer-chat-inference",
            "identity-link",
        } else None
        directory = tempfile.mkdtemp(prefix="foodtech-tls-", dir=volume)
        os.chmod(directory, 0o700)
    for path_name, material in materials.items():
        path = os.path.join(directory, path_name.lower())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(material)
        os.environ[path_name] = path
    command = ["python", "/app/tonkatsu_transport_probe.py"] if probe == "true" else ["python", "-m", module]
    os.execvpe("python", command, os.environ)


if __name__ == "__main__":
    main()
