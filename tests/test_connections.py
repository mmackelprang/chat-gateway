"""CG-93: pure helpers and the room-discovery cache."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from chat_gateway.admin import ID_RE
from chat_gateway.connections import (RoomDiscovery, SendLimiter, alert_route_lost,
                                      console_test_text, identity_name_for, room_slug)


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_room_slug_from_name():
    assert room_slug("Family Workspace!", "spaces/X") == "family-workspace"


def test_room_slug_falls_back_to_space_id():
    assert room_slug("", "spaces/AAQA_x") == "aaqa-x"


def test_room_slug_cut_to_40():
    assert len(room_slug("a" * 100, "spaces/X")) == 40


def test_identity_name_suffixes_on_collision():
    assert identity_name_for("fw", "family", {"fw-family"}) == "fw-family-2"
    assert identity_name_for("fw", "family", {"fw-family", "fw-family-2"}) == "fw-family-3"
    assert identity_name_for("fw", "family", set()) == "fw-family"


def test_identity_name_is_a_valid_id():
    name = identity_name_for("a" * 60, "x" * 40, set())
    assert ID_RE.match(name) and len(name) <= 63
    taken = {name}
    second = identity_name_for("a" * 60, "x" * 40, taken)
    assert second != name and ID_RE.match(second)


def test_alert_route_lost():
    assert alert_route_lost({"default": "a"}, {}) is True
    assert alert_route_lost({"alert": "a"}, {"alert": "a"}) is False
    assert alert_route_lost({}, {}) is False
    assert alert_route_lost({"alert": "a"}, {"default": "b"}) is False


def test_console_test_text_exact():
    now = datetime(2026, 12, 11, 21, 4, tzinfo=timezone.utc)
    assert console_test_text("fw", now) == (
        "[fw] console test — connection check\n"
        "Sent from the chat-gateway admin console at 11 Dec 2026 21:04 UTC.\n"
        "What to do: nothing. This confirms fw can post here.")


def _rooms(*names):
    return [{"space": f"spaces/{n}", "display_name": n.upper()} for n in names]


def test_discovery_caches_for_ttl_and_refresh_bypasses():
    clock, calls = Clock(), []

    def list_fn():
        calls.append(1)
        return _rooms("a")

    wall = datetime(2026, 12, 11, 21, 4, 5, tzinfo=timezone.utc)
    d = RoomDiscovery(list_fn, clock, ttl_s=60.0, wall_fn=lambda: wall)
    first = d.get()
    assert first["ok"] and first["stale"] is False and first["error"] is None
    assert first["checked_at"] == "2026-12-11T21:04:05+00:00"
    assert first["rooms"] == _rooms("a")
    d.get()
    assert len(calls) == 1
    clock.t += 61
    d.get()
    assert len(calls) == 2
    d.get(refresh=True)
    assert len(calls) == 3


def test_discovery_failure_keeps_last_good_list_marked_stale():
    clock = Clock()
    state = {"fail": False}

    def list_fn():
        if state["fail"]:
            raise ValueError("secret https://chat.googleapis.com/key=abc")
        return _rooms("a")

    d = RoomDiscovery(list_fn, clock)
    d.get()
    state["fail"] = True
    got = d.get(refresh=True)
    assert got["ok"] is False and got["stale"] is True
    assert got["rooms"] == _rooms("a")
    assert got["error"] == "ValueError"
    assert "secret" not in got["error"]


def test_discovery_failure_with_no_prior_list():
    def list_fn():
        raise RuntimeError("x")

    got = RoomDiscovery(list_fn, Clock()).get()
    assert got["ok"] is False and got["rooms"] == [] and got["error"] == "RuntimeError"


def test_discovery_unavailable_without_list_fn():
    d = RoomDiscovery(None, Clock())
    assert d.available is False
    assert RoomDiscovery(lambda: [], Clock()).available is True


def test_mark_updates_names():
    d = RoomDiscovery(lambda: _rooms("a"), Clock())
    d.get()
    assert d.names() == {"spaces/a": "A"}
    d.mark("spaces/b", True, "Bee")
    assert d.names()["spaces/b"] == "Bee"
    d.mark("spaces/a", False)
    assert "spaces/a" not in d.names()
    assert {r["space"] for r in d.get()["rooms"]} == {"spaces/b"}


def test_send_limiter_window():
    clock = Clock()
    lim = SendLimiter(clock, window_s=10.0)
    assert lim.allow("fw", "id") is True
    assert lim.allow("fw", "id") is False
    assert lim.allow("fw", "other") is True
    clock.t += 10
    assert lim.allow("fw", "id") is True


def _race(fn, n=8):
    """Start n threads on one barrier; return each call's result."""
    gate, out = threading.Barrier(n), []

    def run():
        gate.wait()
        out.append(fn())

    threads = [threading.Thread(target=run) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


class _SlowReads(dict):
    def get(self, *a):
        value = super().get(*a)
        time.sleep(0.01)  # widens the read-then-write window a lock must close
        return value


def test_send_limiter_is_safe_under_concurrent_calls():
    lim = SendLimiter(Clock(), window_s=10.0)
    lim._last = _SlowReads()
    assert _race(lambda: lim.allow("a", "i")).count(True) == 1


def test_discovery_lists_once_under_concurrent_gets():
    calls = []

    def list_fn():
        calls.append(1)
        time.sleep(0.01)
        return _rooms("a")

    d = RoomDiscovery(list_fn, Clock())
    _race(d.get)
    assert len(calls) == 1
