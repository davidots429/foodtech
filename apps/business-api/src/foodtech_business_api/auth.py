"""Initial Cognito code/PKCE BFF and server-owned browser sessions."""

import base64
import asyncio
import hashlib
import os
import re
import secrets
import time
from dataclasses import dataclass
from importlib.resources import files
from urllib.parse import urlencode, urlparse

import httpx
import jwt
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from .auth_store import CUSTOMER_AUTH_TABLE, AuthStore, LoginFlow, Session, get_store
from . import demo_cognito_relay as demo_relay
from .tier_store import get_tier_store

router = APIRouter(prefix="/api")
SESSION_COOKIE = "ft_session"
FLOW_COOKIE = "ft_login_flow"
FLOW_SECONDS = 300
SESSION_SECONDS = 3600
REFRESH_SESSION_SECONDS = 8 * 3600
REFRESH_LEASE_SECONDS = 30
DEMO_NOTICE = "실제 과금이 발생하지 않으며 사업자 진위 조회를 수행하지 않는 비영리 시연 기능입니다."
ADMIN_ACR = "urn:cognito:loa:4"
_DEV_COGNITO_ISSUER = re.compile(
    r"https://cognito-idp[.]ap-southeast-2[.]amazonaws[.]com/ap-southeast-2_[A-Za-z0-9]+"
)
_HTTPS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HTTPS_ORIGIN = re.compile(rf"https://{_HTTPS_LABEL}(?:\.{_HTTPS_LABEL})+(?::443)?")


@dataclass(frozen=True)
class Settings:
    issuer: str
    domain: str
    customer_client_id: str
    admin_client_id: str
    customer_callback: str
    admin_callback: str
    customer_web: str
    admin_web: str
    secure_cookies: bool

    @classmethod
    def from_env(cls) -> "Settings":
        names = (
            "FOODTECH_COGNITO_ISSUER", "FOODTECH_COGNITO_DOMAIN",
            "FOODTECH_CUSTOMER_CLIENT_ID", "FOODTECH_ADMIN_CLIENT_ID",
            "FOODTECH_CUSTOMER_CALLBACK", "FOODTECH_ADMIN_CALLBACK",
            "FOODTECH_CUSTOMER_WEB", "FOODTECH_ADMIN_WEB",
        )
        values = [os.getenv(name, "").rstrip("/") for name in names]
        if not all(values):
            raise HTTPException(503, "Cognito 설정이 완료되지 않았습니다.")
        secure = os.getenv("FOODTECH_SECURE_COOKIES", "true").lower() == "true"
        if secure and not os.getenv("FOODTECH_AUTH_TABLE"):
            raise HTTPException(503, "배포 환경에는 공유 인증 저장소가 필요합니다.")
        if not values[0].startswith("https://") or not values[1].startswith("https://"):
            raise HTTPException(503, "Cognito 주소는 HTTPS여야 합니다.")
        if secure and any(not value.startswith("https://") for value in values[4:]):
            raise HTTPException(503, "공개 URL은 HTTPS여야 합니다.")
        if not secure and any(urlparse(value).hostname not in {"localhost", "127.0.0.1"} for value in values[4:]):
            raise HTTPException(503, "비보안 쿠키는 로컬 개발에서만 허용됩니다.")
        return cls(*values, secure)

    def client(self, surface: str) -> tuple[str, str, str]:
        if surface == "customer":
            return self.customer_client_id, self.customer_callback, self.customer_web
        if surface == "admin":
            return self.admin_client_id, self.admin_callback, self.admin_web
        raise HTTPException(404)


@dataclass(frozen=True)
class ClaimCustomerSessionSettings:
    issuer: str

    @classmethod
    def from_env(cls) -> "ClaimCustomerSessionSettings":
        issuer = os.getenv("FOODTECH_COGNITO_ISSUER", "")
        if _DEV_COGNITO_ISSUER.fullmatch(issuer) is None:
            raise HTTPException(503, "고객 Cognito 설정이 올바르지 않습니다.")
        if os.getenv("FOODTECH_AUTH_TABLE") != CUSTOMER_AUTH_TABLE:
            raise HTTPException(503, "공유 인증 저장소 설정이 올바르지 않습니다.")
        return cls(issuer)


