"""The aitrader contract's acceptance criteria, as deterministic tests:
severity routing/rendering, dedupe collapse, dead-man weekday logic with no
weekend false alarms, and full delivery-log accounting."""

import datetime as dt
import json
import time

import pytest
from fastapi.testclient import TestClient

from chat_gateway import delivery as delivery_module
from chat_gateway.delivery import DeliveryLog, Dispatcher
from chat_gateway.envelope import TEXT_MAX, DeliveryResult
from chat_gateway.heartbeat import (
    DEFAULT_REPEAT_S,
    DEFAULT_STEPS,
    MAX_BODY_LEN,
    MAX_DESCRIPTION_LEN,
    MAX_INFO_COMBINED_LEN,
    MAX_NAME_LEN,
    MAX_REPEAT_S,
    MAX_STEP_LEN,
    MAX_STEPS,
    MAX_THREAD_KEY_LEN,
    MAX_TITLE_LEN,
    MAX_WHY_LEN,
    Check,
    HeartbeatError,
    HeartbeatMonitor,
    HeartbeatStore,
    alert_message,
    format_elapsed,
    format_local,
    parse_schedule,
    recovery_message,
    repeat_after,
    thread_key_for,
    thread_root_message,
)
from chat_gateway.inbox import Inbox
from chat_gateway.notifications import (
    INFO_BODY_SEPARATOR,
    SEVERITY_EMOJI,
    Deduper,
    Notification,
    dedupe_counter,
    info_max_combined_length,
    render,
    severity_prefix,
)
from chat_gateway.registry import load_registry
from chat_gateway.service import create_app

UTC = dt.timezone.utc

REGISTRY_YAML = """
identities:
  aitrader-alerts:
    display: "aitrader"
    mode: webhook
    webhook_url_env: T_HOOK_ALERTS
  aitrader-reports:
    display: "aitrader reports"
    mode: webhook
    webhook_url_env: T_HOOK_REPORTS
apps:
  aitrader:
    key_env: T_KEY_AITRADER
    identities: [aitrader-alerts, aitrader-reports]
    allow_inbound: false
    routes: {alert: aitrader-alerts, warning: aitrader-reports, info: aitrader-reports}
"""


class Clock:
    def __init__(self, start: dt.datetime):
        self.now = start

    def __call__(self) -> dt.datetime:
        return self.now


class FakeAdapter:
    def __init__(self, fail_times: int = 0):
        self.sent = []
        self.fail_times = fail_times

    def send(self, identity, message):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("chat unreachable")
        self.sent.append((identity.name, message))
        return DeliveryResult(status="delivered", channel="google_chat",
                              identity=identity.name, mode=identity.mode)


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("T_KEY_AITRADER", "cgk_trader")
    monkeypatch.setenv("T_HOOK_ALERTS", "https://x.example/alerts")
    monkeypatch.setenv("T_HOOK_REPORTS", "https://x.example/reports")
    p = tmp_path / "r.yaml"
    p.write_text(REGISTRY_YAML, encoding="utf-8")
    return load_registry(p)


def make_client(registry, clock, tmp_path, adapter=None, log=None):
    adapter = adapter or FakeAdapter()
    log = log or DeliveryLog()
    dispatcher = Dispatcher({"webhook": adapter}, log, now_fn=clock)
    app = create_app(
        registry, Inbox(), {"webhook": adapter},
        delivery_log=log, dispatcher=dispatcher,
        deduper=Deduper(window_seconds=3600, now_fn=clock),
        heartbeats=HeartbeatStore(tmp_path / "hb.json", now_fn=clock),
    )
    return TestClient(app), app, adapter


AUTH = {"Authorization": "Bearer cgk_trader"}


def rendered_as(adapter, severity):
    """The adapter's sends that RENDERED as `severity`, in order.

    CG-86 put more than one message on the dead-man path — a quiet thread root,
    the alert, its reminders, and an all-clear — so `len(adapter.sent)` stopped
    being the alert count. Filtering on `severity_prefix()` rather than on
    `.cards` keeps the thread root and the recovery notice apart from each
    other where a test needs that, and derives the discriminator from the
    renderer instead of writing a copy of it down.

    ⚠ EVERY ONE OF THEM IS *ROUTED* `alert` (CG-86 D2), so `identity` does not
    discriminate here and must not be used to. That is the property
    `test_every_monitor_message_is_routed_to_the_alert_identity` exists for.
    """
    prefix = severity_prefix(severity)
    return [(i, m) for i, m in adapter.sent if m.text.startswith(prefix)]


# --- routing + rendering -----------------------------------------------------

