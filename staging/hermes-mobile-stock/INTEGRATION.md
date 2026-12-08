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
4. The factory contains **complete absolute route paths** under
   `/api/plugins/hermes-mobile/stock`. Serve it on an isolated loopback listener
   for staging. If composing ASGI applications later, preserve those paths.
   This PR deliberately supplies no production mounting recipe: stock's plugin
   middleware has its own authentication/ticket gate, so mounting beneath its
   guarded prefix without integration work may reject requests before this edge.
   Never bypass that gate globally or register broad anonymous exemptions.
5. Wire provider registration through the host's profile-scoped plugin registrar
   only when production lifecycle integration is implemented. The standalone
   staging edge calls its own bound provider directly; it does not register
   token routes or issue stock plugin WebSocket tickets.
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
cleared and temporary process/profile homes. Python AST checks cover every
included module. The canonical stock runner was attempted but its selected
runtime lacked pytest and entered isolated environment provisioning; it was
interrupted. No canonical-runner or full-fork-CI pass is claimed.

## Provenance

The device registry and audit writer are retained from the MIT-licensed
[original mobile plugin](https://github.com/abhibansal-sg/hermes-ios-legacy-archive),
with narrow changes for fail-closed missing scopes and exact approval audit
identity. The original license and notice are retained alongside this staging
package. New authentication, edge, and tests implement the stock compatibility
experiment; no legacy gateway observer implementation is copied here.

## Remaining gates and rollback

Before release: implement and test stock plugin mounting/lifecycle registration,
updated iOS pairing/REST/WS/approval handling, push lifecycle hooks with mocked
APNs, session-create and broader multi-profile/multi-client acceptance coverage,
and operational request/frame/resource limits. The application frame-size check
occurs after receive; the embedding server also needs a transport-level limit.
Audit persistence is best-effort, not transactional with approval resolution.

Do not copy this staging directory over an installed plugin or run the old
installer as deployment. After the gates pass, back up the owning profile's
plugin/config privately, review the exact install diff, and restart only that
profile's owning gateway service. Retain the old plugin/config for rollback;
remove the new mount and restore those files if acceptance fails. Do not rotate
or delete device records as a rollback shortcut.