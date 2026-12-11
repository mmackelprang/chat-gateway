"""The admin console's connections endpoints (CG-93; spec
docs/superpowers/specs/2026-12-11-admin-connections-design.md §5).

Registered onto the admin router by `build_admin_router`, which hands over its
wiring and closures as one `_Ctx`, so every guard here is the router's own.
`/rooms` and `/verify` are reads; `/test` sends one gateway-authored message
and records it. Google calls stay in `adapters/` (hard rule #3); a failure is
named with `describe_exception`, never `str()` of a foreign exception (hard
rule #2).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .admin import ID_RE, AdminRefusal, _Ctx, rooms_for
from .connections import SPACE_RE, console_test_text
from .envelope import OutboundMessage
from .errors import describe_exception
from .registry import RegistryError
from .registry_store import category_for

NO_SERVICE_ACCOUNT = ("the gateway has no service account (GOOGLE_APPLICATION_CREDENTIALS "
                      "is not set), so it cannot act as the Chat Gateway app — the webhook "
                      "path still works")


def _shown(value: str) -> str:
    """Quote a client-sent name only if it has the shape of an id: anything
    else may be a URL pasted into the wrong field (hard rule #2)."""
    return f" {value!r}" if ID_RE.match(value) else ""


class SendTestIn(BaseModel):
    app_id: str = ""
    identity: str = ""


class VerifyIn(BaseModel):
    identity: str = ""


def register(router: APIRouter, ctx: _Ctx) -> None:
    registry = ctx.registry

    def chat_app(method: str):
        adapter = ctx.adapters.get("app")
        if adapter is None or not hasattr(adapter, method):
            raise ctx.refuse(503, NO_SERVICE_ACCOUNT, "refused: no chat app")
        return adapter

    @router.get("/api/rooms", dependencies=[Depends(ctx.require_admin)])
    def rooms(refresh: int = 0):
        if not ctx.discovery.available:
            return {"available": False, "reason": NO_SERVICE_ACCOUNT}
        view = ctx.discovery.get(refresh=bool(refresh))
        joined = rooms_for(registry.current)
        out = []
        for r in view["rooms"]:
            j = joined.get(r["space"]) or {}
            out.append({"space": r["space"], "display_name": r.get("display_name", ""),
                        "identities": j.get("identities", []),
                        "apps": j.get("posting_apps", []),
                        "locked_by": j.get("locked_by")})
        return {"available": True, "ok": view["ok"], "checked_at": view["checked_at"],
                "stale": view["stale"], "error": view["error"], "rooms": out}

    @router.post("/api/test")
    def send_test(body: SendTestIn, client: str = Depends(ctx.require_admin)):
        if body.app_id not in registry.apps:
            raise HTTPException(404, f"unknown app{_shown(body.app_id)}")
        try:
            # Hard rule #4: the console sends only as an identity the app holds.
            identity = registry.identity_for(body.app_id, body.identity)
        except RegistryError as exc:
            raise ctx.refuse(403, f"app {body.app_id!r} does not hold identity"
                                  f"{_shown(body.identity)} (hard rule #4)",
                             "refused: identity not held") from exc
        if identity.mode == "app":
            adapter = chat_app("send")
        else:
            adapter = ctx.adapters.get(identity.mode)
            if adapter is None:  # as `POST /v1/messages` answers it
                raise HTTPException(503, f"no adapter for mode {identity.mode!r} on this "
                                         "deployment")
        if not ctx.limiter.allow(body.app_id, identity.name):
            raise ctx.refuse(429, "a test for this app and identity was sent less than "
                                  "10 seconds ago", "refused: test too soon")
        text = console_test_text(body.app_id, datetime.now(timezone.utc))
        title = text.split("\n", 1)[0]
        status, detail = "delivered", ""
        try:
            adapter.send(identity, OutboundMessage(identity=identity.name, text=text))
        except Exception as exc:  # any failure is a result to show, not a 500
            status, detail = "failed", describe_exception(exc)
        ctx.delivery_log.record(body.app_id, "console_test", title, status, detail)
        ctx.audit.record("test_sent", body.app_id, [identity.name], client=client)
        return {"status": status, "detail": detail}

    @router.post("/api/verify", dependencies=[Depends(ctx.require_admin)])
    def verify(body: VerifyIn):
        # Only the name comes from the client; the space is the registry's.
        ident = registry.identities.get(body.identity)
        if ident is None:
            raise HTTPException(404, f"unknown identity{_shown(body.identity)}")
        if ident.mode != "app":
            raise ctx.refuse(409, f"identity {ident.name!r} is a webhook; only a Chat Gateway "
                                  "app identity can be verified",
                             "refused: not a chat-app identity")
        # `get_space` puts the space into the URL path; the registry only checks
        # a `mode: app` space is non-empty. Names the identity, never the value.
        if not SPACE_RE.match(ident.space or ""):
            raise ctx.refuse(409, f"identity {ident.name!r} has a space that is not of the "
                                  "form spaces/<id> — fix it in the registry",
                             "refused: bad space")
        adapter = chat_app("get_space")
        try:
            found = adapter.get_space(ident.space)
        except Exception as exc:
            # A Google failure, not a console refusal: not counted on the store.
            raise AdminRefusal(502, f"Google refused the check: {describe_exception(exc)}",
                               category_for(502)) from exc
        if found is None:
            ctx.discovery.mark(ident.space, False)
            return {"in_room": False, "display_name": ""}
        name = found.get("display_name", "")
        ctx.discovery.mark(ident.space, True, name)
        return {"in_room": True, "display_name": name}