def test_severity_routing_and_rendering(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    r = client.post("/v1/notify", headers=AUTH, json={
        "severity": "alert", "title": "HALT: drawdown breaker",
        "body": "Circuit open.", "action": "Check the guardrails proxy on the dev box"})
    assert r.status_code == 202 and r.json()["status"] == "enqueued"
    r2 = client.post("/v1/notify", headers=AUTH, json={
        "severity": "info", "title": "weekly report posted"})
    assert r2.status_code == 202

    app.state.dispatcher.process_due()
    (ident1, msg1), (ident2, msg2) = adapter.sent
    assert ident1 == "aitrader-alerts" and ident2 == "aitrader-reports"
    assert msg1.cards and "⚠️🔴" in msg1.text and "[ALERT]" in msg1.text
    widgets = msg1.cards[0]["card"]["sections"][0]["widgets"]
    assert any(w.get("decoratedText", {}).get("topLabel") == "What to do" for w in widgets)
    assert not msg2.cards and msg2.text.startswith("ℹ️ [INFO]")


def test_missing_route_is_503(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    # registry has no 'default' and we remove alert route via a fresh registry
    bad_yaml = REGISTRY_YAML.replace("routes: {alert: aitrader-alerts, warning: aitrader-reports, info: aitrader-reports}",
                                     "routes: {info: aitrader-reports}")
    p = registry  # keep fixture signature simple; build inline instead
    import chat_gateway.registry as regmod
    from pathlib import Path
    tmp = Path(str(tmp_path)) / "bad.yaml"
    tmp.write_text(bad_yaml, encoding="utf-8")
    bad_registry = regmod.load_registry(tmp)
    client2, _, _ = make_client(bad_registry, clock, tmp_path)
    r = client2.post("/v1/notify", headers=AUTH, json={"severity": "alert", "title": "x"})
    assert r.status_code == 503 and "no notify route" in r.json()["detail"]


# --- the info path's plain-text budget (CG-30) -------------------------------
#
# Boundaries are DERIVED from info_max_combined_length(), never written down as
# 3989: the prefix length is not a number anyone should hardcode (the info emoji
# alone is two code points), and a test carrying its own copy of the bound would
# stop catching drift the moment the prefix changed.

def _info_payload(combined: int) -> dict:
    """An info notification whose len(title) + len(body) is exactly `combined`,
    split so each field stays well inside its OWN max_length."""
    title = "t" * 200
    return {"severity": "info", "title": title, "body": "b" * (combined - len(title))}


def test_info_at_the_combined_limit_is_accepted(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    r = client.post("/v1/notify", headers=AUTH, json=_info_payload(info_max_combined_length()))
    assert r.status_code == 202

    app.state.dispatcher.process_due()
    (_, msg), = adapter.sent
    assert not msg.cards and len(msg.text) == TEXT_MAX  # the budget is exact, not slack


def test_info_one_over_the_limit_is_422_naming_the_limit_not_500(registry, tmp_path):
    """The whole point of CG-30: this range used to raise inside render() and
    surface as an uncaught 500. raise_server_exceptions=False so a regression
    shows up as a 500 response rather than blowing up the test itself."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    _, app, _ = make_client(registry, clock, tmp_path)
    client = TestClient(app, raise_server_exceptions=False)

    limit = info_max_combined_length()
    r = client.post("/v1/notify", headers=AUTH, json=_info_payload(limit + 1))
    assert r.status_code != 500
    assert r.status_code == 422
    detail = str(r.json()["detail"])
    assert str(limit) in detail        # the caller is told the limit ...
    assert str(limit + 1) in detail    # ... and the size they sent
    assert str(TEXT_MAX) in detail


def test_alert_and_warning_full_length_bodies_stay_accepted(registry, tmp_path):
    """Regression guard against 'simplifying' CG-30's fix into a global
    Notification.body limit.

    A title-200 + body-4000 alert or warning (4200 combined — well over the info
    path's budget) is ACCEPTED today, because those severities put the body in a
    card widget and only a short fallback line goes through the envelope's text
    field. Lowering body's max_length would be the obvious one-line fix and it
    would start rejecting these. They must stay accepted."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    over_the_info_budget = 200 + 4000
    assert over_the_info_budget > info_max_combined_length()
    for severity in ("alert", "warning"):
        r = client.post("/v1/notify", headers=AUTH, json={
            "severity": severity, "title": "t" * 200, "body": "b" * 4000,
            "dedupe_key": None})
        assert r.status_code == 202, (severity, r.status_code, r.text)

    app.state.dispatcher.process_due()
    assert len(adapter.sent) == 2
    assert all(msg.cards for _, msg in adapter.sent)


def test_guard_and_renderer_share_one_prefix_construction():
    """severity_prefix() must be what render() actually emits — otherwise the
    budget above would be derived from a string the renderer no longer uses."""
    msg = render(Notification(severity="info", title="x", body="y"), "aitrader")
    assert msg.text.startswith(severity_prefix("info") + "x")
    assert msg.text == severity_prefix("info") + "x" + INFO_BODY_SEPARATOR + "y"


# --- the dedupe counter yields to the app's content (CG-32) ------------------
#
# Same derivation discipline as the CG-30 block above: every boundary here comes
# from info_max_combined_length(), severity_prefix(), or the counter's own
# rendered strings. The ONE deliberate exception is
# test_the_accepted_bound_did_not_move, which pins the literal 3989 on purpose —
# see its docstring.

def _deduped_info_payload(combined: int, dedupe_key: str = "weekly-report") -> dict:
    """`_info_payload` plus a dedupe_key, so repeats collapse and the next
    delivered message carries a count."""
    return {**_info_payload(combined), "dedupe_key": dedupe_key}


def test_deduped_redelivery_at_the_limit_is_202_not_500(registry, tmp_path):
    """CG-32's measured sequence, which used to end 202 / 202 / 202 / **500**.

    A payload accepted at exactly info_max_combined_length() was rendered again
    after the window reopened, this time with " (×3 since last notice)" appended
    — 23 characters past a budget that was already exact — and the resulting
    pydantic ValidationError fired inside the endpoint with nothing to catch it.
    Step 4 is the one that used to be an uncaught 500.

    raise_server_exceptions=False so a regression shows up as a 500 *response*
    rather than blowing up the test itself."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    _, app, adapter = make_client(registry, clock, tmp_path)
    client = TestClient(app, raise_server_exceptions=False)

    payload = _deduped_info_payload(info_max_combined_length())

    r1 = client.post("/v1/notify", headers=AUTH, json=payload)
    assert r1.status_code == 202 and r1.json()["status"] == "enqueued"
    assert r1.json()["occurrences"] == 1

    r2 = client.post("/v1/notify", headers=AUTH, json=payload)
    assert r2.status_code == 202 and r2.json() == {"status": "deduped", "occurrences": 1}

    r3 = client.post("/v1/notify", headers=AUTH, json=payload)
    assert r3.status_code == 202 and r3.json() == {"status": "deduped", "occurrences": 2}

    clock.now += dt.timedelta(seconds=3601)  # the window reopens
    r4 = client.post("/v1/notify", headers=AUTH, json=payload)
    assert r4.status_code != 500, r4.text
    assert r4.status_code == 202
    assert r4.json()["occurrences"] == 3  # the count that used to overflow

    # and it really rendered — the 202 is not the whole claim
    app.state.dispatcher.process_due()
    assert len(adapter.sent) == 2
    _, msg = adapter.sent[-1]
    assert len(msg.text) <= TEXT_MAX


def test_the_apps_body_survives_when_the_counter_is_dropped(registry, tmp_path):
    """Hard rule #1: the counter is gateway-generated transport decoration, the
    body is the application's content — so the counter is what yields.

    Nothing of what the caller sent may be truncated to make room for the
    gateway's own parenthetical accounting."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    _, app, adapter = make_client(registry, clock, tmp_path)
    client = TestClient(app, raise_server_exceptions=False)

    payload = _deduped_info_payload(info_max_combined_length())
    for _ in range(3):
        assert client.post("/v1/notify", headers=AUTH, json=payload).status_code == 202
    clock.now += dt.timedelta(seconds=3601)
    assert client.post("/v1/notify", headers=AUTH, json=payload).status_code == 202

    app.state.dispatcher.process_due()
    _, msg = adapter.sent[-1]
    assert payload["body"] in msg.text                      # body intact, not clipped
    assert payload["title"] in msg.text                     # title too
    assert msg.text == (severity_prefix("info") + payload["title"]
                        + INFO_BODY_SEPARATOR + payload["body"])
    assert len(msg.text) == TEXT_MAX                        # exactly full: no room left
    assert "since last notice" not in msg.text              # the counter is what went


def test_counter_degrades_full_then_short_then_gone():
    """The three forms, driven directly at boundaries derived from the strings
    themselves rather than from counted characters."""
    full = " (×7 since last notice)"
    short = " (×7)"
    assert dedupe_counter(7, None) == full                 # unbounded -> full form
    assert dedupe_counter(7, len(full)) == full            # exactly enough -> full
    assert dedupe_counter(7, len(full) - 1) == short       # one short -> shorten
    assert dedupe_counter(7, len(short)) == short          # exactly enough -> short
    assert dedupe_counter(7, len(short) - 1) == ""         # one short -> drop
    assert dedupe_counter(7, 0) == ""                      # no room at all -> drop

    # a first occurrence has no count to carry, at any room
    for room in (None, 0, len(short), len(full), 10_000):
        assert dedupe_counter(1, room) == ""


def test_counter_width_is_measured_not_assumed():
    """`×3` and `×10000` are different lengths, so the room calculation must come
    from the rendered string — a fixed-width reservation would be wrong the first
    time a count reached four digits."""
    assert len(dedupe_counter(10_000, None)) > len(dedupe_counter(3, None))

    # a room where the narrow count still gets the full form and the wide one
    # has already been pushed down to the short form — computed, not written down
    room = len(dedupe_counter(3, None))
    assert dedupe_counter(3, room) == dedupe_counter(3, None) == " (×3 since last notice)"
    assert dedupe_counter(10_000, room) == " (×10000)"


def test_the_accepted_bound_did_not_move(registry, tmp_path):
    """CG-32 fixed the renderer, NOT the request-time bound — and this test pins
    the actual number to prove it.

    The literal 3989 is deliberate here and only here: every other boundary in
    this block is derived, but a derivation assert alone would happily follow the
    bound downwards if someone later reserved counter width in
    info_max_combined_length(). That reservation is exactly what option 1
    rejected, because it would shrink the accepted length of every info
    notification including the ones with no dedupe_key that can never grow a
    counter."""
    assert info_max_combined_length() == (
        TEXT_MAX - len(severity_prefix("info")) - len(INFO_BODY_SEPARATOR))
    assert info_max_combined_length() == 3989

    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    _, app, _ = make_client(registry, clock, tmp_path)
    client = TestClient(app, raise_server_exceptions=False)

    limit = info_max_combined_length()
    assert client.post("/v1/notify", headers=AUTH,
                       json=_info_payload(limit)).status_code == 202     # still accepted
    assert client.post("/v1/notify", headers=AUTH,
                       json=_info_payload(limit + 1)).status_code == 422  # CG-30 intact


def test_a_dropped_counter_is_still_recoverable_from_the_delivery_log(
        registry, tmp_path):
    """The claim option 1 rests on: dropping the counter loses the DECORATION,
    not the COUNT. Pinned here rather than left in a review note, because it is
    the whole reason degrading is acceptable instead of merely convenient.

    Two stores with different retention, and the test exercises both:
    `GET /v1/deliveries` reads an in-memory ring buffer that evicts (`keep` is
    200 per source in production; shrunk here so eviction is actually reached),
    while the JSONL mirror `__main__` configures is append-only and complete.
    Eviction is the benign direction — the ordinal a dropped counter would have
    shown is the highest one, so it is the newest entry, the last a ring buffer
    discards."""
    keep = 10
    suppressed = keep * 2 + 5           # deep enough that the ring buffer evicts
    audit_dir = tmp_path / "deliveries"
    log = DeliveryLog(audit_dir=audit_dir, keep=keep)
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path, log=log)

    payload = _deduped_info_payload(info_max_combined_length())
    assert client.post("/v1/notify", headers=AUTH, json=payload).status_code == 202
    for _ in range(suppressed):
        assert client.post("/v1/notify", headers=AUTH, json=payload).status_code == 202
    clock.now += dt.timedelta(seconds=3601)
    r = client.post("/v1/notify", headers=AUTH, json=payload)
    assert r.status_code == 202 and r.json()["occurrences"] == suppressed + 1

    # the message itself carries no counter — there was no room for one
    app.state.dispatcher.process_due()
    _, msg = adapter.sent[-1]
    assert "(×" not in msg.text and len(msg.text) == TEXT_MAX

    # ... but the count is right there in the log the docstring points at
    api = client.get("/v1/deliveries?limit=200", headers=AUTH).json()["deliveries"]
    assert len(api) == keep                                  # it really did evict
    visible = [e["detail"] for e in api if e["status"] == "deduped"]
    assert visible[-1] == f"occurrence {suppressed} within window"   # newest survives
    assert "occurrence 1 within window" not in visible               # oldest did not

    lines = [ln for f in sorted(audit_dir.glob("*.jsonl"))
             for ln in f.read_text(encoding="utf-8").splitlines()]
    ordinals = [json.loads(ln)["detail"] for ln in lines
                if json.loads(ln)["status"] == "deduped"]
    assert len(ordinals) == suppressed                       # every one, durably
    assert ordinals[0] == "occurrence 1 within window"
    assert ordinals[-1] == f"occurrence {suppressed} within window"


def test_card_severities_keep_the_full_counter():
    """Degradation is the info path's business only. A card severity's `text` is
    the prefix plus a title capped at 200, thousands of characters clear of
    TEXT_MAX, so its counter never has to give anything up. Since CG-87 the
    `text` line is the ONLY place the counter appears — there is no card header
    to carry a second copy."""
    full = " (×4 since last notice)"
    for severity in ("alert", "warning"):
        msg = render(Notification(severity=severity, title="t" * 200, body="b" * 4000),
                     "aitrader", 4)
        assert msg.text.endswith(full)
        assert "header" not in msg.cards[0]["card"]
        assert len(msg.text) <= TEXT_MAX


# --- presentation (CG-87, owner decisions 2026-12-11) ------------------------
#
# Four owner decisions, one per block below: the card loses its header (the
# `text` line already carries severity and title), `route` picks the space
# independently of the rendering, `action` renders on info, and `link` is a
# transport-level field rendered per severity.

def test_card_has_no_header_and_never_repeats_severity_title_or_app_id():
    n = Notification(severity="warning", title="[alphaforge] Momentum — book paused",
                     body="Holdings do not match.", action="Check the account.")
    msg = render(n, "aitrader")
    card = msg.cards[0]["card"]
    assert "header" not in card
    dumped = json.dumps(card, ensure_ascii=False)
    assert "WARNING" not in dumped and SEVERITY_EMOJI["warning"] not in dumped
    assert n.title not in dumped
    assert "aitrader" not in dumped
    # The text line is unchanged: it is what a phone notification shows.
    assert msg.text == f"{severity_prefix('warning')}{n.title}"


def test_card_widget_order_is_body_action_link_timestamp():
    n = Notification(severity="alert", title="t", body="B", action="A",
                     link={"url": "https://app.example:8443/real-money", "label": "Real Money"},
                     timestamp=dt.datetime(2026, 12, 11, 8, 45, tzinfo=dt.timezone(dt.timedelta(hours=-5))))
    widgets = render(n, "aitrader").cards[0]["card"]["sections"][0]["widgets"]
    assert widgets[0] == {"textParagraph": {"text": "B"}}
    assert widgets[1]["decoratedText"]["topLabel"] == "What to do"
    assert widgets[2] == {"buttonList": {"buttons": [{
        "text": "Real Money",
        "onClick": {"openLink": {"url": "https://app.example:8443/real-money"}}}]}}
    # Short, named, and converted to UTC — never raw isoformat().
    assert widgets[3] == {"textParagraph": {"text": "<i>11 Dec 2026 13:45 UTC</i>"}}


def test_naive_timestamp_is_read_as_utc():
    n = Notification(severity="alert", title="t", timestamp=dt.datetime(2026, 1, 2, 3, 4))
    widgets = render(n, "aitrader").cards[0]["card"]["sections"][0]["widgets"]
    assert widgets == [{"textParagraph": {"text": "<i>2 Jan 2026 03:04 UTC</i>"}}]


def test_card_with_nothing_but_a_title_sends_no_card():
    """With the header gone, a card holding only the title would repeat the
    text line. Nothing to put in it means no card at all."""
    msg = render(Notification(severity="alert", title="down"), "aitrader")
    assert not msg.cards
    assert msg.text == f"{severity_prefix('alert')}down"


def test_info_renders_action_and_link_lines_in_order():
    n = Notification(severity="info", title="T", body="B", action="nothing.",
                     link={"url": "https://app.example/strategies/x", "label": "its page"})
    msg = render(n, "aitrader")
    assert not msg.cards
    assert msg.text == (f"{severity_prefix('info')}T\nB\n*What to do:* nothing.\n"
                        "<https://app.example/strategies/x|its page>")


def test_info_action_without_body_still_renders():
    msg = render(Notification(severity="info", title="T", action="nothing."), "aitrader")
    assert msg.text == f"{severity_prefix('info')}T\n*What to do:* nothing."


def test_info_budget_counts_action_and_link_lines(registry, tmp_path):
    """The extra lines share the one plain-text field, so they count. Exactly
    at the limit is accepted and renders to at most TEXT_MAX; one over is 422."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    _, app, adapter = make_client(registry, clock, tmp_path)
    client = TestClient(app, raise_server_exceptions=False)
    link = {"url": "https://app.example/p", "label": "page"}
    extras = len("\n*What to do:* go") + len("\n<https://app.example/p|page>")
    base = _info_payload(info_max_combined_length() - extras)
    ok = {**base, "action": "go", "link": link}
    assert client.post("/v1/notify", headers=AUTH, json=ok).status_code == 202
    app.state.dispatcher.process_due()
    (_, msg), = adapter.sent
    assert len(msg.text) == TEXT_MAX

    over = {**_info_payload(info_max_combined_length() - extras + 1), "action": "go", "link": link}
    r = client.post("/v1/notify", headers=AUTH, json=over)
    assert r.status_code == 422
    assert str(info_max_combined_length()) in str(r.json()["detail"])


def test_info_dedupe_counter_still_yields_with_extra_lines():
    link = {"url": "https://a.example/p", "label": "p"}
    extras = len("\n*What to do:* go") + len("\n<https://a.example/p|p>")
    n = Notification(severity="info", title="t" * 200,
                     body="b" * (info_max_combined_length() - 200 - extras),
                     action="go", link=link)
    msg = render(n, "aitrader", occurrences=7)
    assert len(msg.text) <= TEXT_MAX
    assert msg.text.endswith("<https://a.example/p|p>")


@pytest.mark.parametrize("link", [
    {"url": "javascript:alert(1)", "label": "x"},
    {"url": "ftp://a.example/x", "label": "x"},
    {"url": "https://", "label": "x"},
    {"url": "https://a.example/a b", "label": "x"},
    {"url": "https://a.example/a|b", "label": "x"},
    {"url": "https://a.example/a>b", "label": "x"},
    {"url": "https://a.example/" + "a" * 2000, "label": "x"},
    {"url": "https://a.example/", "label": ""},
    {"url": "https://a.example/", "label": "a|b"},
    {"url": "https://a.example/", "label": "a>b"},
    {"url": "https://a.example/", "label": "a<b"},
    {"url": "https://a.example/", "label": "two\nlines"},
    {"url": "https://a.example/", "label": "x" * 61},
    # Control and format characters (review of CG-87): a synchronous 422, not
    # a job that walks the retry ladder against Google.
    {"url": "https://a.example/\x00a", "label": "x"},
    {"url": "https://a.example/\x7f", "label": "x"},
    {"url": "https://a.example/​a", "label": "x"},
    {"url": "\x01https://a.example/", "label": "x"},
    {"url": "https://a.example/", "label": "a\x00b"},
    {"url": "https://a.example/", "label": "a b"},
    {"url": "https://a.example/", "label": "a​b"},
    {"url": "https://a.example/", "label": "   "},
])
def test_bad_link_is_422(registry, tmp_path, link):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    r = client.post("/v1/notify", headers=AUTH,
                    json={"severity": "info", "title": "t", "link": link})
    assert r.status_code == 422, link


def test_route_picks_the_space_and_severity_picks_the_rendering(registry, tmp_path):
    """The quiet all-clear: rendered info, delivered to the ALERT identity, in
    the alert's thread. The public form of CG-86's internal route_severity."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    r = client.post("/v1/notify", headers=AUTH, json={
        "severity": "info", "route": "alert", "title": "Trading — turned back on",
        "thread_key": "trading-switch"})
    assert r.status_code == 202
    app.state.dispatcher.process_due()
    (ident, msg), = adapter.sent
    assert ident == "aitrader-alerts"
    assert not msg.cards and msg.text.startswith(severity_prefix("info"))
    assert msg.thread_key == "trading-switch"


def test_route_defaults_to_severity(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    client.post("/v1/notify", headers=AUTH, json={"severity": "info", "title": "x"})
    app.state.dispatcher.process_due()
    assert adapter.sent[0][0] == "aitrader-reports"


def test_route_to_a_route_the_app_lacks_is_503(tmp_path, monkeypatch):
    """`route` reaches only the app's own routes: naming one it does not have is
    the same 503 a missing severity route gives, never a different space."""
    monkeypatch.setenv("T_KEY_AITRADER", "cgk_trader")
    monkeypatch.setenv("T_HOOK_ALERTS", "https://x.example/alerts")
    monkeypatch.setenv("T_HOOK_REPORTS", "https://x.example/reports")
    p = tmp_path / "r.yaml"
    p.write_text(REGISTRY_YAML.replace(
        "routes: {alert: aitrader-alerts, warning: aitrader-reports, info: aitrader-reports}",
        "routes: {info: aitrader-reports}"), encoding="utf-8")
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, _, adapter = make_client(load_registry(p), clock, tmp_path)
    r = client.post("/v1/notify", headers=AUTH,
                    json={"severity": "info", "route": "alert", "title": "x"})
    assert r.status_code == 503 and "no notify route" in r.json()["detail"]
    assert adapter.sent == []


def test_unknown_route_is_422(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    r = client.post("/v1/notify", headers=AUTH,
                    json={"severity": "info", "route": "default", "title": "x"})
    assert r.status_code == 422


# --- dedupe (acceptance #2) --------------------------------------------------

def test_dedupe_ten_fires_one_message(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    for i in range(10):
        r = client.post("/v1/notify", headers=AUTH, json={
            "severity": "alert", "title": "HALT still active", "dedupe_key": "halt-1"})
        assert r.status_code == 202
        clock.now += dt.timedelta(minutes=1)
    app.state.dispatcher.process_due()
    assert len(adapter.sent) == 1  # one message despite ten fires

    # window reopens -> next fire delivers and carries the collapsed count
    clock.now += dt.timedelta(hours=1)
    client.post("/v1/notify", headers=AUTH, json={
        "severity": "alert", "title": "HALT still active", "dedupe_key": "halt-1"})
    app.state.dispatcher.process_due()
    assert len(adapter.sent) == 2
    assert "×10 since last notice" in adapter.sent[1][1].text

    log = app.state.delivery_log.query("aitrader", limit=50)
    assert sum(1 for e in log if e["status"] == "deduped") == 9
    assert sum(1 for e in log if e["status"] == "delivered") == 2


# --- dispatcher retries + accounting (acceptance #4) -------------------------

def test_dispatcher_retries_then_delivers_and_log_accounts(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    adapter = FakeAdapter(fail_times=2)
    client, app, _ = make_client(registry, clock, tmp_path, adapter)
    client.post("/v1/notify", headers=AUTH, json={"severity": "alert", "title": "flaky"})

    assert app.state.dispatcher.process_due() == 1 and not adapter.sent      # attempt 1 fails
    clock.now += dt.timedelta(seconds=31)
    assert app.state.dispatcher.process_due() == 1 and not adapter.sent      # attempt 2 fails
    clock.now += dt.timedelta(seconds=121)
    assert app.state.dispatcher.process_due() == 1 and len(adapter.sent) == 1  # attempt 3 delivers

    statuses = [e["status"] for e in app.state.delivery_log.query("aitrader")]
    assert statuses == ["enqueued", "retrying", "retrying", "delivered"]
    assert app.state.dispatcher.pending() == 0


def test_dispatcher_gives_up_after_backoff_exhausted(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    adapter = FakeAdapter(fail_times=99)
    client, app, _ = make_client(registry, clock, tmp_path, adapter)
    client.post("/v1/notify", headers=AUTH, json={"severity": "alert", "title": "down"})
    for _ in range(6):
        app.state.dispatcher.process_due()
        clock.now += dt.timedelta(hours=2)
    log = app.state.delivery_log.query("aitrader")
    assert log[-1]["status"] == "failed" and "gave up" in log[-1]["detail"]
    assert app.state.dispatcher.pending() == 0


# --- heartbeat / dead-man (acceptance #3) ------------------------------------

def test_schedule_parsing():
    assert parse_schedule("weekdays") == ("weekdays", 86400)
    assert parse_schedule("every:30m") == ("every", 1800)
    with pytest.raises(HeartbeatError):
        parse_schedule("fortnightly")


def test_weekday_deadman_no_weekend_false_alarm(registry, tmp_path):
    # Friday 2026-07-24 16:30 ET == 20:30 UTC (EDT)
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "weekdays", "grace": "2h"})
    assert r.status_code == 200
    # deadline rolls over the weekend: Monday 16:30 ET + 2h grace = 22:30 UTC
    assert r.json()["next_deadline"].startswith("2026-07-27T22:30")

    # Saturday + Sunday scans: silence is fine
    clock.now = dt.datetime(2026, 7, 25, 20, 0, tzinfo=UTC)
    assert app.state.monitor.scan_once() == 0
    clock.now = dt.datetime(2026, 7, 26, 20, 0, tzinfo=UTC)
    assert app.state.monitor.scan_once() == 0
    # Monday before the grace deadline: still fine
    clock.now = dt.datetime(2026, 7, 27, 21, 0, tzinfo=UTC)  # 17:00 ET
    assert app.state.monitor.scan_once() == 0
    # Monday past 18:30 ET: exactly one alert
    clock.now = dt.datetime(2026, 7, 27, 23, 0, tzinfo=UTC)
    assert app.state.monitor.scan_once() == 1
    app.state.dispatcher.process_due()
    # TWO messages now, not one: CG-86 opens the check's thread with a quiet
    # root and then replies to it with the alert. Both go to the ALERT
    # identity — severity picks the space, and a thread split across two
    # spaces threads nothing.
    assert len(adapter.sent) == 2
    assert [i for i, _ in adapter.sent] == ["aitrader-alerts"] * 2
    (_, root), = rendered_as(adapter, "info")
    (_, msg), = rendered_as(adapter, "alert")
    assert "🧵 daily-run" in root.text
    assert "[aitrader] daily-run didn't check in — " in msg.text
    assert root.thread_key == msg.thread_key == "hb:aitrader:daily-run"
    # repeat suppressed within the daily backoff...
    clock.now += dt.timedelta(minutes=30)
    assert app.state.monitor.scan_once() == 0
    # ...and fires again a day later
    clock.now += dt.timedelta(days=1)
    assert app.state.monitor.scan_once() == 1

    # refresh clears it
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "weekdays", "grace": "2h"})
    assert r.status_code == 200
    assert app.state.monitor.scan_once() == 0
    state = client.get("/v1/heartbeat/aitrader", headers=AUTH).json()
    assert state["checks"][0]["status"] == "ok"


def test_heartbeat_every_interval_and_delete(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, app, _ = make_client(registry, clock, tmp_path)
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "loop", "schedule": "every:30m", "grace": "5m"})
    clock.now += dt.timedelta(minutes=34)
    assert app.state.monitor.scan_once() == 0
    clock.now += dt.timedelta(minutes=2)
    assert app.state.monitor.scan_once() == 1
    r = client.delete("/v1/heartbeat/aitrader/loop", headers=AUTH)
    assert r.status_code == 200
    assert client.get("/v1/heartbeat/aitrader", headers=AUTH).json()["checks"] == []
    assert client.delete("/v1/heartbeat/aitrader/loop", headers=AUTH).status_code == 404


def test_heartbeat_persistence_across_restart(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    store = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    store.refresh("aitrader", "daily-run", "weekdays", "2h")
    store2 = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    assert [c.check_id for c in store2.list_for("aitrader")] == ["daily-run"]


# --- enforcement of the no-inbound contract + scoping ------------------------

def test_no_inbound_control_path_enforced(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    r = client.get("/v1/inbox", headers=AUTH)
    assert r.status_code == 403
    assert "no-inbound-control" in r.json()["detail"]


def test_heartbeat_source_scoping(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    assert client.get("/v1/heartbeat/other-app", headers=AUTH).status_code == 403
    assert client.delete("/v1/heartbeat/other-app/x", headers=AUTH).status_code == 403


# --- CG-74: the failure counters the two loop threads never had --------------
#
# These three drive a REAL loop thread, which nothing in `test_service.py` does
# for the counters: that file stubs liveness so it can pin an exact `/healthz`
# body, and a live `_run` would clear `consecutive_*` under the assertion. The
# increment-and-clear mechanism therefore has to be proven here, against the
# actual `while` loop, or it is only ever proven by assignment.

def _wait_until(predicate, timeout=5.0, what="condition"):
    """Poll `predicate` until true, or fail after `timeout` seconds.

    Module-local rather than in `conftest.py`: this cluster is the only place in
    the suite that watches a loop thread make progress, and a shared fixture
    with one caller is a dependency nobody pays for.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def test_a_raising_pass_is_counted_and_cleared_on_recovery(monkeypatch):
    """Two raises then recovery: history keeps 2, the live signal returns to 0."""
    # `PASS_INTERVAL_S` is a module constant read by `_run` on every iteration,
    # not a per-instance setting, so this is the only way to run four passes
    # without spending four seconds of suite time on a timing assertion that
    # does not depend on the interval.
    monkeypatch.setattr(delivery_module, "PASS_INTERVAL_S", 0.01)
    d = Dispatcher({}, DeliveryLog())
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError(28, "No space left on device")
        return 0

    d.process_due = flaky
    d.start()
    try:
        _wait_until(lambda: calls["n"] >= 4, what="four dispatch passes")
    finally:
        d.stop()
    assert d.pass_failures == 2
    assert d.consecutive_pass_failures == 0, "recovery must clear the consecutive counter"
    assert d.last_pass_error is None, "recovery must clear the error string"


def test_the_pass_error_is_a_type_name_never_a_path(tmp_path, monkeypatch):
    """Hard rule #2: `str(OSError)` embeds the absolute path; this must not.

    `OSError` is deliberately NOT marked in `errors.py`, so `describe_exception`
    renders it by type alone. That is lossy on purpose — the operator loses
    `ENOSPC` vs `EACCES` — and the thing it buys is this: `/healthz` is
    unauthenticated, and a state-dir path is not something it may publish.
    """
    monkeypatch.setattr(delivery_module, "PASS_INTERVAL_S", 0.01)
    d = Dispatcher({}, DeliveryLog())
    secret = tmp_path / "very-secret-dir" / "x.jsonl"
    # ENOSPC deliberately, and not `OSError(2, ...)`: Python refines an errno-2
    # `OSError` into `FileNotFoundError` at construction, so that spelling would
    # have tested a different class than the one the spec names. 28 has no
    # subclass. The third argument is what puts the path into `str()` —
    # asserted below, so this cannot pass because the path was never there.
    leaky = OSError(28, "No space left on device", str(secret))
    assert "very-secret-dir" in str(leaky)

    def boom():
        raise leaky

    d.process_due = boom
    d.start()
    try:
        _wait_until(lambda: d.pass_failures >= 1, what="one failed pass")
    finally:
        d.stop()
    assert d.last_pass_error == "OSError"
    assert "very-secret-dir" not in (d.last_pass_error or "")


def test_a_raising_scan_is_counted_but_the_cumulative_one_never_clears():
    """The asymmetry, pinned. `scan_failures` must survive recovery.

    `Dispatcher.pass_failures` clears nothing either — but it drives nothing, so
    nobody would notice if it did. This one degrades `/healthz`.

    ⚠ THE DOCSTRING'S REASON CHANGED WITH CG-76; THE ASSERTIONS DID NOT. It used
    to end: "the reason it may is that the alert a raising scan would have sent
    is already gone: `due_alerts` marked the check before persisting, so no
    later scan re-sends it." CG-76 reordered exactly that, so a raising scan now
    leaves the check unmarked and the next one re-fires it. The counter still
    degrades, on the weaker surviving reason, which has ONE home —
    `HeartbeatMonitor.__init__` — and this is not it.

    The fake notify returns True for the reason every fake notify in this suite
    now must: since CG-76 `scan_once` reads the return value, and a `None` reads
    as "not accepted for delivery". It is never actually called here (`scan_once`
    is stubbed and the store is empty), but a fake that would misreport if it
    were is a trap for whoever copies it next.

    ⚠ AND IT TAKES `**k`, which it did not until 2026-08-31 — the docstring
    above named the trap and then was one. CG-86 gave `notify_fn` a
    keyword-only `severity`, and `lambda *a: True` does not accept a keyword
    argument at all: had `scan_once` ever reached it, this fake would have
    raised `TypeError` rather than misreporting, which is the louder failure
    but still not the one the test is about.
    """
    mon = HeartbeatMonitor(HeartbeatStore(), lambda *a, **k: True,
                           interval_seconds=0.01)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError(28, "No space left on device")
        return 0

    mon.scan_once = flaky
    mon.start()
    try:
        _wait_until(lambda: calls["n"] >= 4, what="four scans")
    finally:
        mon.stop()
    assert mon.scan_failures == 2, "cumulative must NOT clear on recovery"
    assert mon.consecutive_scan_failures == 0
    assert mon.last_scan_error is None


# --- CG-74: where the scan counter does NOT reach -----------------------------

ROUTELESS_REGISTRY_YAML = REGISTRY_YAML.replace(
    "    routes: {alert: aitrader-alerts, warning: aitrader-reports, "
    "info: aitrader-reports}\n", "")
assert "routes:" not in ROUTELESS_REGISTRY_YAML  # the replace really landed


def test_a_routeless_alert_is_counted_and_degrades_healthz(registry, tmp_path):
    """CG-76 door 2. THIS TEST USED TO ASSERT THE OPPOSITE, on purpose.

    Its previous name was
    `test_a_routeless_alert_is_dropped_without_raising_or_counting`, and its
    docstring said: "CG-76 is expected to change what this asserts. When a
    dropped alert becomes visible on /healthz, this test is the one that should
    go red — the `scan_failures == 0` and `status == "ok"` assertions below are
    a record of a hole, not a contract."

    This is that change. The hole is closed: the alert is still not delivered —
    there is genuinely no route — but it is now COUNTED, /healthz DEGRADES, and
    the check is NOT marked, so it re-fires and will deliver the moment a route
    is added.
    """
    from pathlib import Path

    import chat_gateway.registry as regmod

    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    p = Path(str(tmp_path)) / "routeless.yaml"
    p.write_text(ROUTELESS_REGISTRY_YAML, encoding="utf-8")
    client, app, adapter = make_client(regmod.load_registry(p), clock, tmp_path)

    # Registration itself is now refused (Task A4b) — so drive the store
    # directly to reach the runtime path this test is about.
    app.state.heartbeats.refresh("aitrader", "daily-run", "weekdays", "2h")

    clock.now = dt.datetime(2026, 7, 27, 23, 0, tzinfo=UTC)
    assert app.state.monitor.scan_once() == 0          # 0 ACCEPTED, not 0 due

    app.state.dispatcher.process_due()
    assert adapter.sent == []

    # The check is NOT marked, so it re-fires rather than going quiet for 24h.
    state = client.get("/v1/heartbeat/aitrader", headers=AUTH).json()["checks"][0]
    assert state["status"] == "ok" and state["last_alerted"] is None
    assert len(app.state.heartbeats.due_alerts()) == 1

    body = client.get("/healthz").json()
    assert body["heartbeats"]["alerts_undeliverable"] == 1
    assert body["heartbeats"]["checks_undeliverable"] == 1
    assert body["heartbeats"]["scan_failures"] == 0     # nothing RAISED
    assert body["status"] == "degraded"
    assert any("could NOT be routed" in r for r in body["reasons"])


def test_a_second_outage_inside_the_dedupe_window_is_still_alerted(registry, tmp_path):
    """CG-76 door 4. Two distinct outages used to produce ONE alert.

    A source dies, is alerted on, recovers and refreshes its check (which
    clears `last_alerted`), then dies AGAIN inside the deduper's 3600s window.
    The second alert used to be deduped against the first outage's — a false
    positive, because `alert_due` already guarantees at most one alert per check
    per 86400s, so the deduper could never suppress a real duplicate here.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
    clock.now += dt.timedelta(seconds=300)
    assert app.state.monitor.scan_once() == 1
    app.state.dispatcher.process_due()
    # Counted as ALERTS, not as sends: CG-86's thread root and its all-clear
    # ride the same adapter, and this test is about neither.
    assert len(rendered_as(adapter, "alert")) == 1

    # Recovered, refreshed — a brand-new check with `last_alerted` cleared.
    clock.now += dt.timedelta(seconds=60)
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})

    # ...and dies again, still well inside DEFAULT_DEDUPE_WINDOW_S.
    clock.now += dt.timedelta(seconds=300)
    assert app.state.monitor.scan_once() == 1
    app.state.dispatcher.process_due()
    assert len(rendered_as(adapter, "alert")) == 2, "the second real outage must alert"
    assert client.get("/healthz").json()["heartbeats"]["alerts_undeliverable"] == 0


def test_repeat_window_must_exceed_the_dedupe_window(registry, tmp_path):
    """Pins the REASONING behind dropping the dead-man path's dedupe_key.

    The key was removed because `alert_due`'s repeat window is strictly longer
    than the deduper's, so the deduper could only ever produce false positives
    on that path. If someone inverts these constants that argument stops
    holding, and this test is where they are told.
    """
    from chat_gateway.heartbeat import DEFAULT_REPEAT_S
    from chat_gateway.notifications import DEFAULT_DEDUPE_WINDOW_S

    assert DEFAULT_REPEAT_S > DEFAULT_DEDUPE_WINDOW_S


def test_an_exhausted_retry_ladder_is_counted_and_degrades_healthz(registry, tmp_path):
    """CG-76 door 3. An accepted alert that never lands used to be invisible.

    `expired`/`unroutable` are BOOT-REPLAY counters (`*_at_boot`); a job that
    exhausts the ladder in-process had none. Post-CG-75 this path is silent —
    until CG-75 it raised and produced the send storm, which is the only thing
    that ever made it loud.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    adapter = FakeAdapter(fail_times=99)
    client, app, _ = make_client(registry, clock, tmp_path, adapter=adapter)

    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
    clock.now += dt.timedelta(seconds=300)
    assert app.state.monitor.scan_once() == 1

    for _ in range(len(delivery_module.BACKOFF_S) + 2):
        app.state.dispatcher.process_due()
        clock.now += dt.timedelta(seconds=4000)

    assert adapter.sent == []
    assert app.state.dispatcher.pending() == 0
    body = client.get("/healthz").json()
    # TWO exhausted jobs since CG-86, not one: the check's thread root is a
    # message of its own and rides the same broken transport as the alert it
    # opens the thread for. The property under test is unchanged — an accepted
    # message that never lands is COUNTED — and it now counts both.
    assert body["delivery"]["delivery_failures"] == 2
    assert body["delivery"]["pass_failures"] == 0        # nothing RAISED
    assert body["status"] == "degraded"
    assert any("exhausted the retry ladder" in r for r in body["reasons"])


def test_one_tenants_failing_notify_does_not_strand_anothers_alert(tmp_path):
    """CG-76 §2.7. Measured before the fix: a routeless `job-hunter` check
    aborted the loop, `aiteam-harness`'s alert was NEVER ATTEMPTED, and all
    three checks were marked alerted anyway — so the next scan fired zero."""
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    store = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    for src in ("aitrader", "job-hunter", "aiteam-harness"):
        store.refresh(src, "c", "every:60s", "60s")

    sent = []

    def notify(source, title, body, key, thread_key, severity="alert"):
        if source == "job-hunter":
            raise RuntimeError("no route")
        sent.append((source, severity))
        return True

    monitor = HeartbeatMonitor(store, notify)
    clock.now += dt.timedelta(seconds=300)
    with pytest.raises(RuntimeError):
        monitor.scan_once()

    # Alerts only — every check also opens its thread with a quiet root, and
    # the isolation claim is about the ALERT.
    assert sorted(s for s, sev in sent if sev == "alert") == [
        "aiteam-harness", "aitrader"]
    # The two that succeeded are marked; the one that failed is not, and
    # re-fires on the next scan.
    assert [c.source for c in store.due_alerts()] == ["job-hunter"]
    assert monitor.alerts_undeliverable == 1


def test_a_failing_save_no_longer_suppresses_the_alert(registry, tmp_path, monkeypatch):
    """CG-76 door 1. The alert is now SENT before the mark is attempted, so a
    failing `_save()` costs at most a duplicate on the next scan — never a drop.

    ⚠ This is the scenario CG-74's UAT used, and it now produces a DIFFERENT
    and better result. There, `main` sent zero notifications and answered `ok`
    while the branch sent zero and answered `degraded`. Here the alert is
    actually DELIVERED. `scan_failures` still moves; what it accompanies is no
    longer a lost alert (spec §7.3).

    ⚠ WHERE THE DUPLICATE LANDS: THE NEXT BOOT, NOT THE NEXT SCAN. The plan's
    draft of this test asserted `due_alerts() == 1` immediately after the failed
    save, i.e. an in-PROCESS re-fire. Measured, that is not what `mark_alerted`
    does and it must not be: the marks are applied in memory and `_save()` then
    raises, so the live store is marked and only the DISK is stale. Rolling the
    marks back to get an in-process re-fire would re-notify every scan interval
    for as long as the disk stayed full — the unbounded re-send storm
    `_journal_write` names in as many words, and the failure CG-75 was filed
    for. What the reordering buys is stated exactly by `mark_alerted`'s own
    docstring, which cites `_journal_write`'s wording: "at most one duplicate on
    the next boot". So this test asserts BOTH halves — no in-process storm, and
    a restart that re-alerts.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(app.state.heartbeats, "_save", boom)
    clock.now += dt.timedelta(seconds=300)
    with pytest.raises(OSError):
        app.state.monitor.scan_once()

    app.state.dispatcher.process_due()
    assert len(rendered_as(adapter, "alert")) == 1, \
        "the alert must be sent before the mark"

    # No in-process storm: the live store IS marked, so the next scan is quiet.
    assert app.state.heartbeats.due_alerts() == []
    assert app.state.monitor.scan_once() == 0

    # ...and the durability that was lost shows up where the loss actually is —
    # on disk. A restart re-reads an UNMARKED check and alerts again. That is
    # the duplicate, and it is the whole of the cost.
    rebooted = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    assert len(rebooted.due_alerts()) == 1
    assert [(c.status, c.last_alerted) for c in rebooted.list_all()] == [("ok", "")]


def test_registering_a_check_with_no_alert_route_is_refused(registry, tmp_path):
    """CG-76 §4.2. `aiteam-harness` and `job-hunter` have no `routes:` block in
    the example registry, so this is the live shape, not a contrived one.

    Takes the `registry` fixture without using its return value — the fixture is
    what monkeypatches `T_KEY_AITRADER` into the environment, and without it the
    app would 401 before ever reaching the check this test is about.
    """
    from pathlib import Path

    import chat_gateway.registry as regmod

    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    p = Path(str(tmp_path)) / "routeless.yaml"
    p.write_text(ROUTELESS_REGISTRY_YAML, encoding="utf-8")
    client, _, _ = make_client(regmod.load_registry(p), clock, tmp_path)

    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "weekdays", "grace": "2h"})
    assert r.status_code == 422
    assert "no route for alert" in r.json()["detail"] or \
           "no route" in r.json()["detail"]
    assert "http" not in r.json()["detail"].lower(), "hard rule #2: never a URL"


