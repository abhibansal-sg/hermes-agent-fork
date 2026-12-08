# Stock Hermes mobile edge: staging integration

## Status and compatibility

This is a **review-only staging implementation**, not an installable plugin or an
iOS-compatible release. It does not replace `plugins/hermes-mobile`, the legacy
dashboard routes, the installer, or the gateway entry point. No core patches,
service restarts, public listeners, live credentials, or APNs calls are required
to test it.

Verified runtime: stock Hermes `v0.23.6+4724.g9dcc0ae`, commit
`9dcc0aec470f261d7f37eef53428b0532c01d0e4`, on Linux with Python 3.14.
The enclosing fork is a contribution/review destination, **not a claim that its
current main implements the same stock contracts**.

Contents:

- `plugin/stock_auth.py`: token-only `DashboardAuthProvider`, bound to a resolved
  profile home and profile-specific provider name; no interactive owner session.
- `plugin/stock_edge.py`: explicit ASGI app factory using stock
  `AuthorityConnection` and `WSTransport`; no automatic plugin registration.
- `plugin/stock_mount.py`: in-process router resolving the owning gateway
  authority on each request, without bootstrapping another owner.
- `plugin/stock_push.py`: targeted prompt lifecycle service, device/session
  subscriptions and opt-in APNs transport.
- `plugin/device_tokens.py`: existing hashed registry persistence; missing stored
  scopes grant nothing. No live registry files are included.
- `plugin/audit_log.py`: bounded profile-local audit records, including exact
  prompt/generation identity for confirmed resolutions.
- `tests/`: synthetic credentials, temporary storage, real stock imports,
  loopback network tests, and a deterministic local-model gateway-worker test.

## Integrating the server, in order

1. Use a disposable checkout/home on the pinned stock revision. Provision its
   development/test dependencies before testing; do not use a live gateway home.
   Set `HERMES_DISABLE_LAZY_INSTALLS=1` in the test process before importing stock
   modules. Direct bootstrap under a new home can otherwise attempt dependency
   repair/relaunch. Do not import `hermes_bootstrap` just to activate test imports.
2. Run the tests below unchanged against that stock checkout. Keep this directory
   separate from the installed plugin; importing the legacy `register()` would
   still attempt removed observer hooks.
3. The embedding host must already own and initialize its profile's
   `SessionAuthority`. Load `plugin/` as an isolated Python package and call
   `create_staging_app(authority, home=resolved_profile_home,
   allowed_origins=explicit_browser_origins)`. The resolved home must exactly
   equal `authority.profile_id`. Do not create another gateway or authority for a
   live profile merely to serve mobile traffic.
4. For stock composition, export
   `router = create_owner_router(resolved_profile_home, allowed_origins=origins,
   push=optional_push_lifecycle)` from the trusted plugin's dashboard API module.
   Stock's loader adds `/api/plugins/hermes-mobile`; the router adds `/stock`.
   Preserve stock HTTP middleware, plugin consent, profile/secret dependencies
   and `PluginApiWebSocketGate`. Use in-process isolation: host-isolated HTTP
   forwarding cannot carry sockets. The standalone app factory retains complete
   absolute paths for isolated loopback experiments.
5. The router resolves `request.app.state.gateway_runner` and that runner's
   `authority_for_home` on every request. It pins the explicit home and rejects
   missing, draining, retiring, retired or foreign owners. Relay-only standalone
   dashboards return 503, never another authority. Owner replacement invalidates
   mobile tickets; existing sockets close when their owner disappears. No global
   device-provider registration, bearer-route exemption or owner fallback is
   added. Stock HTTP auth must succeed independently of the mobile bearer using
   a supported stock session/native-auth path; a device bearer alone is not
   granted access through the outer HTTP gate.
6. Preserve existing `device_tokens.json` records and private file permissions.
   Issue credentials only through a separately authorized owner-side path; this
   app has **no device-issuance/admin HTTP route**. Never use a shared dashboard
   token as a fallback. Review records without explicit scopes before any
   migration; do not silently add scopes.
