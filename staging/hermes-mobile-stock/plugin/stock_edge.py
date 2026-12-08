"""Isolated staging ASGI edge; not mounted by the legacy plugin entry point."""
import asyncio
import hashlib
import json
import secrets
import time

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from hermes_cli.dashboard_auth import ProviderError
from . import device_tokens
from .stock_auth import MobileDeviceProvider

PREFIX = "/api/plugins/hermes-mobile/stock"
PROTOCOL = "hermes-mobile-stock-v1"
READ = {"ping", "session.list", "session.info", "session.resume",
        "session.detach", "session.events.since"}
CHAT = {"session.create", "prompt.submit", "prompt.receipt",
        "prompt.cancel", "session.interrupt"}


def create_staging_app(authority, *, home, allowed_origins=(), push=None):
    """Use an already-owned authority. Never starts a gateway or grants owner access."""
    provider = MobileDeviceProvider(home)
    if str(provider.home) != authority.profile_id:
        raise ValueError("Authority must belong to the resolved profile home")
    if push is not None and push.home != provider.home:
        raise ValueError("Push home mismatch")
    app = FastAPI()
    tickets = {}
    origins = frozenset(allowed_origins)
    app.state.mobile_provider = provider

    def verify(credential):
        try:
            return provider.verify_token(token=credential)
        except ProviderError:
            raise HTTPException(503, "Device registry unavailable") from None

    def origin_of(headers):
        origin = headers.get("origin")
        if origin is not None and origin not in origins:
            raise HTTPException(403, "Origin denied")
        return origin

    def authenticate(request):
        origin_of(request.headers)
        if request.query_params:
            raise HTTPException(400, "URL parameters are not supported")
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        principal = verify(credential) if scheme.lower() == "bearer" else None
        if principal is None:
            raise HTTPException(401, "Device credential required")
        return principal, credential

    @app.get(PREFIX + "/capabilities")
    async def capabilities(request: Request):
        principal, _ = authenticate(request)
        return {"protocol": PROTOCOL, "scopes": list(principal.scopes),
                "legacy_client": False, "push": push is not None,
                "approval_identity": ["session_id", "execution_generation", "prompt_id"],
                "device_issuance": "owner CLI only; no HTTP issuance"}

    @app.get(PREFIX + "/devices/me")
    async def current_device(request: Request):
        principal, _ = authenticate(request)
        with provider.home_scope():
            rows = device_tokens.list_devices()
        row = next((r for r in rows if r["device_id"] == principal.principal), None)
        if row is None:
            raise HTTPException(401, "Device revoked")
        return row

    @app.delete(PREFIX + "/devices/me")
    async def revoke_self(request: Request):
        principal, _ = authenticate(request)
        try:
            with provider.home_scope():
                device_tokens.revoke(principal.principal)
        except device_tokens.DeviceRegistryError:
            raise HTTPException(503, "Revocation persistence failed") from None
        return {"revoked": True}

    @app.post(PREFIX + "/ws-ticket")
    async def issue_ticket(request: Request):
        principal, credential = authenticate(request)
        if not set(principal.scopes) & {"chat", "approve"}:
            raise HTTPException(403, "Device scope required")
        now = time.monotonic()
        for key, entry in list(tickets.items()):
            if entry[1] <= now:
                tickets.pop(key, None)
        if len(tickets) >= 256:
            raise HTTPException(429, "Ticket capacity reached")
        ticket = secrets.token_urlsafe(32)
        tickets[hashlib.sha256(ticket.encode()).digest()] = (
            credential, now + 30, request.headers.get("origin"))
        return {"ticket": ticket, "expires_in": 30, "protocol": PROTOCOL}

    if push is not None:
        @app.post(PREFIX + "/push/me")
        async def subscribe_push(request: Request):
            principal, _ = authenticate(request)
            from .stock_push import KINDS
            try:
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > 8192:
                        raise HTTPException(413, "Subscription too large")
                body = json.loads(raw)
                if not isinstance(body, dict) or set(body) != {
                        "token", "environment", "sessions", "events"}:
                    raise ValueError()
                events = body["events"]
                if (not isinstance(events, list)
                        or any(not isinstance(e, str) or e not in KINDS
                               or KINDS[e] not in principal.scopes for e in events)):
                    raise HTTPException(403, "Device scope required")
                push.subscribe(principal.principal, **body)
            except (ValueError, TypeError):
                raise HTTPException(400, "Invalid push subscription") from None
            except OSError:
                raise HTTPException(503, "Push registry unavailable") from None
            return {"registered": True}

        @app.delete(PREFIX + "/push/me")
        async def unsubscribe_push(request: Request):
            principal, _ = authenticate(request)
            try:
                push.unsubscribe(principal.principal)
            except (ValueError, OSError):
                raise HTTPException(503, "Push registry unavailable") from None
            return {"removed": True}

    @app.websocket(PREFIX + "/ws")
    async def socket(ws: WebSocket):
        try:
            origin = origin_of(ws.headers)
            offered = ws.scope.get("subprotocols", [])
            credentials = [p.removeprefix("hermes-mobile-ticket.") for p in offered
                           if p.startswith("hermes-mobile-ticket.")]
            if ws.query_params or PROTOCOL not in offered or len(credentials) != 1:
                raise HTTPException(401, "Single-use ticket required")
            entry = tickets.pop(hashlib.sha256(credentials[0].encode()).digest(), None)
            if entry is None or entry[1] <= time.monotonic() or entry[2] != origin:
                raise HTTPException(401, "Invalid ticket")
            credential = entry[0]
            principal = verify(credential)
            if principal is None:
                raise HTTPException(401, "Device revoked")
        except HTTPException:
            await ws.close(code=1008)
            return
        from gateway.session_controls import AuthorityConnection
        from tui_gateway.ws import WSTransport
        caps = {"session:read"} if principal.scopes else set()
        if "chat" in principal.scopes:
            caps.update({"session:create", "session:submit", "session:control"})
        if "approve" in principal.scopes:
            caps.add("session:approve")
        identity = {"user_id": principal.principal, "profile_id": authority.profile_id,
                    "instance_id": authority.instance_id, "capabilities": sorted(caps)}
        await ws.accept(subprotocol=PROTOCOL)
        transport = WSTransport(ws, asyncio.get_running_loop(), auth_identity=identity)
        connection = AuthorityConnection(authority, transport, identity, operator=False)
        try:
            while True:
                # Bound revocation latency even for idle event subscribers.
                if verify(credential) != principal:
                    await ws.close(code=1008)
                    break
                try:
                    text = await asyncio.wait_for(ws.receive_text(), timeout=1)
                except TimeoutError:
                    continue
                # Recheck after blocking receive, before acting on a frame.
                if verify(credential) != principal:
                    await ws.close(code=1008)
                    break
                if len(text.encode()) > 65536:
                    await ws.close(code=1009)
                    break
                try:
                    frame = json.loads(text)
                except ValueError:
                    frame = None
                allowed = READ | (CHAT if "chat" in principal.scopes else set())
                if "approve" in principal.scopes:
                    allowed = allowed | {"approval.respond"}
                if not isinstance(frame, dict) or not isinstance(frame.get("method"), str):
                    response = {"jsonrpc": "2.0", "id": None,
                                "error": {"code": -32600, "message": "Invalid request"}}
                elif frame["method"] not in allowed:
                    response = {"jsonrpc": "2.0", "id": frame.get("id"),
                                "error": {"code": 403, "message": "Method denied"}}
                else:
                    response = await connection.dispatch(frame)
                    if (frame["method"] == "approval.respond"
                            and response.get("result", {}).get("status") == "resolved"):
                        from . import audit_log
                        params = frame["params"]
                        with provider.home_scope():
                            audit_log.append(session_id=params["session_id"],
                                prompt_id=params["prompt_id"],
                                execution_generation=params["execution_generation"],
                                choice=params["choice"], credential="device",
                                device_id=principal.principal)
                if response is not None:
                    await transport.write_async(response)
        except WebSocketDisconnect:
            pass
        except HTTPException:
            await ws.close(code=1008)
        finally:
            await connection.close()
            transport.close()

    return app