@dataclass(frozen=True)
class AdminSessionSettings:
    issuer: str
    domain: str
    admin_client_id: str
    admin_web: str
    secure_cookies: bool = True

    @classmethod
    def from_env(cls) -> "AdminSessionSettings":
        issuer = os.getenv("FOODTECH_COGNITO_ISSUER", "")
        domain = os.getenv("FOODTECH_COGNITO_DOMAIN", "").rstrip("/")
        web = os.getenv("FOODTECH_ADMIN_WEB", "").rstrip("/")
        admin_id = os.getenv("FOODTECH_ADMIN_CLIENT_ID", "")
        customer_id = os.getenv("FOODTECH_CUSTOMER_CLIENT_ID", "")
        from .runtime_tables import runtime_tables

        try:
            admin_auth_table = runtime_tables().auth
        except ValueError:
            raise HTTPException(503, "관리자 저장소 설정이 올바르지 않습니다.") from None
        if (os.getenv("FOODTECH_SECURE_COOKIES", "true").lower() != "true"
                or os.getenv("FOODTECH_AUTH_TABLE") != admin_auth_table
                or _DEV_COGNITO_ISSUER.fullmatch(issuer) is None
                or not all(_HTTPS_ORIGIN.fullmatch(origin) for origin in (domain, web))
                or not all(re.fullmatch(r"[A-Za-z0-9]{1,128}", identifier) for identifier in (admin_id, customer_id))
                or admin_id == customer_id):
            raise HTTPException(503, "관리자 Cognito 설정이 올바르지 않습니다.")
        return cls(issuer, domain, admin_id, web)

    def client(self, surface: str) -> tuple[str, str, str]:
        if surface != "admin":
            raise HTTPException(404)
        return self.admin_client_id, "", self.admin_web


def _session_settings(request: Request, surface: str) -> Settings | AdminSessionSettings:
    app_state = getattr(request.scope.get("app"), "state", None)
    admin_settings = getattr(app_state, "admin_session_settings", None)
    if admin_settings is not None:
        if surface != "admin":
            raise HTTPException(404)
        return admin_settings()
    return Settings.from_env()


def auth_store_for(request: Request) -> AuthStore:
    app_state = getattr(request.scope.get("app"), "state", None)
    admin_store = getattr(app_state, "admin_auth_store", None)
    if admin_store is not None:
        return admin_store()
    customer_store = getattr(app_state, "customer_auth_store", None)
    return customer_store() if customer_store is not None else get_store()


def _cookie(response: Response, name: str, value: str, max_age: int, secure: bool) -> None:
    response.set_cookie(
        name, value, max_age=max_age, httponly=True, secure=secure,
        samesite="lax", path="/api",
    )


def _cognito_access(settings: Settings | AdminSessionSettings | ClaimCustomerSessionSettings, subject: str, surface: str) -> bool:
    """Check current account and admin group, including changes outside this API."""
    client = boto3.client("cognito-idp", region_name="ap-southeast-2")
    pool_id = settings.issuer.rsplit("/", 1)[-1]
    try:
        user = client.admin_get_user(UserPoolId=pool_id, Username=subject)
        attributes = {item['Name']: item.get('Value') for item in user.get('UserAttributes', []) if 'Name' in item}
        if not user.get("Enabled", False) or user.get("UserStatus") != "CONFIRMED" or attributes.get('sub') != subject:
            return False
        if surface == "admin":
            pages = client.get_paginator("admin_list_groups_for_user").paginate(
                UserPoolId=pool_id, Username=subject,
            )
            return any(group.get("GroupName") == "foodtech-admin"
                       for page in pages for group in page.get("Groups", []))
        return True
    except client.exceptions.UserNotFoundException:
        return False


async def _checked_cognito_access(settings: Settings | AdminSessionSettings | ClaimCustomerSessionSettings, subject: str, surface: str) -> bool:
    try:
        return await asyncio.to_thread(_cognito_access, settings, subject, surface)
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(503, "현재 계정 권한을 확인할 수 없습니다.") from exc


async def _login_principal(settings, store, subject, surface):
    from .account_withdrawal import WithdrawalConflict, _integer
    from .principal_enrollment import PrincipalEnrollmentConflict
    provision = os.getenv('FOODTECH_PRINCIPAL_PROVISIONING_ENABLED') == 'true'
    try:
        principal = await asyncio.to_thread(store.principal_record if provision else store.principal, subject)
        def check(record):
            if not isinstance(record, dict) or record.get('suspended', False) is not False or 'deletion_lock_request' in record or \
                    (surface == 'admin' and record.get('admin_blocked')):
                raise HTTPException(403, '이용이 중단되었거나 권한이 회수된 계정입니다.')
            if provision:
                _integer(record.get('epoch'))
        if principal is None and isinstance(settings, AdminSessionSettings):
            raise HTTPException(403, '관리자 계정이 준비되지 않았습니다.')
        if principal is not None:
            check(principal)
        elif not provision:
            check(None)
        # Read the generation before the uncached external identity check. An
        # old check cannot recreate a principal removed by fenced retirement.
        generation = await asyncio.to_thread(store.enrollment_fence) if principal is None and provision else None
        if not await _checked_cognito_access(settings, subject, surface):
            raise HTTPException(403, '현재 계정 권한을 확인할 수 없습니다.')
        if principal is None:
            principal = await asyncio.to_thread(store.enroll_principal, subject, generation)
        check(principal)
        return principal
    except (PrincipalEnrollmentConflict, WithdrawalConflict):
        raise HTTPException(409, '계정 초기화 상태가 변경되었거나 준비되지 않았습니다. 다시 인증해 주세요.') from None
    except (BotoCoreError, ClientError):
        raise HTTPException(503, '계정 상태 저장소를 확인하지 못했습니다.') from None