def test_a_check_whose_source_left_the_registry_is_counted_not_hidden(
        registry, tmp_path):
    """CG-76 door 5. Measured before the fix: renaming the app took the check
    out of BOTH `checks` and `missed` — `checks: 1 -> 0` — while the store
    still held it, still scanned it, and its alert still died through
    `route_for`'s `unknown app` branch. `/healthz` claimed zero dead-man
    coverage, which reads as "nothing to worry about"."""
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
    assert client.get("/healthz").json()["heartbeats"]["checks"] == 1

    # The tenant leaves the registry; the state file is untouched. BOTH the key
    # and the Check's own `source` carry the dead id — `refresh` always writes
    # the two together, `list_for` reads the key and `_checks_orphaned` reads
    # the field, and a fixture that moved only one of them would exercise
    # neither census honestly.
    orphan = app.state.heartbeats._checks.pop(("aitrader", "daily-run"))
    orphan.source = "ghost"
    app.state.heartbeats._checks[("ghost", "daily-run")] = orphan

    body = client.get("/healthz").json()
    assert body["heartbeats"]["checks"] == 0        # still excluded, by design
    assert body["heartbeats"]["checks_orphaned"] == 1
    assert body["status"] == "degraded"
    assert any("NOT a registered app" in r for r in body["reasons"])
    assert "ghost" not in json.dumps(body), "hard rule #5 vs CG-12: count, never name"


