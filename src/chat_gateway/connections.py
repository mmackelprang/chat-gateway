"""Pure helpers and the room-discovery cache for the admin connections flow (CG-93).

No Google calls here (hard rule #3): discovery takes an injected ``list_fn``
that wraps ``ChatApiAdapter.list_spaces``. No threads; time comes from an
injected clock so tests need no sleeping.

This module deliberately does not import ``admin`` (which will import this one);
the identity-id rule is restated below and pinned against ``admin.ID_RE`` by a
test.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

from .errors import describe_exception
from .notifications import format_timestamp

SPACE_RE = re.compile(r"^spaces/[A-Za-z0-9_-]{1,128}$")
_ID_MAX = 63
_SLUG_MAX = 40


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:_SLUG_MAX].strip("-")


def room_slug(display_name: str, space: str) -> str:
    """Lowercase, runs of non-alphanumerics to ``-``, cut to 40; falls back to the space id."""
    return _slugify(display_name) or _slugify(space.split("/", 1)[-1]) or "room"


def identity_name_for(app_id: str, slug: str, taken: set[str]) -> str:
    """``<app>-<slug>`` within 63 chars and a valid id; ``-2``, ``-3`` on collision."""
    def build(suffix: str) -> str:
        base = f"{app_id}-{slug}"[:_ID_MAX - len(suffix)].rstrip("-")
        return base + suffix

    candidate = build("")
    n = 2
    while candidate in taken:
        candidate = build(f"-{n}")
        n += 1
    return candidate


def alert_route_lost(before: dict[str, str], after: dict[str, str]) -> bool:
    """True when an app that could route alerts no longer can."""
    return bool(before.get("alert") or before.get("default")) and not (
        after.get("alert") or after.get("default"))


def console_test_text(app_id: str, now: datetime) -> str:
    return "\n".join([
        f"[{app_id}] console test — connection check",
        f"Sent from the chat-gateway admin console at {format_timestamp(now)}.",
        f"What to do: nothing. This confirms {app_id} can post here.",
    ])


class RoomDiscovery:
    """TTL cache over the rooms the Chat app is a member of.

    On failure the last good list is kept and marked stale; the error is
    ``describe_exception`` output only (hard rule #2).
    """

    def __init__(self, list_fn: Callable[[], list[dict]] | None,
                 now_fn: Callable[[], float], ttl_s: float = 60.0):
        self._list_fn = list_fn
        self._now = now_fn
        self._ttl = ttl_s
        self._rooms: list[dict] = []
        self._checked_at: float | None = None
        self._error: str | None = None
        self._fetched_at: float | None = None

    @property
    def available(self) -> bool:
        return self._list_fn is not None

    def _view(self) -> dict:
        return {"ok": self._error is None, "checked_at": self._checked_at,
                "stale": self._error is not None, "error": self._error,
                "rooms": [dict(r) for r in self._rooms]}

    def get(self, refresh: bool = False) -> dict:
        if self._list_fn is None:
            return self._view()
        now = self._now()
        fresh = self._fetched_at is not None and now - self._fetched_at < self._ttl
        if fresh and not refresh:
            return self._view()
        try:
            rooms = self._list_fn()
        except Exception as exc:  # any failure, incl. a malformed 200 (ValueError/KeyError)
            self._error = describe_exception(exc)
        else:
            self._rooms = [dict(r) for r in rooms]
            self._checked_at = now
            self._error = None
        self._fetched_at = now
        return self._view()

    def names(self) -> dict[str, str]:
        return {r["space"]: r.get("display_name", "") for r in self._rooms}

    def mark(self, space: str, present: bool, display_name: str = "") -> None:
        """Write a verified fact through the cache."""
        self._rooms = [r for r in self._rooms if r["space"] != space]
        if present:
            self._rooms.append({"space": space, "display_name": display_name})


class SendLimiter:
    """One test send per (app, identity) per window."""

    def __init__(self, now_fn: Callable[[], float], window_s: float = 10.0):
        self._now = now_fn
        self._window = window_s
        self._last: dict[tuple[str, str], float] = {}

    def allow(self, app_id: str, identity: str) -> bool:
        now = self._now()
        last = self._last.get((app_id, identity))
        if last is not None and now - last < self._window:
            return False
        self._last[(app_id, identity)] = now
        return True
