"""CG-90 Task 7 — the shell is static, CSP-locked, and stores nothing."""
import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chat_gateway.admin import AdminWiring
from chat_gateway.admin_audit import AdminAudit
from chat_gateway.inbox import Inbox
from chat_gateway.managed_secrets import ManagedSecrets
from chat_gateway.registry import load_registry
from chat_gateway.registry_holder import RegistryHolder
from chat_gateway.registry_store import RegistryStore
from chat_gateway.service import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "chat_gateway" / "static" / "admin"
ADMIN = "cgk_admin_page_tests"
AUTH = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture()
def gw(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_GATEWAY_ADMIN_KEY", ADMIN)
    p = tmp_path / "registry.yaml"
    p.write_text("identities:\n  i1:\n    display: d\n    webhook_url_env: PG_W\n"
                 "apps:\n  a1:\n    key_env: PG_K\n    identities: [i1]\n"
                 "    allow_inbound: false\n", encoding="utf-8")
    holder = RegistryHolder(load_registry(p))
    secrets = ManagedSecrets(tmp_path / "state" / "managed.env",
                             process_env_names=frozenset(), environ=os.environ)
    wiring = AdminWiring(store=RegistryStore(p, holder, secrets), secrets=secrets,
                         audit=AdminAudit(tmp_path / "state" / "admin_audit.jsonl"))
    return (TestClient(create_app(holder, Inbox(), {"webhook": object()}, admin=wiring)),)


def test_page_is_served_with_strict_headers(gw):
    client, *_ = gw
    r = client.get("/admin")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp
    assert r.headers["cache-control"] == "no-store"


def test_only_known_static_files_are_served(gw):
    client, *_ = gw
    assert client.get("/admin/static/admin.js").status_code == 200
    assert client.get("/admin/static/admin.css").status_code == 200
    assert client.get("/admin/static/..%2Fadmin.py").status_code == 404
    assert client.get("/admin/static/index.html").status_code == 404


def test_no_inline_script_and_no_third_party_origin():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "<script>" not in html and "onclick=" not in html
    for f in (p for p in STATIC.iterdir() if p.is_file()):  # avatars/ holds PNGs
        text = f.read_text(encoding="utf-8")
        assert "http://" not in text and "cdn" not in text.lower()


def test_the_admin_key_is_never_persisted_by_the_page():
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    for api in ("localStorage", "sessionStorage", "document.cookie", "indexedDB"):
        assert api not in js
    assert "innerHTML" not in js  # all data rendered via textContent
    # D5: the board's expanded-rooms set and the selected app are page variables
    # (lost on reload by design), so the storage ban above covers them too.
    assert "let expanded = new Set();" in js and "let selectedApp = null;" in js


def test_api_responses_are_no_store(gw):
    client, *_ = gw
    assert client.get("/admin/api/state", headers=AUTH).headers["cache-control"] == "no-store"


def test_avatar_url_is_handed_to_the_operator_and_nothing_is_loaded_cross_origin():
    """The picker hands the operator the public raw PNG URL to paste into Chat; the
    page never fetches or embeds anything from GitHub (CSP img-src/connect-src
    stay 'self'). The gallery link is gone: the picker replaced it."""
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    assert "AVATAR_GALLERY" not in js and "github.com/mmackelprang" not in js
    assert not re.search(r"""\bsrc\s*[:=]\s*["'`]?https?:""", js)
    assert "new Image" not in js
    assert not re.search(r"""fetch\(\s*["'`]https?:""", js)
    # The only <img> the page builds is the bundled avatar, served same-origin
    # (D6); the raw GitHub URL exists once, as the constant handed to the operator.
    for m in re.finditer(r"""el\("img",\s*\{([^}]*)\}""", js):
        assert 'src: "/admin/static/avatars/"' in m.group(1), m.group(0)
    raw = "https://raw.githubusercontent.com/"
    assert js.count(raw) == 1
    assert f'AVATAR_PNG_PATTERN = "{raw}' in js
    for line in js.splitlines():
        if "https://" in line:
            assert line.lstrip().startswith("const AVATAR_PNG_PATTERN =") or 'startsWith("https://")' in line, line


def test_write_never_throws_after_the_mutation_succeeded():
    """A minted or rotated key is committed server-side before `refresh()` runs;
    if that follow-up GET threw, the caller would never reach `reveal()` and the
    key would be lost (for a rotation, the old one is already dead)."""
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    body = js[js.index("async function write("):]
    body = body[:body.index("\n}\n")]
    assert "try { await refresh(); }" in body
    assert body.count("await refresh()") == 1
    assert body.rstrip().endswith("return out;")


def test_conditional_children_never_render_as_literal_null():
    """UAT (Task 8) saw a literal "null" on the board and the reveal panel:
    DOM append/prepend/replaceChildren stringify null. Every such call must go
    through the one helper that skips null/undefined."""
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    helper = js[js.index("function toNodes("):]
    helper = helper[:helper.index("\n}\n")]
    assert "if (c != null)" in helper
    assert "function view(...nodes) { $(\"view\").replaceChildren(...toNodes(nodes)); }" in js
    calls = re.findall(r"\.(append|prepend|replaceChildren)\(([^)]*)", js)
    assert calls, "expected DOM insertion calls"
    for method, arg in calls:
        assert arg.startswith("...toNodes("), f".{method}({arg}) bypasses toNodes"


def test_rule_6_is_stated_once_in_the_typed_confirm():
    """The server's 428 detail already quotes hard rule #6; the page appends its
    own copy only when the server's text lacks it."""
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    fn = js[js.index("async function withInboundConfirm("):]
    fn = fn[:fn.index("\n}\n")]
    assert "note: has || !/hard rule #6/i.test(e.message) ? RULE_6 : null" in fn


def test_mcp_snippet_is_gated_on_the_state_flag():
    """CG-90 final review (minor): the reveal panel offers an MCP config only
    when the gateway serves /mcp — otherwise it hands the operator a config for
    a 404."""
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    fn = js[js.index("function reveal("):]
    fn = fn[:fn.index("\n}\n")]
    assert "state.mcp_enabled ?" in fn
    assert fn.count('"MCP client config"') == 1


def test_replace_webhook_handles_the_inbound_428():
    """CG-90 final review I1: moving an inbound app's identity to a new space is
    a 428; the page answers it with one typed confirmation of the identity name."""
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    fn = js[js.index("function replaceWebhook("):]
    fn = fn[:fn.index("\n}\n")]
    assert "e.status !== 428" in fn and "typedConfirm(" in fn and "confirm_name" in fn


def test_no_inline_style_attribute_the_csp_would_block():
    """The page's CSP is `style-src 'self'` with no 'unsafe-inline', which blocks
    `style="…"` attributes — including ones set through setAttribute. A styled
    element that silently renders unstyled is the failure; classes in admin.css
    are the fix."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    assert "style=" not in html and "<style" not in html
    assert not re.search(r"""\bstyle\s*:\s*["']""", js)
    assert "setAttribute(\"style\"" not in js and "setAttribute('style'" not in js


def test_page_probes_before_showing_the_login():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    assert '<section id="login" hidden>' in html
    assert 'id="auth-mode" class="pill warn" hidden>open · no sign-in<' in html
    fn = js[js.index("async function probePosture("):]
    fn = fn[:fn.index("\n}\n")]
    assert "await refresh()" in fn and 'e.status === 401' in fn
    # a 401 shows the login silently; any other failure shows its message
    assert 'e.status === 401 ? "" : e.message' in fn
    assert 'document.addEventListener("DOMContentLoaded"' in js and "probePosture()" in js


def test_hidden_attribute_beats_display_classes():
    """UAT 2026-10-16 found the `open \u00b7 no sign-in` pill visible in key mode:
    `.pill` sets `display`, which outranks the UA `[hidden]{display:none}` rule, so
    neither the markup's `hidden` nor `signOut`'s `.hidden = true` hid it."""
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    assert "[hidden] { display:none !important; }" in css


def test_api_sends_no_authorization_header_without_a_key():
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    fn = js[js.index("async function api("):]
    fn = fn[:fn.index("\n}\n")]
    assert 'Authorization: "Bearer " +' not in fn
    assert 'if (k) headers.Authorization = "Bearer " + k;' in fn


def test_avatar_route_serves_bundled_icons_and_nothing_else(gw):
    client, *_ = gw
    r = client.get("/admin/static/avatars/alert.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.headers["Content-Security-Policy"]
    assert client.get("/admin/static/avatars/nope.png").status_code == 404
    assert client.get("/admin/static/avatars/..%2Fadmin.py").status_code == 404
    assert client.get("/admin/static/avatars/..%2F..%2Fregistry.py.png").status_code == 404


def test_css_defines_the_cg92_tokens_in_both_schemes():
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    for token in ("--panel:", "--locked-bg:", "--accent-soft:"):
        assert css.count(token) == 2, f"{token} must be defined in light and dark"
    for needle in (".matrix-wrap", "dialog::backdrop", ".avatar.s40",
                   "@media (max-width: 720px)", "[hidden] { display:none !important; }"):
        assert needle in css, needle


# --- CG-92 Task 6: shell, router, notices, dialog, refusal plumbing ----------

def _js():
    return (STATIC / "admin.js").read_text(encoding="utf-8")


def _html():
    return (STATIC / "index.html").read_text(encoding="utf-8")


def _fn(js, head):
    body = js[js.index(head):]
    return body[:body.index("\n}\n")]


def test_router_knows_every_route():
    js = _js()
    assert "function routeFromHash(" in js
    fn = _fn(js, "function routeFromHash(")
    for literal in ('"connections"', '"connect"', '"connection"', '"advanced"', '"board"',
                    '"app"', '"identity"', '"room"', '"new-app"', '"new-identity"', '"replace"', '"reveal"'):
        assert literal in fn, literal
    for name in ("function navigate(", "function render(", "function guardNavigation(",
                 "function setDirty(", "function notFound(", "function revealView("):
        assert name in js, name
    assert "let dirty = false;" in js
    assert 'addEventListener("hashchange"' in js


def test_unknown_ids_route_to_not_found():
    js = _js()
    assert "state.apps[params.id]) || notFound(" in js
    assert "state.identities[params.id]) || notFound(" in js
    assert "Object.hasOwn(state.apps, params.id)" in js and "Object.hasOwn(state.identities, params.id)" in js
    assert "function appInspector(" in js and "function identityInspector(" in js and "function roomInspector(" in js


def test_typed_confirm_is_a_modal_dialog_with_a_gated_verb():
    js = _js()
    fn = _fn(js, "function typedConfirm(")
    assert "showModal()" in fn
    assert "verbBtn.disabled = " in fn and "expected" in fn
    assert 'v === "ok" ? input.value : null' in fn
    assert "trigger.focus()" in js[js.index("function dialogClosed("):js.index("function typedConfirm(")]
    assert 'class: "card"' not in fn  # the card version is gone
    for opt in ("title", "intro", "reasons", "expected", "verb", "tone"):
        assert opt in js[js.index("function typedConfirm("):][:200], opt


def test_in_page_wording_and_dialog_shell():
    html = _html()
    assert '<dialog id="confirm"' in html and '<dialog id="shortcuts"' in html
    # CG-93 §4.1: the nav is Connections · Connect a room · Advanced; New app
    # and New identity moved into the Advanced view's tools row.
    for ident in ("nav-connections", "nav-connect", "nav-advanced", 'id="filter"', 'id="registry-menu"',
                  "menu-refresh", "menu-reload", "menu-shortcuts", 'id="banners"', 'id="crumbs"',
                  'id="view"', 'id="notices"', 'id="counts"'):
        assert ident in html, ident
    # CG-91 pieces are untouched
    assert '<section id="login" hidden>' in html
    assert 'id="auth-mode" class="pill warn" hidden>open · no sign-in<' in html
    assert "<script>" not in html and "style=" not in html


def test_notices_replace_the_toast():
    js = _js()
    assert "function notify(" in js
    fn = _fn(js, "function notify(")
    assert "6000" in fn and "alert" in fn and "status" in fn
    assert 'role' in fn


def test_api_attaches_category_and_reasons():
    fn = _fn(_js(), "async function api(")
    assert "e.category = data && data.category" in fn or "err.category = data && data.category" in fn
    assert "reasons = data && data.reasons" in fn


def test_explain_is_category_first():
    fn = _fn(_js(), "function explain(")
    assert fn.index("e.category") < fn.index("e.status")


def test_inbound_confirm_passes_reasons_through():
    fn = _fn(_js(), "async function withInboundConfirm(")
    assert "reasons: e.reasons" in fn


def test_probe_resumes_the_hash_and_keys_are_wired():
    js = _js()
    fn = _fn(js, "async function probePosture(")
    assert "render()" in fn and "board()" not in fn
    assert "function onKey(" in js
    keys = _fn(js, "function onKey(")
    assert '"/"' in keys and '"Escape"' in keys and '"?"' in keys


def test_route_key_is_the_single_normalisation():
    js = _js()
    assert 'function routeKey(hash) { return hash || "#/"; }' in js
    assert "shownHash = routeKey(window.location.hash)" in js
    assert "const target = routeKey(window.location.hash)" in js
    nav = _fn(js, "function navigate(")
    assert "routeKey(window.location.hash) === routeKey(hash)) render()" in nav


def test_hrefFor_is_the_only_route_builder():
    js = _js()
    assert "function hrefFor(name, id)" in js
    outside = js.replace(_fn(js, "function hrefFor("), "")
    assert '"#/app/"' not in outside and '"#/identity/"' not in outside and '"#/room/"' not in outside


def test_show_key_bypasses_the_guard_and_sign_out_clears_dirty():
    js = _js()
    sk = _fn(js, "function showKey(")
    assert "setDirty(false)" in sk and "navigate(" not in sk and "guardNavigation" not in sk
    assert "setDirty(false)" in _fn(js, "function signOut(")


def test_dialog_copy_prefers_reasons_over_detail():
    js = _js()
    assert 'REFUSED_INTRO = "The server refused this save until you confirm:"' in js
    assert "intro: has ? REFUSED_INTRO : e.message" in _fn(js, "async function withInboundConfirm(")
    assert "intro: has ? REFUSED_INTRO : e.message" in _fn(js, "function replaceWebhook(")


def test_view_is_not_a_live_region_and_toast_rule_is_gone():
    assert "aria-live" not in _html()
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    assert "#toast" not in css and "kbd {" in css


# --- CG-92 Task 7: the board — grant matrix, bounded region, collapsible rooms

CAPTION = ("Which app may send as which identity, grouped by room. A column with two or more dots "
           "is a shared identity; a collapsed room shows one column, and a dot there means the app "
           "sends into that room.")


def test_board_is_a_real_table_in_a_bounded_region():
    js = _js()
    fn = _fn(js, "function board(")
    assert 'class: "matrix"' in js and 'class: "matrix-wrap"' in js
    assert 'el("caption"' in js and CAPTION in js
    assert 'scope: "colgroup"' in js and 'scope: "col"' in js and 'scope: "row"' in js
    assert '"table-wrap"' not in fn  # the two old tables are gone
    assert "state.rooms" in fn  # D2: the page never re-derives rooms


def test_rooms_collapse_by_default_in_page_memory_only():
    js = _js()
    assert "let expanded = new Set();" in js and "let selectedApp = null;" in js
    for name in ("function toggleRoom(", "function expandAll(", "function collapseAll(", "function expandRoomsOf("):
        assert name in js, name
    assert '"aria-expanded"' in js
    assert '"any identity here"' in js
    assert '"Expand all rooms"' in js and '"Collapse all rooms"' in js
    assert '" room groups expanded · remembered for this session only"' in js
    assert "Enter expands the room" in js
    # a collapsed group header shows the id WITHOUT `spaces/`; the full id stays in the title and the expanded header
    fn = _fn(js, "function groupHeaderCell(")
    assert 'const shortLabel = g.space ? roomSegment(g.space) : "no room";' in fn
    assert 'title: roomLabel(g.space), text: collapsed ? shortLabel : roomLabel(g.space)' in fn
    assert "cannot route inbound; not covered by any lock" in js
    assert 'id: "expand-all"' in js and 'id: "collapse-all"' in js


def test_avatar_mark_is_same_origin_or_a_dashed_circle():
    js = _js()
    fn = _fn(js, "function avatarMark(")
    assert 'src: "/admin/static/avatars/"' in fn and 'alt: ""' in fn
    assert "createElementNS" in fn and '"custom avatar URL"' in fn and '"no avatar recorded"' in fn
    assert "state.avatars" in fn  # a bundled NAME, decided by the server's list, not by shape
    assert "function relTime(" in js


def test_filter_is_a_plain_substring_never_a_regexp():
    js = _js()
    fn = _fn(js, "function applyFilter(")
    assert ".toLowerCase().includes(" in fn
    assert "new RegExp(" not in js
    assert '" apps · "' in fn and '" identities match "' in fn


def test_grid_keyboard_contract():
    js = _js()
    fn = _fn(js, "function gridKeydown(")
    for key in ('"ArrowLeft"', '"ArrowRight"', '"Home"', '"End"', '"ArrowUp"', '"ArrowDown"', '"Enter"', '" "'):
        assert key in fn, key
    assert "setRovingStop(cells, target)" in fn  # one stop: the moved-to cell gets tabindex 0
    assert "tabIndex = -1" in _fn(js, "function setRovingStop(") and "tabIndex = 0" in _fn(js, "function setRovingStop(")
    # Up/Down between the group row and the identity row ride on the group's span;
    # a collapsed column (header or cell) expands on Enter/click.
    assert "dataset.span" in fn and "cur.dataset.collapsed" in fn
    assert '"data-span": g.start + "," + g.end' in js and '"data-collapsed": collapsed ? "1" : null' in js
    assert "cell.dataset.collapsed" in _fn(js, "function gridClick(")
    # edges: the arrow is claimed before the target search, so the page never scrolls under the grid
    assert fn.index("ev.preventDefault()") < fn.index("const cells = ")
    # after a toggle the matrix re-renders and focus returns to that room's header
    assert "focusRoomHeader(" in _fn(js, "function toggleRoom(")
    assert 'x.dataset.grid.startsWith("0,")' in _fn(js, "function focusRoomHeader(")


def test_board_states_are_worded_as_the_spec():
    js = _js()
    assert '"aria-busy": "true"' in js and "Loading registry…" in js
    assert "Nothing registered yet. An app needs an identity to send as, so start there." in js
    assert "identities, no apps. Nothing can send until an app is registered and granted one." in js
    assert "apps and nothing to send as. Every grant list is empty." in js
    assert "Could not load the registry view (HTTP " in js and 'text: "Retry", on: { click: reloadView }' in js
    assert "reloadView()" in js[js.index('$("menu-refresh")'):]  # a failed Refresh view is the card, not a stale board
    assert 'class: "cards"' in js  # phone rendering of the same data
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    assert css.count("var(--group-h)") == 2 and "--group-h:" in css  # one height for the group row and the identity row's top


# --- CG-92 Task 8: the app inspector — grants by room, consequences before Save

def test_app_inspector_replaces_app_detail_and_tracks_dirty():
    js = _js()
    assert "function appInspector(" in js and "function appDetail(" not in js
    fn = _fn(js, "function appInspector(")
    assert "expandRoomsOf(" in fn  # D5: entry expands the app's rooms and selects its row
    assert "setDirty(" in fn
    assert '"Unsaved changes"' in js and '"No changes"' in js
    assert 'class: "savebar"' in js
    assert "ungrant" in fn  # `?ungrant=<name>` enters with that box unchecked and the bar dirty
    assert 'addEventListener("input"' in fn and 'addEventListener("change"' in fn


def test_app_inspector_copy_is_the_specs():
    js = _js()
    # API key card: one status line by key_source; rotate/mint disabled when the process env owns the key
    assert 'key_source === "process"' in js
    assert "Missing — this app cannot authenticate. Mint a key to fix it." in js
    assert "which overrides managed.env at boot — rotate it in the compose environment, not here" in js
    assert "is still in the read-only .env — inert now, but it would come back if managed.env were lost. Remove that line by hand." in js
    # Sends as: the three dynamic notes and the locked callout
    assert "New room for an inbound app — Save will ask you to confirm (rule #6)" in js
    assert "Also removes its routes: " in js and "Severities left without a route return 503 at /v1/notify" in js
    assert " — an inbound app cannot be granted an identity here." in js
    assert "Grants on an inbound_locked app are a registry file edit, not a console action. Routes and display names stay editable here." in js
    assert "held by no other app" in js and "also held by " in js
    # Routes: the computed CG-86 line, four variants
    assert "an all-clear will land in a different room from the alert it closes" in js
    assert "All severities post to one room." in js
    assert "No routes — every /v1/notify returns 503. Set a default at least" in js
    # Inbound
    assert "Receives inbound from:" in js and "nothing (inbound off)" in js
    assert "Inbound can be narrowed here, never widened." in js
    assert "turning this on asks for a typed confirmation" in js
    # Recent deliveries, danger zone
    assert "No deliveries since the gateway started. The log is in memory; the newest five are shown." in js
    assert "inbox_pending" in js and "poll or drain its inbox first" in js
    assert "Deleting an inbound_locked app is a registry file edit" in js
    assert "queued messages close as unroutable" in js


def test_read_app_fields_keeps_the_ordered_identities_rule_and_the_put_body():
    js = _js()
    fn = _fn(js, "function readAppFields(")
    assert "if (a.inbound_locked) identities = a.identities.slice();" in fn
    for key in ("identities,", "routes,", "allow_inbound:", 'callback_url: readOptional(form, "callback_url")',
                "allowed_users:", 'unreachable_message: readOptional(form, "unreachable_message")'):
        assert key in fn, key
    save = _fn(js, "function appInspector(")
    # CG-93 Task 8: through putApp, which composes the inbound and stranded-alerts confirmations
    assert "putApp(appId, readAppFields(form, a))" in save


def test_router_parses_the_query_string():
    fn = _fn(_js(), "function routeFromHash(")
    assert "URLSearchParams" in fn


# --- CG-92 Task 9: identity and room inspectors, avatar picker, replace webhook

def test_identity_and_room_inspectors_and_picker_copy():
    js = _js()
    for head in ("function identityInspector(", "function roomInspector(", "function avatarPicker(", "function replaceWebhook("):
        assert head in js, head
    assert "function renameIdentity(" not in js  # the inspector renames inline
    assert "aria-pressed" in _fn(js, "function avatarPicker(")
    assert "avatarMark(" in _fn(js, "function avatarPicker(") and ", 40)" in _fn(js, "function avatarPicker(")
    assert '"Recorded: bundled icon' in js and "Remove it from" in js and "Select URL" in js
    assert "AVATAR_PNG_PATTERN.replace(" in js and 'startsWith("https://")' in js
    assert "Recording an avatar here does not change the webhook." in js
    assert "Not granted to any app. Nothing can send as this identity" in js
    assert "?ungrant=" in js and "Consequences" in js
    fn = _fn(js, "function identityInspector(")
    # CG-93 Task 8: the avatar card is shared with the room editor
    assert 'write("PUT", url, { avatar: pending })' in _fn(js, "function identityAvatarCard(")
    assert '"/admin/api/identities/" + encodeURIComponent(name)' in _fn(js, "function identityNameRow(")
    assert "identityNameRow(" in fn and "identityAvatarCard(" in fn
    assert "Delete identity" in js or "deleteIdentity(" in fn


# --- CG-92 Task 10: new app draft, identity stepper, reveal, discard guard

def test_new_app_draft_return_ticket_and_stepper():
    js = _js()
    assert "?return=new-app" in js and "let draft = null;" in js
    assert '"Discard the unsaved new app?"' in js and '"Discard unsaved changes?"' in js
    assert '"Back to new app (pre-granted)"' in js
    ni = _fn(js, "function newIdentity(")
    assert "avatarPicker(" in ni and "avatar" in ni
    assert 'query.get("return") === "new-app"' in ni and "Open identity" in js  # never an unconditional jump
    assert "Never shown again" in js


def test_reveal_view_selects_on_http_and_done_is_the_only_way_out():
    js = _js()
    fn = _fn(js, "function reveal(")
    assert "window.isSecureContext" in js and "Copy — selects on HTTP" in fn
    assert '"Select key"' in fn and "details" in fn and '"Done — I have stored the key"' in js
    assert "Leave this page and the key is gone" in js


def test_stale_page_panel_picks_the_recovery_by_category():
    js = _js()
    fn = _fn(js, "function stalePanel(")
    assert "Refresh view" in fn and "Reload from disk" in fn
    assert "The registry changed since this page loaded. Your edits are kept." in js
    assert "refused: edited outside the console" in fn


# --- CG-93 Task 6: navigation, the Connections home, Test / Verify, Advanced --

def test_home_is_connections_and_board_moves_to_advanced():
    js, html = _js(), _html()
    route = _fn(js, "function routeFromHash(")
    assert 'if (!seg.length) return r("connections", {});' in route
    assert 'seg[0] === "advanced"' in route and 'return r("board", {});' in route
    href = _fn(js, "function hrefFor(")
    assert 'case "connections": return "#/";' in href and 'case "board": return "#/advanced";' in href
    assert 'case "connect": return "#/connect";' in href and '"#/connection/"' in href
    rnd = _fn(js, "function render(")
    assert "connections()" in rnd and "board()" in rnd and "loadRooms(false)" in rnd
    # nav: three entries, in order; New app / New identity moved into Advanced's tools row
    order = [html.index(f'id="nav-{n}"') for n in ("connections", "connect", "advanced")]
    assert order == sorted(order)
    for text in (">Connections<", ">Connect a room<", ">Advanced<"):
        assert text in html, text
    assert "nav-new-app" not in html and "nav-new-identity" not in html and "nav-board" not in html
    tools = _fn(js, "function advancedTools(")
    assert '"New app"' in tools and '"New identity"' in tools
    assert "advancedTools()" in _fn(js, "function board(")
    for name in ("function connections(", "function appConnectionCard(", "function roomRows(",
                 "async function testRow(", "async function verifyRow(", "async function loadRooms(",
                 "function readyRooms("):
        assert name in js, name
    # spec §4.2 copy
    for text in ("Nothing is connected yet.", "Not connected to any room", "granted, no route",
                 "Room name unavailable — discovery failed", "as Chat Gateway", "Webhook URL not set",
                 "Ready to connect — the Chat Gateway app is in these rooms, nothing posts:",
                 "A webhook can only be checked by posting — use Test", "Edit this room"):
        assert text in js, text
    card = _fn(js, "function appConnectionCard(")
    assert 'hrefFor("connect") + "?app=" + encodeURIComponent(appId)' in card
    # room rows ordered by the first severity routed there, unrouted last
    assert 'const ROW_ORDER = ["alert", "warning", "info", "default"];' in js
    assert "ROW_ORDER" in _fn(js, "function roomRows(")
    # Ready to connect excludes every space any identity names
    ready = _fn(js, "function readyRooms(")
    assert "state.identities" in ready and ".space" in ready
    # the page reaches the discovery endpoint with refresh only on Check again
    assert '"/admin/api/rooms" + (refresh ? "?refresh=1" : "")' in _fn(js, "async function loadRooms(")


def test_test_button_is_disabled_for_ten_seconds():
    fn = _fn(_js(), "async function testRow(")
    assert '"/admin/api/test"' in fn
    assert "10000" in fn
    assert "disabled = true" in fn
    assert "explain(e)" in fn  # a refusal renders inline in the row, by category


def test_verify_only_for_chat_app_identities():
    js = _js()
    fn = _fn(js, "async function verifyRow(")
    assert 'mode === "app"' in fn
    assert fn.index('mode === "app"') < fn.index('"/admin/api/verify"')
    assert "explain(e)" in fn
    # the Verify button itself is only built for a chat-app identity
    line = _fn(js, "function senderLine(")
    assert 'i.mode === "app" ?' in line


def test_removed_from_room_needs_a_successful_discovery():
    js = _js()
    i = js.index("Chat Gateway is no longer in this room")
    j = js.rfind("rooms.ok", 0, i)
    assert j != -1 and i - j < 300
    assert "rooms.available" in js[j - 200:i]


def test_new_refusal_categories_have_one_home():
    fn = _fn(_js(), "function explain(")
    for cat in ("refused: test too soon", "refused: identity not held",
                "refused: no chat app", "refused: not a chat-app identity"):
        assert f'case "{cat}"' in fn, cat


def test_row_actions_wrap_on_a_phone():
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    phone = css[css.index("@media (max-width: 720px)"):]
    assert ".c-actions" in phone


def test_result_line_stays_in_the_accessibility_tree_when_empty():
    """Review fix: a role=status line that is display:none until filled is out of
    the accessibility tree, so screen readers often never announce the result."""
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    for m in re.finditer(r"\.c-result:empty\s*\{([^}]*)\}", css):
        assert "display:none" not in m.group(1).replace(" ", "")
    assert re.search(r"\.c-result:empty\s*\{", css)


def test_successful_verify_rereads_discovery():
    """Spec §4.5: Verify refreshes the server's discovery cache, so the page
    re-reads /rooms after a 200 and the row state repaints to agree."""
    fn = _fn(_js(), "async function verifyRow(")
    ok = fn.index('"/admin/api/verify"')
    assert "loadRooms(false)" in fn[ok:fn.index("catch (e)")]


# --- CG-93 Task 7: the guided Connect a room flow ------------------------------

def test_actor_badges_use_the_three_labels():
    js = _js()
    fn = _fn(js, "function actorBadge(")
    assert '"actor actor-" + kind' in fn
    assert 'const ACTORS = { console: "Console", chat: "You · in Google Chat", app: "You · in your app" };' in js
    assert "Waiting for you" in js
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    for cls in (".actor-console", ".actor-chat", ".actor-app"):
        assert cls in css, cls
    m = re.search(r"\.manual-step\s*\{([^}]*)\}", css)
    assert m and "border-left" in m.group(1) and "var(--accent)" in m.group(1)


def test_connect_flow_posts_once_to_connect():
    js = _js()
    fn = _fn(js, "function connectFlow(")
    assert fn.count('"/admin/api/connect"') == 1 and js.count('"/admin/api/connect"') == 1
    # a room joined seconds ago is not refused from the server's 60 s cache
    assert "loadRooms(true)" in fn
    assert fn.index("loadRooms(true)") < fn.index('"/admin/api/connect"')
    # a widening 428 is the typed confirm; both confirmations ride the resubmit
    assert "typedConfirm(" in fn and "confirm_app_id" in fn and "confirm_stranded_alerts" in fn
    # refusals land at their step, through explain() / the stale panel
    step = _fn(js, "function connectStepFor(")
    for cat in ("refused: already connected", "refused: not in room", "refused: discovery failed",
                "refused: no chat app", "refused: bad space", "refused: already exists"):
        assert f'"{cat}"' in step, cat
    assert "showFormError(" in fn  # the stale panel, or explain()'s words
    for cat in ("refused: already connected", "refused: already exists"):
        assert f'case "{cat}"' in _fn(js, "function explain("), cat
    # the home screen's Test logic is shared, not copied
    assert "testControls(" in fn and "testControls(" in _fn(js, "function senderLine(")


def test_key_step_precedes_test_for_new_apps():
    js = _js()
    fn = _fn(js, "function connectFlow(")
    assert "r.key ? [keyStep, testStep] : [testStep, keyStep]" in fn
    assert "This is the only time it is shown." in fn
    assert "already has a key; nothing to do in the app" in fn
    # the reveal panel's pieces are reused, not forked
    assert "reveal(r, true)" in fn
    assert js.count('"MCP client config"') == 1


def test_webhook_url_field_is_cleared_after_save():
    """Hard rule #2: the URL is read once, at submit, never kept in page state,
    and the field is emptied as soon as the request returns, success or not."""
    js = _js()
    fn = _fn(js, "function connectFlow(")
    assert 'type: "password"' in fn[fn.index("const urlInput"):][:300]
    assert 'autocomplete: "off"' in fn[fn.index("const urlInput"):][:300]
    assert fn.count("urlInput.value") <= 4
    assert "webhook_url: urlInput.value" in fn
    assert re.search(r"finally\s*\{\s*urlInput\.value = \"\";", fn)
    assert "d.webhook_url" not in js and "webhookUrl" not in js


def test_stranded_alerts_needs_a_tick():
    js = _js()
    tick = _fn(js, "async function tickConfirm(")
    assert 'type: "checkbox"' in tick and "verbBtn.disabled = !box.checked" in tick
    fn = _fn(js, "function connectFlow(")
    # CG-93 Task 8: the dialog is shared (strandedConfirm), not forked
    assert "e.category === STRANDED" in fn and "strandedConfirm(" in fn
    assert "tickConfirm(" in _fn(js, "function strandedConfirm(")
    assert "confirm_stranded_alerts = true" in fn


def test_changing_the_app_resets_steps_4_and_5():
    """Review fix 1: step 4's defaults belong to the chosen app (new vs
    existing, and which one). A different app recomputes them and walks
    steps 4 and 5 again instead of submitting the previous app's set."""
    fn = _fn(_js(), "function connectFlow(")
    chosen = fn[fn.index("function appChosen("):]
    chosen = chosen[:chosen.index("\n  }\n")]
    assert "d.chosenFor === appKey()" in chosen
    assert "d.sevsFor = null" in chosen and "d.repliesFor = null" in chosen
    assert "d.done.delete(4)" in chosen and "d.done.delete(5)" in chosen
    assert "if (n === 1) appChosen();" in fn
    assert 'const appKey = () => d.appMode + ":" + appId();' in fn
    assert "if (d.sevsFor === appKey()) return;" in fn and "if (d.repliesFor === appKey()) return;" in fn


def test_a_submit_that_returns_after_leaving_never_paints_or_drops_a_key():
    """Review fix 2: Discard during the POST nulls connectDraft; the orphaned
    submit must not paint the flow over the new page, and a minted key goes
    to the key panel rather than being lost."""
    fn = _fn(_js(), "function connectFlow(")
    sub = fn[fn.index("async function submit("):]
    post = sub.index('"/admin/api/connect"')
    guard = sub.index("if (connectDraft !== d) {\n", post)
    assert "if (r && r.key) showKey(r);" in sub[guard:guard + 300]
    assert guard < sub.index("d.result = r;")
    # no confirm dialog over another page, and nothing sent after leaving mid-check
    assert "if (connectDraft !== d) throw e;" in sub
    assert sub.index("if (connectDraft !== d) return;") < post


# --- CG-93 Task 8: the room editor and Disconnect -----------------------------

def test_room_editor_has_two_saves():
    """Spec §4.4, C10: one Save per section, each ONE existing endpoint call —
    severities through PUT /api/apps/<id>, the sender through
    PUT /api/identities/<name>. Never a chained write."""
    js = _js()
    assert "The room editor is not built yet." not in js  # Task 6's placeholder is gone
    ed = _fn(js, "function connectionEditor(")
    # severities: the shared move semantics, saved through the one stranded-aware PUT
    assert "severityChoices(" in ed and "severityChoices(" in _fn(js, "function connectFlow(")
    assert "putApp(appId, {" in ed and '"Save severities"' in ed
    for key in ("identities: a.identities.slice()", "routes: routesAfter()", "allow_inbound: a.allow_inbound", "allowed_users:"):
        assert key in ed, key
    assert "callback_url" not in ed and "unreachable_message" not in ed  # omitted = unchanged
    # C8: a newly checked severity routes to the first identity in the room by name
    assert "names.slice().sort()" in ed
    # sender: the CG-92 pieces, each its own save
    assert "identityNameRow(" in ed and "identityAvatarCard(" in ed
    assert "identityNameRow(" in _fn(js, "function identityInspector(") and "identityAvatarCard(" in _fn(js, "function identityInspector(")
    assert 'write("PUT", url, { display: input.value.trim() })' in _fn(js, "function identityNameRow(")
    assert 'write("PUT", url, { avatar: pending })' in _fn(js, "function identityAvatarCard(")
    # replies: one line linking to the app's settings
    assert "repliesLine(appId, a)" in ed and 'hrefFor("app", appId)' in ed
    # the editor itself never writes the disconnect; it opens the dialog
    assert '"/admin/api/disconnect"' not in ed and "disconnectDialog(appId, space)" in ed
    # locked: severities stay editable, Disconnect is disabled with the reason
    assert "disabled: !!a.inbound_locked" in ed and "FILE_EDIT" in ed
    # the draft is page memory only and is dropped when the route leaves
    assert 'if (name !== "connection") editorDraft = null;' in _fn(js, "function render(")


def test_webhook_sender_copy_says_chat_is_unchanged():
    js = _js()
    ed = _fn(js, "function connectionEditor(")
    assert "WEBHOOK_SENDER_NOTE" in ed and "CHAT_APP_SENDER_NOTE" in ed
    assert ('const WEBHOOK_SENDER_NOTE = "The display name and avatar recorded here do not change what Chat shows — '
            'those are fixed in the webhook\'s own dialog in Google Chat. Only Replace webhook… changes the sender Chat shows.";') in js
    assert 'const CHAT_APP_SENDER_NOTE = "Sent as the Chat Gateway app; its name and icon are set in Google Cloud, not here.";' in js
    assert 'hrefFor("replace", n)' in ed and "replaceReasonFor(n)" in ed
    assert "replaceReasonFor(name)" in _fn(js, "function identityInspector(")


def test_disconnect_uses_the_atomic_endpoint():
    """Spec §4.4, C6, C9: one POST /admin/api/disconnect after a typed confirm
    naming the severities left without a route; never PUT-then-DELETE."""
    js = _js()
    fn = _fn(js, "async function disconnectDialog(")
    assert js.count('"/admin/api/disconnect"') == 1 and '"/admin/api/disconnect"' in fn
    assert "/delete" not in fn and '"PUT"' not in fn
    assert "typedConfirm(" in fn and "expected: appId" in fn
    for key in ("app_id: appId", "space", "delete_unheld_identities: del", "confirm_app_id: typed", "confirm_stranded_alerts: ack"):
        assert key in fn, key
    assert "withStrandedConfirm(" in fn
    # the intro names what is left without a route; the C9 warning is computed from state
    assert "left without a route" in fn and "heartbeat_checks" in fn
    assert "their alerts would have nowhere to go and /healthz would report alerts_undeliverable" in fn
    # the unheld-identity checkbox, default checked, only when one exists
    assert 'type: "checkbox", checked: true' in fn and "unheld.length" in fn
    assert "The Chat Gateway app stays in the room; remove it in Google Chat if nothing else posts there." in fn
    # success: back home with a notice naming removed / deleted / kept
    assert 'hrefFor("connections")' in fn
    for word in ("r.removed", "r.deleted", "r.kept"):
        assert word in fn, word
    assert "\" set in the gateway's process environment — remove \"" in fn
    # the typed confirm grew an optional extra block (the checkbox), nothing else
    assert "extra" in _fn(js, "async function typedConfirm(")
    # reachable from the room row's menu, disabled for a locked app
    line = _fn(js, "function senderLine(")
    assert '"Disconnect…"' in line and "disconnectDialog(appId, row.space)" in line
    assert 'case "refused: not connected"' in _fn(js, "function explain(")


def test_app_inspector_handles_stranded_alerts():
    """C9: every PUT that can 428 `confirm: stranded alerts` goes through one
    helper — the tick dialog, then the same body with the acknowledgement —
    composed with the inbound typed confirm."""
    js = _js()
    put = _fn(js, "function putApp(")
    assert "withInboundConfirm(appId, (c) => withStrandedConfirm(appId, (ack) =>" in put
    assert '"/admin/api/apps/" + encodeURIComponent(appId)' in put
    assert "confirm_app_id: c, confirm_stranded_alerts: ack" in put
    assert js.count('write("PUT", "/admin/api/apps/"') == 1  # the one PUT site
    assert "putApp(appId, readAppFields(form, a))" in _fn(js, "function appInspector(")
    ws = _fn(js, "async function withStrandedConfirm(")
    assert "e.category !== STRANDED" in ws and "strandedConfirm(" in ws and "send(true)" in ws
    assert 'const STRANDED = "confirm: stranded alerts";' in js
    assert "tickConfirm(" in _fn(js, "function strandedConfirm(")
    # the inbound helper never answers a stranded 428 with a typed id
    assert "e.category === STRANDED" in _fn(js, "async function withInboundConfirm(")
    # the connect flow reuses the same dialog rather than forking it
    assert "strandedConfirm(" in _fn(js, "function connectFlow(") and js.count("tickConfirm(") == 2  # definition + strandedConfirm


def test_disconnect_never_claims_to_delete_a_secret_it_keeps():
    """Final review: only a managed secret is deleted with its identity. A URL
    in the hand-written .env outlives it, and the dialog and notice say so."""
    fn = _fn(_js(), "async function disconnectDialog(")
    # the "also delete" label names a managed secret only for a managed source
    assert 'state.identities[n].secret_source === "managed"' in fn
    assert 'state.identities[n].secret_source === ".env"' in fn
    assert "\"'s webhook URL stays\" : \"'s webhook URLs stay\"" in fn
    assert "\" in the hand-written .env — remove \"" in fn and "\" there by hand.\"" in fn
    assert "and the managed webhook secret" in fn and "andList(managed)" in fn
    # the notice lists orphaned_env names beside kept, plural-correct
    assert "r.orphaned_env" in fn
    assert "(r.orphaned_env.length === 1 ? \"its value stays\" : \"their values stay\")" in fn
    assert "(r.kept.length === 1 ? \"its webhook URL is\" : \"their webhook URLs are\")" in fn
    assert "Kept: \" + r.kept.join(\", \") + \" — its webhook URL" not in fn
    assert "sticky: r.kept.length > 0 || r.orphaned_env.length > 0" in fn


def test_dead_man_check_count_is_plural_correct():
    fn = _fn(_js(), "async function disconnectDialog(")
    assert '" dead-man check" + (checks === 1 ? "" : "s")' in fn
    assert '" dead-man checks;' not in fn


def test_severities_save_repaints_only_if_the_page_did_not_move():
    ed = _fn(_js(), "function connectionEditor(")
    save = ed[ed.index('sevSave.addEventListener("click"'):]
    save = save[:save.index("\n  });\n")]
    assert "const at = routeKey(window.location.hash);" in save
    assert save.index("const at = routeKey(window.location.hash);") < save.index("await putApp(")
    assert "if (routeKey(window.location.hash) === at) rerender();" in save
    assert 'routeFromHash().name === "connection"' not in save
