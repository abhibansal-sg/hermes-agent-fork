"""In-process stock plugin router; the embedding dashboard retains all host gates."""
from pathlib import Path

from fastapi import APIRouter, Request, WebSocket
from starlette.responses import JSONResponse, Response

from gateway.session_authorities import authority_for_home
from hermes_constants import get_hermes_home
from .stock_edge import create_staging_app


class AuthorityOwnerMount:
    def __init__(self, home, *, allowed_origins=(), push=None):
        self.home = Path(home).resolve()
        if push is not None and push.home != self.home:
            raise ValueError("Push home mismatch")
        self.allowed_origins, self.push = tuple(allowed_origins), push
        self._authority = self._edge = None

    def owner(self, scope):
        runner = getattr(scope["app"].state, "gateway_runner", None)
        if runner is None or getattr(runner, "_draining", False):
            return None
        if Path(get_hermes_home()).resolve() != self.home:
            return None
        authority = authority_for_home(runner, self.home)
        if (authority is None or str(self.home) != authority.profile_id
                or getattr(authority, "retiring", False)
                or getattr(authority, "retired", False)):
            return None
        return authority

    async def __call__(self, scope, receive, send):
        authority = self.owner(scope)
        socket = scope["type"] == "websocket"
        if socket and not (scope.get("state") or {}).get("plugin_ws_ticket_principal"):
            await send({"type": "websocket.close", "code": 4401})
            return
        if authority is None:
            if socket:
                await send({"type": "websocket.close", "code": 1013})
            else:
                await JSONResponse({"detail": "authority_owner_unavailable"}, status_code=503)(
                    scope, receive, send)
            return
        if authority is not self._authority:
            self._edge = create_staging_app(authority, home=self.home,
                allowed_origins=self.allowed_origins, push=self.push)
            self._authority = authority
        # FastAPI rebinds scope.app to the inner edge; retain the embedding owner state.
        owner_scope = dict(scope)

        async def receive_owned():
            if self.owner(owner_scope) is not authority:
                await send({"type": "websocket.close", "code": 1013})
                return {"type": "websocket.disconnect", "code": 1013}
            message = await receive()
            if self.owner(owner_scope) is not authority:
                await send({"type": "websocket.close", "code": 1013})
                return {"type": "websocket.disconnect", "code": 1013}
            return message

        await self._edge(dict(scope), receive_owned if socket else receive, send)


def create_owner_router(home, *, allowed_origins=(), push=None):
    """Export as ``router`` in a trusted plugin dashboard API module.

    Include through stock's plugin loader, never on an ungated public app.
    HTTP retains stock auth AND device auth. WS requires stock and mobile tickets.
    """
    adapter = AuthorityOwnerMount(home, allowed_origins=allowed_origins, push=push)
    router = APIRouter()

    class OwnerResponse(Response):
        async def __call__(self, scope, receive, send):
            await adapter(scope, receive, send)

    @router.api_route("/stock/{path:path}", methods=["GET", "POST", "DELETE"])
    async def http(request: Request):
        return OwnerResponse()

    @router.websocket("/stock/ws")
    async def socket(ws: WebSocket):
        await adapter(ws.scope, ws.receive, ws.send)

    return router