7. Keep TLS/private ingress and origin policy outside this loopback experiment.
   Tickets and active sockets are process-local: do not assume multi-worker
   redemption, restart persistence, or cross-process socket shutdown. Device
   registry persistence is shared by home; a failed revoke write is reported as
   unavailable and only the issuing process's deny-set is guaranteed.

### Push lifecycle composition

Create one `PushLifecycle(home, sender=targeted_sender)` in the owning plugin
package, call `push.register(ctx)` from its stock `register(ctx)`, and pass that
**same object** to `create_owner_router`. Keep it in profile-owned module state,
not a process-global cross-profile singleton. Stock registration leases remove
the hooks; `ctx.on_unload` calls `close()` to drop queued work and stop the lazy
worker. An embedding host without a plugin context must call `close()` itself.

The sender signature is `(apns_token, environment, payload) -> HTTP_status`.
For real delivery explicitly construct
`APNsTransport(topic=bundle_id, jwt_provider=profile_bound_jwt_supplier)`.
The supplier owns ES256 signing, caching and private key retrieval for this
profile; it must not borrow another profile's ambient secrets. No signing
supplier is configured automatically. The default edge creates no sender.
Tests inject a fake sender and mock the HTTP/2 client.

With a lifecycle supplied, `POST .../stock/push/me` takes exactly `token`
(64 hexadecimal characters), `environment` (`sandbox` or `production`),
`sessions` (1–32 explicit session IDs), and `events` (a nonempty subset of
`approval`, `clarify`). `DELETE .../stock/push/me` removes only the authenticated
device's subscription. Approval requires `approve`; clarify requires `chat`.
Bodies are capped at 8 KiB. A device cannot overwrite another device's
registered APNs endpoint.

Subscriptions live in atomic mode-0600 `stock_mobile_push.json`, keyed by
device ID. Legacy push and ActivityKit registries are not imported, modified or
broadcast to. Current scopes, in-process revocation and subscriptions are checked
before delivery. Notifications use generic text and exact session/prompt/
generation coordinates, never commands, questions or answers. Only
generation-bound approval/clarify prompts are supported. Settlement and newer
observed generations suppress queued stale work; work expires after 30 seconds.
The queue, open-prompt table and subscription registry are bounded at 64, 256
and 128 respectively (queue capacity configurable up to 256). Full queues drop
new work. APNs 410 prunes only the unchanged target subscription. Failures log
no endpoint, credential or transport exception text.

This is best-effort notification, not an approval transport or durable queue.
There are no retries, turn-complete alerts or ActivityKit updates. A push already
handed to the transport cannot be recalled by later revocation/settlement.
`close()` waits up to six seconds for an in-flight sender; injected senders must
honor bounded network timeouts.

## Client protocol changes required

The current legacy iOS app cannot connect unchanged.

1. Send the device credential using `Authorization: Bearer <credential>` on REST
   requests, not `X-Hermes-Session-Token`. Do not log request headers or ticket
   responses.
2. Authenticated REST endpoints are:
   - `GET /api/plugins/hermes-mobile/stock/capabilities`
   - `GET /api/plugins/hermes-mobile/stock/devices/me`
   - `DELETE /api/plugins/hermes-mobile/stock/devices/me`
   - `POST /api/plugins/hermes-mobile/stock/ws-ticket`
3. Request a fresh ticket for each socket connection. Tickets expire after 30
   seconds, are single-use, and bind the REST request's Origin (including its
   absence). Browser origins require an explicit allowlist entry; native clients
   may omit Origin consistently. The pending-ticket pool is bounded at 256.
