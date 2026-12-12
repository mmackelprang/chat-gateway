# Admin console: connections home and connect-a-room flow (CG-93) — design

**Status:** draft for owner review, 2026-12-11.
**Extends:** CG-90 (`2026-10-15-admin-console-design.md`), CG-91 (open mode),
CG-92 (`2026-10-16-admin-console-ux-design.md`). Nothing in those is reopened
unless this document says so by section number.

---

## 0. Intent

The owner wants the admin console to be **the one place** where a Google Chat
room is connected to an app, and where every existing connection is seen,
checked and changed. Today connecting a room takes six or more steps across
Google Chat, the console and the consuming app; the console's home is a grant
matrix that answers "which app may send as which identity", which is the
gateway's internal model rather than the owner's question ("what is connected
to what, and is it working?").

Success: connecting the next app (FamilyWorkspace is the first) takes **one
action in Google Chat, one guided pass through the console, and one paste into
the consuming app**, with every step that needs a human labelled as such; and
the home screen answers "is it connected and working?" for every app, with a
test and a check one click away.

## 1. Decisions

**Owner, 2026-12-11:**

| # | Decision | Chosen | Declined, and what it would have given |
|---|---|---|---|
| D1 | What a "connection" is | **Per app.** The home screen shows one card per app, listing the room(s) it posts into. A room shared by two apps appears under both, configured separately. | *Per room* (one card per room, apps under it): makes sharing visible at the top level, but puts the key and reply settings — which are per app — one level down. *Per app-and-room pair with its own reply switch*: reply settings are per app in the registry (`allow_inbound`), so a per-room switch would need a schema change under hard rule #6. |
| D2 | The home screen | **An inventory of connections**, with per-room **Test** and **Verify** and an **Edit** that reaches every setting of a connection (which severities go to which room, replies, sender name and avatar). | Keeping the grant matrix as home. |
| D3 | The connect flow | **A numbered, guided flow** in which steps the owner performs outside the console are visibly marked as such and distinct from steps the console performs. | — |
| D4 | Identities | **Out of sight in the main path.** The connect flow creates and names them; the CG-92 grant matrix and inspectors move under an **Advanced** tab, unchanged. | Showing identities on the home screen. |
| D5 | Room names | **From Google**, wherever the Chat Gateway app is a member of the room. A room reached only by webhook shows its id. | A hand-entered label in the registry (CG-92 D4 already declined this). |

**Controller's calls, 2026-12-11** (recorded as calls, not owner decisions):

| # | Call | Chosen | Declined |
|---|---|---|---|
| C1 | How to build | **Extend the existing console in place** (one HTML, one JS, one CSS; no build step; the CSP at `admin.py` unchanged). | A second "Connections" page beside the console: two UIs over one registry. A framework rebuild: needs a build step and outside scripts, which the console's CSP forbids. |
| C2 | Room discovery | **Ask Google** (`spaces.list` as the app) when the home screen or the connect flow loads; cache in memory for 60 s; a **Check again** button bypasses the cache. | Listening for `ADDED_TO_SPACE` events: real-time, but misses rooms the app joined before this ships and turns an inbound event path into a configuration input. Can be added later. |
| C3 | Default sender for a new connection | **The Chat Gateway app** (`mode: app`): no secret, one action in Chat, and the gateway can verify it silently. **A webhook** stays a choice in the flow for an app that wants its own sender name and avatar. | Webhook as default: a sender name and avatar per app, at the cost of a manual webhook creation and a secret per room. |
| C4 | Saving a connection | **One server endpoint writes the whole connection atomically** (identity, grant, routes, and for a new app the app and its key) in one registry write. | Chaining the existing endpoints from the page: CG-92 D3 already rejected chained client writes, since each carries a sha and any one can 409 midway. |
| C5 | Test message | **Sent by the server, synchronously, as one named identity, through the same adapter and `DeliveryLog` as `/v1/messages`.** The page shows the result immediately. | Reusing CG-90's key-based `testSend()`: needs the app's key, which the console only holds on the reveal page. |
| C6 | Disconnect | **Its own atomic endpoint** (§5.6), the same reasoning as C4: un-grant, drop routes, and optionally delete the now-unheld identity and its managed secret in one registry write. The page's confirm dialog carries the typed confirmation the server checks. | Chaining `PUT /api/apps` then `DELETE` identity: the second write can 409 on the first's sha and leave a half-disconnected room. Relaxing `delete_identity`'s typed confirm: weakens an existing guard for one caller. |
| C7 | The app inspector | **Unchanged.** *Edit* on an app card opens the CG-92 inspector exactly as it is; the per-room editor (§4.4) is the new, room-first view. One inspector, one set of tests. | Restyling it with room-first vocabulary: either Advanced changes too, or two views of one write path. |
| C8 | One app, two identities in one room | **`/connect` refuses** when the app already holds an identity in that room (`category: already_connected`), and the page offers *Edit this room* instead. Changing an existing room's sender is a separate, later item. Where such a pair already exists (hand-edited registries), the room row lists **one sender line per identity**, each with its own Test (and Verify for `mode: app`); Disconnect removes all of the app's identities in that room. | Adding a second identity beside the first: two senders in one room for one app, with no rule for which the routes use. Silently replacing: deletes a webhook the operator may still want. |
| C9 | A route change that strands dead-man alerts | **Warn and require a tick, do not refuse.** When a connect, a room edit or a disconnect would leave an app with registered heartbeat checks without an `alert` route (and no `default`), the confirm names the checks (*"aitrader has 8 dead-man checks; their alerts would have nowhere to go and /healthz would report alerts_undeliverable"*) and Save stays disabled until *"I understand"* is ticked. The server returns this as a 428 reason, so the guard is not page-only. Needs `HeartbeatStore` passed to the admin router, read-only. | Refusing: blocks a deliberate rerouting. Silent: the CG-76 class of quiet alert loss, on a real-money tenant. |
| C10 | Saving in the room editor | **One Save per section** (severities; sender), each a single existing endpoint call. | One Save across both: a chained write (C4, C6). |

## 2. Goals, non-goals, anti-goals

**Goals**
- A home screen that lists every app, the rooms it posts into, which severities
  go to each room, whether replies are on, the last delivery, and per-room
  **Test** / **Verify**.
- A connect flow from "nothing" to "test message seen in Chat" for a new or
  existing app, Chat-app or webhook sender.
- Rooms the Chat Gateway app is in but no app posts to are listed as ready to
  connect.
- Editing a connection without visiting the Advanced tab.

**Non-goals**
- Creating rooms, creating webhooks or adding the app to a room through
  Google's API. Webhooks have no creation API that this project knows of; the
  other two need user OAuth or Workspace-admin-approved app authentication, and
  a ten-second action in Chat does not justify either.
- Replies switched per room (see D1).
- Removing the grant matrix or the CG-92 inspectors.
- Delivering the API key into the consuming app.

**Anti-goals — failure even if it technically works**
- A flow that turns replies on without the existing typed confirmation (hard
  rule #6), or that lets discovery grant anything.
- A home screen that says "connected" for a room the app was removed from.
- A test message that is not tagged with its app, or that a double-click posts
  twice.
- A webhook URL appearing anywhere after it is pasted (hard rule #2).

## 3. Constraints carried in

- **Hard rule #1.** The test message is gateway-authored content, the same
  standing as the dead-man messages; no app schema is involved.
- **Hard rule #2.** Webhook URLs are written to `managed.env` and never
  returned, logged or audited by value — the existing `create_identity` path
  (`admin.py:765-799`) is the model.
- **Hard rule #3.** `spaces.list` and the verify call are new Google calls and
  live only in `adapters/chat_api.py`, behind the injectable transport, each
  with a ⚠ LIVE-UNVERIFIED docstring until a real round trip.
- **Hard rule #4.** A test sends as app X only through an identity X holds
  (`registry.identity_for`). The admin credential does not let the console send
  as an identity no app holds.
- **Hard rule #6 / #7.** A new app's `allow_inbound` is written `false`
  explicitly. Turning it on in the flow goes through the existing 428
  typed-confirmation path. An inbound app connecting to a room it does not yet
  post in is a widening and gets the same 428 (`widening()`). A room locked by
  another app (`locked_space_violations`) refuses an inbound app's connection,
  as today.
- **`inbound_locked` apps** (aitrader, on the NAS copy only — neither readable
  registry sets it, so offline fixtures must): grant changes stay a registry
  file edit. The flow and the home screen show those rows read-only for grants, with
  the reason, as CG-92 §4.3 does.
- **Chat-app path needs the service account.** If the gateway runs without
  `GOOGLE_APPLICATION_CREDENTIALS` (no `"app"` adapter), discovery, Verify and
  the Chat-app sender are disabled with that reason; the webhook path still
  works.
- **Open mode (CG-91).** Anyone who can reach the port can use the console, so
  anyone on the LAN can now send a test message into any connected room. That
  is the same trust the console already extends to creating apps and minting
  keys; it is recorded here, not mitigated.

## 4. The page

Mode, tokens, primitives, notices, dialogs, keyboard rules: CG-92 §4.1, §4.6,
§4.7, §6, unchanged.

### 4.1 Navigation

`Connections` (home, `#/`) · `Connect a room` (`#/connect`) · `Advanced`
(`#/advanced` — the CG-92 board; its inspectors keep their routes). The CG-92
nav items *New app* and *New identity* move inside Advanced. `Registry` menu
and header line unchanged.

### 4.2 Connections — `#/`

```
Connections                                          [ + Connect a room ]
──────────────────────────────────────────────────────────────────────────
aitrader   key ok · last delivery 2h ago (delivered)                 [Edit]
  Ai Trader          alert            🦉 aitrader-alerts   [Test]       [⋯]
  Ai Trader Reports  warning, info    📊 aitrader-reports  [Test]       [⋯]
  Replies: off · room grants are a registry file edit (inbound_locked)
──────────────────────────────────────────────────────────────────────────
familyworkspace   key ok · no deliveries yet                         [Edit]
  FamilyWorkspace    all severities  as Chat Gateway   [Test] [Verify] [⋯]
  Replies: on · from FamilyWorkspace · anyone in the room
──────────────────────────────────────────────────────────────────────────
Ready to connect — the Chat Gateway app is in these rooms, nothing posts:
  JobHunt Ops   [Connect]
```

- **App card header.** App id, key status (CG-92 `keyState`), last delivery
  (status + relative time), CG-92 row marks (*stale .env value*, *inbound
  defaulted*, *routes span N rooms*), **Edit** → the app's settings (§4.4).
- **Room rows.** One per room the app holds an identity in, ordered by the
  first severity routed there (`alert`, `warning`, `info`, `default`), rooms
  with no route last. Each row: room name (§5.2) or id; severity chips for the
  routes that land there, or *granted, no route*; the sender — *as Chat
  Gateway* for `mode: app`, otherwise the identity's avatar mark and display
  name; **Test** (§4.5); **Verify** for `mode: app` only (webhooks: a
  `title`/tooltip *"A webhook can only be checked by posting — use Test"*);
  a row menu (⋯) with *Edit this room* (§4.4), *Disconnect…*.
- **Row states** (§5.2 discovery joined to the registry):
  - *Chat Gateway is no longer in this room* in `--err`, for a `mode: app`
    identity whose space is absent from the latest successful discovery.
  - *Webhook URL not set* in `--err` (CG-92's unresolved state).
  - *Room name unavailable — discovery failed* muted, with the id, when the
    last discovery call failed; never shown as disconnected on a failure.
- **Replies line.** *Replies: off* · or *on · from <rooms> · <anyone in the
  room | N allowed users> · <polled | pushed to callback>*. Derived from the
  same data as CG-92's `receivesLine`.
- **An app with no rooms:** *Not connected to any room* + **Connect a room**
  pre-filled with that app.
- **Ready to connect:** rooms from discovery whose space no identity in the
  registry names. Each has **Connect**, which opens §4.3 at step 3 with app
  unset and the room chosen. Direct messages are never listed (only
  `spaceType: SPACE`).
- **Empty registry:** *Nothing is connected yet.* + **Connect a room**.
- **Loading / error:** CG-92's `boardLoading` / `boardError`; discovery runs
  in parallel and its failure only affects names and the Ready list.
- **Phone (≤ 720 px):** the same cards; row actions wrap under the row.

### 4.3 Connect a room — `#/connect`

A single page with numbered steps, revealed in order; completed steps collapse
to a one-line summary with **Change**. **Every step carries a badge saying who
acts:**

- `Console` — the console does it, or you choose something in the console.
- `You · in Google Chat` — a manual step outside the console. Rendered as a
  distinct callout (a person mark, a left rule in `--accent`, a *Waiting for
  you* status until the console sees the result), with the exact clicks
  written out.
- `You · in your app` — a manual step in the consuming app.

Steps:

1. **Choose the app** · `Console`. An existing app (select; `inbound_locked`
   apps listed but disabled: *"Grants on aitrader are a registry file edit"*),
   or **New app** with its id (CG-92 new-app validation: pattern, duplicate,
   derived env name shown live).
2. **Choose how messages appear** · `Console`. Two cards:
   - **As the Chat Gateway app** — *Recommended. No secret to manage; the
     console can check it without posting. Every message shows "Chat Gateway"
     as the sender; the `[app]` title prefix tells apps apart.* Disabled with
     the reason when the gateway has no service account (§3).
   - **As a webhook with its own name and avatar** — *One more step in Google
     Chat, and a secret the console stores for you.*
3. **Put the gateway in the room**
   - *Chat-app path* · `You · in Google Chat`: *"Open the room in Google Chat →
     click the room name → Apps & integrations → Add apps → search **Chat
     Gateway** → Add."* Below it, `Console`: the list of rooms the app is in
     (discovery, names, already-connected rooms marked with who posts there),
     **Check again**, and a pick. While the wanted room is absent the callout
     stays *Waiting for you*. A room locked by another app is shown disabled
     for an inbound app, with the lock reason.
   - *Webhook path* · `You · in Google Chat`: *"Open the room → room name →
     Apps & integrations → Webhooks → Add webhook. Name: `<suggested display
     name>`. Avatar URL: pick one below and paste it. Save, then copy the
     webhook's URL."* The CG-92 avatar picker sits inside this step. Then
     `Console`: paste the URL; the room id is derived and shown (and named, if
     discovery knows the room); the URL field is cleared from the page after
     the save (rule #2).
4. **What goes to this room** · `Console`. Four checkboxes — *alert*,
   *warning*, *info*, *everything else (default)* — pre-checked: all four for
   an app with no routes; otherwise none, with each currently routed severity
   labelled *now goes to <room>* and checking it labelled *moves from <room>*.
   The CG-92 computed route line beneath (one room / CG-86 split warning / no
   routes → 503).
5. **Replies** · `Console`. *Off* by default for a new app, the app's current
   setting for an existing one. Turning on shows the CG-92 inbound fields
   (polled or callback URL, allowed users, unreachable message) and *"Saving
   will ask you to type the app id (hard rule #6)"*. Shows, before saving,
   which rooms replies would come from if on.
6. **Review and connect** · `Console`. A plain summary ("familyworkspace will
   post alert, warning, info and everything else into **FamilyWorkspace** as
   the Chat Gateway app. Replies: off.") and **Connect**. A 428 opens the
   typed-confirmation dialog with the server's reasons; any refusal renders at
   the step it belongs to (CG-92 `category` routing).
7. **Send a test** · `Console`, then `You · in Google Chat`. **Send test
   message** (§4.5) shows the result inline; then *"Look in **FamilyWorkspace**:
   a message titled `[familyworkspace] console test` should be there."* with
   **It arrived** / **It didn't arrive** (the latter opens troubleshooting
   text for the path taken: app removed from room, webhook deleted, service
   account problem). Neither button writes anything; they close the flow.
8. **Give the app its key** · `You · in your app` — new apps only, and shown
   **before** step 7 in that case (a test needs no key, but a key that is not
   copied is lost). The CG-90 reveal panel (copy key, snippets), framed as
   *"Put this in familyworkspace's environment as `CHAT_GATEWAY_API_KEY`. This
   is the only time it is shown."* For an existing app: a line *"familyworkspace
   already has a key; nothing to do in the app"*.

Leaving the flow with unsaved choices uses CG-92's discard confirmation.

### 4.4 Editing a connection

- **Edit on the app card** opens the CG-92 app inspector (`#/app/<id>`)
  **unchanged** (C7): key, grants, routes, replies, deliveries, danger zone.
- **Edit this room** (`#/connection/<app>/<space-id>`) is a focused editor for
  one row: severities to this room (same move semantics as §4.3 step 4);
  sender — for a webhook identity the CG-92 display rename, avatar card and
  **Replace webhook…**; for `mode: app` the line *"Sent as the Chat Gateway
  app; its name and icon are set in Google Cloud, not here."*; replies are
  app-wide, shown as a line linking to the app's settings. **One Save per
  section** (C10): severities through `PUT /api/apps/<id>`, sender through
  `PUT /api/identities/<name>`. ⚠ For a webhook the display name and avatar
  recorded here **do not change what Chat shows** — those are fixed in the
  webhook's own dialog in Google Chat (`adapters/webhook.py:3`); the copy says
  so, as CG-92 §4.4 does, and only *Replace webhook…* changes the sender Chat
  shows.
- **Disconnect…** removes all of the app's identities in that room from its
  grants and the routes to them, through `POST /admin/api/disconnect` (§5.6,
  C6), after a typed confirm (the app id) that names the severities left
  without a route and, under C9, any stranded dead-man checks. If no other app
  holds an identity being dropped, the dialog offers *also delete the identity*
  (and, for a webhook, its managed secret) as a checkbox, default checked. For
  `mode: app` it adds *"The Chat Gateway app stays in the room; remove it in
  Google Chat if nothing else posts there."*

### 4.5 Test and Verify

- **Test** sends, as that row's identity and on behalf of that app, one text
  message:

  ```
  [familyworkspace] console test — connection check
  Sent from the chat-gateway admin console at 11 Dec 2026 21:04 UTC.
  What to do: nothing. This confirms familyworkspace can post here.
  ```

  The result renders in the row: *Delivered* (`--ok`) or the failure from the
  `DeliveryLog` detail (`--err`). The button is disabled while a test is in
  flight and for 10 s after, and the server refuses a second test for the same
  app and identity inside 10 s (429 with `category`), so a double click posts
  once.
- **Verify** (`mode: app` only) asks Google whether the Chat Gateway app can
  see the room, without posting. Result: *The Chat Gateway app is in
  <room name>* (`--ok`) · *Not in this room — add it in Google Chat* · *Google
  refused: HTTP <status>* (`--err`). Verify also refreshes the discovery cache.

## 5. Server surface

All under `/admin/api`, admin-authenticated as today, each write audited by
**names only** (CG-90 audit rules).

### 5.1 `POST /admin/api/connect`

One atomic connection write (C4). Body (shape is the builder's; content is
fixed): app (existing id, or new id), sender kind (`app` | `webhook`), the
room (`spaces/<id>` for `app`; the webhook URL for `webhook`, from which the
room is derived by `parse_webhook_space`), avatar and display (webhook only),
the severities to route here, the reply settings, `registry_sha256`, and the
CG-90 confirmation fields.

Server behaviour:
- **Identity naming:** `<app>-<room-slug>` where the slug comes from the room's
  discovered name (lowercased, non-alphanumerics to `-`, trimmed) or the space
  id; a numeric suffix on collision. A `mode: app` identity for the same app
  and space that already exists is reused rather than duplicated.
- **Identity reuse across apps:** a second app connecting the same room as the
  Chat Gateway app gets **its own** identity (per-app config, D1); identities
  are never shared by this endpoint.
- **One registry mutation** creating the identity, creating or updating the
  app (grant appended, routes set per the severities chosen — a chosen
  severity's route moves here), and for a new app minting its key into
  `managed.env` in the same `run()` as CG-90's create-app path. Response
  carries the new key for a new app, exactly once, as `POST /api/apps` does.
- **All existing checks apply:** `widening()` → 428; locked-space violations
  → 403; `inbound_locked` app → 403 *file edit*; reply settings validation
  (rule #6, #7). The refusal `category` lets the page show it at the right
  step.

### 5.2 `GET /admin/api/rooms`

Discovery (C2). Calls the new `ChatApiAdapter.list_spaces()` (`spaces.list`,
paginated, filtered to `spaceType = "SPACE"`), cached 60 s in process;
`?refresh=1` bypasses the cache. Returns, per room: `space`, `display_name`,
and joined from the registry: `identities` naming it, `apps` posting there,
`locked_by`. Plus `ok`, `checked_at` (ISO-8601 UTC, the last successful
list), and on failure `error` (the
`ChatApiError` text — gateway-authored, CG-29 rules) with the last good list,
if any, marked stale. Returns `{"available": false, "reason": …}` when there is
no `"app"` adapter. Room names are not secret; they are only ever served
behind `/admin`.

### 5.3 `POST /admin/api/test`

Body: app id, identity name. Checks `registry.identity_for(app, identity)`
(rule #4), the 10 s per-(app, identity) limit, then sends the §4.5 text
synchronously through the identity's adapter and records a `DeliveryLog` row
under that app with a kind the builder names (e.g. `console_test`), so it
appears in the app's *Recent deliveries*. Returns the delivery status and
detail. Audited as `test_sent` with app and identity names.

### 5.4 `POST /admin/api/verify`

Body: identity name (must be `mode: app`). Calls the new
`ChatApiAdapter.get_space(space)` (`spaces.get` as the app). 200 → in room;
403/404 → not in room; anything else → the error. Refreshes the cached
discovery entry. No audit row (read-only).

### 5.5 `state()` and wiring

`build_admin_router` today takes no adapters (`admin.py:358-362`, called at
`service.py:534`). It gains the `adapters` map (for `/test`, `/verify`,
`/rooms` and `adapters_available`) and the `HeartbeatStore`, read-only (for
C9's check counts).

`state()` gains `adapters_available` (`{"app": bool, "webhook": true}`) so the
page can disable the Chat-app path, and per app `heartbeat_checks` (a count).
Everything else the home screen needs is already in `state()` (CG-92 §5) or
comes from `/rooms`.

### 5.6 `POST /admin/api/disconnect`

Body: app id, space, `delete_unheld_identities` (bool), `confirm_app_id`, the
C9 acknowledgement, `registry_sha256`. One registry write: remove every
identity of that app homed in the space from its grants, drop routes to them,
and when asked delete those identities no other app holds, with their managed
secrets, in the same `run()`. Refusals: `inbound_locked` app → 403 *file
edit*; missing typed confirm → 428; stranded dead-man checks without the
acknowledgement → 428 with the check count; a webhook URL set in the process
environment cannot be removed (the existing `managed_name` refusal) → the
identity is kept and the response says so (`kept`). A deleted identity whose
URL lives in the hand-written `.env` is not the gateway's to remove: the
identity goes, and the response names the variable — never its value — in
`orphaned_env` so the operator can remove it by hand. Audited by names.

### 5.7 `/healthz`

**No change.** Discovery and verify are on-demand console reads, not
background loops; a failure is shown where it happens. (Rule #5 concerns
reporting real state; nothing here runs unobserved.) A refusal of `/test` or
`/verify` is a refused *read*, so it moves neither `admin.refused` nor
`admin.last_write_error`, which describe registry writes; `/connect` and
`/disconnect` refusals are refused writes and are counted.

## 6. What is left to the builder

- Exact request/response field names for §5.1–§5.4, and the `DeliveryLog`
  kind string.
- Whether `/connect` composes the existing `create_identity` / `create_app` /
  `update_app` mutate functions or gets its own; it must stay one `run()`.
- The room-slug function's exact character rules, within §5.1.
- CSS for the actor badges, within CG-92's tokens.
- Troubleshooting copy for *It didn't arrive*, one paragraph per path.

## 7. Testing

- **Server, offline, with fakes:** `/connect` for each path (new/existing app ×
  app/webhook sender), identity reuse and per-app separation, route moves,
  428 widening, 403 locked space and locked app, atomicity (a forced failure
  mid-write leaves registry and `managed.env` unchanged), webhook URL absent
  from response, audit and logs; `/rooms` paging, DM filtering, cache and
  refresh, failure with stale list, no-adapter answer; `/test` rule #4 refusal,
  rate limit, `DeliveryLog` row, message text starts `[<app>]`; `/verify`
  200/403/404/other, webhook identity refused; `/connect` refuses
  `already_connected` (C8); `/disconnect` atomicity, unheld-identity deletion
  and its managed secret, typed confirm, `inbound_locked` refusal; C9's 428
  on connect, room edit and disconnect when heartbeat checks would lose their
  `alert` route.
- **No live `mode: app` identity exists yet** in either readable registry, so
  the Chat-app path, Verify and *no longer in this room* are first exercised
  by FamilyWorkspace. Fixtures build `mode: app` identities explicitly.
- **Adapter:** `list_spaces` and `get_space` against a fake transport,
  including non-200 and transport-error branches; no response body in any
  error (CG-23/CG-29 guard test covers the new raise sites).
- **Page:** the existing console test approach (whatever CG-92 used) for the
  home cards' states (§4.2), the step badges and ordering in §4.3, and the
  disabled states.
- **Live, by the operator after deploy:** connect FamilyWorkspace through the
  flow; Verify and Test it; record the first real `spaces.list` / `spaces.get`
  round trip before removing either LIVE-UNVERIFIED flag (hard rule #3).

## 8. Documentation

- `docs/deploy/nas.md` §6, the CG-90 subsection: the connect flow replaces the
  hand steps; the service-account precondition for the Chat-app path.
- `docs/integration-guide.md`: "Connecting a new app" points at the flow.
- `CLAUDE.md` status: one bullet, pointing here.
- `docs/BUILDER_QUEUE.md`: the CG-93 row.
