"""A bounded, private Lambda handler for one Cognito pool; no general proxy."""

import http.client
import json
import os
import re
import ssl
from urllib.parse import urlencode

_ISSUER_HOST = "cognito-idp.ap-southeast-2.amazonaws.com"
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}[.]auth[.]ap-southeast-2[.]amazoncognito[.]com")
_POOL = re.compile(r"ap-southeast-2_[A-Za-z0-9]+")
_CLIENT = re.compile(r"[A-Za-z0-9]{1,128}")
_CODE = re.compile(r"[A-Za-z0-9._~-]{1,512}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_CALLBACK = "https://app.kitchenrelay.o-r.kr/api/auth/customer/callback"
_MAX_BODY = 48_000


def _request(host, method, path, body=None):
    conn = http.client.HTTPSConnection(host, port=443, timeout=5, context=ssl.create_default_context())
    try:
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            raise ValueError
        data = resp.read(_MAX_BODY + 1)
        if len(data) > _MAX_BODY:
            raise ValueError
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise ValueError
        return obj
    finally:
        conn.close()


def _jwks():
    pool = os.environ.get("POOL_ID", "")
    if not _POOL.fullmatch(pool):
        raise ValueError
    obj = _request(_ISSUER_HOST, "GET", f"/{pool}/.well-known/jwks.json")
    keys = obj.get("keys")
    if not isinstance(keys, list) or not 1 <= len(keys) <= 16:
        raise ValueError
    result = []
    for key in keys:
        fields = ("kid", "kty", "alg", "use", "n", "e")
        if (not isinstance(key, dict) or key.get("kty") != "RSA"
                or key.get("alg") != "RS256" or key.get("use") != "sig"
                or not all(isinstance(key.get(k), str) and 0 < len(key[k]) <= 2048 for k in fields)):
            raise ValueError
        result.append({k: key[k] for k in fields})
    return {"keys": result}


def _exchange(code, verifier):
    host = os.environ.get("COGNITO_TOKEN_HOST", "")
    client = os.environ.get("CUSTOMER_CLIENT_ID", "")
    if (os.environ.get("SURFACE") != "customer" or not _DOMAIN.fullmatch(host)
            or not _CLIENT.fullmatch(client) or not isinstance(code, str) or not _CODE.fullmatch(code)
            or not isinstance(verifier, str) or not _VERIFIER.fullmatch(verifier)):
        raise ValueError
    data = _request(host, "POST", "/oauth2/token", urlencode({
        "grant_type": "authorization_code", "client_id": client,
        "redirect_uri": _CALLBACK, "code": code, "code_verifier": verifier,
    }).encode("ascii"))
    tokens = {name: data[name] for name in ("access_token", "id_token", "refresh_token") if name in data}
    if not {"access_token", "id_token"} <= tokens.keys() or not all(
        isinstance(value, str) and 1 <= len(value) <= 16_384 and value.isascii() for value in tokens.values()
    ):
        raise ValueError
    return tokens


def handler(event, _context):
    try:
        if not isinstance(event, dict) or os.environ.get("SURFACE") not in ("customer", "admin"):
            raise ValueError
        if event.get("operation") == "jwks" and set(event) == {"operation"}:
            return {"ok": True, "data": _jwks()}
        if event.get("operation") == "exchange" and set(event) == {"operation", "code", "verifier"}:
            return {"ok": True, "data": _exchange(event["code"], event["verifier"])}
    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError):
        pass
    # Do not log untrusted payload, remote errors, PKCE secrets or tokens.
    return {"ok": False}