def test_a_failed_REPEAT_alert_is_counted_even_though_missed_does_not_move(
        registry, tmp_path):
    """CG-76 door 6 — the worst of the six, and the one that survived the first
    deliberate sweep.

    `heartbeats.missed` is derived from `check.status`, which `due_alerts` set
    to "missed" on the FIRST fire. So when the 24h REPEAT — the alert that
    exists to keep shouting — dies, `missed` was already 1 and did not move.
    Measured on `main`: NOT ONE FIELD in the whole /healthz body changed.

    ⚠ This is why `alerts_undeliverable` counts per ALERT ATTEMPT and never
    references `check.status`. Do not "simplify" it into a derivation from
    check state — that refactor looks like tidying and reopens this door.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    adapter = FakeAdapter()
    client, app, _ = make_client(registry, clock, tmp_path, adapter=adapter)
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})

    # First alert: delivered. `missed` goes 0 -> 1 and now STAYS there.
    clock.now += dt.timedelta(seconds=300)
    assert app.state.monitor.scan_once() == 1
    app.state.dispatcher.process_due()
    assert len(rendered_as(adapter, "alert")) == 1
    assert client.get("/healthz").json()["heartbeats"]["missed"] == 1

    # Chat becomes unreachable, and the 24h REPEAT comes due.
    adapter.fail_times = 99
    clock.now += dt.timedelta(seconds=86401)
    assert app.state.monitor.scan_once() == 1, "the repeat must re-fire"
    for _ in range(len(delivery_module.BACKOFF_S) + 2):
        app.state.dispatcher.process_due()
        clock.now += dt.timedelta(seconds=4000)

    body = client.get("/healthz").json()
    assert len(rendered_as(adapter, "alert")) == 1, "the repeat never landed"
    # THE POINT: `missed` is unchanged — it was already 1 — and on `main` that
    # was the whole of the observable state. Now something else moved.
    assert body["heartbeats"]["missed"] == 1
    assert body["delivery"]["delivery_failures"] == 1
    assert body["status"] == "degraded"
    assert any("exhausted the retry ladder" in r for r in body["reasons"])


def test_mark_alerted_with_nothing_does_not_touch_the_disk(tmp_path):
    store = HeartbeatStore(tmp_path / "hb.json")
    store.refresh("aitrader", "c", "every:60s", "60s")
    before = (tmp_path / "hb.json").stat().st_mtime_ns
    store.mark_alerted([])
    assert (tmp_path / "hb.json").stat().st_mtime_ns == before


# --- CG-76 pre-merge review: what the first cut of the fix broke -------------

def test_an_existing_checks_refresh_survives_its_alert_route_disappearing(
        registry, tmp_path):
    """The §4.2 refusal must NOT fire on a refresh — only on a registration.

    `POST /v1/heartbeat` is both calls; docs/consumers/aitrader.md §2 says so in
    as many words ("Registering and refreshing are the **same call**"). The
    first cut of the A4b guard ran on every call, so an operator removing the
    alert route turned a healthy source's on-schedule pings into 422s.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)

    body = {"check_id": "daily-run", "schedule": "every:60s", "grace": "60s"}
    assert client.post("/v1/heartbeat", headers=AUTH, json=body).status_code == 200

    # An operator edits the registry and the alert route goes away. There is no
    # `default` route in this fixture, so `route_for(..., "alert")` now raises.
    registry.apps["aitrader"].routes.pop("alert")

    clock.now += dt.timedelta(seconds=30)
    r = client.post("/v1/heartbeat", headers=AUTH, json=body)
    assert r.status_code == 200, "a liveness ping is not the moment to refuse"

    # A DIFFERENT check id is a registration, and is still refused.
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "a-new-one", "schedule": "every:60s", "grace": "60s"})
    assert r.status_code == 422


def test_a_broken_alert_route_never_manufactures_an_alert_for_a_live_source(
        registry, tmp_path):
    """⚠ ANTI-REGRESSION for a FALSE ALERT, measured end-to-end on a real server.

    With the refusal applied to every call: route removed -> the source's pings
    422 -> `last_seen` freezes -> the check drifts into `is_missed` -> and the
    moment the route was restored the gateway delivered
    `[ALERT] heartbeat missed: daily-run` for a source that never stopped
    pinging. The dead-man switch must never be the thing that invents the death.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    body = {"check_id": "daily-run", "schedule": "every:60s", "grace": "60s"}
    assert client.post("/v1/heartbeat", headers=AUTH, json=body).status_code == 200

    registry.apps["aitrader"].routes.pop("alert")

    # The source is ALIVE and pinging well inside schedule+grace (60s+60s).
    # Statuses are COLLECTED rather than asserted in the loop, deliberately: the
    # finding this test exists for is the fabricated alert below, and asserting
    # 200 here first would short-circuit before ever reaching it.
    ping_statuses = []
    for _ in range(6):
        clock.now += dt.timedelta(seconds=30)
        ping_statuses.append(
            client.post("/v1/heartbeat", headers=AUTH, json=body).status_code)
        app.state.monitor.scan_once()

    # The operator notices and restores the route. The scan tick lands BEFORE
    # the source's next ping — the two run on independent clocks and nothing
    # orders them — and that ordering is where the fabricated alert was
    # delivered: a check driven into `missed` by refused pings, now routable.
    registry.apps["aitrader"].routes["alert"] = "aitrader-alerts"
    clock.now += dt.timedelta(seconds=30)
    app.state.monitor.scan_once()
    app.state.dispatcher.process_due()

    assert adapter.sent == [], "no alert for a source that never died"

    ping_statuses.append(
        client.post("/v1/heartbeat", headers=AUTH, json=body).status_code)
    hb = client.get("/healthz").json()["heartbeats"]
    assert hb["missed"] == 0
    assert hb["alerts_undeliverable"] == 0
    assert hb["checks_undeliverable"] == 0
    # ...and the cause: every ping was accepted, so `last_seen` kept advancing.
    assert ping_statuses == [200] * 7


def test_the_counters_survive_a_mark_alerted_that_raises(tmp_path, monkeypatch):
    """`mark_alerted`'s `_save()` is unguarded BY DESIGN, so it can raise — and
    while the counter updates sat after it, a scan that both lost an alert and
    hit a full disk discarded the loss permanently: the cumulative count never
    took the increment and the gauge stuck at a stale value, so /healthz went on
    reporting checks as unroutable against a registry that was fine.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    store = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    store.refresh("aitrader", "good", "every:60s", "60s")
    store.refresh("job-hunter", "broken", "every:60s", "60s")

    routed = {"job-hunter": False}

    def notify(source, title, body, key, thread_key, severity="alert"):
        return routed.get(source, True)

    monitor = HeartbeatMonitor(store, notify)
    monkeypatch.setattr(store, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))

    clock.now += dt.timedelta(seconds=300)
    with pytest.raises(OSError):
        monitor.scan_once()

    assert monitor.alerts_undeliverable == 1, "the loss must not be discarded"
    assert monitor.checks_undeliverable == 1

    # The registry is fixed and the disk comes back: the gauge returns to 0
    # while the cumulative history does not.
    monkeypatch.undo()
    routed["job-hunter"] = True
    clock.now += dt.timedelta(seconds=300)
    monitor.scan_once()
    assert monitor.checks_undeliverable == 0
    assert monitor.alerts_undeliverable == 1


