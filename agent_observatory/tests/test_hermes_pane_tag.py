"""Hermes panes carry a LOCAL LLM tag with the real model (observatory/hermes_pane_tag.py).

Card "Hermes LOCAL LLM tag": the + Hermes pane's header read only ``hermes hermes``. It now reads
``hermes · LOCAL LLM · strata-qwen38`` everywhere panes are listed, follows a ``/model`` switch
(read from Hermes' status footer in the poller's screen sweep), says ``loading <model>…`` while
llmr swaps, never claims LOCAL for a cloud model, and the talk page points at — but never answers —
a Hermes approval prompt.

Every screen below is RECORDED text: the footers are copied from live Hermes v0.22.2 panes
(``☤ local-qwen │ 16.8K/1M pinned │ …``, 2026-10-18) and the existing ``hermes_session.txt``
fixture (``⚕ MiniMax-M3 │ …``); the approval panel is Hermes' own layout
(hermes_cli/cli_tui_mixin.py ``_render_approval``, English locale). The llmr statuses are the
router's real ``/api/status`` shape. No live router, no live config, no live pane.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from observatory import hermes_pane_tag as hpt
from observatory import holo_terminal

_ROOT = Path(__file__).resolve().parents[1]
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "screens"

# ------------------------------------------------------------------------------ recorded screens

_RULE = "─" * 120
FOOTER_LOCAL_QWEN = (" ☤ local-qwen │ 16.8K/1M pinned │ [░░░░░░░░░░] 2% │ ◷ 67.2s │ ↑ 1 t/s │ 11m │ "
                     "⏲ 1m 7s │ ✓ 9m" + " " * 60 + "─ Friendly greeting")
FOOTER_LOCAL_DEEPSEEK = " ☤ local-deepseek │ 3.1K/512K │ [░░░░░░░░░░] 1% │ 2m │ ⏲ 0s"
FOOTER_LOCAL = " ☤ local │ ctx -- │ [░░░░░░░░░░] -- │ 8s │ ⏲ 0s"
FOOTER_CLOUD = " ⚕ MiniMax-M3 │ 18.5K/1M │ [░░░░░░░░░░] 2% │ 2m │ ⏱ 15s │ ⚠ YOLO"


def _screen(footer: str, *, above: str = "") -> str:
    """A Hermes TUI bottom: banner tail / reply box, the status footer, the composer rules."""
    return "\n".join([
        "│  strata-qwen38 · Nous Research                 local-llm: llmr, switch-model          │",
        "│  Session: 20261018_000000_000000               web: blocked-page-recovery             │",
        "╰" + "─" * 118 + "╯",
        "╭─ ☤ Hermes ─────────────────────────────────────────────────────────╮",
        "    Hello! It is 16:02 here.",
        "╰────────────────────────────────────────────────────────────────────╯",
        above,
        footer,
        _RULE,
        "❯ ",
        _RULE,
    ])


APPROVAL_PANEL = "\n".join([
    "╭──────────────────────────────────────────────────────────────╮",
    "│ ⚠️  Dangerous Command                                          │",
    "│                                                              │",
    "│ rm -rf /tmp/build-cache                                      │",
    "│                                                              │",
    "│ ❯ 1. Allow once                                              │",
    "│   2. Allow for this session                                  │",
    "│   3. Add to permanent allowlist                              │",
    "│   4. Deny                                                    │",
    "│                                                              │",
    "│ Recursive delete                                             │",
    "╰──────────────────────────────────────────────────────────────╯",
])

# The operator's ~/.hermes/config.yaml, the parts that matter (2026-10-18).
CONFIG = {
    "model": {"default": "strata-qwen38", "provider": "local-llm",
              "base_url": "http://127.0.0.1:8700/v1", "api_mode": "chat_completions"},
    "providers": {"local-llm": {
        "name": "Local LLM router (llmr)", "api": "http://127.0.0.1:8700/v1",
        "models": {"default": {}, "strata-qwen38": {}, "llamacpp-qwen35-2b": {},
                   "offload-deepseek-v41": {}}}},
    "model_aliases": {
        "local": {"model": "default", "provider": "local-llm"},
        "local-qwen": {"model": "strata-qwen38", "provider": "local-llm"},
        "local-deepseek": {"model": "offload-deepseek-v41", "provider": "local-llm"},
        "local-small": {"model": "llamacpp-qwen35-2b", "provider": "local-llm"},
    },
}


def _route(rid, title, state, *, active=False, pending=False):
    return {"id": rid, "title": title, "engine": rid.split("-")[0], "state": state,
            "active": active, "pending": pending, "aliases": []}


def _router(active="strata-qwen38", pending=None, states=None):
    states = {"strata-qwen38": "running", "offload-deepseek-v41": "stopped",
              "llamacpp-qwen35-2b": "stopped", **(states or {})}
    titles = {"strata-qwen38": "Qwen3.8-Flash-Next 125B · UD-IQ4_XS",
              "offload-deepseek-v41": "DeepSeek V4.1 Flash 552B · EXL3 3.0 bpw (RAM-pinned experts)",
              "llamacpp-qwen35-2b": "Qwen3.5 2B · Q8"}
    return {"router": {"port": 8700}, "active": active, "pending": pending, "switch": None,
            "routes": [_route(rid, titles[rid], st, active=(rid == active), pending=(rid == pending))
                       for rid, st in states.items()]}


ROUTER_IDLE = _router()
# `/model local-deepseek` sent a request: llmr is switching (auto_switch), the route is starting.
ROUTER_SWITCHING = _router(pending="offload-deepseek-v41",
                           states={"offload-deepseek-v41": "starting"})


@pytest.fixture
def cfg():
    return hpt.parse_config(CONFIG)


@pytest.fixture(autouse=True)
def _fresh_memo():
    hpt._seen.clear()
    yield
    hpt._seen.clear()


# ------------------------------------------------------------------------------ status footer

@pytest.mark.parametrize("footer, want", [
    (FOOTER_LOCAL_QWEN, "local-qwen"),
    (FOOTER_LOCAL_DEEPSEEK, "local-deepseek"),
    (FOOTER_LOCAL, "local"),
    (FOOTER_CLOUD, "MiniMax-M3"),
])
def test_status_footer_names_the_model(footer, want):
    assert hpt.parse_status_model(_screen(footer)) == want


def test_status_footer_from_the_existing_recorded_hermes_session():
    text = (_FIXTURES / "hermes_session.txt").read_text(encoding="utf-8")
    assert hpt.parse_status_model(text) == "MiniMax-M3"


def test_status_footer_ignores_box_tops_prose_and_input_hints():
    text = "\n".join([
        "╭─ ⚕ Hermes ──────────╮",
        "⚕ ❯ msg=interrupt · /queue",
        "● local-qwen is the alias │ for strata",       # prose with one pipe
        "  ⚕ Hermes thinks │ about it │ deeply",          # >1 token before the first pipe
    ])
    assert hpt.parse_status_model(text) is None


def test_the_last_footer_wins_in_a_scrollback():
    text = _screen(FOOTER_LOCAL_QWEN) + "\n" + _screen(FOOTER_LOCAL_DEEPSEEK)
    assert hpt.parse_status_model(text) == "local-deepseek"


# ------------------------------------------------------------------------------ the tag

def test_spawn_without_a_footer_uses_the_config_default(cfg):
    tag = hpt.resolve(None, cfg, ROUTER_IDLE)
    assert tag["label"] == "hermes · LOCAL LLM · strata-qwen38"
    assert tag["local"] is True and tag["loading"] is False
    assert tag["title"] == "Qwen3.8-Flash-Next 125B · UD-IQ4_XS"


def test_local_qwen_footer(cfg):
    model = hpt.parse_status_model(_screen(FOOTER_LOCAL_QWEN))
    assert hpt.resolve(model, cfg, ROUTER_IDLE)["label"] == "hermes · LOCAL LLM · strata-qwen38"


def test_local_deepseek_footer_while_its_route_is_stopped_reads_loading(cfg):
    model = hpt.parse_status_model(_screen(FOOTER_LOCAL_DEEPSEEK))
    tag = hpt.resolve(model, cfg, ROUTER_IDLE)
    assert tag["label"] == "hermes · LOCAL LLM · loading offload-deepseek-v41…"
    assert tag["loading"] is True and tag["model"] == "offload-deepseek-v41"


def test_local_deepseek_with_a_pending_switch_reads_loading_then_plain_once_running(cfg):
    model = hpt.parse_status_model(_screen(FOOTER_LOCAL_DEEPSEEK))
    assert hpt.resolve(model, cfg, ROUTER_SWITCHING)["label"] == \
        "hermes · LOCAL LLM · loading offload-deepseek-v41…"
    done = _router(active="offload-deepseek-v41",
                   states={"offload-deepseek-v41": "running", "strata-qwen38": "stopped"})
    assert hpt.resolve(model, cfg, done)["label"] == "hermes · LOCAL LLM · offload-deepseek-v41"


def test_local_alias_is_the_routers_active_route(cfg):
    model = hpt.parse_status_model(_screen(FOOTER_LOCAL))
    tag = hpt.resolve(model, cfg, ROUTER_IDLE)
    assert tag["label"] == "hermes · LOCAL LLM · strata-qwen38"
    assert tag["shown"] == "local" and tag["title"] == "Qwen3.8-Flash-Next 125B · UD-IQ4_XS"


def test_local_alias_during_a_switch_reads_loading_the_target(cfg):
    model = hpt.parse_status_model(_screen(FOOTER_LOCAL))
    assert hpt.resolve(model, cfg, ROUTER_SWITCHING)["label"] == \
        "hermes · LOCAL LLM · loading offload-deepseek-v41…"


def test_a_pending_switch_to_another_model_leaves_a_running_pane_plain(cfg):
    switching_small = _router(pending="llamacpp-qwen35-2b", states={"llamacpp-qwen35-2b": "starting"})
    model = hpt.parse_status_model(_screen(FOOTER_LOCAL_QWEN))
    assert hpt.resolve(model, cfg, switching_small)["label"] == "hermes · LOCAL LLM · strata-qwen38"


def test_router_down(cfg):
    for footer in (FOOTER_LOCAL, FOOTER_LOCAL_QWEN):
        tag = hpt.resolve(hpt.parse_status_model(_screen(footer)), cfg, None)
        assert tag["label"] == "hermes · LOCAL LLM · router down"
        assert tag["router"] == "down"


def test_cloud_model_is_never_tagged_local(cfg):
    model = hpt.parse_status_model(_screen(FOOTER_CLOUD))
    for router in (ROUTER_IDLE, None):
        tag = hpt.resolve(model, cfg, router)
        assert tag["label"] == "hermes · MiniMax-M3"
        assert tag["local"] is False and hpt.LOCAL_LLM not in tag["label"]


def test_a_cloud_default_provider_is_not_local():
    cloud = hpt.parse_config({"model": {"default": "MiniMax-M3", "provider": "minimax"},
                              "providers": {"minimax": {"api": "https://api.minimax.io/v1"}}})
    assert hpt.resolve(None, cloud, ROUTER_IDLE)["label"] == "hermes · MiniMax-M3"


def test_a_broken_route_shows_its_state_not_a_loading_that_never_ends(cfg):
    failed = _router(states={"offload-deepseek-v41": "failed"})
    assert hpt.resolve("local-deepseek", cfg, failed)["label"] == \
        "hermes · LOCAL LLM · offload-deepseek-v41 · failed"


def test_nothing_known_gives_no_tag():
    assert hpt.resolve(None, hpt.parse_config({}), None) is None


def test_the_config_is_read_by_hermes_local_and_a_missing_file_means_nothing(tmp_path, monkeypatch):
    """Nothing under observatory/ opens ~/.hermes (Phase E): the existing train reader does, and the
    tag parses the dict it returns."""
    import yaml
    from conveyor_engine.calibration import hermes_local
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_HERMES_CONFIG", str(path))
    loaded = hpt.parse_config(hermes_local.read_config())
    assert loaded["default_model"] == "strata-qwen38" and loaded["local_providers"] == {"local-llm"}
    assert loaded["aliases"]["local-qwen"]["model"] == "strata-qwen38"
    monkeypatch.setenv("OBSERVATORY_HERMES_CONFIG", str(tmp_path / "absent.yaml"))
    assert hermes_local.read_config() == {}
    assert hpt.parse_config(hermes_local.read_config())["default_model"] == ""


def test_router_status_unreachable_is_none(monkeypatch):
    monkeypatch.setenv("OBSERVATORY_LLMR_STATUS_URL", "http://127.0.0.1:9/api/status")
    hpt._router_cache.update(until=0.0, url=None, value=None)
    assert hpt.router_status() is None


# ------------------------------------------------------------------------------ the sweep memo

def test_observe_keeps_the_model_sticky_and_the_approval_live(cfg):
    hpt.observe("p1", _screen(FOOTER_LOCAL_QWEN))
    assert hpt.seen("p1")["status_model"] == "local-qwen" and hpt.seen("p1")["approval"] is False
    # the approval panel covers the footer: the model stays, the approval flag rises
    hpt.observe("p1", APPROVAL_PANEL + "\n" + _RULE + "\n❯ \n" + _RULE)
    assert hpt.seen("p1") ["status_model"] == "local-qwen" and hpt.seen("p1")["approval"] is True
    # /model local-deepseek in the pane: the next sweep moves the tag
    hpt.observe("p1", _screen(FOOTER_LOCAL_DEEPSEEK))
    assert hpt.seen("p1")["status_model"] == "local-deepseek" and hpt.seen("p1")["approval"] is False
    hpt.prune(["other"])
    assert hpt.seen("p1")["status_model"] is None


def test_pane_tag_follows_the_swept_footer(monkeypatch):
    monkeypatch.setattr(hpt, "router_status", lambda: ROUTER_IDLE)
    assert hpt.pane_tag("p2", CONFIG)["label"] == "hermes · LOCAL LLM · strata-qwen38"   # at spawn
    hpt.observe("p2", _screen(FOOTER_LOCAL_DEEPSEEK))
    assert hpt.pane_tag("p2", CONFIG)["label"] == "hermes · LOCAL LLM · loading offload-deepseek-v41…"
    hpt.observe("p2", _screen(FOOTER_CLOUD))
    calls = []
    monkeypatch.setattr(hpt, "router_status", lambda: calls.append(1) or ROUTER_IDLE)
    assert hpt.pane_tag("p2", CONFIG)["label"] == "hermes · MiniMax-M3"
    assert calls == [], "a cloud model must not poll the local router"


# ------------------------------------------------------------------------------ approval panel

def test_approval_panel_is_detected_on_a_recorded_screen():
    assert hpt.is_approval(_screen(FOOTER_LOCAL_QWEN, above=APPROVAL_PANEL))


def test_no_approval_without_the_panel():
    assert not hpt.is_approval(_screen(FOOTER_LOCAL_QWEN))
    prose = _screen(FOOTER_LOCAL_QWEN, above="    That is a dangerous command; 1. Deny it.\n"
                                            "    ⚠️  Dangerous Command is Hermes' panel title.")
    assert not hpt.is_approval(prose)


# ------------------------------------------------------------------------------ the poller sweep

def test_poller_sweep_observes_hermes_panes_only(monkeypatch):
    from runtime import loops as loopsmod
    appmod = importlib.import_module("app")
    monkeypatch.setattr(loopsmod, "_pane_state", holo_terminal.PaneState())
    monkeypatch.setattr(loopsmod, "_board", appmod.Board())
    monkeypatch.setattr(loopsmod, "_build_snapshot_safe", lambda: {})
    monkeypatch.setattr(loopsmod, "_history_pass", lambda: None)
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [
        {"addr": "h1", "pane_id": "h1", "dead": False, "agent_kind": "hermes"},
        {"addr": "c1", "pane_id": "c1", "dead": False, "agent_kind": "claude"},
    ])
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda target, **kw: _screen(FOOTER_LOCAL_DEEPSEEK) if target == "h1" else "❯ ")
    asyncio.run(appmod._poll_once())
    assert hpt.seen("h1")["status_model"] == "local-deepseek"
    assert "c1" not in hpt._seen


# ------------------------------------------------------------------------------ /api/terminals

def _get(path):
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path)

    return asyncio.run(_go())


def _post(path, body):
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, json=body)

    return asyncio.run(_go())


def _rows():
    return [
        {"addr": "h1", "pane_id": "h1", "command": "hermes", "session": "hermes", "title": "hermes",
         "window_name": "hermes", "active": False, "dead": False, "alive": True,
         "agent_kind": "hermes", "pid": 1},
        {"addr": "c1", "pane_id": "c1", "command": "claude", "session": "claude", "title": "claude",
         "window_name": "claude", "active": False, "dead": False, "alive": True,
         "agent_kind": "claude", "pid": 2},
    ]


def test_api_terminals_tags_the_hermes_row_and_leaves_others_unchanged(cfg, monkeypatch):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", _rows)
    monkeypatch.setattr(appmod.transcript_mod, "agent_process_for", lambda *_a, **_k: (None, None))
    from conveyor_engine.calibration import hermes_local
    monkeypatch.setattr(hermes_local, "read_config", lambda: CONFIG)
    monkeypatch.setattr(hpt, "router_status", lambda: ROUTER_IDLE)
    hpt.observe("h1", _screen(FOOTER_LOCAL_QWEN, above=APPROVAL_PANEL))
    rows = {t["pane_id"]: t for t in _get("/api/terminals").json()["terminals"]}
    h = rows["h1"]
    assert h["pane_tag"] == "hermes · LOCAL LLM · strata-qwen38"
    assert h["pane_model"]["local"] is True and h["pane_model"]["title"]
    assert h["hermes_approval"] is True
    assert not {"pane_tag", "pane_model", "hermes_approval"} & set(rows["c1"]), \
        "every other pane kind's row must stay exactly as before"


def test_api_terminals_survives_a_tag_failure(monkeypatch):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", _rows)
    monkeypatch.setattr(appmod.transcript_mod, "agent_process_for", lambda *_a, **_k: (None, None))

    def _boom(_pid, _cfg):
        raise RuntimeError("bad config")

    monkeypatch.setattr(hpt, "pane_tag", _boom)
    rows = {t["pane_id"]: t for t in _get("/api/terminals").json()["terminals"]}
    assert rows["h1"]["pane_tag"] is None and rows["c1"]["command"] == "claude"


# ------------------------------------------------------------------------------ the send guard

@pytest.fixture
def sends(monkeypatch):
    from observatory import actions
    calls = []

    def _send(pane_id, **kw):
        calls.append((pane_id, kw))
        return {"ok": True, "sent": True}

    monkeypatch.setattr(actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(holo_terminal, "list_panes_rich", _rows)
    return calls


def test_guarded_send_into_a_hermes_approval_is_refused(sends, monkeypatch):
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda target, **kw: _screen(FOOTER_LOCAL_QWEN, above=APPROVAL_PANEL))
    for body in ({"text": "yes", "enter": True}, {"key": "enter"}, {"key": "escape"}):
        r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True, **body})
        assert r.status_code == 409
        assert r.json() == {"ok": False, "sent": False, "hermes_approval": True,
                            "guard_refused": True,
                            "error": "Hermes is waiting for your approval in the pane"}
    assert sends == [], "nothing may be typed into a Hermes approval prompt"


def test_guarded_send_passes_when_no_approval_is_up(sends, monkeypatch):
    monkeypatch.setattr(holo_terminal, "capture", lambda target, **kw: _screen(FOOTER_LOCAL_QWEN))
    r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True,
                                    "text": "what time is it?", "enter": True})
    assert r.status_code == 200 and [c[0] for c in sends] == ["h1"]


def test_unguarded_and_non_hermes_sends_are_unchanged(sends, monkeypatch):
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda target, **kw: _screen(FOOTER_LOCAL_QWEN, above=APPROVAL_PANEL))
    assert _post("/api/pane/h1/send", {"pane_id": "h1", "key": "down"}).status_code == 200
    assert _post("/api/pane/c1/send", {"pane_id": "c1", "guard_approval": True,
                                       "key": "down"}).status_code == 200
    assert [c[0] for c in sends] == ["h1", "c1"]


# ------------------------------------------------------------------------------ the UI

_APP_JS = (_ROOT / "static" / "app.js").read_text(encoding="utf-8")
_GRID_JS = (_ROOT / "static" / "pty_grid.js").read_text(encoding="utf-8")
_NODE = shutil.which("node")


def _run_node(src: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(src)
        path = fh.name
    try:
        res = subprocess.run([_NODE, path], capture_output=True, text=True, timeout=30, encoding="utf-8")
    finally:
        Path(path).unlink(missing_ok=True)
    assert res.returncode == 0, res.stdout + res.stderr
    return res.stdout


def test_every_pane_list_uses_the_tag():
    # (the browser /talk session picker retired on 2026-10-30 with the browser HologramChat)
    badge = _APP_JS[_APP_JS.index("function cmdBadge"):]
    assert "t.pane_tag" in badge[:badge.index("\n    }\n")], "the live sessions list badge"
    label = _APP_JS[_APP_JS.index("function labelFor"):]
    assert "t.pane_tag" in label[:label.index("\n    }\n")], "the live page's selected-pane title"


@pytest.mark.skipif(_NODE is None, reason="node not available")
def test_terminal_tile_header_shows_the_tag_executing_setkind():
    block = _GRID_JS[_GRID_JS.index("const KIND_GLYPH"):_GRID_JS.index("function idLabel")]
    out = _run_node(block + r"""
