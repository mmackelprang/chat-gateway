# chat-gateway → aitrader — consumer handoff

**Read the direction first.**
`D:\prj\aitrader\docs\chat-gateway-requirements.md` (2026-07-26) is what aitrader
sent **to** this gateway. **This file is the gateway's answer back**: what is
implemented, how to integrate against it, and what is verified versus merely
tested offline. Where the two disagree, this file describes the code and the
requirements doc describes the ask.

aitrader consumes the gateway strictly as an HTTP service — no code imports in
either direction, as its contract requires. The gateway receives generic
`severity`/`title`/`body` and never learns trading semantics (gateway hard
rule #1).

Curl cookbook: [`../integration-guide.md`](../integration-guide.md). Full
schemas: `GET /docs` (OpenAPI). Optional stdlib-only client:
`src/chat_gateway/client.py` — vendor the single file if you want it; you do not
need it, every endpoint is one `POST` with a bearer header.

---

## 1. What you get

| | |
|---|---|
| **Tier** | **1 only** — both aitrader identities are `mode: webhook`. No Google Cloud project, no service account, no Pub/Sub. See §9 for why that matters. |
| **Outbound** | `POST /v1/notify` (async, deduped, retried), `POST /v1/heartbeat` (dead-man) |
| **Read-back** | `GET /v1/deliveries`, `GET /v1/heartbeat/{source}`, `GET /healthz` |
| **Inbound** | **none, permanently** — `allow_inbound: false`. See §8. |
| **Auth** | `Authorization: Bearer <your app key>`, one key, revocable by rotating one env var |

---

## 2. Endpoints — the actual contracts

Auth on every `/v1/*` call is `Authorization: Bearer <key>`, compared in constant
time (`auth.py:22-38`). Failures: `401` `{"detail": "missing bearer token"}` /
`"empty bearer token"` / `"unknown API key"`.

### `POST /v1/notify` → **202**

Request (`notifications.Notification`; symbol names rather than line numbers,
which went stale here twice):

| Field | Type | Req? | Limit | Notes |
|---|---|---|---|---|
| `severity` | str | **yes** | `alert` \| `warning` \| `info` | anything else → **422** before routing |
| `title` | str | **yes** | 1–200 chars | |
| `route` | str | no | `alert` \| `warning` \| `info` | **since CG-87.** Which of your routes (spaces) delivers it; defaults to `severity`. `severity` still picks the rendering. Anything else → **422**. See §3 |
| `body` | str | no | ≤ 4000 | markdown. On `info` only, `len(title) + len(body)` plus the action and link lines must also be ≤ **3989** — a **422** naming the limit; **see §11** |
| `action` | str | no | ≤ 200 | the "what to do" line. A bold card line on `alert`/`warning`; **since CG-87** a closing `*What to do:* …` line on `info` |
| `link` | object | no | `url` http/https ≤ 2000, `label` 1–60 | **since CG-87.** A button on cards, a `<url\|label>` line on `info`. `url` may not contain whitespace or `\| < >`; `label` may not contain a newline or `\| < >`, nor be only whitespace; neither may contain control or invisible format characters → **422** |
| `dedupe_key` | str | no | ≤ 128 | see §5 |
| `thread_key` | str | no | ≤ 128 | same key → same Chat thread |
| `timestamp` | datetime | no | — | **rendered only on `alert`/`warning`**, as `11 Dec 2026 13:45 UTC` (converted to UTC; naive = UTC). Chat already stamps every post, so most senders leave it out |
| `source` | str | no | — | **accepted and ignored.** The authenticated app is authoritative — the gateway uses your key-derived app id everywhere (routing, dedupe, the delivery log). Keep sending it if your client already does; it changes nothing. |

Unknown extra fields are ignored, not rejected.

Responses:

```jsonc
{"status": "enqueued", "id": 17, "occurrences": 1}   // accepted for delivery
{"status": "deduped",  "occurrences": 4}             // collapsed into the open window
```

Both are **202** — a `deduped` response is a success, not a rejection. `id` is
the delivery-log entry id and is stable across that message's whole lifecycle.

Other failures: **422** on validation; **503** when your registry has no route
for a valid severity, with an actionable detail — `app 'aitrader' has no notify
route for severity 'warning' (add routes: {severity: identity} to the registry)`.

### `POST /v1/heartbeat` → **200**

`{"check_id": str(1-100), "schedule": str, "grace": str, "tz": str = "America/New_York"}`
→ `{"status": "ok", "check_id": "...", "next_deadline": "<iso8601>"}`.
Since 2026-11-20 the request also accepts four **optional** display fields
(`name`, `description`, `why`, `steps`; limits in `docs/integration-guide.md`,
*Optional display fields*). You do not send them and need not: a request
without them is accepted exactly as before, and your messages fall back to the
check id and a generic "What to do" (§7).
Bad `schedule`/`grace`/`tz` → **422** with the parser's own message. Registering
and refreshing are the **same call** — see §7.

**A second 422, new in CG-76:** registering a check id you do **not** already
have, while your app has no `alert` (or `default`) route, is refused —
`cannot register a dead-man check: this app has no route for alert-severity
notifications, so a missed check could never be delivered (...)`. It applies to
a **new** check only. A **refresh** of a check that already exists is your
liveness ping and is always accepted, even if the route disappears afterwards;
refusing those would freeze `last_seen` and manufacture a missed-check alert for
a source that never died. A route removed after registration shows up on
`/healthz` as `heartbeats.alerts_undeliverable` instead — see §7.

⚠ **Same registry fault, two different statuses, deliberately.** No route for
your severity is **503** on `POST /v1/notify` and **422** on
`POST /v1/heartbeat`. 503 says *the gateway cannot serve this right now*; 422
says *this request is wrong and you are the one who can fix it* — and on the
heartbeat route the request really is wrong at the moment it is made, because a
check registered without an alert route is a check that will go missed and tell
nobody. The heartbeat endpoint chose the status that points at the fixer
(CG-76 spec §4.2).

### `GET /v1/heartbeat/{source}` → **200**

```jsonc
{"source": "aitrader", "checks": [
  {"check_id": "daily-trading-run", "schedule": "weekdays", "grace": "2h",
   "tz": "America/New_York", "last_seen": "<iso>", "status": "ok" | "missed",
   "next_deadline": "<iso>", "last_alerted": "<iso>" | null}]}
```

### `DELETE /v1/heartbeat/{source}/{check_id}` → **200**

`{"status": "deleted", "check_id": "..."}`; **404** `no such check '<id>'`.

Both scoped endpoints enforce own-source-only: `{source}` ≠ your authenticated
app id → **403** `a source may only read its own checks` (or `...delete...`),
`service.py:215-216, 227-228`. `POST /v1/heartbeat` needs no such check — the
source is never client-supplied.

### `GET /v1/deliveries?limit=50` → **200**

`limit` defaults to 50 and is clamped to **[1, 200]**. Always scoped to your own
app; there is no way to read another app's log. See §6.

---

## 3. Severity routing — config, not code

Resolution is `routes[severity]`, falling back to `routes["default"]` if you ever
add one (`registry.py:235-246`), then re-checked against your identity allowlist
(hard rule #4). As committed in `config/registry.example.yaml`:

| `severity` | identity | space |
|---|---|---|
| `alert` | **`aitrader-alerts`** | phone-visible, loud |
| `warning` | **`aitrader-reports`** | quiet |
| `info` | **`aitrader-reports`** | quiet |

Both identities are `mode: webhook`. Two failure modes, deliberately different:
an **unknown** severity is a **422** at model validation and never reaches
routing; a **valid** severity with no route is a **503** naming the fix. A route
pointing at an identity you are not granted is rejected at **registry load**, not
at request time.

⚠ **`routes[severity]` is no longer the whole story — one path decouples them
(added 2026-08-31, CG-86).** Every dead-man message is **routed** by your
`alert` route whatever it **renders** as, so a thread root and an all-clear
arrive in `aitrader-alerts` rendered `info`. The table above still describes
`POST /v1/notify` exactly. §7 has the reason and the full consequence, and is
the only home for it — severity picks the destination SPACE, and threading is
per-space.

**Since CG-87 (2026-12-11) you can do the same on `/v1/notify`**, with the
optional `route` field. The table is then read with `route` in place of
`severity`; the rendering still follows `severity`. The case it exists for is a
**quiet all-clear for an alert**: `{"severity": "info", "route": "alert",
"thread_key": "<the alert's thread_key>"}` posts a plain reply into the alert's
own thread in `aitrader-alerts`, without the alert's card. `route` can only name
one of your own routes, so it reaches no space the registry did not already
grant you; naming one you lack is the same **503** as a missing severity route.

⚠ **Dedupe ignores `route` and `severity` (§5).** Give an all-clear its own
`dedupe_key`, or none. If it shares the alert's key inside the window, it is
collapsed into the alert and never posted.

---

## 4. Rendering — what actually lands in the space

One function, `notifications.render`. Emoji are the only "loudness" mechanism —
there is no colour field on a Chat card, so `SEVERITY_EMOJI` is it:
`{"alert": "⚠️🔴", "warning": "🟠", "info": "ℹ️"}`.

**`alert` and `warning` → a text line plus a Cards v2 card.** Identical
structure; only the emoji and the `[SEVERITY]` word differ.

- the message's `text` line: `⚠️🔴 [ALERT] <your title>` (plus the dedupe
  counter, §5). This is what a phone notification shows, and it is the **only**
  place severity and title appear.
- **the card has no header, since CG-87 (owner decision, 2026-12-11).** It used to
  carry `⚠️🔴 ALERT` and `aitrader: <your title>`, repeating the text line above
  it, and the `aitrader:` repeated the `[<app>]` your title leads with.
- widgets, in order and only when non-empty: `body` as a `textParagraph`; `action`
  as a `decoratedText` with `topLabel: "What to do"` and the text **bolded**;
  `link` as a one-button `buttonList` (`openLink`); `timestamp` as an italic
  `11 Dec 2026 13:45 UTC`
- `cardId` is your `dedupe_key`, falling back to the literal `"notification"`
- if `body`, `action`, `link` and `timestamp` are all empty, **no card is sent**:
  the message is the text line alone

`body` and `action` are inserted into card HTML as you send them. Escape `&` and
`<` yourself, as the gateway does in its own dead-man cards.

**`info` → plain text, no card.** In order, one per line and only when non-empty:

```
ℹ️ [INFO] <title>
<body>
*What to do:* <action>
<url|label>
```

All of it goes in the envelope's single 4000-char text field, which is why this
severity alone carries a *combined* limit (§11): title, body and the two extra
lines together.

> **One field is still dropped on `info`: `timestamp`.** Until CG-87 `action` was
> dropped too. It now renders as the closing line above, so you can send `action`
> at every severity.

---

## 5. Dedupe — one message per window, count on the *next* one

`notifications.Deduper`.

- **Key** is `(authenticated app id, dedupe_key)`. **Severity, title and
  `thread_key` are not part of it** — two different alerts sharing one
  `dedupe_key` collapse into one. Choose keys per *condition*, not per message.
- **Window** default **3600s (1h)**, `DEFAULT_DEDUPE_WINDOW_S`. It is a
  **constructor argument with no env var and no registry key** — changing it
  today means a code change or an injected `Deduper`.
- **No `dedupe_key` → always delivered**, never counted, never suppressed.
- The window is **fixed from the last delivery, not sliding**: a suppressed
  message does not push the window out. Fire the same HALT every minute forever
  and you get one message per hour, not silence.

| Event | Delivered? | Logged as |
|---|---|---|
| first occurrence | yes | `enqueued` → … → `delivered` |
| within the window | **no** | `deduped`, detail `occurrence N within window` |
| first one after the window | yes, carrying the count | `enqueued` → … → `delivered` |

The collapsed count rides on the **next delivered** message as
`(×N since last notice)` — at the end of the title line (there is no card header
since CG-87). It is not
back-patched onto the first message, because one-way webhooks cannot edit an
already-posted message (§11). On an `info` notification long enough that the
counter will not fit, it shortens to `(×N)` or is dropped rather than the
message being truncated — see §11, and read the count off the log below.

Every suppressed occurrence is still **logged**, so `GET /v1/deliveries` accounts
for messages you never saw in Chat. That is acceptance criteria 2 and 4 together.
The endpoint serves the last 200 entries per source; the complete record is the
append-only JSONL under `<CHAT_GATEWAY_STATE_DIR>/deliveries/` (§6).

---

## 6. Delivery — accept fast, retry, account for everything

`POST /v1/notify` returns **202 on enqueue** and never blocks on Chat. A
background dispatcher (`delivery.py`) wakes every 1.0s and owns delivery.

**Backoff is `BACKOFF_S = (0, 30, 120, 600, 3600)`** — first attempt immediate,
then 30s, 2m, 10m, 1h. **Five attempts over ~1h13m**, then terminal `failed`.

| Status | Terminal? | Detail |
|---|---|---|
| `enqueued` | no | — |
| `retrying` | no | `attempt N: <exception>` |
| `deduped` | — | `occurrence N within window` |
| `delivered` | **yes** | `after N attempt(s)` |
| `failed` | **yes** | `gave up after N attempts: <exception>` |

**The delivery log** (`GET /v1/deliveries`) stores exactly seven fields per entry:
`id`, `ts`, `source`, `kind`, `title` (truncated to 200), `status`, `detail`
(truncated to 300). An in-memory ring buffer keeps the **last 200 per source**,
mirrored to append-only JSONL under `<CHAT_GATEWAY_STATE_DIR>/deliveries/`.

**Bodies are never logged on this path, structurally — not by convention.**
`DeliveryLog.record()` has **no body or card parameter at all**
(`delivery.py:78-100`); there is nowhere to put one. The rendered message goes to
the adapter, only `title` goes to the log. The method name is the durable pointer
— that line range has drifted twice.

> **One honest scope note, and it now points the other way.** `/v1/messages` —
> which your key can call but your contract does not use — logs `text[:80]` as a
> delivery-log title, and that log is **permanent**. `/v1/notify`, the endpoint
> your contract is built on, writes **more** and keeps it for **less**: since
> 2026-07-31 the durable queue journals the whole rendered message — `text` and
> `cards` — to `<CHAT_GATEWAY_STATE_DIR>/queue/delivery.jsonl`, file mode `0600`.
>
> **How long: only while the alert is undelivered.** Normally well under a
> second. Up to ~73 minutes if it is working through the retry ladder, and up to
> 24 hours if the gateway is down (past that it is closed as `expired` rather
> than sent). The journal is erased the moment the outbound queue drains.
> **One caveat, stated rather than buried:** a single stuck job anywhere on the
> gateway holds that drain open, so a delivered body of yours can persist until
> the stuck job terminates — bounded by the same ~73 minutes, or 24 hours across
> downtime.
>
> **No credential is written.** The journal stores the identity **name** and
> re-resolves it through the registry at boot, so no webhook URL and no API key
> reaches it (hard rule #2).
>
> ⚠ **This replaces a sentence that promised the opposite.** Until 2026-07-31
> this note read *"if you never call `/v1/messages`, no body text of yours is
> ever written anywhere."* That became false when the queue was made durable.
> The decision to keep the durability and rewrite the promise — rather than stop
> journalling your bodies and lose replay for the one tenant with no fallback
> channel — is recorded in
> [ADR-0002](../architecture/decisions/2026-07-31-journalled-message-bodies.md).

**The queue is durable — a restart no longer drops undelivered jobs.** Undelivered
work is journalled and **replayed at boot with its attempt count preserved**, so a
crash does not reset the backoff ladder. Three consequences are yours to plan for:
a job older than 24h at boot is closed **`expired`** rather than posted (a
three-day-old alert delivered now actively misleads); a job whose identity the
registry no longer grants is closed **`unroutable`** rather than sent on a stale
permission (hard rule #4); and a job killed **mid-flight** — after the send
returned, before the close landed — is replayed and may therefore be **delivered
twice**. Chat gives the gateway no idempotency key, and losing an alert was judged
the worse failure. The full replay rule has one home and this is not it:
`delivery.py`'s module docstring. Keep your local fallback log; the contract
already assumes you do.

---

## 7. Dead-man monitor — the critical one

Lives on the gateway (always-on side), exactly as the contract requires; your
host may sleep. `heartbeat.py`.

**`schedule` — the complete grammar.** Input is stripped and lowercased.

| Value | Period |
|---|---|
| `daily` | 24h |
| `weekdays` | 24h, with the weekend roll below |
| `every:<N><s\|m\|h\|d>` | N × unit |

Anything else → `bad schedule '<x>' (use weekdays | daily | every:<N><s|m|h|d>)`.

**`grace` is required — there is no default.** Format `^\d+[smhd]$`: digits, one
unit suffix. It is stripped but **not** lowercased, so `2h` works and **`2H`
fails** with `bad duration '2H' (use e.g. 90s, 30m, 2h, 1d)`.

**The weekend roll** (~~`heartbeat.py:75-85`~~ **`heartbeat.py::Check.next_due`,
its `while local.weekday() >= 5` roll — re-pointed 2026-08-31, CG-86**), which
is the no-false-alarm
guarantee: the due date is computed, converted into `tz`, and then
`while local.weekday() >= 5: local += 1 day` — Saturday and Sunday both roll
forward to Monday, in **your** timezone, default **`America/New_York`**. The
deadline is `next_due + grace`.

~~**Repeat** is daily (`DEFAULT_REPEAT_S = 86400`) until you refresh or
delete.~~ ⚠ **CORRECTED 2026-08-31 (CG-86): THE REPEAT ESCALATES.** It is
**1d, then 2d, then 4d, then weekly** (`repeat_after`, ceiling
`MAX_REPEAT_S = 604800`) until you refresh or delete. `DEFAULT_REPEAT_S` is
now the FIRST interval, not a flat one. **Nothing is suppressed** — the
reminder keeps arriving, and each one carries a fresh elapsed delta in its
title, so no two are the same message. The cause: a check that had not changed
state in seven days produced four consecutive days of byte-identical top-level
alerts.

⚠ **The FIRST transition into `missed` is unchanged and still alerts on the
very next scan.** No backoff, ceiling or alert count can delay it — CG-86
changed the cadence of REMINDERS and nothing else.

⚠ **This used to add "and the repeats collapse through the same deduper
(`dedupe_key: "hb:<check_id>"`)". CG-76 removed that key.** What it buys you:
**two outages now produce two alerts.** If you die, recover, refresh, and die
again inside the hour, the second outage is reported — under the old key it was
collapsed into the first one's alert. Nothing else changes for you; `alert_due()`
is this path's dedupe and still caps you at ~~one alert per check per 24h~~
**one alert per check per `repeat_after(alert_count)`, which is 24h at its
shortest and only ever longer**. The
measurement and the reasoning have one home, CG-76's spec §2.4.

**Every message about one check now shares one Chat thread** (CG-86 D1): the
key is `hb:<source>:<check_id>`, derived from the check's identity and from
nothing that moves. Four messages can appear in it — a thread root, the first
alert, its reminders, and an all-clear.

⚠ **ALL FOUR TAKE YOUR `alert` ROUTE, whatever they render as** (CG-86 D2).
Severity picks the destination SPACE as well as the loudness, and your `alert`
and `info` routes are two different identities; threading is per-space, so a
quiet message routed by its render severity would land in `aitrader-reports`
where nobody watching the alert in `aitrader-alerts` would ever see it.
**Expect thread roots and all-clears in your ALERT space, rendered `info`.**

~~```
title: heartbeat missed: daily-trading-run
body:  No refresh since <iso> (schedule weekdays, grace 2h).
       Repeats daily until refreshed or deleted.
```~~

⚠ **The wire shape above is SUPERSEDED as of 2026-08-31 (CG-86)**, and it is
struck rather than deleted because it is what you received until that date.
Titles now lead with your app id, carry the elapsed delta, and contain **no
severity word or emoji** — the gateway's own `severity_prefix()` supplies that,
and a title repeating it renders it twice.

⚠ **The wording changed again on 2026-11-20** (plain-English messages, an owner
request). Threading, routing, severities and cadence are unchanged; only the
text moved. Bodies now say what is wrong first, in your check's own `tz`
(named once, `New York`), then what to do, and end with one `Details:` line
holding the check id, schedule, grace and the UTC stamp. You send no display
fields, so your messages use the check id and the generic "What to do":

```
# posted once per check, at its first alert — rendered info, routed alert
title: [aitrader] 🧵 daily-trading-run — check-in watch
body:  The check daily-trading-run should check in on weekdays. If it is more
       than 2h late, an alert follows in this thread.
       Closes when: it checks in again, or this check is deleted.
       Action: none — this message opens the thread.
       Details: check daily-trading-run, weekdays, grace 2h, tz America/New_York,
       thread hb:aitrader:daily-trading-run.

# the first miss — rendered alert, routed alert
title: [aitrader] daily-trading-run didn't check in — 1d03h overdue
body:  The check daily-trading-run last checked in Thu 19 Nov 15:21 (New York).
       It should have checked in again by Fri 20 Nov 17:21.

       What to do:
       1. Look at the job's log on the machine that runs it.
       2. If the job is retired, delete this check.

       Next reminder: Sat 18:26 if still missing.
       Details: check daily-trading-run, weekdays, grace 2h, 2026-11-20T23:26:35Z.

# a reminder — same, with "still missing", a fresh delta, and "reminder N"
# on the Details line
title: [aitrader] daily-trading-run didn't check in — still missing, 2d03h

# the all-clear — rendered info, routed alert, same thread (CG-86 D6)
title: [aitrader] daily-trading-run — back to normal after 1d03h
body:  The check daily-trading-run checked in again at Fri 20 Nov 18:26
       (New York). It is back to normal after 1d03h without a check-in.

       Action: none — this closes the alert above.
       Details: check daily-trading-run, weekdays, grace 2h, 2026-11-20T23:26:35Z.
```

The overdue figure in the first title is the time since your last check-in,
not the time past the deadline.

⚠ **THE ALL-CLEAR IS NEW, AND IT FIRES ON THE `missed` → `ok` TRANSITION
ONLY.** Before CG-86 a recovery delivered **nothing at all** — `refresh()`
silently reset `status`. A refresh of a check that was already `ok` still
delivers nothing, which matters to you because registering and refreshing are
the same call and you ping on schedule: a condition one word wider than this
would post to Chat on every ping. Pinned by a test that asserts **zero** sends
across repeated healthy refreshes.

⚠ **Nothing in the all-clear can fail your ping.** It is composed and emitted
inside a guard; a failure is recorded in your delivery log as `failed` with
`recovery notice not sent: <ExceptionType>` and swallowed. Refreshing *is* the
liveness signal, and a 5xx here would freeze `last_seen` and manufacture the
fabricated outage §7 already warns about below.

**Refresh semantics worth knowing:** `POST /v1/heartbeat` builds a **brand-new
check** each call. So a refresh clears `status` back to `ok` and resets
`last_alerted`, **and** lets you change `schedule`, `grace` or `tz` in place —
there is no separate update call. Validation runs before any mutation, so a bad
refresh leaves the existing check untouched.

⚠ **"Brand-new" is no longer literally true, and taking it literally now gives
you the wrong answer — corrected 2026-08-31 (CG-86).** Two fields cross the
refresh, and they cross it in opposite directions:

| field | across a refresh | why |
|---|---|---|
| `thread_started` | **carried over** | the thread's durable subject is the CHECK, not the outage. Reset, it would re-open a Chat thread on **every ping** |
| `alert_count` | **reset to 0** | a recovery ends the outage, so the next one starts its backoff ladder at 1d |

Everything else really is rebuilt. A reader applying "brand-new" to the whole
object concludes that a refresh re-opens your thread; it does not.

**Registration now fails fast if we could never alert you — registration, not
refresh.** The **first** `POST /v1/heartbeat` for a given `check_id` resolves
your `alert` route before storing the check and returns **422** if there isn't
one. A dead-man check whose alert could never be routed is a check that goes
missed and tells nobody, which is the one failure this feature exists to prevent
(CG-76).

⚠ **Your periodic pings are never refused by that check.** Because registering
and refreshing are the same call, applying the refusal to every call would mean
a route removed from your registry block turns your healthy on-schedule pings
into 422s — `last_seen` stops advancing, the check goes missed, and you get a
missed-check alert for a run that never failed. So an existing check's refresh
is always accepted. If your alert route is removed after registration, the
gateway degrades `/healthz` (`heartbeats.alerts_undeliverable` +
`checks_undeliverable`) and keeps re-attempting, rather than refusing your ping.

**Alerts are at-least-once, not at-most-once.** A check is marked alerted only
after its notification is accepted into the durable queue. If the gateway dies
between sending and recording, you get the alert **twice** rather than not at
all — the same trade the delivery queue's replay already makes, and for the same
reason: a duplicate missed-check alert costs you one redundant notification, a
dropped one costs you the feature. ⚠ **Corrected 2026-08-31 (CG-86)**: this
said *a duplicate "heartbeat missed"*, quoting the wire shape struck as
superseded earlier in this same section, and it understated the cost of a drop
— a dropped alert is silent until the next rung of the backoff, which is 24h at
its shortest and up to a **week** at the ceiling.

**Persistence:** `<CHAT_GATEWAY_STATE_DIR>/heartbeats.json`, written atomically
(temp file + replace). Checks survive a gateway restart.

**US market holidays are deliberately not modeled.** This is a decision, not an
oversight, and your contract pre-agreed the remedy: **widen `grace`**. A holiday
Monday means the Friday run's next weekday due-date lands on a closed market —
`grace: "74h"` covers it. Modeling an exchange calendar would put domain
knowledge in the gateway, which hard rule #1 forbids.

**If your alert route is missing when a check fires**, the monitor does not
crash: it records the alert in the delivery log as `failed` with
`no route: <detail>`.

---

## 8. No inbound path — the guarantee, restated on its real basis

> **⚠ Corrected 2026-07-30 (CG-27). The previous version of this section was
> wrong, and it is worth saying exactly how.** It claimed *"the gateway design
> has NO callback/webhook-to-consumer mechanism at all — inbound (where enabled
> for other apps) is passive polling only."* **That has been false since
> 2026-07-24**, when a per-tenant `callback_url` push path landed for another
> tenant. Hard rule #6 names **two** inbound opt-in paths, not one.
>
> **aitrader's guarantee never changed** — but the old sentence grounded a
> correct conclusion in a false premise, which is worse than it looks: a reader
> who discovered the callback path existed would reasonably conclude the
> guarantee was wrong too. It is not. It rests on something stronger.

**The real basis: the mechanism exists, and this app is locked out of every part
of it — at load time, at the door, and at dispatch.** That is a stronger claim
than "no such mechanism exists", because it survives the gateway growing more
inbound features. It is enforced in code, not merely omitted:

> ⚠⚠ **AMENDED 2026-08-31 (CG-88), AND THE AMENDMENT IS TO THE BASIS RATHER
> THAN TO THE GUARANTEE.** Every enforcement point below reads
> `app.allow_inbound`, and until this date **that field defaulted to `True`** —
> so all four rested on one `allow_inbound: false` line being present in
> `config/registry.yaml`. That file has **three copies and only one of them is
> in git** (`pmtrader-registration-handoff.md` §6), and `docs/deploy/nas.md`'s
> install step overwrites the box's copy with a checkout's. **Dropped,
> reformatted away, or missing from a copy, the line's absence INVERTED this
> guarantee in silence** — nothing logged it, nothing counted it, and
> `/healthz` read `ok`.
>
> **The default is now DENY.** Absence is refusal, so the table below no longer
> depends on a line surviving three files; it depends on the loader. The line
> stays written, and `registry.example.yaml` says why at the site: the default
> makes silence safe, it does not make silence good.
>
> ⚠ **A second inversion in the same field is closed with it.** `bool("false")`
> is `True`, so `allow_inbound: "false"` — a *quoted* boolean, which is exactly
> what a YAML formatter or a templating pass produces without being asked —
> read as **true** under the old loader: the entry granted precisely what it
> appeared to refuse. A non-boolean value there is now a load-time
> `RegistryError` naming the app.
>
> ⚠ **What did NOT change, stated because this is the tempting inference:** no
> enforcement point below moved, no new one was added, and this app's live
> entry is untouched. **The guarantee is exactly as strong as it was; what
> changed is what it rests on.** Nor is the fix retroactive to a *running*
> gateway — the default is applied at load, so it reaches a deployment when its
> process next starts, which for the NAS is its next redeploy.
>
> ⚠ **And one thing this cannot reach: the NAS registry copy still cannot be
> read from here.** The default protects an entry that says nothing; it cannot
> tell you what the box's file actually says. ⚠ **ONE copy, not two — corrected
> in pre-merge review.** The dev-box `config/registry.yaml` is gitignored, so it
> is absent from a fresh clone, but it is readable on the dev machine and it was
> read; only the NAS file is unknown, **and it has provably diverged** — it
> gained `agent-mcp` in place on 2026-08-11 and the dev copy has no such block.
> Diff the copies before installing either — `/healthz` publishes
> `registry.inbound_defaulted`, which names every app whose posture came from
> the loader rather than from the file, and is empty when every entry states
> its own.
>
> ⚠⚠ **BUT `/healthz` ANSWERS FOR THE REGISTRY THE PROCESS LOADED AT BOOT, NOT
> FOR THE FILE ON DISK** — named in pre-merge review, because the sentence above
> invites exactly the wrong use. An operator who edits the NAS file and then
> reads `/healthz` **without restarting** is reassured by a stale answer. Only
> `python3 -m chat_gateway check` re-reads the file.

| # | Path | Enforcement | Where |
|---|---|---|---|
| 0 | **Saying nothing** | `allow_inbound` **defaults to `false`** — an app whose entry omits the key gets no inbound path, and one that writes a non-boolean is refused at load. This is why points 1–4 do not depend on a YAML line surviving three copies of one file | `registry.py:160-192` (the field, with its reasoning) and `:374-439` (the loader) |
| 1 | **Passive polling** | `GET /v1/inbox` → **403** `inbound is disabled for this app (no-inbound-control contract — gateway hard rule #6)` | `service.py:640-645` |
| 2 | **`callback_url` push** | Setting `callback_url` on this app is a **registry validation error at process start** — the gateway refuses to boot: `app 'aitrader': callback_url requires allow_inbound: true — an opted-out tenant gets NO inbound path (hard rule #6)` | `registry.py:400-428` — the guard at `:400`, the quoted message at `:426-428` |
| 3 | **Event dispatch** | An opted-out app is skipped before anything is written: nothing to the inbox, nothing forwarded, nothing to the audit trail | `adapters/pubsub.py:697-709` |
| 4 | **Card convention** | `GET /v1/identities` returns `interaction: {"enabled": false, "reason": "inbound is disabled for this app (hard rule #6) — card interactions from it are never routed anywhere"}` — this app is never even handed a routing target | `service.py:244-247` |

Point 2 is the one that makes this a *contract* rather than a setting: the
gateway **will not start** in a configuration that gives aitrader an inbound
path. There is no runtime state in which a misconfiguration quietly opens one.

Point 0 is the one that makes it survive an **edit**, which is a different
hazard: point 2 catches a `callback_url` added beside an opted-out flag, and it
was never able to catch the flag itself going missing.

> ⚠⚠ **THREE OF THE FOUR `Where` CITATIONS IN THE TABLE ABOVE POINTED AT
> UNRELATED CODE, and they were repaired opportunistically on 2026-08-31 by
> CG-88. ⚠ THIS IS NOT A NEW FINDING AND MUST NOT BE READ AS ONE.** CG-69
> measured it on **2026-08-03** and its queue row has carried the number ever
> since: *"8 of the 14 code citations in the live contracts point at the wrong
> code, three of them in `aitrader.md`'s hard-rule-#6 enforcement table"*. These
> are those three. CG-88 was editing this table anyway and fixed them in
> passing; **it did not find them.**
>
> What they were: row 1 (`/v1/inbox` → 403) cited `service.py:242-247`, which is
> row 4's card-convention block; row 4 cited `service.py:85-88`, a comment about
> a **poll timeout**; row 3 cited `adapters/pubsub.py:648-660`, which is
> `normalize_event`'s try/except. **A reader auditing this guarantee by
> following its citations landed on unrelated code three times out of four.**
> Re-measured against the code before repair.
>
> ⚠⚠ **AND THIS PR BROKE A FOURTH ONE OF ITS OWN, IN THE PASS THAT REPAIRED
> THE OTHER THREE — found in pre-merge review, 2026-08-31.** Row 2's citation
> was re-pointed to `registry.py:396-400`, which held the `if` and the first
> lines of a comment and **none of the message the row quotes**. ⚠ **THOSE TWO
> NUMBERS ARE A RECORD OF A PAST ERROR, NOT A POINTER — do not "repair" them.**
> They name where the broken citation pointed on the day it was broken; the
> file has moved since, and re-pointing them would destroy the evidence of what
> went wrong. Row 2 above is the live citation. The cause is
> exact and is the finding: the checking script pinned that span's END by
> **offset** (`start + 4`) instead of by content, so when a comment block was
> inserted between the guard and its `raise`, the checker went on agreeing.
> **A citation checker that resolves one end by content and the other by
> arithmetic verifies half a citation.** Repaired here, and the script now
> resolves both ends by content.
>
> ⚠⚠ **CG-69 IS NOT DISCHARGED BY THIS.** It is a process control over all
> fourteen; three being fixed by a passer-by is precisely the ad-hoc repair the
> row exists because of, and its own design already measured that
> **name-anchored citations are 0 of 8 wrong** where line-anchored ones rot.
> The `registry.py` citations in this repo are now re-resolved by content in a
> script CG-88 used; **the `service.py` and `pubsub.py` ones have no such check
> and can go stale again the next time either file is edited.**

Widening this requires explicit user sign-off naming hard rule #6. Your own
contract's reasoning — a two-way path is a security hole in a system placing
real-money trades; the brakes release only at the machine — is recorded in the
committed registry beside the flag, so nobody removes it thinking it was a
default. ⚠ **That sentence was written against the old loader and is kept
because it aged into being literally true**: removing the flag no longer opens
anything, so the reasoning beside it is now protecting a statement of intent
rather than the guarantee itself.

### What `/healthz` now shows, and what it does not (CG-12, shipped 2026-07-30)

`/healthz` gained two **bare integers** under `subscriber`:
`suppressed_opt_out` and `suppressed_not_authorized`. They exist because a space
whose registered owners **all** opted out used to discard events with *zero*
trace anywhere — hard rule #6 satisfied, hard rule #5 (honest health) not.

Read carefully, because two things about them are easy to get wrong:

1. **They count candidate apps that DECLINED an event — not events that went
   nowhere.** The decision is made per candidate app, so `suppressed_opt_out`
   increments for an opted-out owner **even when a co-owner of the same space
   received that same event**. It is not a lost-event counter;
   `subscriber.events_seen` is the event count.
2. **They store nothing attributable — no app id, no space, no sender, no
   content, no timestamp — because `/healthz` is unauthenticated.** A
   metadata-only record and a full audit record were both considered and
   **rejected**. Neither counter is an input to `status`; suppression never makes
   the gateway report `degraded`, because a guarantee working is not a fault.

**What this means for aitrader specifically, stated precisely rather than
reassuringly.** A "candidate" is an app owning an identity **homed in the event's
space** (`registry.apps_for_space`, `registry.py:248-259`), and an identity with
an empty `space` is homed nowhere.

⚠ **CORRECTED 2026-07-30, and the correction matters more than the original
claim.** This section first said *"both aitrader identities ship with
`space: ""` … so aitrader cannot increment either counter at all"*, and derived
the guarantee from that. **The premise is true only of the committed template.**
`config/registry.example.yaml` ships `space: ""`; the live `config/registry.yaml`
(gitignored) homes **both** aitrader identities:

| Registry | `apps_for_space("spaces/…")` for either aitrader space | Effect |
|---|---|---|
| `registry.example.yaml` (committed) | `[]` | never nominated |
| `registry.yaml` (**live**) | `['aitrader']`, `allow_inbound: false` | **increments `suppressed_opt_out`** — present tense as of 2026-07-31; see below |

Verified by running the real `apps_for_space` against both files, not by reading
them, and **re-run 2026-07-31 with the same result**. This is the second time in
one day a claim about this project was derived from the committed example while
the live registry said otherwise — check which file you are looking at.

**What used to hold, and why that reason has expired — updated 2026-07-31.**
Until 2026-07-31 no inbound event had ever named aitrader as a candidate, and the
stated reason was **not** the registry: the tier-2 Chat app was not in aitrader's
spaces, so no Pub/Sub event originated from them. The half of that reasoning
about *outbound* still stands and always will — those identities are
`mode: webhook`, and a webhook is one-way: it needs no app membership to deliver,
and produces no inbound events of its own.

⚠ **The other half is now false.** Per a **user statement dated 2026-07-31**
about the Google Chat console — not something this repository can prove, and not
something it has measured — the app that was in the JobHunt space only, then
named **"Agent Comms"**, is **deprecated** (it was workspace-specific). It is
replaced by an app named **"Chat Gateway"**, which participates in **four**
spaces — **both aitrader spaces among them**. No source file, no registry entry
and no test records which spaces an app has been added to, so treat this as a
console snapshot that goes stale the moment somebody changes it: re-check the
console, not this line.

So the safeguard was **one step away, not two.** The original text said this
changes only if an operator both fills in a `space:` *and* adds the Chat app to
that space. In the live registry the `space:` is **already filled** — adding the
Chat app to an aitrader space would be sufficient on its own, and it is a console
action that leaves no trace in version control.

**That prediction fired.** The paragraph above is kept in the words it was
written in, before the fact, because it named the trigger correctly and the
trigger was then pulled. A warning deleted the moment it comes true teaches a
reader to skim the next one.

**So, live as of 2026-07-31:** each event in either aitrader space adds 1 to
`suppressed_opt_out` — a bare volume integer, pooled with any other opted-out
tenant, on an unauthenticated endpoint. Still no attribution, still nothing
persisted, and marginal next to `events_seen`, which already publishes total
inbound volume on the same endpoint.

**What has NOT changed — in the same breath, because this is the half that
matters most to you.** `allow_inbound: false` is doing precisely its job. The
`continue` in `dispatch()` fires **before** any `inbox.put`, so **nothing crosses
to aitrader**: no inbox entry, no callback, no `_unrouted` audit record, nothing
written to disk anywhere. Gateway hard rule #6 holds absolutely, and all four
enforcement points in the table at the top of this section are unaffected. What
changed is that **a bare counter moves on an unauthenticated endpoint** — a
volume signal, not a data path.

**And that exposure is not being silently accepted.** It re-priced the `/healthz`
exposure question for the production-readiness arc: no longer app-id enumeration,
but another tenant's live traffic volume and timing, on the one system whose whole
contract is that it takes no inbound path. ~~The user's decision (**D2**, [arc spec
§7](../superpowers/specs/2026-07-31-production-readiness-arc-design.md)) is that
the drafted homelab tailnet ACL lands **before** this gateway is deployed, so
`/healthz` is fenced from the first minute rather than afterwards.~~

⚠ **CORRECTED 2026-08-05 (CG-79) — and this is the correction in this document
that matters most, because the struck sentence told you your exposure was
controlled by a mechanism that does not exist.** D2's tailnet ACL was
**deferred** by the user on 2026-08-03 — still wanted, no longer gating — and the
gateway **deployed on 2026-08-05 without it**. The live tailnet policy is still
the default allow-all; the drafted ACL exists only on an unmerged local branch in
the homelab repo.

**What actually fences `/healthz` today is a different and narrower mechanism,
decided the same day D2 was deferred:** the deployed instance **binds its
published port to the LAN address, not `0.0.0.0`**, so a tailnet peer cannot
reach it whatever any ACL says. That is a property of the socket rather than of a
policy, which is stronger where it applies — and it applies to **less**.

**Named residual, because a fence with an unstated gap is worse than none — and
the gap is now bigger than the one this paragraph originally named:**
- the old residual stands: **that ACL governed the tailnet, not the LAN**;
- **`/healthz` is unauthenticated and reachable by anyone on the home LAN.** No
  ACL was ever going to change that, and the bind does not either;
- ⚠ **the bind's fence lapses if a tailnet subnet route to that LAN is ever
  advertised** — at which point the ACL, not the bind, is the boundary again, and
  it is not applied. The homelab's own drafted policy anticipates exactly this.

Both decisions, their reasoning and the accepted residual have **one home** —
`docs/BUILDER_QUEUE.md` § CG-55, *"Two user decisions, 2026-08-03"*. Read them
there; they are deliberately not restated in full here.

⚠ **One further change to what this endpoint discloses, in your favour:** since
CG-61's live-registry edit landed (2026-08-03), **two** tenants are
`allow_inbound: false`, so `suppressed_opt_out` now **pools** their traffic and no
longer decomposes to you by inference. **Partial, not complete** — it narrows
attributability and authenticates nothing.

Recorded because "nothing about aitrader is observable" should be true for a
**stated and correct** reason, not by assumption — the first stated reason was
wrong, and the second has now expired. The claim that survived both, and the one
your contract actually rests on, is the narrow one — **and it has now survived a
third correction, which is why it is stated with its scope rather than as an
absolute:**

**No inbound event from an Ai Trader space ever crosses to a consumer or is
persisted *as aitrader's*, in any configuration.** `dispatch` hits `continue`
before any `inbox.put`, so there is no inbox record, no callback, and no per-app
audit line under your app id. Hard rule #6 is what makes that structural rather
than careful.

**Two named exceptions, because a fourth correction is not worth the tidier
sentence:**

1. **Your outbound bodies.** Since 2026-07-31 the durable queue journals the
   whole rendered message of every `/v1/notify` — see §6, which states the
   contents, the mode and the window. That is your traffic and it is on disk,
   briefly. The old wording said *"nothing … anywhere, in any configuration"* and
   that word was already false the moment the queue became durable.
2. **An event the gateway cannot parse at all.** It has no attributable space, so
   it cannot be authorized against anything and cannot be attributed to you — it
   is audited under the gateway's own `_unrouted` bucket with its `raw` intact.
   That is not attributed to aitrader and by construction cannot be; it is named
   here only because the previous sentence's *"in any configuration"* invited a
   literal reading that this path defeats. It predates the durable queue by
   months.

---

## 9. Tier 1 is the floor under your alerting — empirically, not by design intent

A Google Chat webhook URL is issued **by the space**, not by a Cloud project.
That was always the design claim; on **2026-07-30 it became an observation**: all
four webhook identities — `aitrader-alerts` among them — returned `delivered`
through the real `WebhookAdapter` **immediately after the tier-2 Cloud project
was deleted**.

**So no tier-2 change can take this consumer's alerting down.** Not a project
migration, not a deleted project, not a revoked service-account key, not Pub/Sub
quota exhaustion — aitrader's path touches none of them.

This matters more for aitrader than for any other consumer, and for a specific
reason: **it is the one tenant with no inbound path to fall back on** (§8). There
is no "tap to acknowledge", no reply channel, no second route by which a missed
alert could surface. The outbound webhook is the entire channel, so its
independence from the rest of the system *is* the reliability argument.

Practical consequence for your runbook: if `/healthz` reports `degraded` for a
tier-2 reason (`subscriber.*`), **your alerting is unaffected**. The two fields
that actually gate your **readiness** are still
`registry.identities["aitrader-alerts"].env_resolved` and
`registry.apps["aitrader"].key_configured`.

⚠ **But `degraded` is no longer only a tier-2 word, and this paragraph used to
train you to ignore exactly the counters that concern you.** Since the queues
became durable, **six** fields can degrade `/healthz` on the delivery side,
across **five** `reasons` lines — `expired_at_boot` and `unroutable_at_boot`
share one. **Four of the six can be about an aitrader alert:**

| Field | What it means for you |
|---|---|
| `delivery.expired_at_boot` | a queued alert was **older than 24h at boot and was NOT posted** |
| `delivery.unroutable_at_boot` | a queued alert was **dropped** because the registry no longer grants its identity |
| `delivery.journal_skipped_lines` | a torn or corrupt journal line — **at least one queued item was lost** |
| `delivery.journal_write_errors` | the queues are running but **no longer durable**: a restart will lose or double-send affected entries |

Each of those means an alert of yours was dropped, or will be sent twice. The
delivery log names which one by id — that is where to look, not here.

**The other two cannot be yours, and the reason is structural rather than
reassuring:** `inbox.unrevivable_at_boot` and `inbox.quarantine_write_errors` are
**inbound** fields, and you never reach the inbox at all (§8, hard rule #6). If
they are non-zero, they belong to a two-way tenant. Chasing them is wasted
runbook time.

---

## 10. Verification status — what has actually met Google

The webhook **send** path is live-verified: text and Cards v2 delivered and
confirmed rendering (2026-07-29, re-confirmed 2026-07-30 — see §9). That is the
success path your alerts travel.

**For the complete and current list of what is still unexercised against Google,
read the verification ledger in [`../../CLAUDE.md`](../../CLAUDE.md)
("Verification ledger").** It is deliberately **not** summarized here. That file
records that every attempt to restate it in this repo has drifted within two PRs
— including one summary that was wrong twice in the same way — so this doc links
it instead of copying it. Read it there; it is the single authoritative list.

Everything in §§2–7 is pinned by deterministic offline tests in
`tests/test_notify_heartbeat.py`, whose docstring is *"The aitrader contract's
acceptance criteria, as deterministic tests"* — including your acceptance
criteria 2 (dedupe 10×→1), 3 (weekday dead-man, weekend silence, ~~daily
repeat~~ **escalating repeat — CG-86, 2026-08-31**)
and 4 (full delivery-log accounting). Criterion 1's remaining half is a **human
observation** — *curl → loud card visible in the alert space within seconds* — a
judgement about rendering and latency, not a code seam. Run it as your first
smoke test.

---

## 11. Sharp edges and accepted limitations

**Sharp edges — behaviours that will surprise you:**

- **`info` has a combined length limit that `alert` does not.** On the `info`
  path the title and body are concatenated into one 4000-char text field, so
  **`len(title) + len(body)` must be ≤ 3989** — even though `body` alone
  validates at 4000. **Since CG-87 the `action` and `link` lines count too**,
  each with its newline: `len("\n*What to do:* " + action)` and
  `len("\n<" + url + "|" + label + ">")` are added to the left-hand side. Over that, the request is a **422** naming both the limit
  and the size you sent; `body`'s own 4000 limit and `title`'s own 200 are
  unchanged and still reported separately. `alert` and `warning` are unaffected
  (their body becomes a card widget, so only the short fallback line goes
  through the text field) — a title-200 + body-4000 payload is accepted on
  those two and rejected on `info`.

  The 3989 is not a number to hardcode: it is `4000` minus the rendered prefix
  `"ℹ️ [INFO] "` (10 characters — the emoji is two code points) minus the
  newline. The gateway derives it from the same construction the renderer uses,
  so relabelling a severity moves it. Read it off the 422 rather than computing
  it yourself.

  Measured at the endpoint, before and after **CG-30** (2026-07-30):

  | severity | `len(title) + len(body)` | before | after |
  |---|---|---|---|
  | `info` | 3989 | 202 | 202 |
  | `info` | 3990 | **500** | **422** |
  | `alert` | 4200 | 202 | 202 |
  | `warning` | 4200 | 202 | 202 |

  **What changed is the status code, not the limit.** Before CG-30 the overflow
  raised inside the renderer, after validation had already passed, and surfaced
  as an uncaught **500**. Nothing that was accepted before is rejected now. If
  your weekly report can run long, either keep it on `warning` (a card, no
  combined limit) or split it — but you no longer have to guess, because the
  rejection tells you the limit and your size.

- **A very long deduped `info` message may show a shortened counter, or none at
  all** (CG-32, 2026-07-30 — this step used to be a **500**). A deduped
  re-delivery has the gateway's `" (×N since last notice)"` appended by the
  renderer, and on an `info` payload near the 3989 bound there is nowhere to put
  it: the message is already exactly as long as the field allows. The renderer
  now degrades **its own** counter rather than overflowing — full form, then
  `" (×N)"`, then nothing — so this sequence is 202 throughout where its last
  step used to raise inside the renderer and surface as an uncaught 500:

  | step (combined 3989, with a `dedupe_key`) | before | after |
  |---|---|---|
  | first delivery | 202 | 202 |
  | repeats within the window (suppressed, counted) | 202 | 202 |
  | after the window reopens, `occurrences=3` | **500** | **202** |

  **Your content is never what gets shortened.** The counter is the gateway's
  own accounting of its own dedupe window — transport decoration, not your
  schema (hard rule #1) — so it is what yields; your title and body are
  delivered byte-for-byte. The "leave ~40 characters of slack under 3989"
  workaround this section used to recommend is **no longer needed**, and 3989 is
  **unchanged**: nothing accepted before is rejected now.

  **The count is not lost when the counter is dropped — it is in the log.**
  Every suppressed occurrence is recorded as `deduped` / `occurrence N within
  window` (§5). `GET /v1/deliveries` serves the last 200 per source (`limit`
  defaults to 50); the complete record is the append-only JSONL under
  `<CHAT_GATEWAY_STATE_DIR>/deliveries/`. Measured 250 suppressions deep: the
  ordinal a dropped counter would have shown is the **highest**, hence the
  newest entry, hence the last thing the ring buffer evicts.
- **`action` and `timestamp` are dropped on `info`** (§4).
- **`grace` is case-sensitive** — `2H` is a 422 (§7).
- **`dedupe_key` ignores severity** — an `info` and an `alert` sharing a key
  collapse into one (§5).
- **`source` in your payload is ignored** (§2).

**Accepted limitations, agreed in the contract:**

- **US market holidays are not modeled** — widen `grace`; `74h` covers a Monday
  holiday from a Friday run (§7).
- **A mid-flight restart may deliver an alert twice** — the queue is durable and
  replays what never finished, so a process killed between the send returning and
  the close landing re-sends (§6). Chat has no idempotency key, and losing an
  alert was judged the worse failure. Keep your local fallback log.
  ⚠ This bullet read *"the queue is in-memory — a restart drops undelivered
  jobs"* until 2026-07-31. That was true of v0 and became false when the queue
  was made durable; it is corrected rather than deleted because it sat under
  *"agreed in the contract"*, where a stale line reads as a negotiated term.
- **Webhooks cannot edit a posted message**, so a dedupe window shows its
  collapsed count on the *next* delivered message rather than by mutating the
  first (§5).
- **The dedupe window is not runtime-configurable** — no env var, no registry
  key (§5).

---

## 12. Operator checklist — env var NAMES only

Per hard rule #2 this repo commits **names**, never values. Webhook URLs embed
`key`+`token` and *are* credentials; they live only in the runtime env
(`/srv/chat-gateway/.env`, mode 600), never on a command line, in a chat message,
or in an assistant prompt.

| Env var **name** | Purpose |
|---|---|
| `CHAT_GATEWAY_API_KEY__AITRADER` | aitrader's bearer key. **Rotate this to revoke** — that is the whole revocation mechanism, and it is per-app. |
| `GOOGLE_CHAT_WEBHOOK_URL__AITRADER_ALERTS` | the loud, phone-visible space |
| `GOOGLE_CHAT_WEBHOOK_URL__AITRADER_REPORTS` | the quiet reports space |
| `CHAT_GATEWAY_STATE_DIR` | heartbeat checks, the delivery log JSONL, **the queue journals (message bodies — yours included — file mode `0600`, §6)** and the quarantine dir for inbound replies that could not be revived. Default `state` |
| `CHAT_GATEWAY_INBOX_RETENTION_DAYS` | how long the **inbound** audit trail under `CHAT_GATEWAY_INBOX_DIR` is kept, in days (default 30; `0` disables). ⚠ **Nothing of aitrader's is in that directory, and this window does not apply to anything of yours.** aitrader is `allow_inbound: false`, so no event ever reaches `inbox.put` and no file is ever written under your app id (§2.7). Listed here because it is an operator knob on this deployment, not because it touches your records. Your delivery log under `CHAT_GATEWAY_STATE_DIR/deliveries/` is **unaffected** — the sweeper never looks there. |
| `CHAT_GATEWAY_REGISTRY` | identities + apps config (default `config/registry.yaml`) |

Mint a key with `python3 -m chat_gateway mint-key`. Confirm readiness without
auth at `GET /healthz`: `registry.identities` reports `env_resolved` per identity
and `registry.apps` reports `key_configured` — booleans and names, never values.

---

## 13. Requirement → implementation map

| Requirement (aitrader, 2026-07-26) | Where it is met |
|---|---|
| Single authenticated POST, curl-able, stdlib-only | `POST /v1/notify`, bearer header, no SDK required (§2) |
| Accept fast (<2s), 2xx on enqueue, gateway owns retries | 202 on enqueue + async dispatcher, backoff 0s/30s/2m/10m/1h → `failed` (§6) |
| Routing is config, not code: (source, severity) → space | registry `apps.aitrader.routes` → `aitrader-alerts` / `aitrader-reports` (§3) |
| Severity rendering — alert loud, info plain | `notifications.render` — card + ⚠️🔴 + prominent "What to do"; info plain text (§4) |
| Dedupe window with occurrence counter (default 1h) | `Deduper`, 3600s; count on the next delivery; every occurrence in the log (§5) |
| Threading via `thread_key` | passed through to Chat thread mechanics (§2) |
| Dead-man checks on the always-on side | `POST /v1/heartbeat` + gateway-resident monitor (§7) |
| Weekday awareness, no weekend false alarms | `schedule: weekdays`, Sat/Sun roll to Monday in `tz` (§7) |
| Missed alerts repeat on backoff until refreshed/deleted | ~~daily repeat, dedupe-collapsed~~ → **escalating 1d/2d/4d/weekly, one thread per check, no dedupe key** (§7; corrected 2026-08-31, CG-86) |
| US-market-holiday awareness (nice-to-have) | **not modeled, documented** — widen `grace` (§7, §11) |
| Check states queryable | `GET /v1/heartbeat/{source}`, own source only (§2) |
| Decommission | `DELETE /v1/heartbeat/{source}/{check_id}` (§2) |
| Versioned paths, schemas, one curl per endpoint | `/v1/*`, `GET /docs`, [integration guide](../integration-guide.md) |
| Per-source revocable tokens | per-app key env var — rotate to revoke (§12) |
| Delivery log (enqueued → delivered/failed) | `GET /v1/deliveries`, last 200 per source (§6) |
| Bodies never logged | `DeliveryLog.record()` has no body parameter (§6) |
| **Non-goal 1** — no inbound control path, enforced not omitted | **enforced at four points, incl. refusing to boot** (§8) |
| **Non-goal 2** — no consumer semantics in the gateway | notify shape is generic; rendering varies only by severity (hard rule #1) |

---

*Companion docs: [`jobhunt-handoff.md`](jobhunt-handoff.md) — the same answer-back
for the **two-way** tenant, and the sharpest available contrast with §8 — plus
[`jobhunt.md`](jobhunt.md), its contract of record. Note the two consumers are
laid out differently: jobhunt keeps contract and handoff as separate files, while
aitrader's are merged into this one. Gateway constitution:
[`../../CLAUDE.md`](../../CLAUDE.md).*
