"""Targeted prompt notifications; no legacy broadcasts, prompt text or owner fallback."""
import json
import logging
from pathlib import Path
import queue
import re
import threading
import time

from hermes_constants import get_hermes_home
from utils import atomic_json_write
from . import device_tokens
from .stock_auth import MobileDeviceProvider

log = logging.getLogger(__name__)
KINDS = {"approval": "approve", "clarify": "chat"}


class APNsTransport:
    """Opt-in targeted sender. jwt_provider owns signing/key loading; never log tokens."""
    def __init__(self, *, topic, jwt_provider):
        if not isinstance(topic, str) or not topic:
            raise ValueError("APNs topic required")
        self.topic, self.jwt_provider = topic, jwt_provider

    def __call__(self, token, environment, payload):
        import httpx
        host = {"sandbox": "api.sandbox.push.apple.com",
                "production": "api.push.apple.com"}[environment]
        with httpx.Client(http2=True, base_url="https://" + host, timeout=5) as client:
            response = client.post("/3/device/" + token, json=payload, headers={
                "authorization": "bearer " + self.jwt_provider(),
                "apns-topic": self.topic, "apns-push-type": "alert",
                "apns-priority": "10", "apns-expiration": "0"})
        return response.status_code


class PushLifecycle:
    """One profile, a bounded queue, and a lazily started single sender."""
    def __init__(self, home, *, sender, capacity=64):
        if type(capacity) is not int or not 1 <= capacity <= 256:
            raise ValueError("Invalid queue capacity")
        self.home = Path(home).resolve()
        self.provider = MobileDeviceProvider(self.home)
        self.path = self.home / "stock_mobile_push.json"
        self.sender = sender
        self._lock = threading.RLock()
        self._queue = queue.Queue(maxsize=capacity)
        self._open = {}
        self._worker = None
        self._closed = False
        self._handles = []

    def _load(self):
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or len(data) > 128:
            raise ValueError("Invalid push registry")
        for device, row in data.items():
            if not isinstance(device, str) or not isinstance(row, dict):
                raise ValueError("Invalid push registry")
            self._validate(**row)
        return data

    @staticmethod
    def _validate(*, token, environment, sessions, events):
        if (not isinstance(token, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", token)
                or environment not in {"sandbox", "production"}
                or not isinstance(sessions, list) or not 0 < len(sessions) <= 32
                or any(not isinstance(s, str) or not 0 < len(s) <= 256 for s in sessions)
                or not isinstance(events, list) or not 0 < len(events) <= 2
                or any(not isinstance(e, str) or e not in KINDS for e in events)):
            raise ValueError("Invalid push subscription")

    def subscribe(self, device, *, token, environment, sessions, events):
        self._validate(token=token, environment=environment, sessions=sessions, events=events)
        with self._lock:
            if self._closed:
                raise ValueError("Push lifecycle closed")
            rows = self._load()
            if any(d != device and r["token"] == token.lower() for d, r in rows.items()):
                raise ValueError("Push endpoint already registered")
            if device not in rows and len(rows) >= 128:
                raise ValueError("Push subscription capacity")
            rows[device] = {"token": token.lower(), "environment": environment,
                            "sessions": sorted(set(sessions)), "events": sorted(set(events))}
            atomic_json_write(self.path, rows, mode=0o600)

    def unsubscribe(self, device):
        with self._lock:
            rows = self._load()
            rows.pop(device, None)
            atomic_json_write(self.path, rows, mode=0o600)

    def register(self, ctx):
        if self._handles or self._closed:
            raise ValueError("Lifecycle already registered or closed")
        try:
            self._handles.append(ctx.register_hook("on_session_prompt", self.opened))
            self._handles.append(ctx.register_hook("on_session_prompt_settled", self.settled))
            ctx.on_unload(self.close)
        except Exception:
            self.close()
            raise
        return self

    def opened(self, *, session_id, kind, prompt_id, execution_generation, **ignored):
        if (Path(get_hermes_home()).resolve() != self.home or kind not in KINDS
                or not isinstance(session_id, str) or not 0 < len(session_id) <= 256
                or not isinstance(prompt_id, str) or not 0 < len(prompt_id) <= 256
                or type(execution_generation) is not int or execution_generation < 1):
            return
        key = (session_id, prompt_id, execution_generation)
        with self._lock:
            now = time.monotonic()
            self._open = {k: v for k, v in self._open.items() if now - v[1] <= 30}
            if any(k[0] == session_id and k[2] > execution_generation for k in self._open):
                return
            self._open = {k: v for k, v in self._open.items()
                          if k[0] != session_id or k[2] >= execution_generation}
            if self._closed or key in self._open or len(self._open) >= 256:
                return
            self._open[key] = (kind, now)
            try:
                self._queue.put_nowait(key)
            except queue.Full:
                self._open.pop(key, None)
                return
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, daemon=True,
                                                name="mobile-prompt-push")
                self._worker.start()

    def settled(self, *, session_id, prompt_id, execution_generation, **ignored):
        if Path(get_hermes_home()).resolve() == self.home:
            with self._lock:
                self._open.pop((session_id, prompt_id, execution_generation), None)

    def _deliver(self, key):
        with self._lock:
            held = self._open.get(key)
            if self._closed or held is None or time.monotonic() - held[1] > 30:
                return
            rows = self._load()
        kind = held[0]
        sid, prompt, generation = key
        for device, row in rows.items():
            with self._lock, self.provider.home_scope():
                if self._closed or key not in self._open:
                    return
                if self._load().get(device) != row:
                    continue
                registry = device_tokens._load()
                scopes = registry.get(device, {}).get("scopes", [])
                if (not device_tokens.is_device_active(device)
                        or not isinstance(scopes, list)
                        or any(not isinstance(s, str) or s not in {"chat", "approve"}
                               for s in scopes)
                        or KINDS[kind] not in scopes
                        or sid not in row["sessions"] or kind not in row["events"]):
                    continue
            status = self.sender(row["token"], row["environment"], {
                "aps": {"alert": {"title": "Hermes needs attention",
                                 "body": "Open Hermes to review a pending request."}},
                "hermes": {"event_type": kind, "session_id": sid,
                           "prompt_id": prompt, "execution_generation": generation}})
            if status == 410:
                with self._lock:
                    current = self._load()
                    if current.get(device) == row:
                        current.pop(device)
                        atomic_json_write(self.path, current, mode=0o600)

    def _run(self):
        while True:
            key = self._queue.get()
            try:
                if key is None:
                    return
                self._deliver(key)
            except Exception:
                log.warning("Mobile push delivery failed")
            finally:
                self._queue.task_done()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._open.clear()
            handles, self._handles = self._handles, []
            while True:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    break
            if self._worker is not None:
                self._queue.put_nowait(None)
        for handle in handles:
            handle.dispose()
        if self._worker is not None and self._worker is not threading.current_thread():
            self._worker.join(timeout=6)