function fakeEl() {
  const k = { textContent: "", title: "", cls: {}, classList: { toggle(c, on) { k.cls[c] = !!on; } } };
  return { k, querySelector: () => k, classList: { toggle() {} } };
}
const rows = [
  {agent_kind: "hermes", alive: true, pane_tag: "hermes · LOCAL LLM · strata-qwen38",
   pane_model: {local: true, title: "Qwen3.8-Flash-Next 125B"}},
  {agent_kind: "hermes", alive: true, pane_tag: "hermes · MiniMax-M3", pane_model: {local: false}},
  {agent_kind: "claude", alive: true},
  {agent_kind: "hermes", alive: true},
];
console.log(JSON.stringify(rows.map((s) => { const e = fakeEl(); setKind(e, s);
  return [e.k.textContent, !!e.k.cls["kind-local"], e.k.title]; })));
""")
    got = json.loads(out)
    assert got[0] == ["hermes · LOCAL LLM · strata-qwen38", True,
                      "hermes · LOCAL LLM · strata-qwen38\nQwen3.8-Flash-Next 125B"]
    assert got[1] == ["hermes · MiniMax-M3", False, "hermes · MiniMax-M3"]
    assert got[2] == ["claude", False, ""], "other kinds keep their plain kind tag"
    assert got[3] == ["hermes", False, ""], "no tag known -> the old plain look"


# The browser /talk approval notice and its guarded sends (startTalk) retired on 2026-10-30 with the
# browser HologramChat; the server half (guard_approval refusal) is pinned with the send route.


# ------------------------------------------------------------------------------ /talk round-trip

# Recorded from a live + Hermes pane (v0.22.2, strata-qwen38) answering the talk lane's
# "what time is it?" on 2026-10-18. This build paints ☤, not ⚕: before ☤ was accepted the parser
# never opened the reply box, so /talk's reply loop read nothing back from a Hermes pane.
_LIVE_TALK_SCREEN = """Welcome to Hermes Agent! Type your message or /help for commands.
────────────────────────────────────────
● what time is it?
Initializing agent...
────────────────────────────────────────
  ┊ 💻 preparing terminal…
  ┊ 💻 $         date  0.2s
