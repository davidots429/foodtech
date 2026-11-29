"""Run the customer Business API behind the private customer proxy."""

import os
import re

import uvicorn
from fastapi import HTTPException

from .ai import CUSTOMER_AI_PREFIX, external_router
from .auth import Settings
from .auth_store import CUSTOMER_AUTH_TABLE, get_customer_store
from .customer_surface import CustomerSurface
from .main import create_app


business_app = create_app()
business_app.state.customer_auth_store = get_customer_store
app = CustomerSurface(
    business_app,
    excluded_paths=tuple(CUSTOMER_AI_PREFIX + route.path for route in external_router.routes),
    health_check=True,
)


def main() -> None:
    if (os.getenv("FOODTECH_STAGE") != "dev"
            or os.getenv("FOODTECH_AUTH_TABLE") != CUSTOMER_AUTH_TABLE
            or os.getenv("FOODTECH_PRINCIPAL_PROVISIONING_ENABLED") != "true"):
        raise SystemExit("Customer API requires the development shared session and principal settings.")
    try:
        settings = Settings.from_env()
    except HTTPException:
        raise SystemExit("Customer API authentication must be configured.") from None
    if not settings.secure_cookies or not re.fullmatch(
        r"https://cognito-idp[.]ap-southeast-2[.]amazonaws[.]com/ap-southeast-2_[A-Za-z0-9]+", settings.issuer,
    ):
        raise SystemExit("Customer API requires secure cookies and a development Cognito issuer.")
    uvicorn.run("foodtech_business_api.serve_customer_core_api:app", host="0.0.0.0", port=8080,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
