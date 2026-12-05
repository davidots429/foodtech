"""Disposable, read-only probe app. Never imported by either service entry point."""

import json
import re
from time import monotonic_ns, time
from uuid import UUID, uuid4

from fastapi import FastAPI
from starlette.responses import Response

from foodtech_business_api import auth, cooking
from foodtech_business_api.auth_store import CUSTOMER_AUTH_TABLE, DynamoAuthStore


# Synthetic upstream identity context is a unique in-process object, not a header,
# environment value, session field, or reachable authentication endpoint.
ISSUER = auth.ClaimCustomerSessionSettings("https://identity-probe.invalid")
ROOT = "/api/customer/cooking-jobs/"
STORE_NAMESPACE = "FTPROBE#"


class TrialDynamoAuthStore(DynamoAuthStore):
    def __init__(self):
        super().__init__(CUSTOMER_AUTH_TABLE, customer_namespace=True)
        self._namespace = STORE_NAMESPACE


def is_id(x):
    try:
        return type(x) is str and str(UUID(x)) == x
    except (ValueError, AttributeError):
        return False


class RestrictedSessions:
    def __init__(self, store, subjects, session_ids):
        self.store, self.subjects, self.session_ids = store, subjects, session_ids

    def read_session(self, session_id):
        if session_id not in self.session_ids:
            return None
        owner, storage_id = self.session_ids[session_id]
        session = self.store.read_session(storage_id)
        if session is None or session.subject != owner or session.surface != "customer":
            return None
        return session

    def principal_record(self, subject):
        if subject not in self.subjects:
            return None
        return self.store.principal_record(subject)

    def delete_session(self, session_id):
        if session_id in self.session_ids:
            self.store.delete_session(self.session_ids[session_id][1])


class TrialSurface:
    def __init__(self, inner, jobs, deadline, now, emit):
        self.inner, self.jobs, self.deadline, self.now, self.emit = inner, jobs, deadline, now, emit
        self.paths = {ROOT + job: job for job in jobs}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.inner(scope, receive, send)
            return
        path = scope.get("path", "")
        if (scope["type"] != "http" or scope.get("scheme") != "https" or scope.get("method") != "GET"
                or path not in self.paths or scope.get("raw_path", b"") != path.encode("ascii")
                or scope.get("query_string") or self.now() >= self.deadline):
            await Response(status_code=404)(scope, receive, send)
            return
        start, body, rid = None, bytearray(), str(uuid4())

        async def checked_send(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body" or start is None:
                raise RuntimeError("unexpected probe response event")
            body.extend(message.get("body", b""))
            if len(body) > 262144:
                raise RuntimeError("oversize probe response")
            if message.get("more_body", False):
                return
            marker = None
            if start["status"] == 200:
                job = json.loads(body)["job"]
                job_id = self.paths[path]
                if (job["job_id"] != job_id or job["owner_subject"] != self.jobs[job_id]
                        or job["menu"] != "JEYUK"):
                    await Response(status_code=404)(scope, receive, send)
                    return
                marker = job.get("process_assessment") or {}
                if not any(k.lower() == b"cache-control" and v == b"no-store" for k, v in start["headers"]):
                    raise RuntimeError("probe job response can be cached")
                start = {**start, "headers": [*start["headers"], (b"x-fixture-request-id", rid.encode("ascii"))]}
            ready_before = monotonic_ns()
            ready = int(self.now() * 1000)
            ready_after = monotonic_ns()
            await send(start)
            await send({"type": "http.response.body", "body": bytes(body)})
            if marker is not None:
                completion_before = monotonic_ns()
                completion = int(self.now() * 1000)
                completion_after = monotonic_ns()
                self.emit({"job": job_id, "jobVersion": job["version"], "sampleSecond": marker.get("second"),
                           "status": 200, "requestId": rid, "readyMs": ready, "completedMs": completion,
                           "apiObservedMonoNs": {"ready": [ready_before, ready_after],
                                                "completed": [completion_before, completion_after]}})

        await self.inner(scope, receive, checked_send)


def build(*, jobs, session_ids, auth_store, cooking_store, deadline, emit, now=time):
    if (type(jobs) is not dict or not 1 <= len(jobs) <= 3 or not all(is_id(j) and is_id(o) for j, o in jobs.items())
            or type(session_ids) is not dict or len(session_ids) != 2
            or not all(type(k) is str and re.fullmatch(r"[a-zA-Z0-9_-]{43}", k) and type(v) is tuple and len(v) == 2
                       and is_id(v[0]) and type(v[1]) is str and re.fullmatch(r"ftprobe_[a-zA-Z0-9_-]{35}", v[1])
                       for k, v in session_ids.items())
            or len({v[1] for v in session_ids.values()}) != 2 or set(session_ids) & {v[1] for v in session_ids.values()}
            or len({v[0] for v in session_ids.values()}) != 2
            or not set(jobs.values()) <= {v[0] for v in session_ids.values()} or not now() < deadline <= now() + 7200
            or type(auth_store) is not TrialDynamoAuthStore or auth_store._namespace != STORE_NAMESPACE):
        raise ValueError("invalid reviewed synthetic identities, jobs, or deadline")
    if getattr(auth._checked_cognito_access, "_synthetic_probe", False):
        raise RuntimeError("run one trial app in its own process")
    jobs, session_ids = dict(jobs), dict(session_ids)
    subjects = frozenset(v[0] for v in session_ids.values())

    async def synthetic_identity_only(settings, subject, surface):
        return settings is ISSUER and subject in subjects and surface == "customer" and now() < deadline

    synthetic_identity_only._synthetic_probe = True
    auth._checked_cognito_access = synthetic_identity_only
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.claim_customer_session_settings = lambda: ISSUER
    app.state.customer_auth_store = lambda: RestrictedSessions(auth_store, subjects, session_ids)
    app.state.customer_core_cooking_store = lambda request: cooking_store
    app.add_api_route(ROOT + "{job_id}", cooking.get_job, methods=["GET"])
    return TrialSurface(app, jobs, deadline, now, emit)