async def _flow(surface: str, settings: Settings, *, request: Request, signup: bool = False,
                purpose: str = 'login') -> RedirectResponse:
    if purpose not in {'login', 'withdrawal'} or (purpose == 'withdrawal' and (surface != 'customer' or signup)):
        raise HTTPException(400, '로그인 목적이 올바르지 않습니다.')
    client_id, callback, _ = settings.client(surface)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    flow_id = secrets.token_urlsafe(32)
    state = secrets.token_urlsafe(32)
    started_at = int(time.time())
    await asyncio.to_thread(auth_store_for(request).save_flow, flow_id,
                            LoginFlow(surface, state, verifier, started_at + FLOW_SECONDS, purpose, started_at))
    params = {
        "response_type": "code", "client_id": client_id, "redirect_uri": callback,
        "scope": "openid email profile aws.cognito.signin.user.admin" if surface == "customer" else "openid email profile",
        "state": state,
        "code_challenge_method": "S256", "code_challenge": challenge,
    }
    if surface == "admin":
        params["acr_values"] = ADMIN_ACR
        params["max_age"] = "0"
    if purpose == 'withdrawal':
        params['prompt'] = 'login'
        params['max_age'] = '0'
    query = urlencode(params)
    path = "/signup" if signup else "/oauth2/authorize"
    response = RedirectResponse(f"{settings.domain}{path}?{query}", status_code=303)
    _cookie(response, FLOW_COOKIE, flow_id, FLOW_SECONDS, settings.secure_cookies)
    return response


@router.get("/auth/{surface}/login")
async def login(surface: str, request: Request) -> RedirectResponse:
    return await _flow(surface, Settings.from_env(), request=request)


@router.get("/auth/customer/signup")
async def signup(request: Request) -> RedirectResponse:
    return await _flow("customer", Settings.from_env(), request=request, signup=True)


def _claims(token: str, settings: Settings | AdminSessionSettings, client_id: str, use: str) -> dict:
    try:
        arn = demo_relay.relay_arn()
        client = (demo_relay.jwk_client(arn, settings.issuer) if arn
                  else jwt.PyJWKClient(f"{settings.issuer}/.well-known/jwks.json"))
        key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], issuer=settings.issuer,
            audience=client_id if use == "id" else None,
            options={"verify_aud": use == "id", "require": ["exp", "iss", "sub", "token_use"]},
            leeway=30,
        )
        if claims.get("token_use") != use:
            raise ValueError("wrong token type")
        if use == "access" and claims.get("client_id") != client_id:
            raise ValueError("wrong client")
        return claims
    except (jwt.PyJWTError, ValueError) as exc:
        raise HTTPException(401, "인증 결과를 확인할 수 없습니다.") from exc


async def _exchange(settings: Settings, client_id: str, callback_url: str, code: str, verifier: str) -> dict:
    arn = demo_relay.relay_arn("customer")
    if arn:
        if (client_id, callback_url) != (settings.customer_client_id, settings.customer_callback):
            raise ValueError("Cognito relay is restricted to the customer callback")
        return await asyncio.to_thread(demo_relay.invoke, arn, "exchange", code=code, verifier=verifier)
    async with httpx.AsyncClient(timeout=10) as client:
        token_response = await client.post(
            f"{settings.domain}/oauth2/token",
            data={"grant_type": "authorization_code", "client_id": client_id,
                  "code": code, "redirect_uri": callback_url, "code_verifier": verifier},
        )
        token_response.raise_for_status()
        return token_response.json()


def _refresh_cipher():
    key_arn = os.getenv("FOODTECH_AUTH_REFRESH_KEY_ARN", "")
    if not key_arn:
        return None
    environment = os.getenv("FOODTECH_ENVIRONMENT", "")
    if not environment:
        raise HTTPException(503, "세션 갱신 설정이 완료되지 않았습니다.")
    from .session_token_cipher import SessionTokenCipher
    try:
        return SessionTokenCipher(key_arn, environment)
    except (ValueError, BotoCoreError, ClientError) as exc:
        raise HTTPException(503, "세션 갱신을 사용할 수 없습니다.") from exc


