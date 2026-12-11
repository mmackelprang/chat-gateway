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


def _build(tmp_path, monkeypatch, *, with_app=True, checks=0):
    monkeypatch.setenv("CHAT_GATEWAY_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("ADM_K1", "cgk_tenant_one")
    monkeypatch.setenv("ADM_W1", "https://x.example/hook")
    p = tmp_path / "registry.yaml"
    p.write_text(TEXT, encoding="utf-8")
    holder = RegistryHolder(load_registry(p))
    secrets = ManagedSecrets(tmp_path / "state" / "managed.env",
                             process_env_names=frozenset({"CHAT_GATEWAY_ADMIN_KEY"}),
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
    assert out["reasons"] == ["1 dead-man checks"]
    assert "alerts_undeliverable" in out["detail"]
    r2 = client.put("/admin/api/apps/a1", headers=AUTH,
                    json={**body, "confirm_stranded_alerts": True})
    assert r2.status_code == 200, r2.text


def test_put_app_without_checks_is_not_asked(gw):
    client, *_ = gw
    body = {"identities": ["i1", "ia"], "routes": {}, "allow_inbound": False}
    r = client.put("/admin/api/apps/a1", headers=AUTH, json=body)
    assert r.status_code == 200, r.text
