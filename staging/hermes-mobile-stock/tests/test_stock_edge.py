"""Synthetic credentials, temporary persistence, actual stock authority and transport."""
import json
import asyncio
import concurrent.futures
from pathlib import Path
import tempfile
import threading
import socket
import time
import types
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_stock_auth import device_tokens
from mobile_port_test.stock_auth import MobileDeviceProvider
from mobile_port_test.stock_edge import create_staging_app, PREFIX, PROTOCOL
from gateway.session_authority import SessionAuthority, LiveSession
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


class EdgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.provider = MobileDeviceProvider(self.home)
        self.store = open_persistence(profile_scope(home=self.home))
        self.addCleanup(self.store.close)
        epoch = self.store.runtime.begin_epoch(instance_id="mobile-test")
        self.authority = SessionAuthority(types.SimpleNamespace(_draining=False),
            profile_id=str(self.home), instance_id="mobile-test", epoch=epoch,
            persistence=self.store)
        seed_session(self.store, "s", "telegram")
        self.live = self.authority.sessions["s"] = LiveSession(None, "synthetic-route")
        with self.provider.home_scope():
            issued = device_tokens.issue("synthetic")
        self.credential, self.device = issued["token"], issued["device_id"]
        self.app = create_staging_app(self.authority, home=self.home)
        self.client = self.enterContext(TestClient(self.app))
        self.headers = {"Authorization": "Bearer " + self.credential}
        self.rid = 0

    def ticket(self):
        result = self.client.post(PREFIX + "/ws-ticket", headers=self.headers)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["ticket"]

    def connect(self, ticket=None, **kwargs):
        return self.client.websocket_connect(PREFIX + "/ws",
            subprotocols=[PROTOCOL, "hermes-mobile-ticket." + (ticket or self.ticket())],
            **kwargs)

    def rpc(self, ws, method, **params):
        self.rid += 1
        ws.send_json({"jsonrpc": "2.0", "id": self.rid, "method": method, "params": params})
        for _ in range(100):
            reply = ws.receive_json()
            if reply.get("id") == self.rid:
                return reply
        self.fail("RPC reply missing")

    def test_rest_auth_and_self_view(self):
        self.assertEqual(self.client.get(PREFIX + "/capabilities").status_code, 401)
        response = self.client.get(PREFIX + "/devices/me", headers=self.headers)
        self.assertEqual(response.json()["device_id"], self.device)
        self.assertNotIn("token_hash", response.text)
        self.assertNotIn(self.credential, response.text)
        self.assertEqual(self.client.post(PREFIX + "/devices", headers=self.headers).status_code, 404)
        self.assertFalse(self.client.get(PREFIX + "/capabilities",
                                        headers=self.headers).json()["legacy_client"])

    def test_ping_allowlist_and_profile_boundary(self):
        with self.connect() as ws:
            self.assertEqual(self.rpc(ws, "ping")["result"], {"pong": True})
            self.assertEqual(self.rpc(ws, "shell.exec", command="unused")["error"]["code"], 403)
            self.assertEqual(self.rpc(ws, "ping", profile="foreign")["error"]["message"],
                             "profile_mismatch")
            self.assertEqual(self.rpc(ws, "approval.respond", session_id="s",
                choice="approve", **{"all": True})["error"]["message"], "invalid_params")

    def test_ticket_single_use_and_revoked_before_redemption(self):
        ticket = self.ticket()
        with self.connect(ticket) as ws:
            self.assertIn("result", self.rpc(ws, "ping"))
        with self.assertRaises(WebSocketDisconnect):
            with self.connect(ticket):
                pass
        ticket = self.ticket()
        self.client.delete(PREFIX + "/devices/me", headers=self.headers)
        with self.assertRaises(WebSocketDisconnect):
            with self.connect(ticket):
                pass

    def test_origin_and_url_credentials_denied(self):
        self.assertEqual(self.client.post(PREFIX + "/ws-ticket",
            headers={**self.headers, "Origin": "https://untrusted.invalid"}).status_code, 403)
        self.assertEqual(self.client.get(PREFIX + "/capabilities?token=synthetic",
            headers=self.headers).status_code, 400)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(PREFIX + "/ws?token=synthetic"):
                pass

    def test_chat_scope_cannot_approve(self):
        with self.provider.home_scope():
            registry = device_tokens._load()
            registry[self.device]["scopes"] = ["chat"]
            device_tokens._save(registry)
        with self.connect() as ws:
            self.assertEqual(self.rpc(ws, "approval.respond")["error"]["code"], 403)

    def test_foreign_home_token_and_authority_denied(self):
        with tempfile.TemporaryDirectory() as other:
            provider = MobileDeviceProvider(other)
            with provider.home_scope():
                foreign = device_tokens.issue("foreign")["token"]
            self.assertEqual(self.client.get(PREFIX + "/capabilities",
                headers={"Authorization": "Bearer " + foreign}).status_code, 401)
            with self.assertRaises(ValueError):
                create_staging_app(self.authority, home=other)

    def test_revocation_cuts_existing_socket(self):
        with self.connect() as ws:
            self.assertIn("result", self.rpc(ws, "ping"))
            self.assertEqual(self.client.delete(PREFIX + "/devices/me",
                                               headers=self.headers).status_code, 200)
            with self.assertRaises(WebSocketDisconnect):
                ws.receive_json()

    def test_expired_ticket(self):
        ticket = self.ticket()
        with patch("mobile_port_test.stock_edge.time.monotonic", return_value=10**12):
            with self.assertRaises(WebSocketDisconnect):
                with self.connect(ticket):
                    pass

    def test_subscribe_stream_replay_and_cleanup(self):
        with self.connect() as ws:
            reply = self.rpc(ws, "session.resume", session_id="s", omit_messages=True)
            self.assertIn("result", reply, reply)
            def publish():
                self.live.event_stream.publish("s", {"text": "synthetic-stream"},
                                               event_type="message.delta")
            self.client.portal.call(publish)
            event = ws.receive_json()
            self.assertEqual(event["params"]["session_id"], "s")
            self.assertIn("synthetic-stream", json.dumps(event))
            self.assertTrue(self.live.subscribers)
            replay = self.rpc(ws, "session.events.since", session_id="s",
                replay_epoch=reply["result"]["replay_epoch"],
                last_sequence=reply["result"]["last_sequence"])
            self.assertIn("synthetic-stream", json.dumps(replay))
        for _ in range(100):
            if not self.authority.events:
                break
            self.client.portal.call(asyncio.sleep, .01)
        self.assertFalse(self.live.subscribers)
        self.assertFalse(self.authority.events)
    def test_exact_native_approval_stale_and_duplicate(self):
        from approval.gateway_wait import _await_gateway_decision
        from approval.gate import resolve_gateway_approval
        self.store.admissions.admit(epoch=self.authority.epoch, principal_id="fixture",
            session_id="s", request_id="first", payload={"text": "synthetic"})
        claim = self.store.admissions.claim(epoch=self.authority.epoch, session_id="s")
        ready = threading.Event()
        def notify(data):
            self.authority.register_approval("s", claim.generation, self.live.route, data)
            ready.set()
            return True
        with self.connect() as ws, concurrent.futures.ThreadPoolExecutor() as pool:
            self.assertIn("result", self.rpc(ws, "session.resume",
                                           session_id="s", omit_messages=True))
            waiter = pool.submit(_await_gateway_decision, self.live.route, notify,
                {"command": "synthetic-no-execution", "allow_session": False,
                 "allow_permanent": False, "pattern_keys": ["synthetic"]})
            try:
                self.assertTrue(ready.wait(5))
                prompts = self.rpc(ws, "session.resume", session_id="s",
                                   omit_messages=True)["result"]["prompts"]
                prompt_id = prompts[0]["prompt_id"]
                params = {"session_id": "s", "execution_generation": claim.generation,
                          "prompt_id": prompt_id, "choice": "once"}
                stale = self.rpc(ws, "approval.respond",
                    **{**params, "execution_generation": claim.generation + 1})
                self.assertEqual(stale["error"]["message"], "stale_generation")
                resolved = self.rpc(ws, "approval.respond", **params)
                self.assertEqual(resolved["result"]["status"], "resolved")
                self.assertEqual(waiter.result(timeout=5)["choice"], "once")
                duplicate = self.rpc(ws, "approval.respond", **params)
                self.assertEqual(duplicate["result"]["status"], "already_resolved")
                records = [json.loads(line) for line in
                           (self.home / "approval_audit.jsonl").read_text().splitlines()]
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["prompt_id"], prompt_id)
                self.assertEqual(records[0]["device_id"], self.device)
            finally:
                resolve_gateway_approval(self.live.route, "deny", resolve_all=True)

    def test_loopback_tcp_http_websocket_stream_replay(self):
        import httpx
        import uvicorn
        from websockets.sync.client import connect
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="error",
                                              access_log=False, ws_max_size=65536))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(500):
                if server.started:
                    break
                time.sleep(.01)
            self.assertTrue(server.started)
            origin = f"http://127.0.0.1:{port}"
            result = httpx.post(origin + PREFIX + "/ws-ticket", headers=self.headers)
            self.assertEqual(result.status_code, 200)
            ticket = result.json()["ticket"]
            with connect(origin.replace("http:", "ws:") + PREFIX + "/ws",
                         subprotocols=[PROTOCOL, "hermes-mobile-ticket." + ticket]) as peer:
                class Wire:
                    def send_json(self, value):
                        peer.send(json.dumps(value))
                    def receive_json(self):
                        return json.loads(peer.recv(timeout=5))
                ws = Wire()
                self.assertIn("result", self.rpc(ws, "ping"))
                snapshot = self.rpc(ws, "session.resume", session_id="s", omit_messages=True)
                self.assertIn("result", snapshot, snapshot)
                self.live.event_stream.publish("s", {"text": "TCP-SYNTHETIC"},
                                               event_type="message.delta")
                self.assertIn("TCP-SYNTHETIC", json.dumps(ws.receive_json()))
                replay = self.rpc(ws, "session.events.since", session_id="s",
                    replay_epoch=snapshot["result"]["replay_epoch"],
                    last_sequence=snapshot["result"]["last_sequence"])
                self.assertIn("TCP-SYNTHETIC", json.dumps(replay))
                self.assertEqual(self.rpc(ws, "ping", profile="foreign")["error"]["message"],
                                 "profile_mismatch")
                self.assertEqual(httpx.delete(origin + PREFIX + "/devices/me",
                                              headers=self.headers).status_code, 200)
                from websockets.exceptions import ConnectionClosed
                with self.assertRaises(ConnectionClosed):
                    peer.recv(timeout=5)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()
        self.assertFalse(thread.is_alive())

    def test_real_gateway_worker_with_loopback_model(self):
        """Actual GatewayRunner and AIAgent, no external model or native messaging."""
        import os
        from http.server import ThreadingHTTPServer
        from tests.gateway.fixtures.authority_controls_peer import ModelPeer
        peer = ThreadingHTTPServer(("127.0.0.1", 0), ModelPeer)
        peer.requests = []
        # Unlike the upstream fixture, never execute a removal command.
        peer.command = "printf MOBILE_STAGING_TOOL_OK"
        thread = threading.Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{peer.server_port}/v1"
        (self.home / "config.yaml").write_text(
            f"gateway:\n  multiplex_profiles: false\nmodel:\n  default: local-control\n"
            f"  provider: custom\n  base_url: {url}\n"
            "approvals:\n  mode: manual\n  timeout: 15\n"
            "streaming:\n  enabled: false\n"
            "auxiliary:\n  title_generation:\n    enabled: false\n")

        async def exercise():
            import httpx
            import uvicorn
            from websockets.asyncio.client import connect
            from gateway.config import Platform, PlatformConfig
            from gateway.platforms.base import BasePlatformAdapter, SendResult
            from gateway.run import GatewayRunner
            from gateway.session import SessionSource
            from gateway.session_authority import initialize_session_authority

            class NativeAdapter(BasePlatformAdapter):
                def __init__(self):
                    super().__init__(PlatformConfig(enabled=True, token="fixture"), Platform.TELEGRAM)
                async def connect(self, *, is_reconnect=False):
                    return True
                async def disconnect(self):
                    pass
                async def send(self, *args, **kwargs):
                    return SendResult(success=True, message_id="fixture")
                async def edit_message(self, *args, **kwargs):
                    return SendResult(success=True, message_id="fixture")
                async def send_typing(self, *args, **kwargs):
                    pass
                async def get_chat_info(self, chat_id):
                    return {"id": chat_id}
                async def _send_exec_approval_prompt(self, prompt):
                    return SendResult(success=True, message_id="fixture-card")

            runner = GatewayRunner()
            authority = await initialize_session_authority(runner,
                profile_id=str(self.home), instance_id="mobile-worker")
            runner.adapters[Platform.TELEGRAM] = NativeAdapter()
            ref = authority.register(SessionSource(platform=Platform.TELEGRAM,
                chat_id="synthetic-chat", chat_type="dm", user_id="synthetic-user"))
            app = create_staging_app(authority, home=self.home)
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            frames = []
            try:
                for _ in range(500):
                    if server.started:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(server.started)
                async with httpx.AsyncClient() as client:
                    result = await client.post(origin + PREFIX + "/ws-ticket", headers=self.headers)
                self.assertEqual(result.status_code, 200)
                async with connect(origin.replace("http:", "ws:") + PREFIX + "/ws",
                        subprotocols=[PROTOCOL, "hermes-mobile-ticket." + result.json()["ticket"]]) as ws:
                    async def call(rid, method, **params):
                        await ws.send(json.dumps({"id": rid, "method": method,
                            "params": {"session_id": ref.session_id, **params}}))
                        async with asyncio.timeout(30):
                            while True:
                                frame = json.loads(await ws.recv())
                                frames.append(frame)
                                if frame.get("id") == rid:
                                    return frame
                    self.assertIn("result", await call(1, "session.resume"))
                    admitted = await call(2, "prompt.submit", input_id="mobile-worker-input",
                                          text="Run the harmless staging printf tool then finish.")
                    self.assertIn("result", admitted, admitted)
                    deadline = asyncio.get_running_loop().time() + 45
                    rid = 2
                    while True:
                        rid += 1
                        receipt = await call(rid, "prompt.receipt",
                            admission_id=admitted["result"]["admission_id"])
                        self.assertIn("result", receipt, receipt)
                        if receipt["result"]["status"] == "terminal":
                            break
                        self.assertLess(asyncio.get_running_loop().time(), deadline)
                        await asyncio.sleep(.05)
                    final = await call(rid + 1, "session.resume")
                    self.assertIn("APPROVAL_FINISHED", json.dumps(final))
                    self.assertGreaterEqual(len(peer.requests), 2)
                    self.assertTrue(any(f.get("method") == "event" for f in frames))
            finally:
                from approval.gate import resolve_gateway_approval
                resolve_gateway_approval(authority.sessions[ref.session_id].route,
                                         "deny", resolve_all=True)
                task = authority.sessions[ref.session_id].task
                if task:
                    await asyncio.wait_for(task, 30)
                server.should_exit = True
                await asyncio.wait_for(serving, 10)
                listener.close()

        try:
            with self.provider.home_scope(), patch.dict(os.environ, {
                "HERMES_HOME": str(self.home), "OPENAI_API_KEY": "loopback-only",
                "OPENAI_BASE_URL": url, "TELEGRAM_ALLOWED_USERS": "synthetic-user",
                "TERMINAL_ENV": "local", "HERMES_DISABLE_LAZY_INSTALLS": "1",
            }):
                asyncio.run(exercise())
        finally:
            peer.shutdown()
            peer.server_close()
            thread.join(timeout=5)