async def _refresh_fields(session_id: str, surface: str, token: object) -> dict:
    cipher = _refresh_cipher()
    if cipher is None or token is None:
        return {}
    if not isinstance(token, str) or not token:
        raise HTTPException(401, "세션 갱신 정보를 확인할 수 없습니다.")
    try:
        ciphertext = await asyncio.to_thread(cipher.seal, bytearray(token.encode("utf-8")), session_id, surface)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(503, "세션 갱신을 준비할 수 없습니다.") from exc
    return {"refresh_ciphertext": ciphertext, "refresh_deadline": int(time.time()) + REFRESH_SESSION_SECONDS}


def _cognito_refresh(client_id: str, token: str) -> dict:
    # A lost response can follow a successful rotation. Send one exchange only.
    client = boto3.client("cognito-idp", region_name="ap-southeast-2",
                          config=Config(retries={"total_max_attempts": 1, "mode": "standard"}))
    return client.get_tokens_from_refresh_token(ClientId=client_id, RefreshToken=token)["AuthenticationResult"]


def _cognito_revoke(client_id: str, token: str) -> None:
    client = boto3.client("cognito-idp", region_name="ap-southeast-2")
    client.revoke_token(ClientId=client_id, Token=token)


async def _try_revoke(client_id: str, token: str) -> bool:
    try:
        await asyncio.to_thread(_cognito_revoke, client_id, token)
        return True
    except (BotoCoreError, ClientError, ValueError):
        return False


@router.get("/auth/{surface}/callback")
async def callback(surface: str, request: Request, code: str = "", state: str = "") -> RedirectResponse:
    settings = Settings.from_env()
    client_id, callback_url, web = settings.client(surface)
    flow_id = request.cookies.get(FLOW_COOKIE, "")
    if not flow_id:
        raise HTTPException(400, "로그인 요청이 만료되었거나 일치하지 않습니다.")
    store = auth_store_for(request)
    flow = await asyncio.to_thread(store.take_flow, flow_id)
    if not flow or flow.surface != surface or not code or not secrets.compare_digest(flow.state, state):
        raise HTTPException(400, "로그인 요청이 만료되었거나 일치하지 않습니다.")
    try:
        tokens = await _exchange(settings, client_id, callback_url, code, flow.verifier)
        identity = _claims(tokens["id_token"], settings, client_id, "id")
        access = _claims(tokens["access_token"], settings, client_id, "access")
        if identity["sub"] != access["sub"]:
            raise HTTPException(401, "인증 주체가 일치하지 않습니다.")
        if surface == "admin" and "foodtech-admin" not in access.get("cognito:groups", []):
            raise HTTPException(403, "관리자 권한이 없습니다.")
        if surface == "admin" and not (
            access.get("acr") == ADMIN_ACR
            or {"pwd", "otp", "mfa"}.issubset(set(access.get("amr") or []))
        ):
            raise HTTPException(403, "관리자 추가 인증이 필요합니다.")
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise HTTPException(401, "로그인을 완료할 수 없습니다.") from exc
    if flow.purpose == 'withdrawal':
        from .withdrawal_api import recovery_callback
        return await recovery_callback(request, settings, flow, identity, access)
    if flow.purpose != 'login':
        raise HTTPException(400, '로그인 목적이 올바르지 않습니다.')
    principal = await _login_principal(settings, store, identity['sub'], surface)
    if surface == 'customer':
        link = getattr(request.app.state, 'customer_identity_link', None)
        if link is not None:
            from .account_withdrawal import WithdrawalConflict, _integer
            try:
                epoch = _integer(principal.get('epoch'))
            except WithdrawalConflict:
                raise HTTPException(503, '계정 연결을 확인할 수 없습니다.') from None
            await link.ensure(subject=identity['sub'], epoch=epoch)
    old_session_id = request.cookies.get(SESSION_COOKIE, "")
    if old_session_id:
        await asyncio.to_thread(store.delete_session, old_session_id)
    session_id = secrets.token_urlsafe(32)
    refresh_fields = await _refresh_fields(session_id, surface, tokens.get("refresh_token"))
    access_expires = int(min(time.time() + SESSION_SECONDS, float(access["exp"])))
    if refresh_fields:
        refresh_fields["access_expires"] = access_expires
    await asyncio.to_thread(store.save_session, session_id, Session(
        surface, identity["sub"], identity.get("email"), secrets.token_urlsafe(32),
        refresh_fields.get("refresh_deadline", access_expires),
        int(principal.get("epoch", 0)),
        tokens["access_token"], **refresh_fields,
    ))
    response = RedirectResponse(web, status_code=303)
    response.delete_cookie(FLOW_COOKIE, path="/api")
    _cookie(response, SESSION_COOKIE, session_id, REFRESH_SESSION_SECONDS if refresh_fields else SESSION_SECONDS, settings.secure_cookies)
    return response