def test_a_notify_that_is_accepted_but_not_enqueued_is_reported_as_unaccepted(
        registry, tmp_path):
    """Pins `_monitor_notify`'s `!= "enqueued"` belt-and-braces branch.

    D4 removed the only cause of it by passing no `dedupe_key` from the dead-man
    path, so on today's code the branch is unreachable through `scan_once` — and
    an unreachable branch with no test is one tidy-up away from deletion. Its
    own comment says it is kept because the failure it guards is SILENT: a
    future severity or route change that reintroduces a non-`enqueued` status
    would otherwise have `scan_once` mark the check as alerted on a message
    nobody ever queued. So drive it directly, with a dedupe_key.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    emit = app.state.monitor._notify

    key = "hb:aitrader:c"
    assert emit("aitrader", "heartbeat missed: c", "body", "hb:c", key) is True
    # Second call inside the deduper's window -> {"status": "deduped"} -> the
    # branch. Not an exception, and a 202 to the caller; only the return value
    # distinguishes it from a real acceptance.
    assert emit("aitrader", "heartbeat missed: c", "body", "hb:c", key) is False

    app.state.dispatcher.process_due()
    assert len(adapter.sent) == 1
    statuses = [d["status"] for d in
                client.get("/v1/deliveries", headers=AUTH).json()["deliveries"]]
    assert "failed" in statuses


def test_a_refresh_between_selection_and_marking_leaves_the_check_ok(tmp_path):
    """The recovery race D1 opened, and the property that makes it safe.

    Splitting selection from marking put a real window between `due_alerts()`
    and `mark_alerted()`: a source can come back to life inside it. If the
    revived check were stamped `missed` + `last_alerted=now`, `alert_due` would
    then suppress the next REAL outage for a full `DEFAULT_REPEAT_S` (24h).

    ⚠ IT IS SAFE ONLY BECAUSE `refresh` CONSTRUCTS A NEW `Check` rather than
    mutating the stored one — so `mark_alerted` stamps a now-detached object
    that the store no longer holds. Nothing else asserts that, which is why this
    test says it out loud: "optimizing" `refresh` into an in-place mutation
    looks harmless and silently re-arms this race.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    store = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    store.refresh("aitrader", "daily-run", "every:60s", "60s")

    clock.now += dt.timedelta(seconds=300)
    fired = store.due_alerts()
    assert len(fired) == 1

    # ...the source wakes up and pings before the mark lands.
    clock.now += dt.timedelta(seconds=1)
    revived = store.refresh("aitrader", "daily-run", "every:60s", "60s")
    assert revived is not fired[0], "refresh must not hand back the stored object"

    store.mark_alerted(fired)

    live = store.list_for("aitrader")[0]
    assert (live.status, live.last_alerted) == ("ok", "")
    assert store.due_alerts() == [], "and the revived check is not due"


# --- CG-86: one thread per check, and the messages that go in it -------------
#
# The observed defect was four consecutive days of byte-identical, top-level
# `⚠️ 🔴 [ALERT] heartbeat missed: candle-crawl` messages on a check whose state
# had not moved in seven days — no thread, no delta, no all-clear, and a flat
# daily repeat. Everything below pins one of the four halves of that.
#
# ⚠ THE FIXTURE'S `alert` AND `info` ROUTES ARE TWO DIFFERENT IDENTITIES, and
# that is not incidental — it is the whole of §2's finding. `route_for` is
# `routes.get(severity) or routes.get("default")`, so severity picks the SPACE
# as well as the rendering, and threading is per-space. Several tests here are
# only meaningful because those two resolve differently.

def _drive_to_missed(client, app, clock, check_id="daily-run"):
    """Register a fast check and take it into `missed` with one scan."""
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": check_id, "schedule": "every:60s", "grace": "60s"})
    assert r.status_code == 200
    clock.now += dt.timedelta(seconds=300)
    fired = app.state.monitor.scan_once()
    app.state.dispatcher.process_due()
    return fired


def test_the_first_transition_into_missed_still_alerts(registry, tmp_path):
    """The non-negotiable. CG-86 changed the CADENCE OF REMINDERS, nothing else.

    Escalating backoff, a thread root posted first, and a new title format all
    sit on the path a first miss takes, and any of the three could have delayed
    or swallowed it. `alert_due` returns True unconditionally while
    `last_alerted` is empty — no backoff, no ceiling and no alert count can
    reach that branch — and this is where that is asserted rather than reasoned.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    assert _drive_to_missed(client, app, clock) == 1

    alerts = rendered_as(adapter, "alert")
    assert len(alerts) == 1
    _, msg = alerts[0]
    assert "didn't check in — " in msg.text and " overdue" in msg.text
    assert client.get("/healthz").json()["heartbeats"]["missed"] == 1


def test_every_message_about_one_check_carries_the_same_thread_key(
        registry, tmp_path):
    """Root, first alert, reminder and all-clear — one thread, one key.

    The durable subject is the CHECK, so the key is derived from its identity
    and from nothing that moves. This is the assertion the whole change exists
    to make true: before it, `_monitor_notify` never set `thread_key` at all
    and every dead-man message was a new top-level post.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    _drive_to_missed(client, app, clock)          # root + first alert
    clock.now += dt.timedelta(seconds=DEFAULT_REPEAT_S)
    assert app.state.monitor.scan_once() == 1     # reminder
    app.state.dispatcher.process_due()
    client.post("/v1/heartbeat", headers=AUTH, json={                # all-clear
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
    app.state.dispatcher.process_due()

    assert len(adapter.sent) == 4, "root, alert, reminder, all-clear"
    keys = {m.thread_key for _, m in adapter.sent}
    assert keys == {"hb:aitrader:daily-run"}
    assert all(k for k in keys), "an empty thread_key threads nothing"


def test_every_monitor_message_is_routed_to_the_alert_identity(
        registry, tmp_path):
    """⚠ THE ONE THAT MATTERS MOST (CG-86 §2), and the fixture is the argument.

    `aitrader`'s `info` route points at `aitrader-reports` and its `alert` route
    at `aitrader-alerts` — a DIFFERENT identity, hence a different Chat space in
    production. Threading is per-space. So a thread root or an all-clear that
    was routed by its RENDER severity would post into a room where nobody
    watching the alert would ever see it: not merely a wrong thread, but a
    RESOLVED that closes an alert its reader cannot see. That is why
    `emit_notification` takes `route_severity` and why `_monitor_notify` passes
    `"alert"` for all four messages.

    Two of the four messages here render `info`, so if the decoupling were
    removed this test fails on the identity while every other test in this file
    stays green.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    # The premise, asserted rather than assumed: a fixture whose two routes
    # collapsed to one identity would make everything below vacuous.
    assert registry.route_for("aitrader", "info").name == "aitrader-reports"
    assert registry.route_for("aitrader", "alert").name == "aitrader-alerts"

    _drive_to_missed(client, app, clock)
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
    app.state.dispatcher.process_due()

    assert [i for i, _ in adapter.sent] == ["aitrader-alerts"] * 3
    assert "aitrader-reports" not in [i for i, _ in adapter.sent]
    # ...and two of the three really did RENDER as the quiet severity, which is
    # what makes the routing claim non-trivial.
    assert len(rendered_as(adapter, "info")) == 2
    assert len(rendered_as(adapter, "alert")) == 1


def test_the_thread_root_is_posted_once_per_check_and_not_after_a_refresh(
        registry, tmp_path):
    """⚠ `thread_started` MUST SURVIVE `refresh()`, which builds a brand-new
    `Check` on every call — that is its documented semantics, and it is what
    makes CG-76's selection race safe, so it is not going to change.

    A field left to its `False` default would therefore re-post the thread root
    on EVERY heartbeat ping: aitrader pings on schedule, so that is a Thread
    Title every few minutes, forever. `refresh_seen` carries it over explicitly
    and this is the pin.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    _drive_to_missed(client, app, clock)
    assert len([m for _, m in adapter.sent if "🧵" in m.text]) == 1

    # Recover, then miss again twice over, with refreshes in between.
    for _ in range(3):
        client.post("/v1/heartbeat", headers=AUTH, json={
            "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
        clock.now += dt.timedelta(seconds=300)
        app.state.monitor.scan_once()
        app.state.dispatcher.process_due()

    assert len([m for _, m in adapter.sent if "🧵" in m.text]) == 1, \
        "the thread root opens the thread once, for the life of the check"
    assert app.state.heartbeats.list_for("aitrader")[0].thread_started is True


def _root_failing_monitor(tmp_path, clock, root):
    """A monitor whose THREAD ROOT fails and whose ALERT does not.

    ⚠ THE FAKE DISCRIMINATES ON `severity`, NOT ON `source`, AND THAT IS THE
    WHOLE POINT OF THESE TWO TESTS. Every other notify fake in this file keys
    on `source`, so it fails a check's root and its alert together — which can
    never exercise the case the inner `try` in `scan_once` exists for:
    root-fails, alert-succeeds. Measured before these tests were written:
    deleting that inner `try` left all 506 tests passing.

    `severity` is the RENDER severity, and it is the only thing that
    distinguishes the two messages at this seam — `info` is the quiet thread
    root, `alert` is the alert. Both are ROUTED `alert` (CG-86 D2), so the
    route cannot be the discriminator here either.

    Returns `(monitor, store, seen)`; `root(...)` is what the root call does.
    """
    store = HeartbeatStore(tmp_path / "hb.json", now_fn=clock)
    store.refresh("aitrader", "daily-run", "every:60s", "60s")
    seen: list[tuple[str, str]] = []

    def notify(source, title, body, key, thread_key, *, severity="alert"):
        seen.append((severity, title))
        if severity == "info":
            return root()
        return True

    return HeartbeatMonitor(store, notify), store, seen


def test_a_thread_root_that_RAISES_never_strands_the_check_s_alert(tmp_path):
    """⚠ THE INNER `try` IN `scan_once` IS WHAT THIS PINS, and until this test
    existed nothing did — deleting that `try` left the whole suite green.

    A thread root is DECORATIVE; the alert is the thing this feature exists to
    deliver. If a root that raises could reach the per-check `except`, the
    alert would never be attempted, the check would be counted undeliverable,
    and it would go on failing on every scan for as long as whatever broke the
    root stayed broken — a new CG-76-class silent door opened by the fix for
    one. So the root's failure is captured beside the alert, not in front of
    it.

    Three scans, because one is not enough to show the door stays shut: the
    root is retried on each (its check never latches `thread_started`) and
    fails on each, and the alert lands on each.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    monitor, store, seen = _root_failing_monitor(
        tmp_path, clock, lambda: (_ for _ in ()).throw(RuntimeError("root refused")))

    clock.now += dt.timedelta(seconds=300)
    # The waits are `repeat_after(alert_count)` exactly — 1d after the first
    # alert, 2d after the second (CG-86 D5).
    for n, wait in enumerate((0, DEFAULT_REPEAT_S, 2 * DEFAULT_REPEAT_S)):
        clock.now += dt.timedelta(seconds=wait)
        # `scan_once` re-raises the root's failure, so /healthz still degrades
        # through `scan_failures` — the root is not swallowed, only deferred.
        with pytest.raises(RuntimeError, match="root refused"):
            monitor.scan_once()
        severities = [s for s, _ in seen]
        assert severities.count("alert") == n + 1, "the alert must still fire"
        assert severities.count("info") == n + 1, "and the root is re-attempted"

    check = store.list_for("aitrader")[0]
    assert check.alert_count == 3, "every alert was accepted and marked"
    assert check.thread_started is False, \
        "a root that never lands must never latch as started"
    # ⚠ A FAILED ROOT IS NOT A FAILED ALERT. `alerts_undeliverable` counts
    # alert ATTEMPTS not accepted for delivery; no alert was lost here, and a
    # root fed into that counter would inflate the dropped-ALERT number with
    # something no alert was lost to.
    assert monitor.alerts_undeliverable == 0
    assert monitor.checks_undeliverable == 0


def test_a_thread_root_that_is_REFUSED_never_strands_the_check_s_alert(tmp_path):
    """The same isolation for the OTHER failure shape: a root that returns
    `False` — refused for want of a route, or deduped — rather than raising.

    ⚠ THIS ARM DOES **NOT** PIN THE INNER `try`, AND SAYING SO IS THE POINT.
    A `False` raises nothing, so the `try` is not on its path and deleting it
    leaves this test green — measured, not assumed. What this pins is the
    neighbouring property, which no test covered either: the root's RETURN
    VALUE does not gate the alert. A `continue` or an early `return` on a
    falsy root would strand the alert exactly as a propagating raise would,
    and would look like tidying.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 12, 0, tzinfo=UTC))
    monitor, store, seen = _root_failing_monitor(tmp_path, clock, lambda: False)

    clock.now += dt.timedelta(seconds=300)
    for n, wait in enumerate((0, DEFAULT_REPEAT_S, 2 * DEFAULT_REPEAT_S)):
        clock.now += dt.timedelta(seconds=wait)
        assert monitor.scan_once() == 1, "one alert accepted, every scan"
        severities = [s for s, _ in seen]
        assert severities.count("alert") == n + 1
        assert severities.count("info") == n + 1

    check = store.list_for("aitrader")[0]
    assert check.alert_count == 3
    assert check.thread_started is False, \
        "a refused root must never latch as started"
    assert monitor.alerts_undeliverable == 0
    assert monitor.checks_undeliverable == 0


def test_a_healthy_refresh_of_an_ok_check_delivers_nothing(registry, tmp_path):
    """⚠ THE HIGHEST-RISK LINE IN CG-86, and the reason D6 is transition-only.

    Registering and refreshing are the same call and aitrader pings on
    schedule, so an all-clear condition that is even slightly too wide posts to
    Chat on every ping. Zero sends across a registration and several healthy
    refreshes is the only assertion that catches that, and it must stay exact —
    "not many" would pass for a condition that fired one ping in ten.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    body = {"check_id": "daily-run", "schedule": "every:60s", "grace": "60s"}
    for _ in range(6):
        assert client.post("/v1/heartbeat", headers=AUTH, json=body).status_code == 200
        clock.now += dt.timedelta(seconds=30)
        assert app.state.monitor.scan_once() == 0
        app.state.dispatcher.process_due()

    assert adapter.sent == [], "a live source must produce no chat traffic at all"
    assert app.state.dispatcher.pending() == 0
    assert client.get("/v1/deliveries", headers=AUTH).json()["deliveries"] == []


def test_a_missed_check_that_refreshes_delivers_exactly_one_recovery(
        registry, tmp_path):
    """RESOLVED, threaded under the alert it closes, rendered `info`.

    There was no all-clear path in `src/` at all before CG-86 — a missed -> ok
    transition delivered nothing and `refresh()` silently reset `status`. It is
    rendered `info` because the policy routes RESOLVED to the quiet lane, and
    that is only safe BECAUSE it threads under an alert the reader was already
    notified about; see the routing test above for the other half.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    _drive_to_missed(client, app, clock)
    before = len(adapter.sent)

    clock.now += dt.timedelta(seconds=120)
    assert client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s",
        "grace": "60s"}).status_code == 200
    app.state.dispatcher.process_due()

    new = adapter.sent[before:]
    assert len(new) == 1, "exactly one all-clear, and only on the transition"
    ident, msg = new[0]
    assert ident == "aitrader-alerts"
    assert msg.text.startswith(severity_prefix("info"))
    assert msg.thread_key == "hb:aitrader:daily-run"
    assert "back to normal after 7m" in msg.text
    assert "Action: none" in msg.text

    # A second refresh, now that the check is `ok`, adds nothing.
    client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s"})
    app.state.dispatcher.process_due()
    assert len(adapter.sent) == before + 1


