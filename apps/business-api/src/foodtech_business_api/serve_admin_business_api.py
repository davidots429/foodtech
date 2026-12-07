"""Run the isolated administrator authentication and Tier review API."""

import os
import re

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from starlette.routing import compile_path

from .admin_model_trial import DynamoModelTrialStore, TRIAL_ROUTE, router as model_trial_router
from .auth import AdminSessionSettings, router as auth_router
from .auth_store import get_admin_store
from .tier import router as tier_router
from .runtime_tables import DEV_TABLES, check_isolated_services, runtime_tables
from .demo_cognito_relay import relay_arn

TIER_TABLE = DEV_TABLES.tier
ALLOWED = frozenset({
    ("POST", "/api/auth/admin/password"),
    ("POST", "/api/auth/admin/totp"),
    ("GET", "/api/admin/me"),
    ("GET", "/api/admin/session/refresh-context"),
    ("POST", "/api/admin/session/refresh"),
    ("POST", "/api/admin/logout"),
    ("GET", "/api/admin/tier-requests/pending"),
})
TIER_DECISION = compile_path("/api/admin/tier-requests/{subject}/{application_id}/decision")[0]
app = FastAPI(title="Foodtech Admin", docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
app.state.admin_session_settings = AdminSessionSettings.from_env
app.state.admin_auth_store = get_admin_store
app.state.admin_model_trial_store = None
app.include_router(auth_router)
app.include_router(tier_router)
app.include_router(model_trial_router)


@app.exception_handler(RequestValidationError)
async def invalid_admin_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
    return JSONResponse({"detail": "요청 형식이 올바르지 않습니다."}, status_code=422,
                        headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def admin_routes(request: Request, call_next):
    path = get_route_path(request.scope)
    method = request.method
    if method == "GET" and path == "/healthz":
        return JSONResponse({"status": "ok"})
    if (method, path) in ALLOWED or (method == "POST" and TIER_DECISION.fullmatch(path)):
        return await call_next(request)
    if (method == "POST" and path == TRIAL_ROUTE and request.scope.get("raw_path") == TRIAL_ROUTE.encode()
            and not request.scope.get("query_string") and app.state.admin_model_trial_store is not None):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response
    return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})


def main() -> None:
    try:
        tables = runtime_tables()
        check_isolated_services()
        relay_arn("admin")
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if (os.getenv("FOODTECH_STAGE") != "dev" or os.getenv("FOODTECH_ENVIRONMENT") != "dev"
            or os.getenv("FOODTECH_PRINCIPAL_PROVISIONING_ENABLED") != "true"
            or os.getenv("FOODTECH_TIER_TABLE") != tables.tier
            or not re.fullmatch(
                r"arn:aws:kms:ap-southeast-2:\d{12}:key/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",
                os.getenv("FOODTECH_AUTH_REFRESH_KEY_ARN", ""),
            )):
        raise SystemExit("Admin API requires development session, Tier and refresh settings.")
    try:
        AdminSessionSettings.from_env()
    except HTTPException:
        raise SystemExit("Admin API authentication must be configured.") from None
    if os.getenv("FOODTECH_ADMIN_MODEL_TRIAL_ENABLED") == "true":
        try:
            app.state.admin_model_trial_store = DynamoModelTrialStore.from_env()
        except ValueError:
            raise SystemExit("Admin model trial registration requires the strict development registry.") from None
    uvicorn.run(app, host="0.0.0.0", port=8080, ws="none", proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