def _admin_password_auth(client_id: str, username: str, password: str) -> dict:
    client = boto3.client("cognito-idp", region_name="ap-southeast-2")
    return client.initiate_auth(
        ClientId=client_id, AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password},
    )


def _admin_totp_auth(client_id: str, username: str, challenge_session: str, code: str) -> dict:
    client = boto3.client("cognito-idp", region_name="ap-southeast-2")
    return client.respond_to_auth_challenge(
        ClientId=client_id, ChallengeName="SOFTWARE_TOKEN_MFA", Session=challenge_session,
        ChallengeResponses={"USERNAME": username, "SOFTWARE_TOKEN_MFA_CODE": code},
    )


@router.post("/auth/admin/password")
async def admin_password(body: dict, request: Request) -> Response:
    """Use Cognito's direct MFA challenge when ACR/AMR is unavailable in this pool."""
    settings = _session_settings(request, "admin")
    username, password = body.get("username"), body.get("password")
    if not isinstance(username, str) or not 3 <= len(username) <= 320 or not isinstance(password, str) or not password:
        raise HTTPException(400, "계정과 비밀번호를 입력해야 합니다.")
    try:
        result = await asyncio.to_thread(_admin_password_auth, settings.admin_client_id, username, password)
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(401, "로그인 정보를 확인하지 못했습니다.") from exc
    if result.get("ChallengeName") != "SOFTWARE_TOKEN_MFA" or not result.get("Session"):
        raise HTTPException(403, "관리자 인증에는 인증 앱 TOTP가 필요합니다.")
    flow_id = secrets.token_urlsafe(32)
    await asyncio.to_thread(auth_store_for(request).save_flow, flow_id, LoginFlow(
        "admin_totp", username, result["Session"], int(time.time() + FLOW_SECONDS),
    ))
    response = JSONResponse({"next": "SOFTWARE_TOKEN_MFA"})
    response.headers["Cache-Control"] = "no-store"
    _cookie(response, FLOW_COOKIE, flow_id, FLOW_SECONDS, settings.secure_cookies)
    return response


@router.post("/auth/admin/totp")
async def admin_totp(request: Request, body: dict) -> Response:
    settings = _session_settings(request, "admin")
    store = auth_store_for(request)
    code = body.get("code")
    if not isinstance(code, str) or len(code) != 6 or not code.isdigit():
        raise HTTPException(400, "6자리 인증 코드를 입력해야 합니다.")
    flow_id = request.cookies.get(FLOW_COOKIE, "")
    flow = await asyncio.to_thread(store.take_flow, flow_id) if flow_id else None
    if not flow or flow.surface != "admin_totp":
        raise HTTPException(400, "관리자 인증 요청이 만료되었습니다.")
    try:
        result = await asyncio.to_thread(_admin_totp_auth, settings.admin_client_id, flow.state, flow.verifier, code)
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(401, "인증 코드를 확인하지 못했습니다. 다시 로그인해 주세요.") from exc
    tokens = result.get("AuthenticationResult")
    if not tokens or result.get("ChallengeName"):
        raise HTTPException(403, "관리자 추가 인증을 완료하지 못했습니다.")
    identity = _claims(tokens["IdToken"], settings, settings.admin_client_id, "id")
    access = _claims(tokens["AccessToken"], settings, settings.admin_client_id, "access")
    if identity["sub"] != access["sub"] or "foodtech-admin" not in access.get("cognito:groups", []):
        raise HTTPException(403, "관리자 권한이 없습니다.")
    principal = await _login_principal(settings, store, identity['sub'], 'admin')
    old_session_id = request.cookies.get(SESSION_COOKIE, "")
    if old_session_id:
        await asyncio.to_thread(store.delete_session, old_session_id)
    session_id = secrets.token_urlsafe(32)
    refresh_fields = await _refresh_fields(session_id, "admin", tokens.get("RefreshToken"))
    access_expires = int(min(time.time() + SESSION_SECONDS, float(access["exp"])))
    if refresh_fields:
        refresh_fields["access_expires"] = access_expires
    await asyncio.to_thread(store.save_session, session_id, Session(
        "admin", identity["sub"], identity.get("email"), secrets.token_urlsafe(32),
        refresh_fields.get("refresh_deadline", access_expires), int(principal.get("epoch", 0)),
        tokens["AccessToken"], **refresh_fields,
    ))
    response = JSONResponse({"authenticated": True})
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(FLOW_COOKIE, path="/api")
    _cookie(response, SESSION_COOKIE, session_id, REFRESH_SESSION_SECONDS if refresh_fields else SESSION_SECONDS, settings.secure_cookies)
    return response


