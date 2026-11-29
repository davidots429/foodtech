"""Start the Business API with the private AI claim intake transport enabled."""

import os

import uvicorn
from fastapi import FastAPI, HTTPException

from .ai import CUSTOMER_AI_PREFIX, external_router
from .auth import ClaimCustomerSessionSettings
from .auth_store import get_customer_store


INTAKE_ORIGIN = "https://intake.ai-claim.foodtech.internal:8443"
TLS_PATHS = (
    "FOODTECH_EXTERNAL_GATEWAY_SERVER_CERT",
    "FOODTECH_EXTERNAL_GATEWAY_CLIENT_CERT",
    "FOODTECH_EXTERNAL_GATEWAY_CLIENT_KEY",
)


app = FastAPI(title="Foodtech External AI", docs_url=None, redoc_url=None, openapi_url=None)
app.state.claim_customer_session_settings = ClaimCustomerSessionSettings.from_env
app.state.customer_auth_store = get_customer_store
app.include_router(external_router, prefix=CUSTOMER_AI_PREFIX)


@app.get("/healthz", include_in_schema=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


def main() -> None:
    if (os.getenv("FOODTECH_EXTERNAL_GATEWAY_ENABLED") != "true"
            or os.getenv("FOODTECH_EXTERNAL_GATEWAY_URL") != INTAKE_ORIGIN
            or not all(os.path.isfile(os.getenv(name, "")) for name in TLS_PATHS)):
        raise SystemExit("Private AI claim intake transport must be configured.")
    try:
        app.state.claim_customer_session_settings()
    except HTTPException:
        raise SystemExit("Private AI claim customer authentication must be configured.") from None
    uvicorn.run("foodtech_business_api.serve_claim_business_api:app", host="0.0.0.0", port=8080, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