def test_a_pre_CG_86_missed_row_that_refreshes_posts_no_orphan_all_clear(
        registry, tmp_path):
    """⚠ THE DEPLOY TRANSITION, and it is the one shape `status == "missed"`
    alone gets wrong.

    A `heartbeats.json` row written by the previous release loads with
    `status: "missed"`, `thread_started=False` and `alert_count=0`: it was
    alerted, but by a build that posted no thread root and set no thread key.
    If it refreshes before the next scan, an all-clear gated on the status
    alone would be the FIRST message ever posted on that thread key — a
    `RESOLVED` starting its own thread, which is the exact rule CG-86 cites.

    `previous.alert_count > 0` is what suppresses it, and nothing is lost:
    before this PR a recovery delivered nothing at all, so the migrated row
    keeps precisely the behaviour it already had. The check is suppressed, not
    broken — the second half of this test drives it missed again and watches
    the thread open normally.
    """
    path = tmp_path / "hb.json"
    path.write_text(json.dumps({"checks": [{
        "source": "aitrader", "check_id": "daily-run", "schedule": "every:60s",
        "grace": "60s", "tz": "America/New_York",
        "last_seen": "2026-07-24T20:30:00+00:00",
        "last_alerted": "2026-07-27T23:00:00+00:00", "status": "missed",
    }]}), encoding="utf-8")

    clock = Clock(dt.datetime(2026, 7, 28, 12, 0, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    migrated = app.state.heartbeats.list_for("aitrader")[0]
    assert (migrated.status, migrated.thread_started, migrated.alert_count) == \
        ("missed", False, 0), "the premise: this is what a pre-CG-86 row loads as"

    body = {"check_id": "daily-run", "schedule": "every:60s", "grace": "60s"}
    assert client.post("/v1/heartbeat", headers=AUTH, json=body).status_code == 200
    app.state.dispatcher.process_due()

    assert adapter.sent == [], "an all-clear here would start its own thread"
    assert client.get("/v1/deliveries", headers=AUTH).json()["deliveries"] == []

    # Suppressed, not broken: the very next outage opens the thread and alerts
    # in the normal way, and its recovery is threaded because by then there is
    # something of ours for it to close.
    clock.now += dt.timedelta(seconds=300)
    assert app.state.monitor.scan_once() == 1
    app.state.dispatcher.process_due()
    assert len(rendered_as(adapter, "info")) == 1     # the thread root
    assert len(rendered_as(adapter, "alert")) == 1    # the alert
    client.post("/v1/heartbeat", headers=AUTH, json=body)
    app.state.dispatcher.process_due()
    assert len(rendered_as(adapter, "info")) == 2, "now the all-clear IS owed"


def test_a_check_whose_ROOT_failed_but_whose_ALERT_landed_still_gets_its_all_clear(
        registry, tmp_path):
    """⚠ WHY THE GATE IS `alert_count`, NOT `not previous.thread_started`.

    `thread_started` is `False` in two states that look identical from the
    field and are opposite in fact: no thread exists (the pre-CG-86 row above),
    and a thread DOES exist because the alert created it after its root failed
    — the adapter posts with `REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`, so an
    alert on an unopened key opens it. `scan_once`'s inner `try` exists
    precisely so that combination can happen.

    Gating on `not previous.thread_started` would swallow the all-clear for the
    alert the reader is actually looking at. `alert_count` increments only in
    `mark_alerted`, i.e. only once a threaded alert was ACCEPTED, so it answers
    the question that matters — is there a message of ours on this thread for
    this to close?
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    body = {"check_id": "daily-run", "schedule": "every:60s", "grace": "60s"}
    assert client.post("/v1/heartbeat", headers=AUTH, json=body).status_code == 200

    # Break the ROOT only. The recovery notice does not go through
    # `monitor._notify` at all — `refresh_heartbeat` calls the shared
    # `_monitor_notify` closure directly — so this cannot mask the assertion.
    original = app.state.monitor._notify

    def root_refusing(source, title, body_, key, thread_key, *, severity="alert"):
        if severity == "info":
            raise RuntimeError("root refused")
        return original(source, title, body_, key, thread_key, severity=severity)

    app.state.monitor._notify = root_refusing
    clock.now += dt.timedelta(seconds=300)
    with pytest.raises(RuntimeError, match="root refused"):
        app.state.monitor.scan_once()
    app.state.monitor._notify = original
    app.state.dispatcher.process_due()

    check = app.state.heartbeats.list_for("aitrader")[0]
    assert (check.status, check.thread_started, check.alert_count) == \
        ("missed", False, 1), "the state the simpler gate would have misread"
    assert len(rendered_as(adapter, "alert")) == 1
    assert rendered_as(adapter, "info") == [], "the root never landed"

    clock.now += dt.timedelta(seconds=120)
    assert client.post("/v1/heartbeat", headers=AUTH, json=body).status_code == 200
    app.state.dispatcher.process_due()

    (ident, msg), = rendered_as(adapter, "info")
    assert ident == "aitrader-alerts"
    assert "back to normal after" in msg.text
    assert msg.thread_key == "hb:aitrader:daily-run", \
        "and it closes the alert's own thread, which the alert opened"


def test_a_recovery_that_raises_does_not_fail_the_heartbeat_request(
        registry, tmp_path, monkeypatch):
    """⚠ REFRESHING **IS** THE LIVENESS PING, so nothing in the all-clear may
    fail it.

    A 5xx here freezes `last_seen`, drives the check into `is_missed`, and the
    gateway then delivers a missed-check alert for a source that never stopped
    pinging — the fabricated outage `refresh_heartbeat`'s own comment records as
    measured end-to-end against a real server.

    Both arms, because they fail in different places: the DELIVERY arm (the
    queue refuses the message) and the COMPOSITION arm (`heartbeats.json` is
    validated nowhere on load, so a corrupted `last_seen` makes the elapsed
    delta raise while it is being formatted — which is why the composition sits
    inside the guard rather than above it).
    """
    import chat_gateway.service as service_module

    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    body = {"check_id": "daily-run", "schedule": "every:60s", "grace": "60s"}

    # --- delivery arm ---
    # ⚠ Restored by hand, NOT by `monkeypatch.undo()`: the `registry` fixture
    # shares this test's `monkeypatch` object, so an undo would also unset
    # `T_KEY_AITRADER` and every later request would 401 instead of asserting
    # what it was written to assert.
    _drive_to_missed(client, app, clock)
    original_enqueue = app.state.dispatcher.enqueue
    app.state.dispatcher.enqueue = \
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("queue down"))
    r = client.post("/v1/heartbeat", headers=AUTH, json=body)
    assert r.status_code == 200, "the liveness ping outranks the all-clear"
    assert app.state.heartbeats.list_for("aitrader")[0].status == "ok"
    app.state.dispatcher.enqueue = original_enqueue

    rows = client.get("/v1/deliveries", headers=AUTH).json()["deliveries"]
    failed = [d for d in rows if d["status"] == "failed"]
    assert len(failed) == 1 and "recovery notice not sent" in failed[0]["detail"]
    # hard rule #2 / CG-29: the failure names a TYPE, never a URL or a payload.
    assert failed[0]["detail"].endswith("RuntimeError")

    # --- composition arm ---
    _drive_to_missed(client, app, clock, check_id="second-run")
    monkeypatch.setattr(service_module, "recovery_message",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("bad last_seen")))
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "second-run", "schedule": "every:60s", "grace": "60s"})
    assert r.status_code == 200


def test_the_missed_alert_backs_off_one_day_then_two_then_four_then_weekly(
        registry, tmp_path):
    """CG-86 D5. Each wait is exactly `repeat_after(alerts_so_far)`.

    Asserted at both edges of every window — one second short is silent, one
    second past fires — so a rung that quietly reverted to the flat 24h window
    fails on the "still silent" half rather than passing by luck.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    base = DEFAULT_REPEAT_S

    assert _drive_to_missed(client, app, clock) == 1        # alert 1

    for expected in (base, 2 * base, 4 * base, MAX_REPEAT_S, MAX_REPEAT_S):
        clock.now += dt.timedelta(seconds=expected - 1)
        assert app.state.monitor.scan_once() == 0, f"early at {expected}s"
        clock.now += dt.timedelta(seconds=1)
        assert app.state.monitor.scan_once() == 1, f"due at {expected}s"

    app.state.dispatcher.process_due()
    assert len(rendered_as(adapter, "alert")) == 6
    assert app.state.heartbeats.list_for("aitrader")[0].alert_count == 6


def test_four_consecutive_days_no_longer_produce_four_identical_alerts(
        registry, tmp_path):
    """The observed defect, reproduced as a scenario and shown not to recur.

    Four daily scans over a check whose state never moves used to emit four
    byte-identical top-level messages. Now: three, in one thread, with three
    different elapsed deltas in their titles — so no two are the same message,
    which is what makes a reminder policy-legal rather than an "unchanged
    state" post.
    """
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)

    _drive_to_missed(client, app, clock)                     # day 0
    for _ in range(4):                                       # days 1..4
        clock.now += dt.timedelta(days=1)
        app.state.monitor.scan_once()
    app.state.dispatcher.process_due()

    alerts = [m for _, m in rendered_as(adapter, "alert")]
    assert len(alerts) == 3, "day 0, day 1, day 3 — not four in a row"
    titles = [m.text for m in alerts]
    assert len(set(titles)) == 3, "no two reminders may be byte-identical"
    assert {m.thread_key for m in alerts} == {"hb:aitrader:daily-run"}


def test_a_dead_man_title_leads_with_the_source_and_carries_no_severity(
        registry, tmp_path):
    """The policy's title rule, on all four messages this path can emit.

    ⚠ NO SEVERITY WORD AND NO SEVERITY EMOJI, because the gateway's own
    `severity_prefix()` is prepended by the renderer — a title carrying its own
    would render it twice, which is what the observed
    `⚠️ 🔴 [ALERT] heartbeat missed: …` was.

    ⚠ AND LEADING WITH `[<source>]` HAS A SECOND PAYOFF: a check misfiled under
    the wrong project announces it in its own title. The observed `candle-crawl`
    was registered under `aitrader` while nothing in aitrader produced it.
    """
    now = dt.datetime(2026, 8, 31, 15, 47, 52, tzinfo=UTC)
    check = Check(source="aitrader", check_id="candle-crawl",
                  schedule="every:15m", grace="45m",
                  last_seen="2026-08-24T14:45:55+00:00")
    fired = Check(**{**check.__dict__, "alert_count": 3})

    titles = [thread_root_message(check)[0], alert_message(check, now)[0],
              alert_message(fired, now)[0], recovery_message(check, now)[0]]
    for title in titles:
        assert title.startswith("[aitrader] "), title
        for severity in ("alert", "warning", "info"):
            assert severity.upper() not in title
            assert SEVERITY_EMOJI[severity] not in title
        assert len(title) <= MAX_TITLE_LEN

    assert titles[0] == "[aitrader] 🧵 candle-crawl — check-in watch"
    assert titles[1] == "[aitrader] candle-crawl didn't check in — 7d01h overdue"
    assert titles[2] == "[aitrader] candle-crawl didn't check in — still missing, 7d01h"
    assert titles[3] == "[aitrader] candle-crawl — back to normal after 7d01h"

    # Every message names its action, including when it is `none` — silence is
    # not information. The alert does it with its "What to do:" list. Every
    # reply keeps its UTC stamp, on the closing `Details:` line only.
    for body in (alert_message(check, now)[1], alert_message(fired, now)[1]):
        assert "\nWhat to do:\n1. " in body
    assert "\nAction: none — this closes the alert above.\n" in \
        recovery_message(check, now)[1]
    assert "\nAction: none — this message opens the thread.\n" in \
        thread_root_message(check)[1]
    for body in (alert_message(check, now)[1], alert_message(fired, now)[1],
                 recovery_message(check, now)[1]):
        last = body.splitlines()[-1]
        assert last.startswith("Details: check candle-crawl, every:15m, grace 45m, ")
        assert last.endswith("2026-08-31T15:47:52Z.")
        assert body.count("2026-08-31T15:47:52Z") == 1, "UTC on the Details line only"


def test_an_overlong_thread_key_is_capped_and_still_distinguishes(registry):
    """⚠ CG-86 D1, and the cap is a DROPPED-ALERT guard rather than tidiness.

    `Notification.thread_key` is `max_length=128` and `HeartbeatIn.check_id`
    allows 100, while nothing anywhere caps an app id — the registry does not.
    A `ValidationError` raised inside `_monitor_notify` is not an
    `HTTPException`, so it would escape to `scan_once`'s per-check `except`, be
    counted undeliverable, and the alert would never be sent FOR THE LIFE OF
    THAT CHECK: a new CG-76-class silent door opened by the fix for one.
    """
    source = "a-very-long-application-identifier-" * 2
    check_id = "c" * 100
    key = thread_key_for(source, check_id)
    assert len(key) == MAX_THREAD_KEY_LEN
    assert Notification(severity="alert", title="t", thread_key=key)

    # Two inputs that share a 128-character prefix must not share a thread —
    # the digest is over the FULL key, which is what the colliding pair differs
    # in, never over the truncated head, which is what they have in common.
    other = thread_key_for(source, check_id + "-second")
    assert other != key and len(other) == MAX_THREAD_KEY_LEN
    assert key[:100] == other[:100], "the collision this guards is real"

    # And a key that fits is left exactly alone — no digest, no truncation.
    assert thread_key_for("aitrader", "daily-run") == "hb:aitrader:daily-run"


def test_the_composition_caps_match_the_notification_model():
    """`heartbeat.py` composes for a model it deliberately does not import.

    Keeping the render layer out of this module's imports costs two written-down
    numbers, so they are pinned against the real pydantic fields here. A
    `max_length` lowered in `notifications.py` without this would silently
    re-open the dropped-alert door the caps exist to close.
    """
    def max_len(field):
        return next(m.max_length for m in Notification.model_fields[field].metadata
                    if hasattr(m, "max_length"))

    assert MAX_THREAD_KEY_LEN == max_len("thread_key")
    assert MAX_TITLE_LEN == max_len("title")


def test_repeat_after_escalates_and_ceilings():
    assert repeat_after(0) == DEFAULT_REPEAT_S      # nothing sent yet
    assert repeat_after(1) == DEFAULT_REPEAT_S
    assert repeat_after(2) == 2 * DEFAULT_REPEAT_S
    assert repeat_after(3) == 4 * DEFAULT_REPEAT_S
    assert repeat_after(4) == MAX_REPEAT_S          # 8d would exceed the week
    assert repeat_after(99) == MAX_REPEAT_S
    assert repeat_after(2, base=60) == 120
    # ⚠ IT ONLY EVER LENGTHENS, which is what preserves
    # `test_repeat_window_must_exceed_the_dedupe_window` a fortiori.
    assert all(repeat_after(n) >= DEFAULT_REPEAT_S for n in range(0, 40))


def test_format_elapsed_at_every_unit_boundary():
    """Two significant units, truncating, in the policy's own spelling.

    Truncating rather than rounding is the load-bearing half: `1d23h59m` must
    read `1d23h`, because a duration that has not reached the next unit must
    never be reported as though it had.
    """
    assert format_elapsed(0) == "0s"
    assert format_elapsed(59) == "59s"
    assert format_elapsed(60) == "1m"
    assert format_elapsed(3599) == "59m"
    assert format_elapsed(3600) == "1h00m"
    assert format_elapsed(8040) == "2h14m"          # the policy's own example
    assert format_elapsed(86399) == "23h59m"
    assert format_elapsed(86400) == "1d00h"
    assert format_elapsed(802800) == "9d07h"        # the policy's own example
    assert format_elapsed(MAX_REPEAT_S) == "7d00h"
    assert format_elapsed(-5) == "0s", "a backwards clock renders no minus sign"


def test_a_heartbeats_json_carrying_an_UNKNOWN_key_still_loads(tmp_path):
    """⚠ THE ROLLBACK DIRECTION, AND IT POINTS FORWARD — see `_load`'s
    docstring for what it cannot do.

    `Check(**row)` makes every field addition a BOOT failure for the previous
    image: `create_app` builds the store, the store loads the file, and an
    unexpected keyword raises before the app exists. CG-86 added two fields, so
    a rollback to a pre-CG-86 image is exactly that failure — and nothing
    committed now can fix an image that already shipped.

    What is fixable is the NEXT one. From this release on, an unknown key is
    dropped rather than fatal, so a state file written by a newer image still
    loads here. The unknown key below stands in for that future field.

    ⚠ THE KEY SET IS FILTERED, NOT THE VALUES. `status` below is a real field
    with a real value and survives; nothing here validates it.
    """
    path = tmp_path / "hb.json"
    path.write_text(json.dumps({"checks": [{
        "source": "aitrader", "check_id": "daily-run", "schedule": "every:60s",
        "grace": "60s", "tz": "America/New_York",
        "last_seen": "2026-07-24T20:30:00+00:00",
        "last_alerted": "2026-07-27T23:00:00+00:00", "status": "missed",
        "thread_started": True, "alert_count": 4,
        # A field some later release adds, that this one has never heard of.
        "escalation_tier": "paging",
    }]}), encoding="utf-8")

    check = HeartbeatStore(path).list_for("aitrader")[0]
    assert (check.status, check.thread_started, check.alert_count) == \
        ("missed", True, 4), "every KNOWN field survives the filter"
    assert not hasattr(check, "escalation_tier")
    # And the row it did not understand is not written back out — `_save`
    # serialises the dataclass, so the unknown key is dropped on the next
    # write. Recorded rather than fixed: preserving it would mean carrying an
    # unvalidated blob through a file this gateway is the only writer of.
    assert "escalation_tier" not in json.dumps(
        {"checks": [check.__dict__]})


def test_a_heartbeats_json_written_before_CG_86_still_loads(tmp_path):
    """The on-disk shape gained two fields, and an upgrade must not lose checks.

    `HeartbeatStore._load` builds a `Check` from a row's known keys, so a row
    written by the previous release — no `thread_started`, no `alert_count` —
    loads only because both defaults exist. This test asserts the LOAD, and
    nothing else; ⚠ it used to claim the migration behaviour too ("an existing
    missed check re-opens its thread once"), which is true only on the
    miss-again path and is exercised nowhere here. Corrected 2026-08-31 in
    CG-86's pre-merge review.

    Where the two migration paths ARE pinned:

    - miss again — the check has no thread, so its next alert opens one and its
      ladder restarts at 1d, the pre-CG-86 cadence
      (`test_the_thread_root_is_posted_once_per_check_and_not_after_a_refresh`
      covers the once-per-check half).
    - refresh first — `alert_count == 0` suppresses the all-clear, so a
      `RESOLVED` cannot be the first message on a thread key nothing has ever
      posted to
      (`test_a_pre_CG_86_missed_row_that_refreshes_posts_no_orphan_all_clear`).
    """
    path = tmp_path / "hb.json"
    path.write_text(json.dumps({"checks": [{
        "source": "aitrader", "check_id": "daily-run", "schedule": "weekdays",
        "grace": "2h", "tz": "America/New_York",
        "last_seen": "2026-07-24T20:30:00+00:00",
        "last_alerted": "2026-07-27T23:00:00+00:00", "status": "missed",
    }]}), encoding="utf-8")

    check = HeartbeatStore(path).list_for("aitrader")[0]
    assert (check.status, check.thread_started, check.alert_count) == \
        ("missed", False, 0)
    assert check.thread_key() == "hb:aitrader:daily-run"


# --- plain-English dead-man messages (owner request, 2026-11-20) -------------
#
# The owner approved one shape for a missed-check alert: what is wrong first,
# in the check's own time zone; why it matters; what to do; the next reminder;
# then one `Details:` line holding the check id, schedule, grace and the UTC
# stamp. Four optional, app-written display fields feed it. These tests pin the
# shape with and without those fields, the time-zone rendering, the field
# limits, and that state files written before the fields existed still load.

SPREADS_STEPS = [
    "Open trader2-spreads.log on the appserver (/srv/trader2/data/logs).",
    "If the job ran but this check didn't refresh, the chat gateway may be down.",
    "It runs again next weekday at 12:20.",
]
SPREADS_WHY = ("Practice Money's fill check uses these quotes; without them it "
               "falls back to older ones.")


def _spreads_check(**over) -> Check:
    """The owner's approved example, as a `Check`: last seen Thu 15:21 New York."""
    fields_ = dict(source="aitrader", check_id="trader2-stock-spreads",
                   schedule="weekdays", grace="3h", tz="America/New_York",
                   last_seen="2026-11-19T20:21:00+00:00",
                   name="Stock spreads job",
                   description="The stock-spreads job on the appserver",
                   why=SPREADS_WHY, steps=list(SPREADS_STEPS))
    fields_.update(over)
    return Check(**fields_)


SPREADS_NOW = dt.datetime(2026, 11, 20, 23, 26, 35, tzinfo=UTC)  # Fri 18:26 NY


def test_the_alert_with_every_display_field_matches_the_approved_shape():
    title, body = alert_message(_spreads_check(), SPREADS_NOW)
    assert title == "[aitrader] Stock spreads job didn't check in — 1d03h overdue"
    assert body == (
        "The stock-spreads job on the appserver last checked in Thu 19 Nov 15:21 "
        "(New York). It should have checked in again by Fri 20 Nov 18:21.\n"
        "\n"
        f"Why it matters: {SPREADS_WHY}\n"
        "\n"
        "What to do:\n"
        f"1. {SPREADS_STEPS[0]}\n"
        f"2. {SPREADS_STEPS[1]}\n"
        f"3. {SPREADS_STEPS[2]}\n"
        "\n"
        "Next reminder: Sat 18:26 if still missing.\n"
        "Details: check trader2-stock-spreads, weekdays, grace 3h, "
        "2026-11-20T23:26:35Z."
    )


def test_the_alert_without_display_fields_says_the_plain_default():
    """aitrader is frozen and will never send the fields; its alert must still
    read as plain English, and still tell the reader what to do."""
    bare = _spreads_check(name="", description="", why="", steps=[])
    title, body = alert_message(bare, SPREADS_NOW)
    assert title == "[aitrader] trader2-stock-spreads didn't check in — 1d03h overdue"
    assert body == (
        "The check trader2-stock-spreads last checked in Thu 19 Nov 15:21 "
        "(New York). It should have checked in again by Fri 20 Nov 18:21.\n"
        "\n"
        "What to do:\n"
        f"1. {DEFAULT_STEPS[0]}\n"
        f"2. {DEFAULT_STEPS[1]}\n"
        "\n"
        "Next reminder: Sat 18:26 if still missing.\n"
        "Details: check trader2-stock-spreads, weekdays, grace 3h, "
        "2026-11-20T23:26:35Z."
    )
    assert "Why it matters" not in body


def test_a_name_without_a_description_leads_the_sentence_as_written():
    """App text is shown as written — re-casing `eBay` would make `EBay`."""
    title, body = alert_message(
        _spreads_check(description="", name="eBay sync job"), SPREADS_NOW)
    assert title.startswith("[aitrader] eBay sync job didn't check in — ")
    assert body.startswith("eBay sync job last checked in Thu 19 Nov 15:21")


def test_a_reminder_says_still_missing_and_counts_itself():
    later = SPREADS_NOW + dt.timedelta(days=1)
    title, body = alert_message(_spreads_check(alert_count=1), later)
    assert title == "[aitrader] Stock spreads job didn't check in — still missing, 2d03h"
    # The second rung is two days out, so the reminder after this one is Monday.
    assert "\nNext reminder: Mon 18:26 if still missing.\n" in body
    assert body.splitlines()[-1] == (
        "Details: check trader2-stock-spreads, weekdays, grace 3h, reminder 1, "
        "2026-11-21T23:26:35Z.")


def test_a_reminder_a_week_out_names_its_date():
    """At the weekly ceiling a weekday alone would name today."""
    _, body = alert_message(_spreads_check(alert_count=4), SPREADS_NOW)
    assert "\nNext reminder: Fri 27 Nov 18:26 if still missing.\n" in body


def test_the_recovery_says_it_is_fine_and_for_how_long_it_was_missing():
    back = dt.datetime(2026, 11, 21, 14, 2, tzinfo=UTC)  # Sat 09:02 NY
    title, body = recovery_message(_spreads_check(alert_count=1), back)
    assert title == "[aitrader] Stock spreads job — back to normal after 1d17h"
    assert body == (
        "The stock-spreads job on the appserver checked in again at Sat 21 Nov 09:02 "
        "(New York). It is back to normal after 1d17h without a check-in.\n"
        "\n"
        "Action: none — this closes the alert above.\n"
        "Details: check trader2-stock-spreads, weekdays, grace 3h, "
        "2026-11-21T14:02:00Z."
    )


def test_the_recovery_without_display_fields():
    back = dt.datetime(2026, 11, 21, 14, 2, tzinfo=UTC)
    title, body = recovery_message(
        _spreads_check(name="", description="", why="", steps=[]), back)
    assert title == "[aitrader] trader2-stock-spreads — back to normal after 1d17h"
    assert body.startswith("The check trader2-stock-spreads checked in again at "
                           "Sat 21 Nov 09:02 (New York).")


def test_the_thread_root_with_and_without_display_fields():
    title, body = thread_root_message(_spreads_check())
    assert title == "[aitrader] 🧵 Stock spreads job — check-in watch"
    assert body == (
        "The stock-spreads job on the appserver should check in on weekdays. "
        "If it is more than 3h late, an alert follows in this thread.\n"
        "Closes when: it checks in again, or this check is deleted.\n"
        "Action: none — this message opens the thread.\n"
        "Details: check trader2-stock-spreads, weekdays, grace 3h, "
        "tz America/New_York, thread hb:aitrader:trader2-stock-spreads."
    )
    title, body = thread_root_message(
        _spreads_check(name="", description="", schedule="every:15m"))
    assert title == "[aitrader] 🧵 trader2-stock-spreads — check-in watch"
    assert body.startswith("The check trader2-stock-spreads should check in every 15m.")


def test_local_times_follow_the_zone_across_a_dst_change():
    """New York leaves daylight time at 02:00 on Sun 1 Nov 2026. The same UTC
    hour reads one hour earlier on the wall clock after the change."""
    assert format_local(dt.datetime(2026, 10, 31, 13, 0, tzinfo=UTC),
                        "America/New_York") == "Sat 31 Oct 09:00"
    assert format_local(dt.datetime(2026, 11, 1, 13, 0, tzinfo=UTC),
                        "America/New_York") == "Sun 1 Nov 08:00"
    assert format_local(dt.datetime(2026, 11, 1, 13, 0, tzinfo=UTC),
                        "America/New_York", short=True) == "Sun 08:00"


def test_an_alert_whose_outage_spans_the_dst_change_reads_in_wall_clock_time():
    """Last seen Fri 16:00 EDT; the weekend rolls the due time to Monday 16:00,
    which is EST by then, so the deadline reads 18:00 on the wall clock."""
    check = Check(source="aitrader", check_id="close-run", schedule="weekdays",
                  grace="2h", last_seen="2026-10-30T20:00:00+00:00")
    _, body = alert_message(check, dt.datetime(2026, 11, 2, 23, 5, tzinfo=UTC))
    assert body.startswith(
        "The check close-run last checked in Fri 30 Oct 16:00 (New York). "
        "It should have checked in again by Mon 2 Nov 18:00.")


def test_the_zone_is_named_by_its_city_and_a_bad_zone_falls_back_to_utc():
    london = _spreads_check(tz="Europe/London", schedule="daily")
    assert "Thu 19 Nov 20:21 (London)" in alert_message(london, SPREADS_NOW)[1]
    utc = _spreads_check(tz="UTC", schedule="daily")
    assert "Thu 19 Nov 20:21 (UTC)" in alert_message(utc, SPREADS_NOW)[1]
    # A hand-edited state file must degrade the message, never drop the alert.
    bad = _spreads_check(tz="Not/AZone", schedule="daily")
    assert "Thu 19 Nov 20:21 (UTC)" in alert_message(bad, SPREADS_NOW)[1]


def test_corrupt_display_fields_degrade_to_the_plain_message():
    """`_load` validates nothing, and a composer that raises drops the alert."""
    odd = _spreads_check(name=5, description=None, why=["x"], steps="open the log")
    title, body = alert_message(odd, SPREADS_NOW)
    assert title.startswith("[aitrader] trader2-stock-spreads didn't check in")
    assert f"1. {DEFAULT_STEPS[0]}" in body
    assert "Why it matters" not in body
    assert thread_root_message(odd)[0].startswith("[aitrader] 🧵 trader2-stock-spreads")
    assert recovery_message(odd, SPREADS_NOW)[0].startswith(
        "[aitrader] trader2-stock-spreads — back to normal")


def test_every_display_field_at_its_limit_renders_without_truncation():
    full = _spreads_check(check_id="c" * 100, name="N" * MAX_NAME_LEN,
                          description="D" * MAX_DESCRIPTION_LEN, why="W" * MAX_WHY_LEN,
                          steps=["S" * MAX_STEP_LEN] * MAX_STEPS)
    title, body = alert_message(full, SPREADS_NOW)
    assert len(title) <= MAX_TITLE_LEN
    assert len(body) < MAX_BODY_LEN and body.endswith("2026-11-20T23:26:35Z.")
    assert Notification(severity="alert", title=title, body=body)
    for title, body in (thread_root_message(full), recovery_message(full, SPREADS_NOW)):
        assert not body.endswith("…")
        assert Notification(severity="info", title=title, body=body)


def test_an_unbounded_schedule_cannot_push_a_body_past_the_model():
    """`every:0…01d` parses at any width and neither `schedule` nor `grace` is
    length-bounded, so the composer caps the body. A body over the model's
    limit raises inside `_monitor_notify` and the alert is never sent."""
    wide = _spreads_check(schedule="every:" + "0" * 4200 + "1d")
    for compose, severity in ((lambda c: alert_message(c, SPREADS_NOW), "alert"),
                              (thread_root_message, "info"),
                              (lambda c: recovery_message(c, SPREADS_NOW), "info")):
        title, body = compose(wide)
        assert body.endswith("…")
        assert Notification(severity=severity, title=title, body=body)


def test_the_body_caps_match_the_notification_model():
    """Same pin as `test_the_composition_caps_match_the_notification_model`."""
    body_max = next(m.max_length for m in Notification.model_fields["body"].metadata
                    if hasattr(m, "max_length"))
    assert MAX_BODY_LEN == body_max
    assert MAX_INFO_COMBINED_LEN == info_max_combined_length()


def test_display_fields_are_stored_persisted_and_replaced_by_each_refresh(
        registry, tmp_path):
    clock = Clock(dt.datetime(2026, 11, 19, 20, 21, tzinfo=UTC))
    client, app, _ = make_client(registry, clock, tmp_path)
    base = {"check_id": "spreads", "schedule": "weekdays", "grace": "3h"}
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        **base, "name": "Stock spreads job",
        "description": "The stock-spreads job on the appserver",
        "why": SPREADS_WHY, "steps": SPREADS_STEPS})
    assert r.status_code == 200
    assert set(r.json()) == {"status", "check_id", "next_deadline"}

    row = json.loads((tmp_path / "hb.json").read_text(encoding="utf-8"))["checks"][0]
    assert (row["name"], row["description"], row["why"], row["steps"]) == (
        "Stock spreads job", "The stock-spreads job on the appserver",
        SPREADS_WHY, SPREADS_STEPS)
    # A restart reads them back.
    reloaded = HeartbeatStore(tmp_path / "hb.json").list_for("aitrader")[0]
    assert reloaded.steps == SPREADS_STEPS and reloaded.name == "Stock spreads job"

    # A refresh stores exactly what it was sent, like `schedule` and `grace`.
    client.post("/v1/heartbeat", headers=AUTH, json={**base, "name": "Spreads"})
    check = app.state.heartbeats.list_for("aitrader")[0]
    assert (check.name, check.description, check.why, check.steps) == (
        "Spreads", "", "", [])
    client.post("/v1/heartbeat", headers=AUTH, json=base)
    assert app.state.heartbeats.list_for("aitrader")[0].name == ""


