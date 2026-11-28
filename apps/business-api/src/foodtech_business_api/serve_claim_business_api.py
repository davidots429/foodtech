"""Start the Business API with the private AI claim intake transport enabled."""

import os

import uvicorn


INTAKE_ORIGIN = "https://intake.ai-claim.foodtech.internal:8443"
TLS_PATHS = (
    "FOODTECH_EXTERNAL_GATEWAY_SERVER_CERT",
    "FOODTECH_EXTERNAL_GATEWAY_CLIENT_CERT",
    "FOODTECH_EXTERNAL_GATEWAY_CLIENT_KEY",
)


def main() -> None:
    if (os.getenv("FOODTECH_EXTERNAL_GATEWAY_ENABLED") != "true"
            or os.getenv("FOODTECH_EXTERNAL_GATEWAY_URL") != INTAKE_ORIGIN
            or not all(os.path.isfile(os.getenv(name, "")) for name in TLS_PATHS)):
        raise SystemExit("Private AI claim intake transport must be configured.")
    uvicorn.run("foodtech_business_api.main:app", host="0.0.0.0", port=8080, proxy_headers=False)


if __name__ == "__main__":
    main()
