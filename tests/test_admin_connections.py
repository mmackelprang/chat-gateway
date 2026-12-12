"""CG-93 Task 3 — state additions, /rooms, /test, /verify and the dead-man
route guard on PUT /api/apps, against a real store in tmp_path."""
import os

import pytest
from fastapi.testclient import TestClient

from chat_gateway.admin import AdminWiring
from chat_gateway.admin_audit import AdminAudit
from chat_gateway.adapters.chat_api import ChatApiError
from chat_gateway.heartbeat import HeartbeatStore
from chat_gateway.inbox import Inbox
from chat_gateway.managed_secrets import ManagedSecrets
from chat_gateway.registry import load_registry
from chat_gateway.registry_holder import RegistryHolder
from chat_gateway.registry_store import RegistryStore
from chat_gateway.service import create_app

ADMIN = "cgk_admin_secret_for_tests"
AUTH = {"Authorization": f"Bearer {ADMIN}"}
TEXT = """identities:
  i1:
    display: d1
    webhook_url_env: ADM_W1
    space: spaces/OLD1
  ia:
    display: da
    mode: app
    space: spaces/ROOMA
  ibad:
    display: db
    mode: app
    space: spaces/X/messages
  il:
    display: dl
    webhook_url_env: ADM_WL
    space: spaces/LOCKED
apps:
  a1:
    key_env: ADM_K1
    identities: [i1, ia]
    routes:
      default: i1
    allow_inbound: false
  locked:
    key_env: ADM_KL
    identities: [il]
    allow_inbound: false
    inbound_locked: true
"""


class FakeWebhook:
    def __init__(self):
        self.sent = []

    def send(self, identity, message):
        self.sent.append((identity.name, message))
        return {"status": "delivered"}


class FakeChatApp:
    """Records sends; `list_spaces` / `get_space` answer from `rooms`."""

    def __init__(self):
        self.sent = []
        self.rooms = [{"space": "spaces/ROOMA", "display_name": "Room A"},
                      {"space": "spaces/NEW1", "display_name": "New Room"}]
        self.fail_with = None
        self.get_calls = []

    def send(self, identity, message):
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append((identity.name, message))
        return {"status": "delivered"}

    def list_spaces(self):
        if self.fail_with is not None:
            raise self.fail_with
        return [dict(r) for r in self.rooms]

    def get_space(self, space):
        self.get_calls.append(space)
        if self.fail_with is not None:
            raise self.fail_with
        for r in self.rooms:
            if r["space"] == space:
                return dict(r)
        return None


