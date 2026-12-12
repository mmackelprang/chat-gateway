"""The admin console's connections endpoints (CG-93; spec
docs/superpowers/specs/2026-12-11-admin-connections-design.md §5).

Registered onto the admin router by `build_admin_router`, which hands over its
wiring and closures as one `_Ctx`, so every guard here is the router's own.
`/rooms` and `/verify` are reads; `/test` sends one gateway-authored message
and records it; `/connect` is one atomic registry write (spec §5.1,
C4). Google calls stay in `adapters/` (hard rule #3); a failure is
named with `describe_exception`, never `str()` of a foreign exception (hard
rule #2).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from ruamel.yaml.comments import CommentedMap

from .admin import (ID_RE, KEY_PREFIX, RULE_6, WEBHOOK_PREFIX, AdminRefusal, AppFields, _Ctx,
                    _Guarded, _node, _section, env_name, parse_webhook_space, rooms_for)
from .auth import mint_key
from .connections import SPACE_RE, console_test_text, identity_name_for, room_slug
from .envelope import OutboundMessage
from .errors import describe_exception
from .registry import SEVERITIES, RegistryError
from .registry_store import StoreError, category_for, flow_seq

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


# ⚠ Hard rule #2: every field that can carry a webhook URL defaults, so a
# missing one never reaches pydantic's 422, which echoes the whole body.
class ConnectIn(_Guarded):
    app_id: str = ""
    new_app: bool = False
    sender: str = ""            # "app" | "webhook"
    space: str = ""             # spaces/<id>, for sender "app"
    webhook_url: str = ""       # for sender "webhook"; the room is derived from it
    display: str = ""           # webhook only
    avatar: str = ""            # webhook only; "" = none
    severities: list[str] = Field(default_factory=list)
    # Reply settings. For an existing app `None` = unchanged; a new app writes
    # `allow_inbound` explicitly, `False` unless given (hard rules #6, #7).
    allow_inbound: bool | None = None
    callback_url: str | None = None
    allowed_users: list[str] | None = None
    unreachable_message: str | None = None
    confirm_app_id: str = ""
    confirm_stranded_alerts: bool = False


class DisconnectIn(_Guarded):
    app_id: str = ""
    space: str = ""             # spaces/<id>; never echoed (it may be a pasted URL)
    delete_unheld_identities: bool = True
    confirm_app_id: str = ""
    confirm_stranded_alerts: bool = False


def register(router: APIRouter, ctx: _Ctx) -> None:
    registry = ctx.registry

    def declined(status: int, message: str, category: str | None = None) -> AdminRefusal:
        """A refusal of a READ (`/test`, `/verify`): the same answer shape as
        `ctx.refuse`, but never counted on the store. `/healthz`'s
        `admin.refused` and `last_write_error` describe registry writes, and a
        too-soon test or a webhook identity sent to /verify is neither (hard
        rule #5)."""
        return AdminRefusal(status, message, category or category_for(status))

    def chat_app(method: str):
        adapter = ctx.adapters.get("app")
        if adapter is None or not hasattr(adapter, method):
            raise declined(503, NO_SERVICE_ACCOUNT, "refused: no chat app")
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
            raise declined(403, f"app {body.app_id!r} does not hold identity"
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
            raise declined(429, "a test for this app and identity was sent less than "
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
            raise declined(409, f"identity {ident.name!r} is a webhook; only a Chat Gateway "
                                "app identity can be verified",
                           "refused: not a chat-app identity")
        # `get_space` puts the space into the URL path; the registry only checks
        # a `mode: app` space is non-empty. Names the identity, never the value.
        if not SPACE_RE.match(ident.space or ""):
            raise declined(409, f"identity {ident.name!r} has a space that is not of the "
                                "form spaces/<id> — fix it in the registry",
                           "refused: bad space")
        adapter = chat_app("get_space")
        try:
            found = adapter.get_space(ident.space)
        except Exception as exc:
            # A Google failure, not a console refusal: not counted on the store.
            raise declined(502, f"Google refused the check: {describe_exception(exc)}") from exc
        if found is None:
            ctx.discovery.mark(ident.space, False)
            return {"in_room": False, "display_name": ""}
        name = found.get("display_name", "")
        ctx.discovery.mark(ident.space, True, name)
        return {"in_room": True, "display_name": name}

    @router.post("/api/connect", status_code=201)
    def connect(body: ConnectIn, client: str = Depends(ctx.require_admin)):
        """One atomic connection write (spec §5.1, C4): the identity, the grant,
        the routes and, for a new app, the app and its key, in ONE `run()`."""
        app_id = body.app_id
        ctx.check_id(app_id, "app")
        if body.new_app:
            if app_id in registry.apps:
                raise ctx.refuse(409, f"app {app_id!r} already exists", "refused: already exists")
        elif app_id not in registry.apps:
            raise HTTPException(404, f"unknown app {app_id!r}")
        if body.sender not in ("app", "webhook"):
            raise ctx.refuse(422, "sender must be 'app' or 'webhook'")
        allowed = ["default", *SEVERITIES]
        for sev in body.severities:
            if sev not in allowed:
                raise ctx.refuse(422, f"severity{_shown(sev)} is not one of {', '.join(allowed)}")

        avatar = None
        if body.sender == "app":
            if "app" not in ctx.adapters or not ctx.discovery.available:
                raise ctx.refuse(503, NO_SERVICE_ACCOUNT, "refused: no chat app")
            # Names the field, never the value: it may be a pasted webhook URL.
            if not SPACE_RE.match(body.space):
                raise ctx.refuse(422, "field 'space' is not a Chat room id")
            view = ctx.discovery.get()
            if not view["ok"]:
                raise ctx.refuse(503, "could not list the Chat Gateway app's rooms: "
                                      f"{view['error']}", "refused: discovery failed")
            found = {r["space"]: r.get("display_name", "") for r in view["rooms"]}
            if body.space not in found:
                raise ctx.refuse(422, f"the Chat Gateway app is not a member of {body.space} — "
                                      "add it to the room in Google Chat, then refresh",
                                 "refused: not in room")
            space, room_name = body.space, found[body.space]
        else:
            if not body.display.strip():
                raise ctx.refuse(422, "display is required for a webhook sender")
            try:
                space = parse_webhook_space(body.webhook_url)
            except ValueError as exc:  # its message never includes the URL
                raise ctx.refuse(422, str(exc)) from exc
            room_name = ctx.discovery.names().get(space, "")
            avatar = ctx.check_avatar(body.avatar) if body.avatar else None

        def held_in_room(reg) -> list[str]:
            app = reg.apps.get(app_id)
            return [n for n in (app.identities if app else [])
                    if (i := reg.identities.get(n)) is not None and i.space == space]

        def connected_message(held: list[str]) -> str:
            return (f"app {app_id!r} already has a sender in {space} ({', '.join(held)}) — "
                    "edit that room instead")

        def locked_message() -> str:
            return (f"app {app_id!r} is inbound_locked: changing its identities is a registry "
                    "file edit, not a console action. " + RULE_6)

        live_app = registry.apps.get(app_id)
        if live_app is not None and live_app.inbound_locked:
            raise ctx.refuse(403, locked_message())
        if held := held_in_room(registry.current):
            raise ctx.refuse(409, connected_message(held), "refused: already connected")

        ident_name = identity_name_for(app_id, room_slug(room_name, space),
                                       set(registry.identities))
        secret_changes: dict[str, str] = {}
        key_env = key = url_env = None
        if body.new_app:
            key_env = env_name(KEY_PREFIX, app_id)
            ctx.managed_name(key_env)
            key = mint_key()
            secret_changes[key_env] = key
        if body.sender == "webhook":
            url_env = env_name(WEBHOOK_PREFIX, ident_name)
            ctx.managed_name(url_env)
            secret_changes[url_env] = body.webhook_url.strip()
        fields: list[str] = []
        widened: list[str] = []
        chosen: list[str] = []  # the identity the write grants: reused or new

        def unheld_app_identity(reg) -> str | None:
            """Spec §5.1: a `mode: app` identity of this app (by name prefix) in
            this room that NO app holds is reused rather than duplicated. Read
            under the lock, so a concurrent grant cannot leave two apps sharing
            one identity — identities are never shared by this endpoint."""
            held = {n for a in reg.apps.values() for n in a.identities}
            for n in sorted(reg.identities):
                i = reg.identities[n]
                if (i.mode == "app" and i.space == space and n.startswith(f"{app_id}-")
                        and n not in held):
                    return n
            return None

        def mutate(tree):
            apps = _section(tree, "apps")
            identities = _section(tree, "identities")
            # Re-checked under the lock: the holder and the file can disagree.
            reg = registry.current
            live = reg.apps.get(app_id)
            if body.new_app:
                if app_id in apps:
                    raise StoreError(409, f"app {app_id!r} already exists",
                                     "refused: already exists")
                ctx.claim_env_name(key_env)
                target = CommentedMap()
            else:
                target = _node(tree, "apps", app_id, "app")
                if live is None:
                    raise StoreError(404, f"unknown app {app_id!r}")
                if live.inbound_locked:
                    raise StoreError(403, locked_message())
            if held := held_in_room(reg):
                raise StoreError(409, connected_message(held), "refused: already connected")
            reused = unheld_app_identity(reg) if body.sender == "app" else None
            name = reused or ident_name
            # The pre-lock name is only for a NEW identity; a reused one exists
            # by definition and must not trip this.
            if reused is None and name in identities:
                raise StoreError(409, f"identity {name!r} was created since this "
                                      "request was checked — try again")
            if url_env:
                ctx.claim_env_name(url_env)

            merged = AppFields(
                identities=[*(live.identities if live else []), name],
                routes={**(live.routes if live else {}),
                        **{sev: name for sev in body.severities}},
                allow_inbound=(body.allow_inbound if body.allow_inbound is not None
                               else bool(live and live.allow_inbound)),
                callback_url=body.callback_url,
                allowed_users=(body.allowed_users if body.allowed_users is not None
                               else (live.allowed_users if live else [])),
                unreachable_message=body.unreachable_message,
                confirm_app_id=body.confirm_app_id,
                confirm_stranded_alerts=body.confirm_stranded_alerts)
            after_apps, after_spaces = ctx.after_app(app_id, merged)
            after_spaces[name] = space  # a created identity is not in the live map
            widened.extend(ctx.guard_inbound(live, merged, app_id, spaces=after_spaces))
            ctx.guard_locked_spaces((after_apps, after_spaces), {app_id})
            ctx.guard_stranded(app_id, live.routes if live else {}, merged.routes,
                               merged.confirm_stranded_alerts)

            # A reused identity is granted and routed as it stands: no new node.
            ident = CommentedMap() if reused is None else None
            if ident is None:
                pass
            elif body.sender == "app":
                ident["display"] = f"{app_id} · {room_name or space}"
                ident["channel"] = "google_chat"
                ident["mode"] = "app"
                ident["space"] = space
            else:  # as `create_identity` writes it
                ident["display"] = body.display
                if avatar:
                    ident["avatar"] = avatar
                ident["channel"] = "google_chat"
                ident["mode"] = "webhook"
                ident["webhook_url_env"] = url_env
                ident["space"] = space
            if ident is not None:
                identities[name] = ident
            chosen.append(name)
            fields.extend(ctx.app_map(target, merged, key_env))
            if body.new_app:
                apps[app_id] = target

        ctx.run(mutate, secret_changes or None, sha=body.registry_sha256)
        # Names only, never values (hard rule #2).
        ctx.audit.record("connection_created", app_id,
                         ["identity", *(["webhook_url_env"] if url_env else []),
                          *(["key_env"] if key_env else []), *fields], client=client)
        if widened:
            ctx.audit.record("inbound_widened", app_id, widened, client=client)
        out = {"app_id": app_id, "identity": chosen[0], "space": space}
        if body.new_app:
            out.update({"key": key, "key_env": key_env,
                        "shadows_env_file": key_env in ctx.secrets.hand_env_names})
        return out

    @router.post("/api/disconnect")
    def disconnect(body: DisconnectIn, client: str = Depends(ctx.require_admin)):
        """One atomic disconnect (spec §5.6, C6): un-grant every identity of
        the app homed in the room, drop the routes to them and, when asked,
        delete the ones no other app holds with their managed secrets, in ONE
        `run()`."""
        app_id = body.app_id
        ctx.check_id(app_id, "app")
        if app_id not in registry.apps:
            raise HTTPException(404, f"unknown app {app_id!r}")
        # Names the field, never the value: it may be a pasted webhook URL.
        if not SPACE_RE.match(body.space):
            raise ctx.refuse(422, "field 'space' is not a Chat room id")
        if body.confirm_app_id != app_id:
            raise ctx.refuse(428, "disconnecting an app from a room requires typing the app "
                                  "id to confirm")
        space = body.space
        # Filled inside `mutate`, under the lock: `RegistryStore.apply` reads its
        # `secrets` argument only after `mutate` returns, so which secrets go is
        # judged against the same registry as which identities go.
        secret_changes: dict[str, str | None] = {}
        orphaned: list[str] = []
        out: dict[str, list[str]] = {}
        fields: list[str] = []

        def mutate(tree):
            target = _node(tree, "apps", app_id, "app")
            identities = _section(tree, "identities")
            reg = registry.current
            live = reg.apps.get(app_id)
            if live is None:
                raise StoreError(404, f"unknown app {app_id!r}")
            if live.inbound_locked:
                raise StoreError(403, f"app {app_id!r} is inbound_locked: changing its "
                                      "identities is a registry file edit, not a console "
                                      "action. " + RULE_6)
            removed = [n for n in live.identities
                       if (i := reg.identities.get(n)) is not None and i.space == space]
            if not removed:
                raise StoreError(404, f"app {app_id!r} has no sender in {space}",
                                 "refused: not connected")
            remaining = [n for n in live.identities if n not in removed]
            routes = {sev: n for sev, n in live.routes.items() if n not in removed}
            ctx.guard_stranded(app_id, live.routes, routes, body.confirm_stranded_alerts)

            held_elsewhere = {n for a in reg.apps.values() if a.app_id != app_id
                              for n in a.identities}
            deleted: list[str] = []
            kept: list[str] = []
            if body.delete_unheld_identities:
                for n in removed:
                    if n in held_elsewhere:
                        continue
                    env = reg.identities[n].webhook_url_env
                    if env and ctx.secrets.blocked(env):
                        # The process environment overrides managed.env at
                        # boot: the URL cannot be removed from here, so the
                        # identity stays (un-granted) and the answer says so.
                        kept.append(n)
                    else:
                        deleted.append(n)
            for n in deleted:
                env = reg.identities[n].webhook_url_env
                # A hand-edited registry can share one variable between
                # identities; never pull it from under one that stays.
                shared = any(i.webhook_url_env == env for i in reg.identities.values()
                             if i.name not in deleted)
                if not env or shared:
                    continue
                source = ctx.secrets.source_of(env)
                if source == "managed":
                    secret_changes[env] = None
                elif source != "unset":
                    # Not the gateway's to delete (the hand-written .env): the
                    # URL outlives its identity, so the answer names the
                    # variable — never its value (hard rule #2).
                    orphaned.append(env)

            # A narrowing write: neither guard can fire, and both run as in
            # every console write (hard rules #6, #7).
            narrowed = AppFields(identities=remaining, routes=routes,
                                 allow_inbound=live.allow_inbound,
                                 allowed_users=list(live.allowed_users))
            ctx.guard_inbound(live, narrowed, app_id)
            after_apps, after_spaces = ctx.after_app(app_id, narrowed)
            for n in deleted:
                after_spaces.pop(n, None)
            ctx.guard_locked_spaces((after_apps, after_spaces), {app_id})

            # In place, so comments and hand-only keys on the app survive.
            target["identities"] = flow_seq(remaining)
            fields.append("identities")
            node = target.get("routes")
            if routes != live.routes and node is not None:
                for sev in [s for s in node if node[s] in removed]:
                    del node[sev]
                if not node:
                    target.pop("routes")
                fields.append("routes")
            for n in deleted:
                identities.pop(n, None)
            out.update(removed=sorted(removed), deleted=sorted(deleted), kept=sorted(kept),
                       orphaned_env=sorted(set(orphaned)))

        ctx.run(mutate, secret_changes, sha=body.registry_sha256)
        # Names and ids only, never a value (hard rule #2).
        ctx.audit.record("connection_removed", app_id,
                         [*fields, *(f"identity_removed:{n}" for n in out["removed"]),
                          *(f"identity_deleted:{n}" for n in out["deleted"])], client=client)
        return {"app_id": app_id, "space": space, **out}