async def _session(request: Request, surface: str, *, allow_expired_access: bool = False) -> Session:
    app_state = getattr(request.scope.get("app"), "state", None)
    claim_settings = getattr(app_state, "claim_customer_session_settings", None)
    admin_settings = getattr(app_state, "admin_session_settings", None)
    if (surface not in {"customer", "admin"} or (claim_settings is not None and surface != "customer")
            or (admin_settings is not None and surface != "admin")):
        raise HTTPException(404)
    session_id = request.cookies.get(SESSION_COOKIE, "")
    if not session_id:
        raise HTTPException(401, "로그인이 필요합니다.")
    settings = claim_settings() if claim_settings is not None else None
    store = auth_store_for(request)
    session = await asyncio.to_thread(store.read_session, session_id)
    if not session or session.surface != surface:
        raise HTTPException(401, "로그인이 필요합니다.")
    strict_principal = settings is not None or os.getenv('FOODTECH_PRINCIPAL_PROVISIONING_ENABLED') == 'true'
    principal = await asyncio.to_thread(store.principal_record if strict_principal else store.principal, session.subject)
    if principal is None:
        await asyncio.to_thread(store.delete_session, session_id)
        raise HTTPException(401, '계정 상태가 없거나 삭제되었습니다.')
    if strict_principal:
        from .account_withdrawal import WithdrawalConflict, _integer
        try:
            _integer(principal.get('epoch'))
            if principal.get('suspended', False) is not False:
                raise WithdrawalConflict('account is not active')
        except WithdrawalConflict:
            await asyncio.to_thread(store.delete_session, session_id)
            raise HTTPException(401, '계정 상태가 유효하지 않거나 이용이 중단되었습니다.') from None
    if (int(principal.get("epoch", 0)) != session.epoch or principal.get("suspended")
            or "deletion_lock_request" in principal
            or (surface == "admin" and principal.get("admin_blocked"))):
        await asyncio.to_thread(store.delete_session, session_id)
        raise HTTPException(401, "세션 권한이 회수되었습니다.")
    if not await _checked_cognito_access(settings if settings is not None else _session_settings(request, surface),
                                         session.subject, surface):
        await asyncio.to_thread(store.delete_session, session_id)
        raise HTTPException(401, "현재 계정 권한이 없습니다.")
    if not allow_expired_access and session.access_expires is not None and session.access_expires <= time.time():
        headers = {"Cache-Control": "no-store"}
        if session.refresh_ciphertext and session.refresh_deadline > time.time():
            headers["X-Foodtech-Session-State"] = "refresh-required"
        raise HTTPException(401, "세션 갱신이 필요합니다.", headers=headers)
    return session