4. Upgrade `/api/plugins/hermes-mobile/stock/ws` with both subprotocols:
   `hermes-mobile-stock-v1` and `hermes-mobile-ticket.<ticket>`. The selected
   protocol is `hermes-mobile-stock-v1`. This is a staging mobile protocol,
   **not** stock's `hermes-plugin-v1` ticket protocol. URL query credentials and
   `/api/ws?token=...` are not supported.
   Mounted mode additionally requires stock admission: obtain a separate ticket
   through authenticated
   `POST /api/webapp/socket-ticket?socket=plugin&plugin=hermes-mobile` on a
   supported stock surface. Offer all four protocols: `hermes-plugin-v1`,
   `hermes-plugin-ticket.<stock-ticket>`, `hermes-mobile-stock-v1`, and
   `hermes-mobile-ticket.<mobile-ticket>`. Both tickets must target the same
   profile and are consumed once. The stock gate strips its ticket and stamps
   its principal; the adapter requires this admission even for absent-Origin
   native clients. The mobile edge accepts no query profile selectors.
5. Use stock JSON-RPC session methods and responses. Resume a session before
   submitting prompts or approving requests. Read methods require an admitted
   device socket; chat additionally enables create/submit/receipt/cancel/
   interrupt. Approval requires the explicit `approve` scope. Neither scope
   grants `session:operator`, host profile access, shell RPCs, or access to
   another principal's local sessions. Stock authority remains the final check.
6. Approval responses must contain exactly `session_id`,
   `execution_generation`, `prompt_id`, and `choice`. Use a choice actually
   advertised on that pending prompt (for example `once` or `deny`). Do not
   translate legacy session-only `approve`/`all` actions by guessing a FIFO
   request. Stale responses are refused; duplicates do not consume another
   request or create a second confirmed-resolution audit entry.
7. Consume authority events and replay cursors from the session snapshot. Use
   `session.events.since` with `session_id`, `replay_epoch`, and `last_sequence`;
   honor `snapshot_required`. Reconnect with a fresh ticket. Idle sockets
   revalidate credentials approximately once per second; checks also run before
   dispatch. This is not a hard one-second guarantee during a long handler.

## Verification

The owner-mount/push follow-up passes **44 tests in 3 files**, zero failures,
22.5 seconds, one worker and retries disabled through the canonical stock
runner. Ruff and whitespace checks pass. The 12 added tests cover real stock
plugin-ticket redemption plus independent mobile tickets, missing/reused/
wrong-plugin tickets, preserved router dependencies, owner retirement/draining/
scope refusal, device-owned subscriptions, queued scope/revocation/settlement/
generation checks, 410 pruning, targeted APNs transport, and plugin unload.
One test drives an actual native approval waiter through
`SessionAuthority.register_approval`, the stock queued owner-scoped prompt
hooks and mocked push delivery, then verifies settlement. Stock discovery/
consent is controlled in the router harness; full installer and outer HTTP
sign-in acceptance are still release gates. No real APNs call or device test
was performed. Earlier 32-test receipts below describe the foundation.

Run from a prepared **pinned stock checkout**, substituting the absolute path to
this contribution:

```sh
scripts/run_tests.sh /absolute/path/to/staging/hermes-mobile-stock/tests -j 1 --file-retries 0
```

The canonical runner must use that stock checkout's development interpreter and
strip real credentials. Use a temporary process `HOME` as well as profile
`HERMES_HOME`; set the lazy-install guard in the interpreter environment before
stock imports. If its environment bootstrap wants to provision/update the live
runtime, stop and prepare an isolated test environment instead.

The suite also supports `unittest` discovery with the stock checkout and existing
dependencies on `sys.path`. Initial staging verification passed **32 tests**:
20 provider/registry tests and 12 REST/WS/authority tests. It exercised:

- token validation, malformed/missing scopes, profile restoration and isolation;
- self-only REST management, forbidden origins/query tokens, single-use/expired/
  revoked tickets, chat-only approval refusal, and active-socket revocation;
- real loopback HTTP/WS subscription, event delivery, replay and teardown;
- a real native approval waiter, generation fencing, duplicate handling and
  one device-attributed audit record for the confirmed exact resolution;
- a real `GatewayRunner`/agent admission, harmless `printf` tool call, final
  assistant response and receipt polling using only a loopback model simulator.