╭─ ☤ Hermes ──────────────────────────────────────────────────────────────────────╮
4:19 PM EEST, Sunday October 18 2026 (UTC+03:00).
╰─────────────────────────────────────────────────────────────────────────────────╯
 ☤ local-qwen │ ~17.2K/1M pinned │ [░░░░░░░░░░] ~2% │ ◎ 66.7% │ ◷ 5.6s │ ↑ 22 t/s │ 43s │ ⏲ 17s │ ✓ 0s
──────────────────────────────────────────────────────────────────────────────────
❯ Explain this error and how to fix it
──────────────────────────────────────────────────────────────────────────────────"""


def test_a_caduceus_hermes_reply_reaches_the_talk_reply_loop():
    from observatory import hermes_transcript
    out = hermes_transcript.parse(_LIVE_TALK_SCREEN.splitlines(), include_tools=False)
    assert out[out.index("● assistant") + 1] == "4:19 PM EEST, Sunday October 18 2026 (UTC+03:00)."
    assert not any("local-qwen" in line or "Explain this error" in line for line in out), \
        "the ☤ footer and the composer hint are chrome, never chat"
    assert hpt.parse_status_model(_LIVE_TALK_SCREEN) == "local-qwen"


# ------------------------------------------------------------------------------ guard: fail closed
# AU rework #1: the guard must REFUSE when it cannot see — an unreadable/empty Hermes screen or a
# pane list that cannot be read is never "no panel" — and it must re-check before EVERY write the
# send makes, so a panel that appears after the route's precheck still stops the Enter.

@pytest.mark.parametrize("capture", [
    lambda target, **kw: "",                                           # empty screen
    lambda target, **kw: (_ for _ in ()).throw(TimeoutError("ptyd")),  # capture timed out
])
def test_guarded_send_refuses_an_unreadable_hermes_screen(sends, monkeypatch, capture):
    from api import pane_actions
    monkeypatch.setattr(holo_terminal, "capture", capture)
    r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True, "key": "enter"})
    assert r.status_code == 409
    assert r.json()["error"] == pane_actions.GUARD_UNREADABLE and r.json()["guard_refused"] is True
    assert r.json()["hermes_approval"] is False
    assert sends == []


def test_guarded_send_refuses_when_the_pane_list_cannot_be_read(sends, monkeypatch):
    from api import pane_actions

    def _boom():
        raise OSError("ptyd down")

    monkeypatch.setattr(holo_terminal, "list_panes_rich", _boom)
    r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True, "key": "enter"})
    assert r.status_code == 409 and r.json()["error"] == pane_actions.GUARD_NO_PANES
    untrusted = holo_terminal._PaneRows(_rows(), enumeration_ok=False)
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: untrusted)
    r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True, "key": "enter"})
    assert r.status_code == 409 and r.json()["error"] == pane_actions.GUARD_NO_PANES
    assert sends == []


@pytest.fixture
def pty_writes(monkeypatch):
    """The REAL actions.send_to_pane_by_id with only the PTY write (ptyd_client.input) mocked."""
    from observatory import actions
    writes = []

    def _input(sid, data, source=None, atomic=False):
        writes.append(data)
        return {"ok": True}

    monkeypatch.setattr(actions.ptyd_client, "input", _input)
    monkeypatch.setattr(actions.ptyd_client, "list_sessions", lambda: [])
    monkeypatch.setattr(holo_terminal, "list_panes_rich", _rows)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [
        {"pane_id": "h1", "addr": "h1", "command": "hermes", "alive": True}])
    monkeypatch.setattr(actions, "_PRE_ENTER_SETTLE_S", 0.0)
    return writes


def test_a_panel_that_appears_after_the_precheck_stops_the_enter(pty_writes, monkeypatch):
    """The auditor's replay: the precheck sees a normal composer, the panel paints once the text
    lands — the Enter (which would CONFIRM "Allow once") must not be written."""
    calm, panel = _screen(FOOTER_LOCAL_QWEN), _screen(FOOTER_LOCAL_QWEN, above=APPROVAL_PANEL)
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda target, **kw: panel if pty_writes else calm)
    r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True,
                                    "text": "go on", "enter": True})
    assert pty_writes == [b"go on"], "the Enter must never reach a Hermes approval panel"
    assert r.status_code == 409
    body = r.json()
    assert body["guard_refused"] is True and body["hermes_approval"] is True
    assert body["error"] == "Hermes is waiting for your approval in the pane"


def test_a_panel_already_up_when_the_action_runs_writes_nothing(pty_writes, monkeypatch):
    """Precheck calm, then the panel is up before the first byte (the action's own baseline read
    sees it): neither the text nor the Enter is written."""
    calm, panel = _screen(FOOTER_LOCAL_QWEN), _screen(FOOTER_LOCAL_QWEN, above=APPROVAL_PANEL)
    reads = []

    def _capture(target, **kw):
        reads.append(1)
        return calm if len(reads) == 1 else panel

    monkeypatch.setattr(holo_terminal, "capture", _capture)
    for body in ({"text": "yes", "enter": True}, {"key": "enter"}, {"keys": ["down", "enter"]}):
        reads.clear()
        r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True, **body})
        assert r.status_code == 409 and r.json()["hermes_approval"] is True
    assert pty_writes == []


def test_guarded_send_with_no_panel_writes_text_and_enter(pty_writes, monkeypatch):
    from observatory import actions
    monkeypatch.setattr(holo_terminal, "capture", lambda target, **kw: _screen(FOOTER_LOCAL_QWEN))
    monkeypatch.setattr(actions, "_verify_submit", lambda *a, **k: {"submitted": True})
    r = _post("/api/pane/h1/send", {"pane_id": "h1", "guard_approval": True,
                                    "text": "what time is it?", "enter": True})
    assert r.status_code == 200 and "guard_refused" not in r.json()
    assert pty_writes == [b"what time is it?", b"\r"]


def test_the_write_funnel_consults_the_guard_on_every_write_and_only_under_a_guard(pty_writes):
    from observatory import actions
    assert actions._send_bytes("h1", b"x") is True                      # no guard: unchanged
    actions._write_guard.check, actions._write_guard.refused = (lambda t: "held"), None
    try:
        assert actions._send_bytes("h1", b"\r") is False                # a verify-retry Enter too
        assert actions._send_bytes("h1", b"y") is False                 # refused stays refused
    finally:
        actions._write_guard.check, actions._write_guard.refused = None, None
    assert pty_writes == [b"x"]
    assert actions._send_bytes("h1", b"z") is True and pty_writes == [b"x", b"z"]


def test_an_unguarded_send_never_installs_a_guard(monkeypatch):
    """The Live composer and every machine caller pass no write_guard: every write goes out with
    no guard installed, so the /talk guard adds no screen read to their path.

    CHANGED 2026-11-12 (pop-up guard, train run 2026-11-12_0002): the card now REQUIRES a screen
    read before every automated write (no blind keys into a CLI pop-up), through the CHECKED capture
    (a read that fails refuses the write). The plain ``capture`` still must not be called — the
    /talk guard adds nothing — and the pop-up guard's cost is pinned: one checked read for the one
    write."""
    from observatory import actions
    seen_guards = []
    reads = []

    def _input(sid, data, source=None, atomic=False):
        seen_guards.append(getattr(actions._write_guard, "check", None))
        return {"ok": True}

    monkeypatch.setattr(actions.ptyd_client, "input", _input)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [
        {"pane_id": "h1", "addr": "h1", "command": "hermes", "alive": True}])
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda target, **kw: (_ for _ in ()).throw(AssertionError("screen read")))
    monkeypatch.setattr(holo_terminal, "capture_checked",
                        lambda target, **kw: reads.append(target) or "❯ ")
    assert actions.send_to_pane_by_id("h1", key="down")["ok"] is True
    assert seen_guards == [None]
    assert reads == ["h1"], "the pop-up guard reads the screen once per automated write"
