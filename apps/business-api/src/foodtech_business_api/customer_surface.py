"""Restrict a Business API listener to the customer's HTTP surface."""

from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.routing import compile_path
from starlette.types import ASGIApp, Receive, Scope, Send


class CustomerSurface:
    def __init__(self, downstream: ASGIApp, *, excluded_paths: tuple[str, ...] = (),
                 health_check: bool = False) -> None:
        self.downstream = downstream
        self.excluded = tuple(compile_path(path)[0] for path in excluded_paths)
        self.health_check = health_check

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.downstream(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        path = get_route_path(scope)
        if self.health_check and path == "/healthz" and scope.get("method") == "GET":
            await JSONResponse({"status": "ok"})(scope, receive, send)
            return
        if path.startswith(("/api/customer/", "/api/auth/customer/")):
            if not any(pattern.fullmatch(path.rstrip("/")) for pattern in self.excluded):
                await self.downstream(scope, receive, send)
                return
        response = JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        await response(scope, receive, send)