@router.post("/{surface}/session/refresh")
async def refresh_session(surface: str, request: Request) -> Response:
    from .session_token_cipher import SessionTokenTemporarilyUnavailable

    session = await _session(request, surface, allow_expired_access=True)
    _csrf(request, session)
    cipher = _refresh_cipher()
    if not cipher or not session.refresh_ciphertext:
        raise HTTPException(401, "다시 로그인해야 합니다.")
    settings = _session_settings(request, surface)
    client_id, _, _ = settings.client(surface)
    session_id = request.cookies.get(SESSION_COOKIE, "")
    lease = secrets.token_urlsafe(32)
    store = auth_store_for(request)
    now = int(time.time())
    claimed = await asyncio.to_thread(store.claim_refresh, session_id, lease, now, now + REFRESH_LEASE_SECONDS)
    if not claimed:
        raise HTTPException(409, "세션 갱신이 진행 중이거나 만료되었습니다.")
    plaintext = None
    original_token = None
    tokens = None
    completed = False
    try:
        retry_headers = {"Cache-Control": "no-store", "Retry-After": str(REFRESH_LEASE_SECONDS)}
        try:
            plaintext = await asyncio.to_thread(cipher.open, claimed.refresh_ciphertext, session_id, surface)
        except SessionTokenTemporarilyUnavailable:
            raise HTTPException(503, "세션을 잠시 갱신할 수 없습니다.", headers=retry_headers) from None
        original_token = plaintext.decode("utf-8")
        try:
            tokens = await asyncio.to_thread(_cognito_refresh, client_id, original_token)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TooManyRequestsException":
                raise HTTPException(503, "세션을 잠시 갱신할 수 없습니다.", headers=retry_headers) from None
            raise
        identity = _claims(tokens["IdToken"], settings, client_id, "id")
        access = _claims(tokens["AccessToken"], settings, client_id, "access")
        if identity.get("sub") != session.subject or access.get("sub") != session.subject or \
                (surface == "admin" and "foodtech-admin" not in access.get("cognito:groups", [])):
            raise ValueError("invalid refreshed principal")
        isolated_admin = isinstance(settings, AdminSessionSettings)
        if isolated_admin:
            from .account_withdrawal import WithdrawalConflict, _integer
            access_confirmed = await _checked_cognito_access(settings, session.subject, surface)
            principal = await asyncio.to_thread(store.principal_record, session.subject)
            try:
                epoch = _integer(principal.get("epoch")) if principal is not None else None
            except WithdrawalConflict:
                epoch = None
        else:
            principal = await asyncio.to_thread(store.principal, session.subject)
            epoch = int(principal.get("epoch", 0))
        if (principal is None or epoch != session.epoch or principal.get("suspended")
                or (isolated_admin and principal.get("suspended", False) is not False)
                or "deletion_lock_request" in principal
                or (surface == "admin" and principal.get("admin_blocked"))
                or not (access_confirmed if isolated_admin
                        else await _checked_cognito_access(settings, session.subject, surface))):
            await asyncio.to_thread(store.delete_session, session_id)
            raise HTTPException(401, "세션 권한이 회수되었습니다.")
        replacement = tokens.get("RefreshToken")
        if replacement is not None:
            if not isinstance(replacement, str) or not replacement:
                raise ValueError("invalid rotated token")
            plaintext[:] = b"\x00" * len(plaintext)
            plaintext = bytearray(replacement.encode("utf-8"))
        ciphertext = await asyncio.to_thread(cipher.seal, plaintext, session_id, surface)
        expires = int(min(time.time() + SESSION_SECONDS, float(access["exp"]), claimed.refresh_deadline))
        completed = await asyncio.to_thread(store.finish_refresh, session_id, lease, claimed.refresh_version,
                                            int(time.time()), tokens["AccessToken"], ciphertext, expires)
        if not completed:
            raise HTTPException(409, "세션이 변경되었습니다. 다시 로그인해 주세요.")
    except HTTPException as exc:
        if tokens is not None and exc.status_code == 503:
            # A completed exchange may already have invalidated the stored token.
            raise HTTPException(401, "세션을 갱신하지 못했습니다. 다시 로그인해 주세요.") from None
        raise
    except (BotoCoreError, ClientError, KeyError, ValueError, UnicodeError) as exc:
        raise HTTPException(401, "세션을 갱신하지 못했습니다. 다시 로그인해 주세요.") from exc
    finally:
        if tokens is not None and not completed:
            orphan = tokens.get("RefreshToken") or original_token
            if isinstance(orphan, str) and orphan:
                await _try_revoke(client_id, orphan)
        if plaintext is not None:
            plaintext[:] = b"\x00" * len(plaintext)
    response = JSONResponse({"authenticated": True, "expires_in": max(0, expires - int(time.time()))})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/{surface}/session/refresh-context")
async def refresh_context(surface: str, request: Request) -> Response:
    """Recover the CSRF value for an existing, refreshable BFF session after a reload."""
    session = await _session(request, surface, allow_expired_access=True)
    if not session.refresh_ciphertext or session.refresh_deadline <= time.time():
        raise HTTPException(401, "다시 로그인해야 합니다.")
    response = JSONResponse({"csrf": session.csrf})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/{surface}/me")
async def me(surface: str, request: Request) -> Response:
    session = await _session(request, surface)
    current_tier = await asyncio.to_thread(get_tier_store().current, session.subject) if surface == "customer" else None
    tier = None if surface == "admin" else "DEMO_PAID" if current_tier and current_tier["status"] == "APPROVED_FOR_DEMO" else "FREE"
    combi_source_mode = getattr(request.app.state, "customer_combi_source_mode", None)
    capabilities = {"combi_source_mode": combi_source_mode()} if (
        surface == "customer" and combi_source_mode is not None
    ) else {}
    cooking_source_mode = getattr(request.app.state, "customer_cooking_source_mode", None)
    if surface == "customer" and cooking_source_mode is not None:
        capabilities["cooking_source_mode"] = cooking_source_mode()
    if surface == "customer" and hasattr(request.app.state, "customer_local_chat"):
        capabilities["local_chat_enabled"] = request.app.state.customer_local_chat is not None
        capabilities["cooking_chat_enabled"] = False
    if surface == "admin" and getattr(request.app.state, "admin_model_trial_store", None) is not None:
        capabilities["model_trial_enabled"] = True
    response = JSONResponse({"email": session.email, "surface": session.surface, "csrf": session.csrf,
            "tier": tier, "refresh_available": bool(session.refresh_ciphertext),
            "expires_in": max(0, int((session.access_expires or session.expires) - time.time())), **capabilities})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/customer/example")
