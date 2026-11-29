"""Holy Center app-level wiring — route + template contracts, post-BAKER→TRAIN M3.

M3 (the EXCISION) removed the stamp/plan legacy. What this guards now:
  * /talk (the desktop activation page since the browser HologramChat retired on 2026-10-30)
    hosts the Holy Center persona panel (editable persona + holy.js) but NO cooked-plans
    list and NO stamp bread — the baker ships via inject_train_card;
  * the retired /plan review desk answers a 410 tombstone (no template resurrection);
  * the /api/holy/specs* stamp routes are GONE; the persona + lanes + chat routes stay;
  * the Lab's own /api/lab/chat is UNCHANGED (no persona injected there);
  * spec_schema.contract_repo_path survives for the operator-settings surface.

The companion guard test (test_baker_legacy_gone.py) covers the negative-space invariants
(no `/plan/` non-tombstone route, no stamps/launch_bridge import, archive folder intact).
"""
from __future__ import annotations

import asyncio

from Local_AI_Chat.spec_schema import contract_repo_path
from Local_AI_Chat import persona

import app
from route_introspect import route_paths

_ROOT = app._PKG_ROOT
# the persona editor moved with the retirement: talk.html -> the desktop activation page
_TALK_HTML = (_ROOT / "templates" / "talk_station.html").read_text(encoding="utf-8")
_SETTINGS_HTML = (_ROOT / "templates" / "settings.html").read_text(encoding="utf-8")
_SETTINGS_JS = (_ROOT / "static" / "settings.js").read_text(encoding="utf-8")
_HOLY_JS = (_ROOT / "static" / "holy.js").read_text(encoding="utf-8")
_LAB_ROUTER = (_ROOT / "llm_lab" / "router.py").read_text(encoding="utf-8")


def _client_call(method: str, path: str, **kw):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.request(method, path, **kw)

    return asyncio.run(_go())


# --- template contracts ----------------------------------------------------

def test_talk_has_holy_center_persona_panel():
    for marker in (
        'id="holy-center"',
        'id="holy-sysprompt"',
        'id="holy-sp-text"',
        'id="holy-sp-default"',
        "Save changes",
        "Load default",
        'src="/static/holy.js',
    ):
        assert marker in _TALK_HTML
    # the persona panel is not mode-gated, and the page carries no browser conversation lane.
    assert "talk-local-only" not in _TALK_HTML, "the mode-only gating class must be gone"
    assert 'id="local-send"' not in _TALK_HTML, "no browser chat composer on the desktop page"


def test_talk_cooked_plans_list_is_gone():
    """M3 (the EXCISION): the cooked-plans list panel + archive group are removed from the
    chat surface (the baker ships an idea onto /train via inject_train_card)."""
    for gone in (
        'id="holy-plans"',
        'id="holy-plans-list"',
        'id="holy-plans-toggle"',
        'id="holy-archived"',
        "Cooked plans",
    ):
        assert gone not in _TALK_HTML, f"cooked-plans markup {gone!r} must be gone (M3)"


def test_talk_stamp_bake_affordance_is_gone():
    """The stamp bread + Save-plan affordance stays gone (removed in M2, sealed in M3)."""
    for gone in (
        'id="holy-bake"',
        'id="holy-bake-save"',
        "This reply looks like a launch spec",
    ):
        assert gone not in _TALK_HTML, f"stamp bread {gone!r} must be gone"
    # holy.js drives ONLY the persona now: no plan list, no stamp, no lane read, no /plan links.
    for gone_js in (
        "/api/holy/save-plan", "looksLikeSpec", "/api/holy/lanes",
        "/api/holy/specs", "/plan/",
    ):
        assert gone_js not in _HOLY_JS, f"holy.js must drop {gone_js!r} (M3)"
    assert 'addEventListener("holo:localreply"' not in _HOLY_JS
    assert 'addEventListener("holo:localreset"' not in _HOLY_JS


def test_lab_chat_untouched_by_persona():
    """The Lab's own chat route must NOT inject the baker persona (that's /talk-only)."""
    assert "load_baker_prompt" not in _LAB_ROUTER
    assert "Local_AI_Chat" not in _LAB_ROUTER
    paths = route_paths(app.app)
    assert "/api/holy/chat" in paths
    # the /plan/<slug> path is still registered — as the 410 tombstone, not the review desk.
    assert "/plan/{slug}" in paths
    assert '"/api/lab/chat"' in _LAB_ROUTER


# --- the retired /plan desk: 410 tombstone ---------------------------------