def _build(tmp_path, monkeypatch, *, with_app=True, checks=0, process_env=frozenset(),
           hand_env=frozenset()):
    monkeypatch.setenv("CHAT_GATEWAY_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("ADM_K1", "cgk_tenant_one")
    monkeypatch.setenv("ADM_W1", "https://x.example/hook")
    p = tmp_path / "registry.yaml"
    p.write_text(TEXT, encoding="utf-8")
    holder = RegistryHolder(load_registry(p))
    secrets = ManagedSecrets(tmp_path / "state" / "managed.env",
                             process_env_names=frozenset({"CHAT_GATEWAY_ADMIN_KEY",
                                                          *process_env}),
                             hand_env_names=frozenset(hand_env),
                             environ=os.environ)
    audit_path = tmp_path / "state" / "admin_audit.jsonl"
    wiring = AdminWiring(store=RegistryStore(p, holder, secrets), secrets=secrets,
                         audit=AdminAudit(audit_path, auth="key"))
    hb = HeartbeatStore(tmp_path / "hb.json")
    for n in range(checks):
        hb.refresh("a1", f"c{n}", "weekdays", "2h")
    webhook, chat = FakeWebhook(), FakeChatApp()
    adapters = {"webhook": webhook}
    if with_app:
        adapters["app"] = chat
    client = TestClient(create_app(holder, Inbox(), adapters, admin=wiring, heartbeats=hb))
    return client, chat, webhook, audit_path


@pytest.fixture()
def gw(tmp_path, monkeypatch):
    return _build(tmp_path, monkeypatch)


# -- state ---------------------------------------------------------------------
def test_state_reports_adapters_and_heartbeat_counts(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, checks=2)
    body = client.get("/admin/api/state", headers=AUTH).json()
    assert body["adapters_available"] == {"app": True, "webhook": True}
    assert body["apps"]["a1"]["heartbeat_checks"] == 2
    assert body["apps"]["locked"]["heartbeat_checks"] == 0

    (tmp_path / "b").mkdir()
    client2, *_ = _build(tmp_path / "b", monkeypatch, with_app=False)
    body2 = client2.get("/admin/api/state", headers=AUTH).json()
    assert body2["adapters_available"] == {"app": False, "webhook": True}


# -- rooms ---------------------------------------------------------------------
def test_rooms_unavailable_without_app_adapter(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, with_app=False)
    r = client.get("/admin/api/rooms", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False
    assert "no service account" in body["reason"]


def test_rooms_joins_registry(gw):
    client, *_ = gw
    body = client.get("/admin/api/rooms", headers=AUTH).json()
    assert body["available"] is True and body["ok"] is True and body["stale"] is False
    rooms = {r["space"]: r for r in body["rooms"]}
    assert rooms["spaces/ROOMA"] == {"space": "spaces/ROOMA", "display_name": "Room A",
                                     "identities": ["ia"], "apps": ["a1"], "locked_by": None}
    assert rooms["spaces/NEW1"]["apps"] == []
    assert rooms["spaces/NEW1"]["identities"] == []


def test_rooms_failure_returns_stale_list(gw):
    client, chat, *_ = gw
    assert client.get("/admin/api/rooms", headers=AUTH).json()["ok"] is True
    chat.fail_with = ChatApiError("Chat API list_spaces failed: HTTP 500 Internal Server Error")
    body = client.get("/admin/api/rooms?refresh=1", headers=AUTH).json()
    assert body["ok"] is False and body["stale"] is True
    assert body["error"].startswith("ChatApiError: Chat API list_spaces failed")
    assert {r["space"] for r in body["rooms"]} == {"spaces/ROOMA", "spaces/NEW1"}


# -- test ----------------------------------------------------------------------
def test_test_sends_as_identity_and_logs(gw):
    client, chat, _, audit_path = gw
    r = client.post("/admin/api/test", headers=AUTH, json={"app_id": "a1", "identity": "ia"})
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "delivered", "detail": ""}
    assert len(chat.sent) == 1
    name, msg = chat.sent[0]
    assert name == "ia"
    assert msg.text.startswith("[a1] console test — connection check")
    deliveries = client.get("/admin/api/state", headers=AUTH).json()["apps"]["a1"][
        "recent_deliveries"]
    assert deliveries[0]["kind"] == "console_test"
    assert deliveries[0]["title"] == "[a1] console test — connection check"
    assert deliveries[0]["status"] == "delivered"
    assert '"test_sent"' in audit_path.read_text(encoding="utf-8")


def test_test_refuses_identity_the_app_does_not_hold(gw):
    client, chat, webhook, _ = gw
    r = client.post("/admin/api/test", headers=AUTH, json={"app_id": "a1", "identity": "il"})
    assert r.status_code == 403
    assert r.json()["category"] == "refused: identity not held"
    assert chat.sent == [] and webhook.sent == []
    # Nothing was consumed: the limiter is checked after identity_for.
    r2 = client.post("/admin/api/test", headers=AUTH, json={"app_id": "a1", "identity": "ia"})
    assert r2.status_code == 200


def test_test_unknown_app_is_404(gw):
    client, *_ = gw
    r = client.post("/admin/api/test", headers=AUTH, json={"app_id": "nope", "identity": "ia"})
    assert r.status_code == 404


def test_test_twice_inside_10s_is_429(gw):
    client, chat, *_ = gw
    body = {"app_id": "a1", "identity": "ia"}
    assert client.post("/admin/api/test", headers=AUTH, json=body).status_code == 200
    r = client.post("/admin/api/test", headers=AUTH, json=body)
    assert r.status_code == 429
    assert r.json()["category"] == "refused: test too soon"
    assert len(chat.sent) == 1


def test_test_failure_reports_detail(gw):
    client, chat, *_ = gw
    chat.fail_with = ChatApiError("Chat API send failed for ia: HTTP 403 Forbidden")
    r = client.post("/admin/api/test", headers=AUTH, json={"app_id": "a1", "identity": "ia"})
    assert r.status_code == 200
    assert r.json() == {"status": "failed",
                        "detail": "ChatApiError: Chat API send failed for ia: HTTP 403 Forbidden"}
    d = client.get("/admin/api/state", headers=AUTH).json()["apps"]["a1"]["recent_deliveries"][0]
    assert d["kind"] == "console_test" and d["status"] == "failed"


def test_test_failure_never_echoes_a_foreign_exception_message(gw):
    client, chat, *_ = gw
    chat.fail_with = RuntimeError("https://chat.googleapis.com/v1/spaces/X?key=K&token=T")
    r = client.post("/admin/api/test", headers=AUTH, json={"app_id": "a1", "identity": "ia"})
    assert r.json() == {"status": "failed", "detail": "RuntimeError"}


def test_test_without_app_adapter_is_503(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, with_app=False)
    r = client.post("/admin/api/test", headers=AUTH, json={"app_id": "a1", "identity": "ia"})
    assert r.status_code == 503
    assert r.json()["category"] == "refused: no chat app"


# -- verify --------------------------------------------------------------------
def test_verify_in_room(gw):
    client, *_ = gw
    r = client.post("/admin/api/verify", headers=AUTH, json={"identity": "ia"})
    assert r.status_code == 200
    assert r.json() == {"in_room": True, "display_name": "Room A"}


def test_verify_not_in_room(gw):
    client, chat, *_ = gw
    client.get("/admin/api/rooms", headers=AUTH)
    chat.rooms = [r for r in chat.rooms if r["space"] != "spaces/ROOMA"]
    r = client.post("/admin/api/verify", headers=AUTH, json={"identity": "ia"})
    assert r.status_code == 200
    assert r.json()["in_room"] is False
    # Verify writes through the discovery cache: the room is gone without a refresh.
    rooms = client.get("/admin/api/rooms", headers=AUTH).json()["rooms"]
    assert "spaces/ROOMA" not in {x["space"] for x in rooms}


def test_verify_webhook_identity_refused(gw):
    client, *_ = gw
    r = client.post("/admin/api/verify", headers=AUTH, json={"identity": "i1"})
    assert r.status_code == 409
    assert r.json()["category"] == "refused: not a chat-app identity"


def test_verify_refuses_a_malformed_space_without_calling_google(gw):
    client, chat, *_ = gw
    r = client.post("/admin/api/verify", headers=AUTH, json={"identity": "ibad"})
    assert r.status_code == 409
    assert r.json()["category"] == "refused: bad space"
    assert "ibad" in r.json()["detail"]
    assert "spaces/X/messages" not in r.json()["detail"]
    assert chat.get_calls == []


def test_verify_without_app_adapter_503(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, with_app=False)
    r = client.post("/admin/api/verify", headers=AUTH, json={"identity": "ia"})
    assert r.status_code == 503
    assert r.json()["category"] == "refused: no chat app"


def test_verify_google_error_is_reported_safely(gw):
    client, chat, *_ = gw
    chat.fail_with = ChatApiError("Chat API get_space failed: HTTP 500 Internal Server Error")
    r = client.post("/admin/api/verify", headers=AUTH, json={"identity": "ia"})
    assert r.status_code == 502
    assert "HTTP 500" in r.json()["detail"]


# -- C9: stranded dead-man alerts ----------------------------------------------
def test_put_app_that_strands_dead_man_alerts_is_428(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, checks=1)
    body = {"identities": ["i1", "ia"], "routes": {}, "allow_inbound": False}
    r = client.put("/admin/api/apps/a1", headers=AUTH, json=body)
    assert r.status_code == 428, r.text
    out = r.json()
    assert out["category"] == "confirm: stranded alerts"
    assert out["reasons"] == ["1 dead-man check"]
    assert "alerts_undeliverable" in out["detail"]
    r2 = client.put("/admin/api/apps/a1", headers=AUTH,
                    json={**body, "confirm_stranded_alerts": True})
    assert r2.status_code == 200, r2.text


def test_put_app_without_checks_is_not_asked(gw):
    client, *_ = gw
    body = {"identities": ["i1", "ia"], "routes": {}, "allow_inbound": False}
    r = client.put("/admin/api/apps/a1", headers=AUTH, json=body)
    assert r.status_code == 200, r.text


# -- connect (Task 4) ----------------------------------------------------------
HOOK = ("https://chat.googleapis.com/v1/spaces/HOOKSP/messages"
        "?key=KEYSECRET123&token=TOKSECRET456")
LOCKED_HOOK = ("https://chat.googleapis.com/v1/spaces/LOCKED/messages"
               "?key=KEYSECRET789&token=TOKSECRET000")
ALL_SEV = ["default", "alert", "warning", "info"]


@pytest.fixture(autouse=True)
def _clean_minted_env():
    """`ManagedSecrets.apply` writes os.environ directly; a key minted by one
    test must not make `claim_env_name` refuse the next."""
    def clean():
        for k in list(os.environ):
            if k.startswith(("CHAT_GATEWAY_API_KEY__", "GOOGLE_CHAT_WEBHOOK_URL__")):
                os.environ.pop(k)
    clean()
    yield
    clean()


def _reg(tmp_path):
    return load_registry(tmp_path / "registry.yaml")


def _managed(tmp_path) -> str:
    p = tmp_path / "state" / "managed.env"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _connect(client, **body):
    return client.post("/admin/api/connect", headers=AUTH, json=body)


def _make_a1_inbound(client):
    r = client.put("/admin/api/apps/a1", headers=AUTH,
                   json={"identities": ["i1", "ia"], "routes": {"default": "i1"},
                         "allow_inbound": True, "confirm_app_id": "a1"})
    assert r.status_code == 200, r.text


def test_connect_new_app_chat_sender(tmp_path, monkeypatch):
    client, _, _, audit_path = _build(tmp_path, monkeypatch)
    r = _connect(client, app_id="newapp", new_app=True, sender="app", space="spaces/NEW1",
                 severities=ALL_SEV)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["app_id"] == "newapp"
    assert out["identity"] == "newapp-new-room"
    assert out["space"] == "spaces/NEW1"
    assert out["key_env"] == "CHAT_GATEWAY_API_KEY__NEWAPP"
    assert out["key"].startswith("cgk_")
    assert out["shadows_env_file"] is False
    key = out["key"]

    reg = _reg(tmp_path)
    ident = reg.identities["newapp-new-room"]
    assert (ident.mode, ident.space, ident.display) == ("app", "spaces/NEW1", "newapp · New Room")
    app = reg.apps["newapp"]
    assert app.identities == ["newapp-new-room"]
    assert app.routes == {s: "newapp-new-room" for s in ALL_SEV}
    assert app.allow_inbound is False
    assert "newapp" not in reg.inbound_defaulted  # written explicitly (hard rule #7)
    assert os.environ["CHAT_GATEWAY_API_KEY__NEWAPP"] == key
    assert key in _managed(tmp_path)

    # The key is returned once: never in state, never in the audit.
    assert key not in client.get("/admin/api/state", headers=AUTH).text
    audit = audit_path.read_text(encoding="utf-8")
    assert '"connection_created"' in audit and key not in audit


def test_connect_existing_app_webhook_sender(tmp_path, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    client, _, _, audit_path = _build(tmp_path, monkeypatch)
    r = _connect(client, app_id="a1", sender="webhook", webhook_url=HOOK, display="A1 hooks",
                 avatar="", severities=["alert"])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out == {"app_id": "a1", "identity": "a1-hooksp", "space": "spaces/HOOKSP"}
    for text in (r.text, audit_path.read_text(encoding="utf-8"), caplog.text):
        assert "KEYSECRET123" not in text and "TOKSECRET456" not in text

    reg = _reg(tmp_path)
    ident = reg.identities["a1-hooksp"]
    assert (ident.mode, ident.space, ident.display) == ("webhook", "spaces/HOOKSP", "A1 hooks")
    assert ident.webhook_url_env == "GOOGLE_CHAT_WEBHOOK_URL__A1_HOOKSP"
    assert reg.apps["a1"].identities == ["i1", "ia", "a1-hooksp"]
    assert reg.apps["a1"].routes == {"default": "i1", "alert": "a1-hooksp"}
    assert reg.apps["a1"].allow_inbound is False
    assert HOOK in _managed(tmp_path)
    assert os.environ["GOOGLE_CHAT_WEBHOOK_URL__A1_HOOKSP"] == HOOK


def test_connect_already_connected_is_409(gw):
    client, *_ = gw
    r = _connect(client, app_id="a1", sender="app", space="spaces/ROOMA", severities=["alert"])
    assert r.status_code == 409, r.text
    assert r.json()["category"] == "refused: already connected"
    hook = "https://chat.googleapis.com/v1/spaces/OLD1/messages?key=K9&token=T9"
    r2 = _connect(client, app_id="a1", sender="webhook", webhook_url=hook, display="d")
    assert r2.status_code == 409
    assert r2.json()["category"] == "refused: already connected"
    assert "K9" not in r2.text


def test_two_apps_same_room_get_separate_identities(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    r1 = _connect(client, app_id="first", new_app=True, sender="app", space="spaces/NEW1",
                  severities=["default"])
    r2 = _connect(client, app_id="second", new_app=True, sender="app", space="spaces/NEW1",
                  severities=["default"])
    r3 = _connect(client, app_id="a1", sender="app", space="spaces/NEW1", severities=[])
    assert [r.status_code for r in (r1, r2, r3)] == [201, 201, 201], (r1.text, r2.text, r3.text)
    names = [r.json()["identity"] for r in (r1, r2, r3)]
    assert names == ["first-new-room", "second-new-room", "a1-new-room"]
    reg = _reg(tmp_path)
    assert reg.apps["first"].identities == ["first-new-room"]
    assert reg.apps["second"].identities == ["second-new-room"]
    assert reg.apps["a1"].identities == ["i1", "ia", "a1-new-room"]
    assert reg.apps["a1"].routes == {"default": "i1"}  # no severity chosen, none moved
    assert {reg.identities[n].space for n in names} == {"spaces/NEW1"}


def test_connect_room_not_discovered_is_422(gw):
    client, *_ = gw
    r = _connect(client, app_id="a1", sender="app", space="spaces/NOTJOINED")
    assert r.status_code == 422
    assert r.json()["category"] == "refused: not in room"


@pytest.mark.parametrize("space", ["spaces/../x", "spaces/", HOOK])
def test_connect_bad_space_values_are_422_without_echo(gw, space):
    client, *_ = gw
    r = _connect(client, app_id="a1", sender="app", space=space)
    assert r.status_code == 422
    assert "space" in r.json()["detail"]
    assert space not in r.text
    assert "KEYSECRET123" not in r.text


def test_connect_locked_app_is_403(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    before = (tmp_path / "registry.yaml").read_bytes()
    r = _connect(client, app_id="locked", sender="app", space="spaces/NEW1")
    assert r.status_code == 403, r.text
    assert "registry file edit" in r.json()["detail"]
    assert (tmp_path / "registry.yaml").read_bytes() == before


def test_connect_inbound_app_new_room_is_428_then_200_with_confirm(tmp_path, monkeypatch):
    client, _, _, audit_path = _build(tmp_path, monkeypatch)
    _make_a1_inbound(client)
    body = {"app_id": "a1", "sender": "app", "space": "spaces/NEW1", "severities": ["info"]}
    r = _connect(client, **body)
    assert r.status_code == 428, r.text
    assert r.json()["reasons"] == ["identity spaces added"]
    assert "a1-new-room" not in _reg(tmp_path).identities
    r2 = _connect(client, **body, confirm_app_id="a1")
    assert r2.status_code == 201, r2.text
    assert _reg(tmp_path).apps["a1"].allow_inbound is True  # unchanged, not reset
    assert '"inbound_widened"' in audit_path.read_text(encoding="utf-8")


def test_connect_new_app_with_inbound_asks_for_confirmation(gw):
    client, *_ = gw
    body = {"app_id": "newapp", "new_app": True, "sender": "app", "space": "spaces/NEW1",
            "allow_inbound": True}
    r = _connect(client, **body)
    assert r.status_code == 428
    assert r.json()["reasons"] == ["allow_inbound"]
    assert "CHAT_GATEWAY_API_KEY__NEWAPP" not in os.environ
    assert _connect(client, **body, confirm_app_id="newapp").status_code == 201


def test_connect_into_locked_space_for_inbound_app_is_403(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    _make_a1_inbound(client)
    before = (tmp_path / "registry.yaml").read_bytes()
    r = _connect(client, app_id="a1", sender="webhook", webhook_url=LOCKED_HOOK, display="d",
                 confirm_app_id="a1")
    assert r.status_code == 403, r.text
    assert "inbound_locked app 'locked'" in r.json()["detail"]
    assert "KEYSECRET789" not in r.text
    assert (tmp_path / "registry.yaml").read_bytes() == before
    assert "GOOGLE_CHAT_WEBHOOK_URL__A1_LOCKED" not in os.environ


def test_connect_moves_routes(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    r = client.put("/admin/api/apps/a1", headers=AUTH,
                   json={"identities": ["i1", "ia"], "allow_inbound": False,
                         "routes": {"default": "i1", "alert": "i1", "info": "ia"}})
    assert r.status_code == 200, r.text
    r = _connect(client, app_id="a1", sender="app", space="spaces/NEW1", severities=["alert"])
    assert r.status_code == 201, r.text
    assert _reg(tmp_path).apps["a1"].routes == {"default": "i1", "alert": "a1-new-room",
                                                 "info": "ia"}


def test_connect_is_atomic(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    reg_path = tmp_path / "registry.yaml"
    before, managed_before = reg_path.read_bytes(), _managed(tmp_path)
    ran = []

    def boom(self):
        ran.append(True)
        raise OSError("disk full")

    monkeypatch.setattr(RegistryStore, "_backup", boom)
    r = _connect(client, app_id="newapp", new_app=True, sender="webhook", webhook_url=HOOK,
                 display="New hooks", severities=ALL_SEV)
    assert r.status_code == 500, r.text
    assert ran == [True]  # the failure came after mutate, at the write
    assert "KEYSECRET123" not in r.text
    assert reg_path.read_bytes() == before
    assert _managed(tmp_path) == managed_before
    assert "CHAT_GATEWAY_API_KEY__NEWAPP" not in os.environ
    assert "GOOGLE_CHAT_WEBHOOK_URL__NEWAPP_HOOKSP" not in os.environ
    assert "newapp" not in client.get("/admin/api/state", headers=AUTH).json()["apps"]


def test_connect_request_checks(gw):
    client, *_ = gw
    cases = [
        ({"app_id": "Bad_Id", "sender": "app", "space": "spaces/NEW1"}, 422, None),
        ({"app_id": "a1", "new_app": True, "sender": "app", "space": "spaces/NEW1"}, 409,
         "refused: already exists"),
        ({"app_id": "ghost", "sender": "app", "space": "spaces/NEW1"}, 404, None),
        ({"app_id": "a1", "sender": "carrier-pigeon", "space": "spaces/NEW1"}, 422, None),
        ({"app_id": "a1", "sender": "app", "space": "spaces/NEW1", "severities": ["urgent"]},
         422, None),
        ({"app_id": "a1", "sender": "webhook", "webhook_url": HOOK}, 422, None),
        ({"app_id": "a1", "sender": "webhook", "display": "d",
          "webhook_url": "https://evil.example/x?key=KEYSECRET123"}, 422, None),
    ]
    for body, status, category in cases:
        r = _connect(client, **body)
        assert r.status_code == status, (body, r.text)
        if category:
            assert r.json()["category"] == category
        assert "KEYSECRET123" not in r.text


def test_connect_chat_sender_needs_the_app_adapter(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, with_app=False)
    r = _connect(client, app_id="a1", sender="app", space="spaces/NEW1")
    assert r.status_code == 503
    assert r.json()["category"] == "refused: no chat app"
    # The webhook path still works without the service account.
    r2 = _connect(client, app_id="a1", sender="webhook", webhook_url=HOOK, display="d")
    assert r2.status_code == 201, r2.text


def test_connect_discovery_failure_is_503(gw):
    client, chat, *_ = gw
    chat.fail_with = ChatApiError("Chat API list_spaces failed: HTTP 500 Internal Server Error")
    r = _connect(client, app_id="a1", sender="app", space="spaces/NEW1")
    assert r.status_code == 503
    assert r.json()["category"] == "refused: discovery failed"
    assert "HTTP 500" in r.json()["detail"]


def _hand_edit(client, tmp_path, identities: str, apps: str = ""):
    """Edit registry.yaml by hand, then reload it as an operator would."""
    p = tmp_path / "registry.yaml"
    p.write_text(TEXT.replace("apps:\n", identities + "apps:\n") + apps, encoding="utf-8")
    assert client.post("/admin/api/reload", headers=AUTH).status_code == 200


def test_connect_reuses_an_unheld_chat_app_identity_of_the_app(tmp_path, monkeypatch):
    # a1 already posts in ROOMA (via `ia`), so the leftover lives in NEW1: the
    # shape a disconnect that kept its identity leaves behind.
    client, *_ = _build(tmp_path, monkeypatch)
    _hand_edit(client, tmp_path, "  a1-new-room:\n    display: old\n    mode: app\n"
                                 "    space: spaces/NEW1\n")
    r = _connect(client, app_id="a1", sender="app", space="spaces/NEW1", severities=["alert"])
    assert r.status_code == 201, r.text
    assert r.json()["identity"] == "a1-new-room"
    reg = _reg(tmp_path)
    assert "a1-new-room-2" not in reg.identities
    assert reg.identities["a1-new-room"].display == "old"  # reused as it stands
    assert reg.apps["a1"].identities == ["i1", "ia", "a1-new-room"]
    assert reg.apps["a1"].routes == {"default": "i1", "alert": "a1-new-room"}


def test_connect_does_not_reuse_held_or_foreign_identities(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    monkeypatch.setenv("ADM_KO", "cgk_other")
    _hand_edit(client, tmp_path,
               "  b9-new-room:\n    display: foreign\n    mode: app\n    space: spaces/NEW1\n"
               "  a1-held:\n    display: held\n    mode: app\n    space: spaces/NEW1\n",
               "  other:\n    key_env: ADM_KO\n    identities: [a1-held]\n"
               "    allow_inbound: false\n")
    r = _connect(client, app_id="a1", sender="app", space="spaces/NEW1")
    assert r.status_code == 201, r.text
    assert r.json()["identity"] == "a1-new-room"
    reg = _reg(tmp_path)
    assert reg.identities["a1-new-room"].display == "a1 · New Room"  # newly created
    assert reg.apps["a1"].identities == ["i1", "ia", "a1-new-room"]
    assert reg.apps["other"].identities == ["a1-held"]
    assert not any("b9-new-room" in a.identities for a in reg.apps.values())


# -- disconnect (Task 5) -------------------------------------------------------
def _disconnect(client, **body):
    return client.post("/admin/api/disconnect", headers=AUTH, json=body)


def test_disconnect_requires_typed_confirm(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    before = (tmp_path / "registry.yaml").read_bytes()
    for confirm in ("", "locked", "A1"):
        r = _disconnect(client, app_id="a1", space="spaces/OLD1", confirm_app_id=confirm)
        assert r.status_code == 428, r.text
        assert r.json()["category"] == "refused: confirmation required"
    assert (tmp_path / "registry.yaml").read_bytes() == before


def test_disconnect_request_checks(gw):
    client, *_ = gw
    cases = [
        ({"app_id": "Bad_Id", "space": "spaces/OLD1", "confirm_app_id": "Bad_Id"}, 422, None),
        ({"app_id": "ghost", "space": "spaces/OLD1", "confirm_app_id": "ghost"}, 404, None),
        ({"app_id": "a1", "space": HOOK, "confirm_app_id": "a1"}, 422, None),
        ({"app_id": "a1", "space": "spaces/../x", "confirm_app_id": "a1"}, 422, None),
        ({"app_id": "a1", "space": "spaces/NEW1", "confirm_app_id": "a1"}, 404,
         "refused: not connected"),
    ]
    for body, status, category in cases:
        r = _disconnect(client, **body)
        assert r.status_code == status, (body, r.text)
        if category:
            assert r.json()["category"] == category
        assert "KEYSECRET123" not in r.text and "spaces/../x" not in r.text


def test_disconnect_drops_grants_and_routes(tmp_path, monkeypatch):
    client, _, _, audit_path = _build(tmp_path, monkeypatch)
    r = _disconnect(client, app_id="a1", space="spaces/OLD1", confirm_app_id="a1",
                    delete_unheld_identities=False)
    assert r.status_code == 200, r.text
    assert r.json() == {"app_id": "a1", "space": "spaces/OLD1", "removed": ["i1"],
                        "deleted": [], "kept": [], "orphaned_env": []}
    reg = _reg(tmp_path)  # the written file loads
    assert reg.apps["a1"].identities == ["ia"]
    assert reg.apps["a1"].routes == {}
    assert reg.apps["a1"].allow_inbound is False
    assert "i1" in reg.identities  # not asked to delete: kept, un-granted
    assert reg.apps["locked"].identities == ["il"]
    audit = audit_path.read_text(encoding="utf-8")
    assert '"connection_removed"' in audit and "x.example" not in audit


def test_disconnect_deletes_unheld_identity_and_managed_secret(tmp_path, monkeypatch):
    client, _, _, audit_path = _build(tmp_path, monkeypatch)
    r = _connect(client, app_id="a1", sender="webhook", webhook_url=HOOK, display="d",
                 severities=["alert"])
    assert r.status_code == 201, r.text
    assert HOOK in _managed(tmp_path)
    r = _disconnect(client, app_id="a1", space="spaces/HOOKSP", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json() == {"app_id": "a1", "space": "spaces/HOOKSP", "removed": ["a1-hooksp"],
                        "deleted": ["a1-hooksp"], "kept": [], "orphaned_env": []}
    reg = _reg(tmp_path)
    assert "a1-hooksp" not in reg.identities
    assert reg.apps["a1"].identities == ["i1", "ia"]
    assert reg.apps["a1"].routes == {"default": "i1"}
    assert HOOK not in _managed(tmp_path)
    assert "GOOGLE_CHAT_WEBHOOK_URL__A1_HOOKSP" not in os.environ
    for text in (r.text, audit_path.read_text(encoding="utf-8")):
        assert "KEYSECRET123" not in text and "TOKSECRET456" not in text


def test_disconnect_keeps_identity_another_app_holds(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    monkeypatch.setenv("ADM_KO", "cgk_other")
    _hand_edit(client, tmp_path, "", "  other:\n    key_env: ADM_KO\n    identities: [i1]\n"
                                     "    allow_inbound: false\n")
    r = _disconnect(client, app_id="a1", space="spaces/OLD1", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json()["removed"] == ["i1"]
    assert r.json()["deleted"] == [] and r.json()["kept"] == []
    reg = _reg(tmp_path)
    assert "i1" in reg.identities
    assert reg.apps["other"].identities == ["i1"]
    assert reg.apps["a1"].identities == ["ia"]


def test_disconnect_keeps_identity_whose_secret_is_process_env(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, process_env={"ADM_W1"})
    r = _disconnect(client, app_id="a1", space="spaces/OLD1", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json() == {"app_id": "a1", "space": "spaces/OLD1", "removed": ["i1"],
                        "deleted": [], "kept": ["i1"], "orphaned_env": []}
    reg = _reg(tmp_path)
    assert "i1" in reg.identities  # kept, but no longer granted
    assert "i1" not in reg.apps["a1"].identities
    assert os.environ["ADM_W1"] == "https://x.example/hook"


def test_disconnect_locked_app_403(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    before = (tmp_path / "registry.yaml").read_bytes()
    r = _disconnect(client, app_id="locked", space="spaces/LOCKED", confirm_app_id="locked")
    assert r.status_code == 403, r.text
    assert "registry file edit" in r.json()["detail"]
    assert (tmp_path / "registry.yaml").read_bytes() == before


def test_disconnect_strands_alerts_428_then_200(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, checks=1)
    before = (tmp_path / "registry.yaml").read_bytes()
    body = {"app_id": "a1", "space": "spaces/OLD1", "confirm_app_id": "a1"}
    r = _disconnect(client, **body)
    assert r.status_code == 428, r.text
    assert r.json()["category"] == "confirm: stranded alerts"
    assert r.json()["reasons"] == ["1 dead-man check"]
    assert (tmp_path / "registry.yaml").read_bytes() == before
    r2 = _disconnect(client, **body, confirm_stranded_alerts=True)
    assert r2.status_code == 200, r2.text
    assert _reg(tmp_path).apps["a1"].routes == {}


def test_disconnect_two_identities_in_one_room_removes_both(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    text = (TEXT.replace("apps:\n", "  ia2:\n    display: da2\n    mode: app\n"
                                    "    space: spaces/ROOMA\napps:\n")
                .replace("identities: [i1, ia]", "identities: [ia, i1, ia2]")
                .replace("      default: i1\n", "      default: i1\n      info: ia2\n"
                                                "      alert: ia\n"))
    (tmp_path / "registry.yaml").write_text(text, encoding="utf-8")
    assert client.post("/admin/api/reload", headers=AUTH).status_code == 200
    r = _disconnect(client, app_id="a1", space="spaces/ROOMA", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json() == {"app_id": "a1", "space": "spaces/ROOMA", "removed": ["ia", "ia2"],
                        "deleted": ["ia", "ia2"], "kept": [], "orphaned_env": []}
    reg = _reg(tmp_path)
    assert reg.apps["a1"].identities == ["i1"]
    assert reg.apps["a1"].routes == {"default": "i1"}
    assert "ia" not in reg.identities and "ia2" not in reg.identities


# -- final review fixes ----------------------------------------------------------
def _admin_health(client):
    h = client.get("/healthz").json()["admin"]
    return h["refused"], h["last_write_error"]


def test_test_and_verify_refusals_do_not_move_healthz(tmp_path, monkeypatch):
    """Rule #5: /test and /verify are not writes, so a refusal there must not
    count on the store or become `last_write_error`."""
    client, *_ = _build(tmp_path, monkeypatch)
    before = _admin_health(client)
    body = {"app_id": "a1", "identity": "ia"}
    assert client.post("/admin/api/test", headers=AUTH, json=body).status_code == 200
    assert client.post("/admin/api/test", headers=AUTH, json=body).status_code == 429
    assert client.post("/admin/api/test", headers=AUTH,
                       json={"app_id": "a1", "identity": "il"}).status_code == 403
    assert client.post("/admin/api/test", headers=AUTH,
                       json={"app_id": "nope", "identity": "ia"}).status_code == 404
    assert client.post("/admin/api/verify", headers=AUTH,
                       json={"identity": "i1"}).status_code == 409
    assert client.post("/admin/api/verify", headers=AUTH,
                       json={"identity": "ibad"}).status_code == 409
    assert _admin_health(client) == before


def test_test_and_verify_503_without_app_does_not_move_healthz(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, with_app=False)
    before = _admin_health(client)
    assert client.post("/admin/api/test", headers=AUTH,
                       json={"app_id": "a1", "identity": "ia"}).status_code == 503
    assert client.post("/admin/api/verify", headers=AUTH,
                       json={"identity": "ia"}).status_code == 503
    assert _admin_health(client) == before


def test_connect_refusal_still_counts_on_healthz(gw):
    client, *_ = gw
    refused, _ = _admin_health(client)
    r = _connect(client, app_id="a1", sender="app", space="spaces/ROOMA", severities=["alert"])
    assert r.status_code == 409
    assert _admin_health(client) == (refused + 1, "refused: already connected")


def test_disconnect_reports_a_hand_env_url_as_orphaned(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, hand_env={"ADM_W1"})
    r = _disconnect(client, app_id="a1", space="spaces/OLD1", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json() == {"app_id": "a1", "space": "spaces/OLD1", "removed": ["i1"],
                        "deleted": ["i1"], "kept": [], "orphaned_env": ["ADM_W1"]}
    assert "x.example" not in r.text  # names only, never the value


def test_disconnect_orphaned_env_skips_a_variable_another_identity_uses(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch, hand_env={"ADM_W1"})
    _hand_edit(client, tmp_path, "  i1b:\n    display: d1b\n    webhook_url_env: ADM_W1\n"
                                 "    space: spaces/OTHER\n")
    r = _disconnect(client, app_id="a1", space="spaces/OLD1", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == ["i1"] and r.json()["orphaned_env"] == []


def test_disconnect_managed_secret_is_not_orphaned(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    assert _connect(client, app_id="a1", sender="webhook", webhook_url=HOOK, display="d",
                    severities=["alert"]).status_code == 201
    r = _disconnect(client, app_id="a1", space="spaces/HOOKSP", confirm_app_id="a1")
    assert r.status_code == 200, r.text
    assert r.json()["orphaned_env"] == []


def test_disconnect_is_atomic(tmp_path, monkeypatch):
    client, *_ = _build(tmp_path, monkeypatch)
    assert _connect(client, app_id="a1", sender="webhook", webhook_url=HOOK, display="d",
                    severities=["alert"]).status_code == 201
    reg_path = tmp_path / "registry.yaml"
    before, managed_before = reg_path.read_bytes(), _managed(tmp_path)
    ran = []

    def boom(self):
        ran.append(True)
        raise OSError("disk full")

    monkeypatch.setattr(RegistryStore, "_backup", boom)
    r = _disconnect(client, app_id="a1", space="spaces/HOOKSP", confirm_app_id="a1")
    assert r.status_code == 500, r.text
    assert ran == [True]
    assert "KEYSECRET123" not in r.text
    assert reg_path.read_bytes() == before
    assert _managed(tmp_path) == managed_before
    assert os.environ["GOOGLE_CHAT_WEBHOOK_URL__A1_HOOKSP"] == HOOK
    state = client.get("/admin/api/state", headers=AUTH).json()
    assert "a1-hooksp" in state["apps"]["a1"]["identities"]


def test_rooms_checked_at_is_iso_utc(gw):
    client, *_ = gw
    from datetime import datetime
    stamp = client.get("/admin/api/rooms", headers=AUTH).json()["checked_at"]
    parsed = datetime.fromisoformat(stamp)
    assert parsed.utcoffset().total_seconds() == 0


NEW_ROUTES = [
    ("GET", "/admin/api/rooms", None),
    ("POST", "/admin/api/test", {"app_id": "a1", "identity": "ia"}),
    ("POST", "/admin/api/verify", {"identity": "ia"}),
    ("POST", "/admin/api/connect", {"app_id": "a1", "sender": "app", "space": "spaces/NEW1"}),
    ("POST", "/admin/api/disconnect", {"app_id": "a1", "space": "spaces/OLD1",
                                       "confirm_app_id": "a1"}),
]


@pytest.mark.parametrize("method,path,body", NEW_ROUTES)
def test_new_routes_need_the_key_and_refuse_a_foreign_origin(tmp_path, monkeypatch,
                                                             method, path, body):
    client, chat, webhook, _ = _build(tmp_path, monkeypatch)
    before = (tmp_path / "registry.yaml").read_bytes()
    kw = {"json": body} if body is not None else {}
    assert client.request(method, path, **kw).status_code == 401
    r = client.request(method, path, headers={**AUTH, "Origin": "http://evil.example"}, **kw)
    assert r.status_code == 403
    assert client.get("/healthz").json()["admin"]["cross_origin_refused"] == 1
    assert chat.sent == [] and webhook.sent == [] and chat.get_calls == []
    assert (tmp_path / "registry.yaml").read_bytes() == before