The worker test imports stock test fixtures; they must exist in the pinned
checkout. It does not call a paid model, send native messaging, or contact APNs.
Synthetic event delivery and the deterministic worker are not proof of physical
iOS behavior. The entire host/fork suite has not been certified by this work.

PR-copy verification repeated all 32 tests successfully with credential variables
cleared and isolated process/profile homes. Python AST checks cover every
included module. On 2026-12-08 the canonical stock runner passed **2 files,
32 tests, zero failures in 14.5 seconds**, with one worker and retries disabled.
Ruff also passed for the entire staging package. This is a targeted canonical
pass, not a full stock-suite or full-fork-CI pass.

The successful run used an isolated Python 3.14 venv at
`/tank-data/hermes-mobile-stock-port/pytest-venv`, with `pytest==9.1.1`,
`pytest-asyncio==1.4.0`, and `ruff==0.15.22`. A staging-only `.pth` exposes the
already-installed stock runtime dependency directory and pinned stock checkout,
and sets `HERMES_DISABLE_LAZY_INSTALLS=1` before imports. No runtime packages
were installed into the live Hermes environment. Reproduce on this staging host:

```sh
HOME=/tank-data/hermes-mobile-stock-port/verification-home \
HERMES_PYTHON=/tank-data/hermes-mobile-stock-port/pytest-venv/bin/python \
HERMES_TEST_WORKERS=1 HERMES_TEST_FILE_RETRIES=0 \
bash /usr/local/lib/hermes-agent/scripts/run_tests.sh \
  /tank-data/hermes-mobile-stock-pr/staging/hermes-mobile-stock/tests \
  -j 1 --file-retries 0
```

The earlier interrupted bootstrap remains under `verification-home`; it is not
a live profile. The venv's dependency paths are host-specific, not a portable
installer or a lock-complete development environment.

### Stock mounting constraints confirmed during follow-up

- Dashboard plugin routers mount below `/api/plugins/<name>`; host-isolated
  plugin forwarding supports buffered HTTP, not WebSocket or streaming.
- The stock browser WebSocket gate requires its own plugin/profile-bound ticket
  and stock subprotocols. The mobile edge's single-use ticket does not replace
  that outer gate. A mounting adapter must preserve both checks rather than
  bypassing the host/origin/consent gate.
- `register_dashboard_auth_provider` is launch-scope global registration, not
  profile-scoped registration. Do not register device credentials globally as a
  shortcut to route admission.
- A standalone dashboard can relay sessions to a different gateway process;
  it does not necessarily own `app.state.session_authority`. Merely exporting
  a router cannot bind this factory to the correct gateway authority.
- Stock exposes `on_session_prompt` and `on_session_prompt_settled` with exact
  session/prompt/generation coordinates. The new lifecycle service registers
  these hooks and is tested against native authority approval intake, stock
  owner-scoped dispatch, settlement and unload with mocked APNs.

## Provenance

The device registry and audit writer are retained from the MIT-licensed
[original mobile plugin](https://github.com/abhibansal-sg/hermes-ios-legacy-archive),
with narrow changes for fail-closed missing scopes and exact approval audit
identity. The original license and notice are retained alongside this staging
package. New authentication, edge, and tests implement the stock compatibility
experiment; no legacy gateway observer implementation is copied here.

## Remaining gates and rollback

Before release: package and accept the adapter through the real plugin installer,
update iOS pairing/REST/dual-ticket WS/approval handling, configure profile-bound
APNs signing and certify physical-device delivery, expand session-create and
multi-profile/multi-client acceptance coverage, and enforce operational
request/frame/resource limits. The application frame-size check
occurs after receive; the embedding server also needs a transport-level limit.
Audit persistence is best-effort, not transactional with approval resolution.

Do not copy this staging directory over an installed plugin or run the old
installer as deployment. After the gates pass, back up the owning profile's
plugin/config privately, review the exact install diff, and restart only that
profile's owning gateway service. Retain the old plugin/config for rollback;
remove the new mount and restore those files if acceptance fails. Do not rotate
or delete device records as a rollback shortcut.