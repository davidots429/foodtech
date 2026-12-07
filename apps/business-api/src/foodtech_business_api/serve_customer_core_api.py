"""Run the customer Business API behind the private customer proxy."""

import os
import re

import uvicorn
from fastapi import HTTPException, Request

from .ai import CUSTOMER_AI_PREFIX, external_router
from .auth import Settings
from .auth_store import get_customer_store
from .runtime_tables import COOKING_SETTING, DEV_TABLES, check_isolated_services, runtime_tables
from .demo_cognito_relay import relay_arn
from .cooking_store import get_cooking_store
from .customer_surface import CustomerSurface
from .customer_local_chat import CustomerLocalChat
from .customer_identity_link import CustomerIdentityLink
from .main import create_app

COOKING_TABLE = DEV_TABLES.cooking
COOKING_STORE_SETTING = COOKING_SETTING
COMBI_FILE_SETTING = "FOODTECH_CUSTOMER_CORE_COMBI_FILE_ENABLED"
COMBI_FILE_OPERATIONS = frozenset({
    "create_meal", "get_meal", "list_meals", "record_rice_preparation", "import_combi_source", "get_combi_source_windows",
})
COOKING_OPERATIONS = frozenset({
    "create_job", "list_jobs", "get_job", "list_events", "get_time_monitor", "register_job_in_list",
    "transition", "record_tonkatsu_batch", "record_tonkatsu_initial_context", "record_jeyuk_feed",
    "record_jeyuk_discharge", "safety_event", "core_check", "tonkatsu_reheat",
    "complete_assessment", "list_assessments", "recook", "refresh_job_aggregates", "refresh_job_comparisons",
    "compare", "list_comparison_results", "list_current_comparisons", "get_comparison", "get_current_comparison",
    "comparison_status", "refresh_comparison", "create_aggregate", "list_groups_for_job", "get_aggregate",
    "list_group_results", "get_current_aggregate", "aggregate_status", "refresh_aggregate",
})


def _cooking_source_mode() -> str:
    return "PREBOUND" if os.getenv(COOKING_STORE_SETTING) == runtime_tables().cooking else "DISABLED"


def _combi_source_mode() -> str:
    if _cooking_source_mode() == "PREBOUND" and os.getenv(COMBI_FILE_SETTING) == "true":
        return "FILE_ONLY"
    return "DISABLED"


def _cooking_store(request: Request):
    if _cooking_source_mode() == "DISABLED":
        raise HTTPException(503, "배포 환경에는 공유 조리작업 저장소가 필요합니다.")
    operation = request.scope["route"].name
    if operation not in COOKING_OPERATIONS and not (
        operation in COMBI_FILE_OPERATIONS and _combi_source_mode() == "FILE_ONLY"
    ):
        raise HTTPException(503, "이 배포 환경에서 사용할 수 없는 조리 기능입니다.")
    job_id = request.path_params.get("job_id")
    if job_id is not None and not re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", job_id):
        raise HTTPException(404, "조리작업을 찾을 수 없습니다.")
    return get_cooking_store(table_name=runtime_tables().cooking)


business_app = create_app()
business_app.state.customer_auth_store = get_customer_store
business_app.state.customer_core_cooking_store = _cooking_store
business_app.state.customer_combi_source_mode = _combi_source_mode
business_app.state.customer_cooking_source_mode = _cooking_source_mode
business_app.state.customer_local_chat = None
business_app.state.customer_identity_link = None
app = CustomerSurface(
    business_app,
    excluded_paths=tuple(CUSTOMER_AI_PREFIX + route.path for route in external_router.routes),
    health_check=True,
)


def main() -> None:
    try:
        tables = runtime_tables()
        check_isolated_services()
        relay_arn("customer")
    except ValueError as error:
        raise SystemExit(str(error)) from None
    cooking_table = os.getenv(COOKING_STORE_SETTING, "")
    if (os.getenv("FOODTECH_STAGE") != "dev"
            or os.getenv("FOODTECH_AUTH_TABLE") != tables.auth
            or os.getenv("FOODTECH_PRINCIPAL_PROVISIONING_ENABLED") != "true"
            or cooking_table not in ("", tables.cooking)):
        raise SystemExit("Customer API requires the development shared session and principal settings.")
    if os.getenv(COMBI_FILE_SETTING) == "true" and cooking_table != tables.cooking:
        raise SystemExit("Customer Combi file import requires the development cooking store.")
    try:
        settings = Settings.from_env()
    except HTTPException:
        raise SystemExit("Customer API authentication must be configured.") from None
    if not settings.secure_cookies or not re.fullmatch(
        r"https://cognito-idp[.]ap-southeast-2[.]amazonaws[.]com/ap-southeast-2_[A-Za-z0-9]+", settings.issuer,
    ):
        raise SystemExit("Customer API requires secure cookies and a development Cognito issuer.")
    try:
        business_app.state.customer_local_chat = CustomerLocalChat.configured(os.environ)
    except ValueError:
        raise SystemExit("Customer chat TLS configuration is invalid.") from None
    try:
        business_app.state.customer_identity_link = CustomerIdentityLink.configured(os.environ)
    except ValueError:
        raise SystemExit("Customer identity link TLS configuration is invalid.") from None
    uvicorn.run(app, host="0.0.0.0", port=8080,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