async def example(request: Request) -> Response:
    await _session(request, "customer")
    # Packaged projection of fixtures/tonkatsu-process-high-v1.json. No tenant storage is read.
    data = files(__package__).joinpath("customer_example.json").read_bytes()
    return Response(data, media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/customer/demo-plan")
async def demo_plan(request: Request) -> dict:
    await _session(request, "customer")
    return {"price": "00원", "notice": DEMO_NOTICE, "billingEnabled": False,
            "businessVerificationEnabled": False}


def _totp_start(access_token: str) -> str:
    client = boto3.client("cognito-idp", region_name="ap-southeast-2")
    return client.associate_software_token(AccessToken=access_token)["SecretCode"]


def _totp_verify(access_token: str, code: str) -> None:
    client = boto3.client("cognito-idp", region_name="ap-southeast-2")
    result = client.verify_software_token(AccessToken=access_token, UserCode=code)
    if result.get("Status") != "SUCCESS":
        raise ValueError("TOTP verification failed")
    client.set_user_mfa_preference(
        AccessToken=access_token,
        SoftwareTokenMfaSettings={"Enabled": True, "PreferredMfa": True},
    )


def _csrf(request: Request, session: Session) -> None:
    if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session.csrf):
        raise HTTPException(403, "CSRF 확인에 실패했습니다.")


@router.post("/customer/mfa/totp/start")
async def totp_start(request: Request) -> Response:
    session = await _session(request, "customer")
    _csrf(request, session)
    if not session.access_token:
        raise HTTPException(401, "다시 로그인해야 합니다.")
    try:
        secret = await asyncio.to_thread(_totp_start, session.access_token)
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(503, "인증 앱 등록을 시작하지 못했습니다.") from exc
    response = JSONResponse({"secret": secret})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/customer/mfa/totp/verify")
async def totp_verify(request: Request, body: dict) -> dict:
    session = await _session(request, "customer")
    _csrf(request, session)
    if not session.access_token:
        raise HTTPException(401, "다시 로그인해야 합니다.")
    code = body.get("code")
    if not isinstance(code, str) or not code.isdigit() or len(code) != 6:
        raise HTTPException(400, "6자리 인증 코드를 입력해야 합니다.")
    try:
        await asyncio.to_thread(_totp_verify, session.access_token, code)
    except (BotoCoreError, ClientError, ValueError) as exc:
        raise HTTPException(400, "인증 코드를 확인하지 못했습니다.") from exc
    return {"totp": "ENABLED"}


@router.post("/{surface}/logout")
async def logout(surface: str, request: Request) -> Response:
    session = await _session(request, surface, allow_expired_access=True)
    _csrf(request, session)
    session_id = request.cookies.get(SESSION_COOKIE, "")
    removed = await asyncio.to_thread(auth_store_for(request).take_session, session_id)
    settings = _session_settings(request, surface)
    client_id, _, web = settings.client(surface)
    revoked = None
    if removed and removed.refresh_ciphertext:
        plaintext = None
        try:
            cipher = _refresh_cipher()
            if cipher:
                plaintext = await asyncio.to_thread(cipher.open, removed.refresh_ciphertext, session_id, surface)
                revoked = await _try_revoke(client_id, plaintext.decode("utf-8"))
            else:
                revoked = False
        except (ValueError, UnicodeError, HTTPException):
            revoked = False
        finally:
            if plaintext is not None:
                plaintext[:] = b"\x00" * len(plaintext)
    logout_url = f"{settings.domain}/logout?{urlencode({'client_id': client_id, 'logout_uri': web})}"
    response = JSONResponse({"logoutUrl": logout_url, "cognitoTokenRevoked": revoked})
    response.delete_cookie(SESSION_COOKIE, path="/api")
    return response


@router.post("/admin/users/{subject}/revoke-admin")
async def revoke_admin(subject: str, request: Request) -> dict:
    """Project-admin action: deny future admin logins and all existing sessions."""
    session = await _session(request, "admin")
    _csrf(request, session)
    if not subject or len(subject) > 128:
        raise HTTPException(400, "대상 식별자가 올바르지 않습니다.")
    await asyncio.to_thread(get_store().block_admin, subject)
    return {"subject": subject, "adminAccess": "REVOKED"}


@router.post("/admin/users/{subject}/suspend")
async def suspend_user(subject: str, request: Request) -> dict:
    session = await _session(request, "admin")
    _csrf(request, session)
    if not subject or len(subject) > 128:
        raise HTTPException(400, "대상 식별자가 올바르지 않습니다.")
    await asyncio.to_thread(get_store().suspend_user, subject)
    return {"subject": subject, "account": "SUSPENDED"}
