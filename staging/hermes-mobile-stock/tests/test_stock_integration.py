"""Real stock owner, ticket gate and lifecycle contracts; synthetic APNs only."""
import concurrent.futures
import json
import threading
import types
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import test_stock_edge as fixtures
from test_stock_auth import device_tokens
from mobile_port_test.stock_edge import PREFIX, PROTOCOL, create_staging_app
from mobile_port_test.stock_mount import create_owner_router
from mobile_port_test.stock_push import APNsTransport, PushLifecycle
from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
from hermes_cli.web_server_dashboard import PluginApiWebSocketGate
from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.EdgeTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.home, self.provider, self.authority = f.home, f.provider, f.authority
        self.headers, self.device = f.headers, f.device
        self.calls = []
        self.sent = threading.Event()
        self.push = PushLifecycle(self.home, sender=self.send)
        self.addCleanup(self.push.close)
        self.client = self.enterContext(TestClient(
            create_staging_app(self.authority, home=self.home, push=self.push)))

    def send(self, token, environment, payload):
        self.calls.append((token, environment, payload))
        self.sent.set()
        return 200

    def subscribe(self, **overrides):
        body = {"token": "a" * 64, "environment": "sandbox",
                "sessions": ["s"], "events": ["approval"]}
        body.update(overrides)
        return self.client.post(PREFIX + "/push/me", headers=self.headers, json=body)

    def opened(self, **overrides):
        data = {"session_id": "s", "kind": "approval", "prompt_id": "prompt",
                "execution_generation": 1, "params": {"command": "secret-do-not-copy"}}
        data.update(overrides)
        with self.provider.home_scope():
            self.push.opened(**data)

    def test_self_push_routes_scopes_and_private_registry(self):
        self.assertEqual(self.subscribe().status_code, 200)
        self.assertEqual(self.push.path.stat().st_mode & 0o777, 0o600)
        with self.provider.home_scope():
            other = device_tokens.issue("other")
        headers = {"Authorization": "Bearer " + other["token"]}
        self.assertEqual(self.client.delete(PREFIX + "/push/me", headers=headers).status_code, 200)
        self.assertIn(self.device, self.push._load())
        with self.provider.home_scope():
            rows = device_tokens._load()
            rows[self.device]["scopes"] = ["chat"]
            device_tokens._save(rows)
        self.assertEqual(self.subscribe().status_code, 403)
        self.assertEqual(self.client.post(PREFIX + "/push/me", json={}).status_code, 401)

    def test_prompt_delivery_is_scoped_generic_and_exact(self):
        self.assertEqual(self.subscribe().status_code, 200)
        self.opened(session_id="foreign")
        self.opened()
        self.assertTrue(self.sent.wait(5))
        self.push._queue.join()
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("secret-do-not-copy", json.dumps(self.calls))
        self.assertEqual(self.calls[0][2]["hermes"], {
            "event_type": "approval", "session_id": "s", "prompt_id": "prompt",
            "execution_generation": 1})
        self.opened()
        self.push._queue.join()
        self.assertEqual(len(self.calls), 1)

    def test_queued_settlement_revocation_and_scope_changes_suppress_delivery(self):
        self.subscribe()
        # Hold the worker before delivery so every state change is deterministic.
        entered, release = threading.Event(), threading.Event()
        deliver = self.push._deliver
        def blocked(key):
            entered.set()
            self.assertTrue(release.wait(5))
            deliver(key)
        with patch.object(self.push, "_deliver", blocked):
            self.opened()
            self.assertTrue(entered.wait(5))
            with self.provider.home_scope():
                self.push.settled(session_id="s", prompt_id="prompt", execution_generation=1)
                device_tokens.revoke(self.device)
            release.set()
            self.push._queue.join()
        self.assertEqual(self.calls, [])
        self.opened(prompt_id="revoked")
        self.push._queue.join()
        self.assertEqual(self.calls, [])

    def test_real_plugin_registration_prompt_dispatch_and_unload(self):
        self.subscribe()
        self.authority.runner.config = types.SimpleNamespace(multiplex_profiles=True)
        manager = PluginManager(scope_key=str(self.home), owner_home=self.home)
        ctx = PluginContext(PluginManifest(name="hermes-mobile"), manager)
        self.push.register(ctx)
        from gateway.session_prompt_hooks import _dispatch
        # Exercise stock profile binding/redaction/dispatch, retaining only this test's manager lookup.
        with self.provider.home_scope(), patch("hermes_cli.plugins._delivery_manager", return_value=manager):
            manager._discovered = True
            _dispatch("on_session_prompt", self.authority, {
                "session_id": "s", "kind": "approval", "prompt_id": "real-prompt",
                "execution_generation": 1, "params": {"command": "do-not-publish"}})
            self.assertTrue(self.sent.wait(5))
            _dispatch("on_session_prompt_settled", self.authority, {
                "session_id": "s", "kind": "approval", "prompt_id": "real-prompt",
                "execution_generation": 1, "reason": "settled"})
        manager._dispose_registrations(list(manager._registration_order))
        self.assertTrue(self.push._closed)
        self.assertFalse(manager._hooks)
        self.assertFalse(self.push._worker.is_alive())

    def mounted(self):
        import hermes_cli.web_server as web
        app = FastAPI()
        app.state.gateway_runner = types.SimpleNamespace(
            _draining=False, session_authority=self.authority)
        app.state.bound_host = ".".join(map(str, (127, 0, 0, 1)))
        app.state.auth_required = False
        app.state.trusted_public_hosts = set()
        app.state.ui_surface = "webapp"
        app.include_router(create_owner_router(self.home, push=self.push),
                           prefix="/api/plugins/hermes-mobile")
        app.add_middleware(PluginApiWebSocketGate)
        self.enterContext(patch.object(web, "app", app))
        self.enterContext(patch("hermes_cli.web_server_dashboard._plugin_api_request_refused",
                                new=AsyncMock(return_value=False)))
        self.enterContext(self.provider.home_scope())
        client = self.enterContext(TestClient(app, base_url="http://localhost",
            client=(app.state.bound_host, 50000)))
        return app, client

    def protocols(self, client, **extra):
        mobile = client.post(PREFIX + "/ws-ticket", headers=self.headers).json()["ticket"]
        ticket = mint_ticket(user_id="synthetic-owner", provider="synthetic-session",
            extra={"socket": "plugin", "plugin": "hermes-mobile",
                   "profile_home": str(self.home), **extra})
        return ["hermes-plugin-v1", "hermes-plugin-ticket." + ticket,
                PROTOCOL, "hermes-mobile-ticket." + mobile]

    def test_owner_router_real_stock_gate_requires_both_tickets(self):
        app, client = self.mounted()
        protocols = self.protocols(client)
        with client.websocket_connect("ws://localhost" + PREFIX + "/ws", subprotocols=protocols) as ws:
            ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(ws.receive_json()["result"], {"pong": True})
        for offered in (protocols, protocols[2:], self.protocols(client, plugin="foreign"),
                        self.protocols(client)[:2]):
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect("ws://localhost" + PREFIX + "/ws", subprotocols=offered):
                    pass
        app.state.gateway_runner = None
        self.assertEqual(client.get(PREFIX + "/capabilities", headers=self.headers).status_code, 503)

    def test_owner_retirement_cuts_socket_and_foreign_scope_refuses(self):
        app, client = self.mounted()
        with client.websocket_connect("ws://localhost" + PREFIX + "/ws", subprotocols=self.protocols(client)) as ws:
            ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            ws.receive_json()
            self.authority.retiring = True
            ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            with self.assertRaises(WebSocketDisconnect):
                ws.receive_json()

    def test_apns_transport_targets_only_supplied_endpoint(self):
        response = types.SimpleNamespace(status_code=410)
        with patch("httpx.Client") as factory:
            conn = factory.return_value.__enter__.return_value
            conn.post.return_value = response
            sender = APNsTransport(topic="synthetic.bundle", jwt_provider=lambda: "synthetic-jwt")
            self.assertEqual(sender("a" * 64, "sandbox", {"aps": {}}), 410)
            self.assertEqual(factory.call_args.kwargs["base_url"], "https://api.sandbox.push.apple.com")
            self.assertEqual(conn.post.call_args.args, ("/3/device/" + "a" * 64,))
    def test_stock_include_router_dependencies_are_not_bypassed(self):
        app = FastAPI()
        async def refused():
            raise HTTPException(403, "synthetic stock dependency")
        app.include_router(create_owner_router(self.home), prefix="/api/plugins/hermes-mobile",
                           dependencies=[Depends(refused)])
        with TestClient(app) as client:
            self.assertEqual(client.get(PREFIX + "/capabilities", headers=self.headers).status_code, 403)
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect(PREFIX + "/ws"):
                    pass

    def test_native_approval_owner_to_push_and_settlement(self):
        from approval.gateway_wait import _await_gateway_decision
        from approval.gate import resolve_gateway_approval
        self.subscribe()
        self.authority.runner.config = types.SimpleNamespace(multiplex_profiles=True)
        manager = PluginManager(scope_key=str(self.home), owner_home=self.home)
        manager._discovered = True
        ctx = PluginContext(PluginManifest(name="hermes-mobile"), manager)
        self.push.register(ctx)
        settled = threading.Event()
        ctx.register_hook("on_session_prompt_settled", lambda **kw: settled.set())
        store = self.fixture.store
        store.admissions.admit(epoch=self.authority.epoch, principal_id="fixture",
            session_id="s", request_id="push-native", payload={"text": "synthetic"})
        claim = store.admissions.claim(epoch=self.authority.epoch, session_id="s")
        live = self.fixture.live
        def notify(data):
            self.authority.register_approval("s", claim.generation, live.route, data)
            return True
        with patch("hermes_cli.plugins._delivery_manager", return_value=manager):
            with concurrent.futures.ThreadPoolExecutor() as pool:
                waiter = pool.submit(_await_gateway_decision, live.route, notify, {
                    "command": "NEVER-RUN-PRIVATE-COMMAND", "allow_session": False,
                    "allow_permanent": False, "pattern_keys": ["synthetic"]})
                try:
                    self.assertTrue(self.sent.wait(5))
                    coordinate = self.calls[0][2]["hermes"]
                    self.assertEqual(coordinate["execution_generation"], claim.generation)
                    self.assertIn(coordinate["prompt_id"], live.controls.pending)
                    self.assertNotIn("NEVER-RUN-PRIVATE-COMMAND", json.dumps(self.calls))
                    live.controls.pending.pop(coordinate["prompt_id"])
                    self.assertTrue(settled.wait(5))
                    self.assertNotIn(("s", coordinate["prompt_id"], claim.generation), self.push._open)
                finally:
                    resolve_gateway_approval(live.route, "deny", resolve_all=True)
                    waiter.result(timeout=5)
        manager._dispose_registrations(list(manager._registration_order))

    def test_owner_scope_and_draining_refuse_without_fallback(self):
        app, client = self.mounted()
        app.state.gateway_runner._draining = True
        self.assertEqual(client.get(PREFIX + "/capabilities", headers=self.headers).status_code, 503)
        app.state.gateway_runner._draining = False
        from mobile_port_test.stock_auth import MobileDeviceProvider
        foreign = self.home / "foreign"
        foreign.mkdir()
        with MobileDeviceProvider(foreign).home_scope():
            self.assertEqual(client.get(PREFIX + "/capabilities", headers=self.headers).status_code, 503)
        self.assertEqual(self.calls, [])

    def test_queue_rechecks_scope_unsubscribe_and_generation(self):
        self.subscribe()
        entered, release = threading.Event(), threading.Event()
        deliver = self.push._deliver
        def blocked(key):
            entered.set()
            release.wait(5)
            deliver(key)
        with patch.object(self.push, "_deliver", blocked):
            self.opened()
            self.assertTrue(entered.wait(5))
            self.opened(prompt_id="new-generation", execution_generation=2)
            with self.provider.home_scope():
                rows = device_tokens._load()
                rows[self.device]["scopes"] = ["chat"]
                device_tokens._save(rows)
            release.set()
            self.push._queue.join()
        self.assertEqual(self.calls, [])
        self.client.delete(PREFIX + "/push/me", headers=self.headers)
        self.opened(prompt_id="unsubscribed", kind="clarify", execution_generation=3)
        self.push._queue.join()
        self.assertEqual(self.calls, [])

    def test_invalid_endpoint_and_stale_token_pruning(self):
        self.assertEqual(self.subscribe(environment="invalid").status_code, 400)
        self.assertEqual(self.subscribe(token="invalid").status_code, 400)
        self.assertEqual(self.subscribe().status_code, 200)
        self.push.sender = lambda *args: 410
        self.opened()
        self.push._queue.join()
        self.assertEqual(self.push._load(), {})
        self.assertEqual(self.calls, [])
        self.push.close()
        self.opened(prompt_id="closed")
        self.assertFalse(self.push._worker.is_alive())