@pytest.mark.parametrize("extra", [
    {"name": "N" * (MAX_NAME_LEN + 1)},
    {"name": ""},
    {"name": "two\nlines"},
    {"description": "D" * (MAX_DESCRIPTION_LEN + 1)},
    {"why": "W" * (MAX_WHY_LEN + 1)},
    {"why": "tab\there"},
    {"steps": ["s"] * (MAX_STEPS + 1)},
    {"steps": ["S" * (MAX_STEP_LEN + 1)]},
    {"steps": [""]},
    {"steps": ["ok", "bad\nstep"]},
    {"steps": "not a list"},
])
def test_display_fields_out_of_bounds_are_refused(registry, tmp_path, extra):
    clock = Clock(dt.datetime(2026, 11, 19, 20, 21, tzinfo=UTC))
    client, app, _ = make_client(registry, clock, tmp_path)
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "spreads", "schedule": "weekdays", "grace": "3h", **extra})
    assert r.status_code == 422
    assert app.state.heartbeats.list_for("aitrader") == []


def test_display_fields_at_their_limits_are_accepted(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 11, 19, 20, 21, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "spreads", "schedule": "weekdays", "grace": "3h",
        "name": "N" * MAX_NAME_LEN, "description": "D" * MAX_DESCRIPTION_LEN,
        "why": "W" * MAX_WHY_LEN, "steps": ["S" * MAX_STEP_LEN] * MAX_STEPS})
    assert r.status_code == 200


