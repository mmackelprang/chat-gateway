# Admin connections home and connect-a-room flow (CG-93) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the admin console's home an inventory of app connections with Test / Verify / Edit, and add a guided, actor-labelled connect-a-room flow backed by atomic connect and disconnect endpoints.

**Architecture:** Two Chat API reads in the adapter; pure helpers and a discovery cache in a new `connections.py`; five new admin endpoints in a new `admin_connections.py`, registered from `build_admin_router` through a small context object exposing its existing closures; page work in the existing one-file `admin.js` / `admin.css` / `index.html`.

**Tech Stack:** Python 3.13, FastAPI, pydantic, httpx, ruamel.yaml; vanilla JS, no build step.

**Spec:** `docs/superpowers/specs/2026-12-11-admin-connections-design.md` (read it with this plan; section numbers below are the spec's).

## Global Constraints

- Hard rule #2: no webhook URL in any response, log, audit row or error message. Request-body fields that can carry one default to `""` (see `IdentityCreate`).
- Hard rule #3: Google calls only in `adapters/chat_api.py`; `list_spaces` and `get_space` carry `⚠ LIVE-UNVERIFIED` docstrings.
- Hard rule #4: `/test` sends only via `registry.identity_for(app_id, identity)`.
- Hard rule #6/#7: new apps write `allow_inbound: false` explicitly; `guard_inbound` and `guard_locked_spaces` run inside every new `mutate`.
- One registry write per endpoint: every new write goes through one `run(mutate, secret_changes, sha=...)`.
- Refusal categories are fixed authored strings: `"refused: already connected"`, `"refused: not in room"`, `"refused: no chat app"`, `"refused: not a chat-app identity"`, `"refused: test too soon"`, `"confirm: stranded alerts"`.
- Page: one HTML / JS / CSS, no inline script or style, CSP unchanged; actor badge text exactly `Console`, `You · in Google Chat`, `You · in your app`.
- Test message text (spec §4.5) exactly:
  `[<app>] console test — connection check` / `Sent from the chat-gateway admin console at <format_timestamp(now)>.` / `What to do: nothing. This confirms <app> can post here.`
- Timings: discovery cache 60 s; test rate limit 10 s per (app, identity).
- Tests: `.venv/bin/python -m pytest -q -p no:cacheprovider <path> > /tmp/claude-1000/s/365879378100/scratchpad/<name>.log 2>&1; echo "exit=$?"` — never piped.

## Review Focus

1. **A room id typed or posted by hand** (`spaces/../x`, `spaces/`, a webhook URL in the `space` field) → 422 naming the field, no echo of the value. Test in Task 4.
2. **Discovery returns a direct message or an unnamed room** → DMs never listed; an unnamed space slugs from its id. Test in Task 2.
3. **Two apps connect the same room** → each gets its own identity; the second is not `already_connected`. Test in Task 4.
4. **A disconnect that would leave a route pointing at a deleted identity** → routes to every removed identity are dropped in the same write, and `load_registry` accepts the result. Test in Task 5.
5. **Clicking Test twice quickly** → one send, the second answers 429 `refused: test too soon`. Test in Task 3.

---

### Task 1: Chat API reads — `list_spaces` and `get_space`

**Files:**
- Modify: `src/chat_gateway/adapters/chat_api.py` (new methods on `ChatApiAdapter`; module docstring summary table gains two rows)
- Test: `tests/test_chat_api_discovery.py`

**Interfaces:**
- Produces: `ChatApiAdapter.list_spaces() -> list[dict]` returning `[{"space": "spaces/X", "display_name": str}]`, only `spaceType == "SPACE"`, following `nextPageToken` (request `pageSize=1000`). `ChatApiAdapter.get_space(space: str) -> dict | None`: `{"space", "display_name"}` on 200, `None` on 403 or 404, `ChatApiError` otherwise. Both GET with `Authorization: Bearer <token>`, URLs `CHAT_API/spaces` and `CHAT_API/<space>`.

- [ ] **Step 1: Write the failing tests** (an `httpx.Client(transport=httpx.MockTransport(handler))` like `tests/test_adapters.py:34`):
  - `test_list_spaces_follows_pages_and_drops_direct_messages` — page 1 returns `{"spaces":[{"name":"spaces/A","displayName":"Alpha","spaceType":"SPACE"},{"name":"spaces/D","spaceType":"DIRECT_MESSAGE"}],"nextPageToken":"t"}`, page 2 (asserted `pageToken=t`) returns `{"spaces":[{"name":"spaces/B","spaceType":"SPACE"}]}` → `[{"space":"spaces/A","display_name":"Alpha"},{"space":"spaces/B","display_name":""}]`.
  - `test_get_space_in_room` (200 → dict), `test_get_space_not_in_room` (403 and 404 → `None`), `test_get_space_other_status_raises` (500 → `ChatApiError`, message contains `HTTP 500` and not the response body text `SECRETBODY`).
  - `test_list_spaces_transport_error_raises_chat_api_error` (handler raises `httpx.ConnectError`).
- [ ] **Step 2: Run, expect FAIL** (`AttributeError: list_spaces`).
- [ ] **Step 3: Implement both methods.** Same failure shape as `send()`: transport → `ChatApiError(f"Chat API list_spaces failed: {type(exc).__name__}")`; non-200 → `HTTP <code> <local reason phrase>`; never the body. Docstrings carry `⚠ LIVE-UNVERIFIED` and the scope note (app auth, `chat.bot` scope).
- [ ] **Step 4: Run Task 1 tests and `tests/test_error_surfaces.py`, expect PASS.**
- [ ] **Step 5: Commit** `feat(CG-93): Chat API list_spaces and get_space (live-unverified)`.

### Task 2: Pure helpers and discovery cache — `connections.py`

**Files:**
- Create: `src/chat_gateway/connections.py`
- Test: `tests/test_connections.py`

**Interfaces:**
- Produces:
  - `room_slug(display_name: str, space: str) -> str` — lowercase, runs of non-`[a-z0-9]` → `-`, strip `-`, cut to 40; empty → the same on the id after `spaces/`.
  - `identity_name_for(app_id: str, slug: str, taken: set[str]) -> str` — `f"{app_id}-{slug}"` cut to 63 chars and matching `admin.ID_RE`; on collision `-2`, `-3`, ….
  - `alert_route_lost(before: dict[str, str], after: dict[str, str]) -> bool` — `bool(before.get("alert") or before.get("default")) and not (after.get("alert") or after.get("default"))`.
  - `console_test_text(app_id: str, now: datetime) -> str` — the Global Constraints text, joined with `\n`, timestamp via `notifications.format_timestamp`.
  - `SPACE_RE = re.compile(r"^spaces/[A-Za-z0-9_-]{1,128}$")`.
  - `class RoomDiscovery(list_fn: Callable[[], list[dict]] | None, now_fn: Callable[[], float], ttl_s: float = 60.0)` with `.available: bool` (list_fn is not None), `.get(refresh: bool = False) -> dict` returning `{"ok": bool, "checked_at": float | None, "stale": bool, "error": str | None, "rooms": list[dict]}` (on failure keeps the last good `rooms`, `stale=True`, `error=describe_exception(exc)`), `.names() -> dict[str, str]` (space → display name from the last good list), `.mark(space: str, present: bool, display_name: str = "") -> None` (verify writes through).
  - `class TestLimiter(now_fn, window_s: float = 10.0)` with `.allow(app_id: str, identity: str) -> bool` (records on allow).

- [ ] **Step 1: Write failing tests:** `test_room_slug_from_name` (`"Family Workspace!"` → `"family-workspace"`), `test_room_slug_falls_back_to_space_id` (`("", "spaces/AAQA_x")` → `"aaqa-x"`), `test_identity_name_suffixes_on_collision` (`taken={"fw-family"}` → `"fw-family-2"`), `test_identity_name_is_a_valid_id` (60-char app id → result matches `ID_RE`), `test_alert_route_lost` (four cases: default→none True; alert kept False; none→none False; alert→default only False), `test_console_test_text_exact` (fixed `datetime(2026,12,11,21,4,tzinfo=UTC)` → exact three lines), `test_discovery_caches_for_ttl_and_refresh_bypasses`, `test_discovery_failure_keeps_last_good_list_marked_stale`, `test_discovery_unavailable_without_list_fn`, `test_mark_updates_names`, `test_test_limiter_window`.
- [ ] **Step 2: Run, expect FAIL** (module missing).
- [ ] **Step 3: Implement** with a fake clock; no threads.
- [ ] **Step 4: Run, expect PASS.**
- [ ] **Step 5: Commit** `feat(CG-93): connection helpers and room discovery cache`.

### Task 3: Wiring, `state()` additions, `/rooms`, `/test`, `/verify`, and C9 on `PUT /api/apps`

**Files:**
- Modify: `src/chat_gateway/admin.py` (signature, `_Ctx`, `state()`, `AppFields`, `update_app_entry`)
- Create: `src/chat_gateway/admin_connections.py`
- Modify: `src/chat_gateway/service.py:534` (pass `adapters=adapters, heartbeats=checks`)
- Test: `tests/test_admin_connections.py` (fixture copied from `tests/test_admin_api.py:_build`, adding a `mode: app` identity `ia` in `spaces/ROOMA` held by `a1`, a fake `"app"` adapter recording sends with `list_spaces`/`get_space`, and a `HeartbeatStore(tmp_path/"hb.json")`)

**Interfaces:**
- Consumes: Task 1 adapter methods; Task 2 `RoomDiscovery`, `TestLimiter`, `console_test_text`, `alert_route_lost`.
- Produces:
  - `build_admin_router(..., adapters: dict | None = None, heartbeats: HeartbeatStore | None = None)`.
  - `@dataclass class _Ctx` in `admin.py` holding `registry, store, secrets, audit, delivery_log, adapters, heartbeats, discovery, limiter, now_fn` and the closures `require_admin, refuse, run, check_id, check_avatar, managed_name, claim_env_name, guard_inbound, guard_locked_spaces, after_app, app_map, guard_stranded`.
  - `guard_stranded(app_id: str, before: dict, after: dict, confirmed: bool) -> None` — raises `StoreError(428, …, "confirm: stranded alerts", reasons=[f"{n} dead-man checks"])` when `heartbeats` lists `n > 0` checks for the app, `alert_route_lost(before, after)` and not `confirmed`. Message per spec C9.
  - `admin_connections.register(router: APIRouter, ctx: _Ctx) -> None`, called at the end of `build_admin_router`.
  - `AppFields.confirm_stranded_alerts: bool = False`; `update_app_entry`'s `mutate` calls `guard_stranded(app_id, live.routes, body.routes, body.confirm_stranded_alerts)`.
  - `state()` adds `"adapters_available": {"app": "app" in adapters, "webhook": "webhook" in adapters}` and per app `"heartbeat_checks": len(heartbeats.list_for(app_id))` (0 without a store).
  - `GET /admin/api/rooms?refresh=0|1` → `{"available": false, "reason": "…no service account…"}` or `{"available": true, "ok", "checked_at", "stale", "error", "rooms": [{"space", "display_name", "identities", "apps", "locked_by"}]}` joined from `rooms_for(registry.current)`.
  - `POST /admin/api/test` body `{"app_id": "", "identity": ""}` → `{"status": "delivered"|"failed", "detail": str}`; `DeliveryLog.record(app_id, "console_test", first_line, status, detail)`; audit `test_sent`.
  - `POST /admin/api/verify` body `{"identity": ""}` → `{"in_room": bool, "display_name": str}`.

- [ ] **Step 1: Write failing tests:**
  - `test_state_reports_adapters_and_heartbeat_counts`.
  - `test_rooms_unavailable_without_app_adapter`, `test_rooms_joins_registry` (space `spaces/ROOMA` lists `apps == ["a1"]`, a discovered-only space lists `[]`), `test_rooms_failure_returns_stale_list`.
  - `test_test_sends_as_identity_and_logs` (adapter saw one send, text starts `[a1] console test — connection check`; `GET state` shows a `console_test` delivery), `test_test_refuses_identity_the_app_does_not_hold` (403, nothing sent), `test_test_twice_inside_10s_is_429` (Review Focus 5), `test_test_failure_reports_detail` (adapter raises → `status == "failed"`, 200).
  - `test_verify_in_room`, `test_verify_not_in_room`, `test_verify_webhook_identity_refused` (409 `refused: not a chat-app identity`), `test_verify_without_app_adapter_503`.
  - `test_put_app_that_strands_dead_man_alerts_is_428` (one heartbeat for `a1`, routes `{"default":"i1"}` → `{}`: 428, category `confirm: stranded alerts`; with `confirm_stranded_alerts: true`: 200), `test_put_app_without_checks_is_not_asked`.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** `/test` runs synchronously like `service.py:540-560` (adapter by `identity.mode`; missing adapter → 503 `refused: no chat app` for `app`); the limiter is checked after `identity_for`. Verify calls `discovery.mark`.
- [ ] **Step 4: Run Task 3 tests plus `tests/test_admin_api.py tests/test_admin_page.py`, expect PASS.**
- [ ] **Step 5: Commit** `feat(CG-93): admin rooms, test, verify; dead-man route guard`.

### Task 4: `POST /admin/api/connect`

**Files:**
- Modify: `src/chat_gateway/admin_connections.py`
- Test: `tests/test_admin_connections.py`

**Interfaces:**
- Consumes: `_Ctx` (Task 3), `room_slug`, `identity_name_for`, `SPACE_RE` (Task 2), `admin.parse_webhook_space`, `admin.env_name`, `admin.mint_key`.
- Produces: `class ConnectIn(_Guarded)`: `app_id: str = ""`, `new_app: bool = False`, `sender: str = ""` (`"app"`|`"webhook"`), `space: str = ""`, `webhook_url: str = ""`, `display: str = ""`, `avatar: str = ""`, `severities: list[str] = []` (subset of `["default", *SEVERITIES]`), `allow_inbound: bool | None = None`, `callback_url: str | None = None`, `allowed_users: list[str] | None = None`, `unreachable_message: str | None = None`, `confirm_app_id: str = ""`, `confirm_stranded_alerts: bool = False`. Response `201 {"app_id", "identity", "space", "key"?, "key_env"?, "shadows_env_file"?}` (key fields only for a new app).

Server rules (spec §5.1, C8): `app` sender requires `SPACE_RE` and the space present in `discovery.get()` (absent → 422 `refused: not in room`; discovery error → 503) ; `webhook` sender requires `display` and derives the space with `parse_webhook_space`; the app already holding an identity homed in the space → 409 `refused: already connected`; `inbound_locked` app → 403; new identity `mode: app` has `display: "<app> · <room name or id>"`, `channel: google_chat`, `space`; webhook identity as `create_identity`; app grant appended, each chosen severity's route set to the new identity; new app: `key_env`, `allow_inbound` (`False` unless given), minted key in the same `run()`; `guard_inbound`, `guard_locked_spaces`, `guard_stranded` inside `mutate`; audit `connection_created` with names only.

- [ ] **Step 1: Write failing tests:** `test_connect_new_app_chat_sender` (201, key returned once, registry has the `mode: app` identity and routes for the four severities, `allow_inbound` written `false`), `test_connect_existing_app_webhook_sender` (URL absent from response body, audit and log text; `managed.env` holds it), `test_connect_already_connected_is_409`, `test_two_apps_same_room_get_separate_identities` (Review Focus 3), `test_connect_room_not_discovered_is_422`, `test_connect_bad_space_values_are_422_without_echo` (Review Focus 1: `"spaces/../x"`, `"spaces/"`, `HOOK` in `space` — response text excludes the value), `test_connect_locked_app_is_403`, `test_connect_inbound_app_new_room_is_428_then_200_with_confirm`, `test_connect_into_locked_space_for_inbound_app_is_403`, `test_connect_moves_routes` (existing `alert` route moves, others kept), `test_connect_is_atomic` (monkeypatch the store's write to raise after mutate → registry file and `managed.env` unchanged, no key in env).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** `connect` in `admin_connections.register`.
- [ ] **Step 4: Run Task 4 tests, expect PASS; `load_registry` reloads every written file in the tests.**
- [ ] **Step 5: Commit** `feat(CG-93): atomic connect endpoint`.

### Task 5: `POST /admin/api/disconnect`

**Files:**
- Modify: `src/chat_gateway/admin_connections.py`
- Test: `tests/test_admin_connections.py`

**Interfaces:**
- Produces: `class DisconnectIn(_Guarded)`: `app_id: str = ""`, `space: str = ""`, `delete_unheld_identities: bool = True`, `confirm_app_id: str = ""`, `confirm_stranded_alerts: bool = False`. Response `{"app_id", "space", "removed": [names], "deleted": [names], "kept": [names]}`; `kept` = identities not deleted because their webhook env is in the process environment (`secrets.blocked`).

Rules (spec §5.6): typed confirm first (428); `inbound_locked` → 403; app holds no identity in the space → 404; removes every identity of the app homed in the space from `identities`, drops routes whose value is a removed identity, `guard_stranded` on the before/after routes, deletes unheld identities (and their managed secret) in the same `run()`; audit `connection_removed`.

- [ ] **Step 1: Write failing tests:** `test_disconnect_requires_typed_confirm`, `test_disconnect_drops_grants_and_routes` (Review Focus 4: result reloads with `load_registry`), `test_disconnect_deletes_unheld_identity_and_managed_secret`, `test_disconnect_keeps_identity_another_app_holds`, `test_disconnect_keeps_identity_whose_secret_is_process_env`, `test_disconnect_locked_app_403`, `test_disconnect_strands_alerts_428_then_200`, `test_disconnect_two_identities_in_one_room_removes_both` (C8).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run all admin tests, expect PASS.**
- [ ] **Step 5: Commit** `feat(CG-93): atomic disconnect endpoint`.

### Task 6: Page — navigation, Connections home, Test / Verify, Advanced

**Files:**
- Modify: `src/chat_gateway/static/admin/admin.js`, `admin.css`, `index.html`
- Test: `tests/test_admin_page.py`

**Interfaces:**
- Consumes: `state()` fields (Task 3), `/rooms`, `/test`, `/verify`.
- Produces (JS): routes `#/` → `connections()`, `#/advanced` → the CG-92 `board()`, `#/connect`, `#/connection/<app>/<space-id>`; functions `connections()`, `appConnectionCard(appId)`, `roomRows(appId) -> [{space, identities, severities}]`, `testRow(appId, identity, out)`, `verifyRow(identity, out)`, `loadRooms(refresh)`, `readyRooms(rooms)`. Nav: `Connections · Connect a room · Advanced`; CG-92's New app / New identity links move into the Advanced view's tools row.

Rendering per spec §4.2: room rows ordered by first routed severity (`alert`, `warning`, `info`, `default`, then unrouted); sender line per identity (C8); row states (*Chat Gateway is no longer in this room* only when the last discovery `ok` and the space is absent; *Room name unavailable — discovery failed* when not ok); replies line from `receivesLine`; Ready to connect excludes spaces any identity names; Test disabled while in flight and 10 s after; at ≤ 720 px row actions wrap under the row; an app with no rooms shows *Not connected to any room* with **Connect a room** linking `#/connect?app=<id>`; an empty registry shows *Nothing is connected yet.*

- [ ] **Step 1: Update failing page tests:** `test_router_knows_the_eight_routes` → the new route list; new `test_home_is_connections_and_board_moves_to_advanced`, `test_test_button_is_disabled_for_ten_seconds` (source contains `10000` in `testRow`), `test_verify_only_for_chat_app_identities` (`mode === "app"` guards `verifyRow`), `test_removed_from_room_needs_a_successful_discovery` (`rooms.ok` checked before the *no longer in this room* string).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement**, reusing `keyState`, `lastDelivery`, `relTime`, `avatarMark`, `receivesLine`, `chips`, `boardLoading`, `boardError`, notices.
- [ ] **Step 4: Run `tests/test_admin_page.py`, expect PASS.**
- [ ] **Step 5: Commit** `feat(CG-93): connections home with test and verify`.

### Task 7: Page — Connect a room flow

**Files:**
- Modify: `admin.js`, `admin.css`
- Test: `tests/test_admin_page.py`

**Interfaces:**
- Produces: `connectFlow(query)` (query `app=`, `space=` pre-fill), `actorBadge(kind)` with `kind` in `"console" | "chat" | "app"` rendering exactly the three Global Constraints labels with classes `actor actor-console|actor-chat|actor-app`; `.manual-step` callout CSS (left rule `--accent`, person mark, *Waiting for you* status).

Steps and copy per spec §4.3 (1–8, with 8 before 7 for a new app). Submit is one `POST /admin/api/connect`; a 428 opens `typedConfirm` (widening) or a tick dialog (`confirm: stranded alerts`) and resubmits with the confirm field; refusal `category` maps to its step. *It arrived / It didn't arrive* write nothing.

- [ ] **Step 1: Write failing page tests:** `test_actor_badges_use_the_three_labels`, `test_connect_flow_posts_once_to_connect` (one `"/admin/api/connect"` call site in `connectFlow`), `test_key_step_precedes_test_for_new_apps`, `test_webhook_url_field_is_cleared_after_save`, `test_stranded_alerts_needs_a_tick`.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run page tests, expect PASS.**
- [ ] **Step 5: Commit** `feat(CG-93): guided connect-a-room flow`.

### Task 8: Page — room editor and Disconnect

**Files:**
- Modify: `admin.js`
- Test: `tests/test_admin_page.py`

**Interfaces:**
- Produces: `connectionEditor(appId, spaceSeg)`, `disconnectDialog(appId, space)`; app inspector's save handles `confirm: stranded alerts`.

Per spec §4.4 and C10: severities section saves via `PUT /api/apps/<id>`; sender section via `PUT /api/identities/<name>` or the existing replace-webhook flow, with the "does not change what Chat shows" copy for webhooks; Disconnect posts `/admin/api/disconnect` after a typed confirm naming severities left without a route.

- [ ] **Step 1: Write failing page tests:** `test_room_editor_has_two_saves`, `test_webhook_sender_copy_says_chat_is_unchanged`, `test_disconnect_uses_the_atomic_endpoint`, `test_app_inspector_handles_stranded_alerts`.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** (`.venv/bin/python -m pytest -q -p no:cacheprovider > …/full.log 2>&1; echo "exit=$?"`), expect PASS.
- [ ] **Step 5: Commit** `feat(CG-93): room editor and disconnect`.

### Task 9: Docs

**Files:**
- Modify: `docs/deploy/nas.md` (§6 CG-90 subsection), `docs/integration-guide.md` (connecting a new app), `CLAUDE.md` (one status bullet pointing at the spec), `docs/BUILDER_QUEUE.md` (CG-93 row)

- [ ] **Step 1:** Write the four edits: the flow replaces the hand steps; the Chat-app path needs `GOOGLE_APPLICATION_CREDENTIALS`; `list_spaces`/`get_space` are LIVE-UNVERIFIED until the first FamilyWorkspace round trip; merged is not in effect until the box is rebuilt.
- [ ] **Step 2:** Commit `docs(CG-93): connections flow`.