def test_plan_slug_returns_410_tombstone():
    r = _client_call("GET", "/plan/whatever-slug")
    assert r.status_code == 410
    assert "Crew Train" in r.text and "/train" in r.text
    # no template resurrection — a plain-text tombstone, not the old review-desk HTML.
    assert "plan-repo-corner" not in r.text
    assert "plan-stamp-btn" not in r.text


def test_bare_plan_returns_410_tombstone():
    r = _client_call("GET", "/plan")
    assert r.status_code == 410
    assert "/train" in r.text


# --- the stamp/plan API routes are gone ------------------------------------

def test_holy_specs_routes_are_removed():
    # No route registered for the old cooked-plans list / detail / save-plan / stamp.
    paths = route_paths(app.app)
    for gone in (
        "/api/holy/specs",
        "/api/holy/specs/{slug}",
        "/api/holy/save-plan",
        "/api/holy/specs/{slug}/stamp",
        "/api/holy/specs/{slug}/archive",
    ):
        assert gone not in paths, f"stamp-flow route {gone!r} must be gone (M3)"


def test_save_plan_route_404s():
    r = _client_call("POST", "/api/holy/save-plan", json={"reply": "x"})
    assert r.status_code == 404


# --- surviving persona + lanes routes --------------------------------------

def test_system_prompt_get():
    r = _client_call("GET", "/api/holy/system-prompt")
    assert r.status_code == 200
    assert "Idea Baker" in r.json()["text"]


def test_system_prompt_default_route():
    r = _client_call("GET", "/api/holy/system-prompt/default")
    assert r.status_code == 200
    assert r.json()["text"] == persona.load_default_persona()


def test_system_prompt_save_uses_override_and_preserves_default(tmp_path, monkeypatch):
    default_path = tmp_path / "system_prompt.md"
    override_path = tmp_path / "system_prompt.local.md"
    original = (
        f"# Default\n\n{persona.START_MARKER}\n\nBuilt-in default\n\n"
        f"{persona.END_MARKER}\n"
    )
    default_path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(persona, "PROMPT_PATH", default_path)
    monkeypatch.setattr(persona, "OVERRIDE_PATH", override_path)

    r = _client_call("PUT", "/api/holy/system-prompt", json={"text": "My saved changes"})
    assert r.status_code == 200
    assert r.json()["text"] == "My saved changes"
    assert override_path.read_text(encoding="utf-8") == "My saved changes\n"
    assert default_path.read_text(encoding="utf-8") == original
    assert _client_call("GET", "/api/holy/system-prompt").json()["text"] == "My saved changes"
    assert _client_call("GET", "/api/holy/system-prompt/default").json()["text"] == "Built-in default"

    r = _client_call("PUT", "/api/holy/system-prompt/default")
    assert r.status_code == 200
    assert r.json()["text"] == "Built-in default"
    assert not override_path.exists()
    assert _client_call("GET", "/api/holy/system-prompt").json()["text"] == "Built-in default"


def test_settings_has_holy_center_section():
    for marker in (
        "Holy Center",
        'id="hc-planning"',
        'id="hc-sending"',
        'id="hc-floor-note"',
        "HOLY_CENTER_ARM_LAUNCH=0",     # the emergency-floor doc is on the page
    ):
        assert marker in _SETTINGS_HTML, marker
    assert "saveHolyCenter" in _SETTINGS_JS
    assert "holy_center" in _SETTINGS_JS
    assert "env_floor" in _SETTINGS_JS


def test_lanes_route_shape(monkeypatch):
    # default install => both lanes ON, no floor. The lanes are retained operator switches
    # (they gate nothing in the baker path post-M3) surfaced for /settings.
    monkeypatch.delenv("HOLY_CENTER_ARM_LAUNCH", raising=False)
    r = _client_call("GET", "/api/holy/lanes")
    assert r.status_code == 200
    d = r.json()
    assert set(d) >= {"planning_enabled", "crew_sending_enabled", "env_floor"}
    assert d["planning_enabled"] is True and d["crew_sending_enabled"] is True


def test_lanes_route_reflects_env_floor(monkeypatch):
    monkeypatch.setenv("HOLY_CENTER_ARM_LAUNCH", "0")
    r = _client_call("GET", "/api/holy/lanes")
    d = r.json()
    assert d["crew_sending_enabled"] is False and d["env_floor"] is True


# --- spec_schema.contract_repo_path survives (used by operator_settings) ----

def test_contract_repo_path_hides_operator_home():
    from pathlib import Path
    # The operator's REAL home, not /home/<user>: macOS homes live under /Users.
    assert contract_repo_path(str(Path.home() / "projects" / "x")) == "~/projects/x"
    assert contract_repo_path("~/a/b") == "~/a/b"                 # idempotent
    assert contract_repo_path("/srv/outside") == "/srv/outside"  # nothing to hide