def test_display_fields_reach_the_delivered_messages(registry, tmp_path):
    """End to end: the app's text, through the store and the monitor, into the
    rendered card and the quiet thread root."""
    clock = Clock(dt.datetime(2026, 7, 24, 20, 30, tzinfo=UTC))
    client, app, adapter = make_client(registry, clock, tmp_path)
    assert client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "daily-run", "schedule": "every:60s", "grace": "60s",
        "name": "Daily run", "description": "The daily run on the dev box",
        "why": "Nothing trades without it.", "steps": ["Open the run log."]},
    ).status_code == 200
    clock.now += dt.timedelta(seconds=300)
    assert app.state.monitor.scan_once() == 1
    app.state.dispatcher.process_due()

    (_, root), = rendered_as(adapter, "info")
    (_, alert), = rendered_as(adapter, "alert")
    assert "[aitrader] 🧵 Daily run — check-in watch" in root.text
    assert "The daily run on the dev box should check in every 60s." in root.text
    assert alert.text == severity_prefix("alert") + \
        "[aitrader] Daily run didn't check in — 5m overdue"
    card_body = alert.cards[0]["card"]["sections"][0]["widgets"][0]["textParagraph"]["text"]
    assert card_body.startswith("The daily run on the dev box last checked in ")
    assert "\nWhy it matters: Nothing trades without it.\n" in card_body
    assert "\nWhat to do:\n1. Open the run log.\n" in card_body


def test_a_heartbeats_json_written_before_the_display_fields_still_loads(tmp_path):
    """A CG-86-era row has no display fields; it loads with all four empty and
    its alert falls back to the check id and the default steps."""
    path = tmp_path / "hb.json"
    path.write_text(json.dumps({"checks": [{
        "source": "aitrader", "check_id": "daily-run", "schedule": "weekdays",
        "grace": "2h", "tz": "America/New_York",
        "last_seen": "2026-11-19T20:21:00+00:00", "last_alerted": "",
        "status": "ok", "thread_started": True, "alert_count": 0,
    }]}), encoding="utf-8")
    check = HeartbeatStore(path).list_for("aitrader")[0]
    assert (check.name, check.description, check.why, check.steps) == ("", "", "", [])
    title, body = alert_message(check, SPREADS_NOW)
    assert title.startswith("[aitrader] daily-run didn't check in — ")
    assert f"1. {DEFAULT_STEPS[0]}" in body


def test_a_refresh_with_bad_display_fields_is_still_a_liveness_ping(registry, tmp_path):
    """⚠ A bad display field must never refuse a refresh: a refused refresh
    freezes `last_seen` and the gateway reports a running job as silent. The
    check's ping is accepted and its text repaired to fit."""
    clock = Clock(dt.datetime(2026, 11, 19, 20, 21, tzinfo=UTC))
    client, app, _ = make_client(registry, clock, tmp_path)
    base = {"check_id": "spreads", "schedule": "weekdays", "grace": "3h"}
    assert client.post("/v1/heartbeat", headers=AUTH,
                       json={**base, "name": "Spreads"}).status_code == 200

    clock.now += dt.timedelta(hours=1)
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        **base, "name": "N" * (MAX_NAME_LEN + 5), "why": "two\nlines here",
        "steps": ["S" * (MAX_STEP_LEN + 1), "", "ok"] + ["more"] * MAX_STEPS})
    assert r.status_code == 200
    check = app.state.heartbeats.list_for("aitrader")[0]
    assert check.last_seen == clock.now.isoformat(), "the ping counted"
    assert len(check.name) == MAX_NAME_LEN and check.name.endswith("…")
    assert check.why == "two lines here"
    assert len(check.steps) == MAX_STEPS
    assert len(check.steps[0]) == MAX_STEP_LEN and check.steps[1] == "ok"


def test_a_refused_registration_names_every_problem(registry, tmp_path):
    clock = Clock(dt.datetime(2026, 11, 19, 20, 21, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "spreads", "schedule": "weekdays", "grace": "3h",
        "name": "N" * (MAX_NAME_LEN + 1), "steps": ["ok", "bad\u0085step"]})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert f"name is {MAX_NAME_LEN + 1} characters, limit {MAX_NAME_LEN}" in detail
    assert "step 2 must be one line" in detail


@pytest.mark.parametrize("extra", [
    {"why": "line separator"},
    {"why": "paragraph separator"},
    {"description": "c1\u0085control"},
])
def test_unicode_line_breaks_are_refused_on_registration(registry, tmp_path, extra):
    clock = Clock(dt.datetime(2026, 11, 19, 20, 21, tzinfo=UTC))
    client, _, _ = make_client(registry, clock, tmp_path)
    r = client.post("/v1/heartbeat", headers=AUTH, json={
        "check_id": "spreads", "schedule": "weekdays", "grace": "3h", **extra})
    assert r.status_code == 422


def test_app_text_is_escaped_in_the_card_and_plain_in_the_info_messages():
    """The alert renders as a card, whose `textParagraph` reads HTML; the root
    and the all-clear render as plain text and must show the text as is."""
    odd = _spreads_check(description="The <b>sort</b> job", why="A & B",
                         steps=["Run sort < input.txt"])
    _, body = alert_message(odd, SPREADS_NOW)
    assert body.startswith("The &lt;b&gt;sort&lt;/b&gt; job last checked in")
    assert "Why it matters: A &amp; B" in body
    assert "1. Run sort &lt; input.txt" in body
    assert "&#x27;" not in alert_message(_spreads_check(), SPREADS_NOW)[1], "apostrophes stay"
    assert thread_root_message(odd)[1].startswith("The <b>sort</b> job should")
    assert recovery_message(odd, SPREADS_NOW)[1].startswith("The <b>sort</b> job checked")


def test_an_etc_zone_keeps_its_full_name():
    """`Etc/GMT+5` is five hours BEHIND UTC; its last segment alone misleads."""
    check = _spreads_check(tz="Etc/GMT+5", schedule="daily")
    assert "Thu 19 Nov 15:21 (Etc/GMT+5)" in alert_message(check, SPREADS_NOW)[1]
