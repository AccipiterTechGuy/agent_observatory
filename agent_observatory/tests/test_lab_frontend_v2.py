"""LLM Lab V2 frontend contract — modular shell, assets, and the 4-theme CSS.

The page is served by ``llm_lab/router.py`` (frozen backend); this file only asserts what the
frontend modules promise, through the real ``GET /lab`` / ``GET /lab/assets/*`` routes:

1. ``/lab`` links/scripts every split module exactly as the card names them, carries no mock
   fixture and no hardcoded model name, and keeps every DOM id ``lab.js`` binds.
2. Every asset route answers 200.
3. ``lab_themes.css`` owns the four selectors, Pure White written text, the left-aligned role
   geometry and the CSS-only ``USER`` / ``LLM`` badges.
4. The split-UTF-8 browser proof judges what the decoder received: these checks run without a
   browser, so the gate notices if that proof's verdict or its negative controls go soft.
"""
from __future__ import annotations

import codecs
import importlib.util
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import app as app_mod  # noqa: E402

_ASSET_MODULES = [
    "/lab/assets/lab_base.css",
    "/lab/assets/lab_components.css",
    "/lab/assets/lab_themes.css",
    "/lab/assets/lab_themes.js",
    "/lab/assets/lab_telemetry.js",
    "/lab/assets/lab.js",
]

_REQUIRED_IDS = [
    "model-select", "btn-start", "btn-stop", "btn-switch", "btn-think", "think-state",
    "st-server", "st-ready", "st-model", "st-port", "st-pid", "st-vram",
    "vram-bar-used", "vram-bar-req", "spec-fields", "btn-spec-save", "sys-text",
    "inp-temp", "inp-topp", "inp-maxtok", "samp-summary-pill", "presets",
    "theme-switcher", "session-id", "transcript", "metrics", "thinking",
    "btn-think-clear", "chat-form", "chat-input", "btn-send",
]

_THEMES = ["cyber-cyan", "emerald-amber", "violet-rose", "neutral"]


@pytest.fixture()
def client():
    return TestClient(app_mod.app)


def test_lab_page_links_every_split_module(client):
    r = client.get("/lab")
    assert r.status_code == 200, r.text[:400]
    html = r.text
    for asset in _ASSET_MODULES:
        assert asset in html, f"{asset} missing from /lab"
        # each module is loaded ONCE by the shell (no duplicate import)
        assert html.count(asset) == 1, f"{asset} referenced {html.count(asset)} times"
    # cache-buster, as the card pins it
    for asset in ("lab_base.css", "lab_components.css", "lab_themes.css",
                  "lab_themes.js", "lab_telemetry.js", "lab.js"):
        assert f"/lab/assets/{asset}?v=6" in html, f"{asset} lacks ?v=6"


def test_lab_page_carries_no_mock_fixture_and_no_hardcoded_model(client):
    html = client.get("/lab").text
    assert "lab_mock_data.js" not in html
    assert "LAB_MOCK_DATA" not in html
    assert "Qwen3.8-27B" not in html
    # the production api helper talks to /api/lab/* directly, never a mock
    js = client.get("/lab/assets/lab.js").text
    for marker in ("IS_STANDALONE", "mockApi", "applyStandalonePreviewHash"):
        assert marker not in js, f"{marker} leaked into production lab.js"
    assert 'fetch(path, opts)' in js


def test_lab_page_preserves_every_dom_id_the_controller_binds(client):
    html = client.get("/lab").text
    for dom_id in _REQUIRED_IDS:
        assert re.search(rf'id="{re.escape(dom_id)}"', html), f"#{dom_id} missing from /lab"
    # the hidden session badge keeps lab.js' textContent update harmless
    assert 'class="badge session-badge hidden"' in html


def test_lab_page_has_the_brand_link_and_320px_sidebar(client):
    html = client.get("/lab").text
    assert '<a class="sb-back" href="/">' in html
    assert 'class="sb-back-arrow"' in html
    assert '<img src="/static/holo-army.png" alt="Agent Observatory Logo" class="sb-back-logo" />' in html
    assert '<span class="sb-back-title">Agent Observatory</span>' in html
    base = client.get("/lab/assets/lab_base.css").text
    app_block = base.split(".app {")[1].split("}")[0]
    assert "display: flex;" in app_block
    assert "height: 100vh;" in app_block and "width: 100vw;" in app_block
    sidebar_block = base.split(".sidebar {")[1].split("}")[0]
    assert "width: 320px;" in sidebar_block and "flex: 0 0 320px;" in sidebar_block
    main_block = base.split(".main {")[1].split("}")[0]
    assert "flex: 1 1 auto;" in main_block and "min-width: 0;" in main_block
    assert ".sb-back-title" in base and "#5aa6ff" in base
    assert "font-size: 1.25rem;" in base.split(".sb-back-title {")[1].split("}")[0]
    assert "@media (max-width: 860px)" in base, "responsive stacking breakpoint lost"


def test_main_head_is_chat_only_with_the_theme_switcher(client):
    html = client.get("/lab").text
    head = html.split('<div class="main-head">')[1].split('<div class="chat-stage-wrap">')[0]
    assert '<span class="mh-title">Chat</span>' in head
    assert 'id="theme-switcher"' in head
    assert 'id="session-id"' in head
    # no duplicate server-ready pill and no sampling strip in the top bar
    assert "server ready" not in head and "mh-sampling-strip" not in html


def test_every_asset_module_answers_200(client):
    for asset in _ASSET_MODULES + ["/lab/assets/lab.css"]:
        r = client.get(asset)
        assert r.status_code == 200, f"{asset} -> {r.status_code}"
        assert r.text.strip(), f"{asset} served empty"


def test_lab_css_is_an_import_shim_for_the_three_modules(client):
    css = client.get("/lab/assets/lab.css").text
    for module in ("lab_base.css", "lab_components.css", "lab_themes.css"):
        assert f'@import url("{module}")' in css, f"{module} not imported by lab.css"


def test_lab_themes_css_defines_all_four_selectors_and_pure_white_text(client):
    css = client.get("/lab/assets/lab_themes.css").text
    for theme in _THEMES:
        assert f'body[data-chat-theme="{theme}"]' in css, f"{theme} selector missing"
    # Pure White written text in every palette block
    assert css.count("--user-text: #ffffff") == len(_THEMES)
    assert css.count("--llm-text: #ffffff") == len(_THEMES)
    assert css.count("--think-fg: #ffffff") == len(_THEMES)
    assert css.count("--user-badge-fg: #ffffff") == len(_THEMES)
    assert css.count("--llm-badge-fg: #ffffff") == len(_THEMES)
    assert css.count("--think-pill-fg: #ffffff") == len(_THEMES)


def test_lab_themes_css_left_aligns_roles_and_renders_css_badges(client):
    css = client.get("/lab/assets/lab_themes.css").text
    assert ".msg.user,\n.msg.assistant {" in css
    geometry = css.split(".msg.user,\n.msg.assistant {")[1].split("}")[0]
    assert "align-self: flex-start" in geometry
    assert "width: 100%" in geometry and "max-width: 100%" in geometry
    assert '.msg.user::before {\n  content: "USER"' in css
    assert '.msg.assistant::before {\n  content: "LLM"' in css
    # the streaming controller only ever writes textContent into the box, so the badge survives
    js = client.get("/lab/assets/lab.js").text
    assert "asstEl.textContent = acc" in js


def test_lab_themes_js_allowlists_the_four_ids_and_persists(client):
    js = client.get("/lab/assets/lab_themes.js").text
    assert 'const VALID_THEMES = ["cyber-cyan", "emerald-amber", "violet-rose", "neutral"]' in js
    assert 'localStorage.setItem(STORAGE_KEY, chosen)' in js
    assert "window.LabThemes" in js
    assert "try { localStorage.setItem" in js, "storage denial must be caught, not thrown"


def test_lab_telemetry_js_owns_the_gauge_pills_and_think_badge(client):
    js = client.get("/lab/assets/lab_telemetry.js").text
    for fn in ("updateVramGauge", "updateTopHeader", "updateRuntimePills", "updateThinkBadge"):
        assert f"function {fn}" in js, f"{fn} missing"
    assert "window.LabTelemetry" in js
    # no independent fetch loop / model state store in the helper module
    assert "fetch(" not in js and "MODELS" not in js
    assert "samp-summary-pill" in js
    assert "composer-state-pill" in js
    assert "think-char-badge" in js


# --- split-UTF-8 proof: the verdict logic the harness uses on real browser recordings ---

def _load_harness_module(name):
    path = _ROOT / "tests" / "lab_frontend_v2" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"lab_frontend_v2_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def split_tools():
    return _load_harness_module("fixture_server"), _load_harness_module("harness")


def _recorded(harness, raw, cuts, *, decode="stream", stream_flag=True):
    """A recording shaped like the browser probe's: a call per piece, a page snapshot per boundary."""
    edges = [0, *cuts, len(raw)]
    calls, steps = [], []
    streaming = codecs.getincrementaldecoder("utf-8")()
    for start, end in zip(edges, edges[1:]):
        piece = raw[start:end]
        out = streaming.decode(piece) if decode == "stream" else piece.decode("utf-8", "replace")
        calls.append({"bytes": list(piece), "stream": stream_flag, "out": out})
        steps.append({"end": end, "seen": end, "snapshot": harness.split_visible_after(raw[:end])})
    done = harness.split_visible_after(raw)
    final = {"calls": calls, "snapshot": done, "roles": ["msg user", "msg assistant"],
             "sid": "fixture-session-1",
             "history": [{"role": "user", "content": "x"}, {"role": "assistant", "content": done["assistant"]}]}
    return steps, final


def test_split_plan_cuts_every_codepoint_and_every_separator(split_tools):
    fixture, _ = split_tools
    raw, cuts = fixture.split_utf8_plan()
    text = raw.decode("utf-8")
    assert {len(ch.encode()) for ch in text} >= {1, 2, 3, 4}
    assert [i for i, b in enumerate(raw) if 0x80 <= b <= 0xBF] == [c for c in cuts if 0x80 <= raw[c] <= 0xBF]
    assert [m.start() + 1 for m in re.finditer(b"\n\n", raw)] == [c for c in cuts if raw[c - 1:c + 1] == b"\n\n"]
    assert cuts == sorted(set(cuts)) and 0 < cuts[0] and cuts[-1] < len(raw)


def test_split_acceptance_takes_a_recording_that_really_split(split_tools):
    fixture, harness = split_tools
    raw, cuts = fixture.split_utf8_plan()
    steps, final = _recorded(harness, raw, cuts)
    verdict = harness.split_acceptance(raw, cuts, steps, final)
    assert verdict["accepted"], verdict
    assert verdict["delivery"]["chunks_ending_mid_codepoint"] == verdict["delivery"]["continuation_bytes"] > 0


def test_split_acceptance_rejects_correct_text_when_no_codepoint_was_split(split_tools):
    """The false pass: the fixture meant to cut, the browser merged it, and the text looks perfect."""
    fixture, harness = split_tools
    raw, cuts = fixture.split_utf8_plan()
    whole_codepoints = [c for c in cuts if raw[c] == 0x0A]        # only frame separators stay split
    steps, final = _recorded(harness, raw, whole_codepoints)
    verdict = harness.split_acceptance(raw, cuts, steps, final)
    assert verdict["render"]["final_text_ok"] and verdict["decoder"]["ok"]
    assert verdict["delivery"]["chunks_ending_mid_codepoint"] == 0
    assert not verdict["delivery"]["ok"] and not verdict["accepted"]


@pytest.mark.parametrize("stream_flag", [True, False])
def test_split_acceptance_rejects_a_decoder_without_streaming(split_tools, stream_flag):
    fixture, harness = split_tools
    raw, cuts = fixture.split_utf8_plan()
    steps, final = _recorded(harness, raw, cuts, decode="broken", stream_flag=stream_flag)
    verdict = harness.split_acceptance(raw, cuts, steps, final)
    assert verdict["delivery"]["ok"]
    assert verdict["decoder"]["replacement_chars"] > 0
    assert not verdict["decoder"]["ok"] and not verdict["accepted"]


def test_split_acceptance_rejects_a_frame_shown_before_its_separator(split_tools):
    fixture, harness = split_tools
    raw, cuts = fixture.split_utf8_plan()
    steps, final = _recorded(harness, raw, cuts)
    steps[0]["snapshot"] = {**steps[0]["snapshot"], "thinking": "pens"}
    verdict = harness.split_acceptance(raw, cuts, steps, final)
    assert verdict["render"]["wrong_steps"] and not verdict["accepted"]


def test_split_negative_controls_still_target_real_production_lines(split_tools):
    """A renamed line must not leave a negative control mutating nothing."""
    fixture, _ = split_tools
    source = (_ROOT / "llm_lab" / "frontend" / "assets" / "lab.js").read_text(encoding="utf-8")
    for old, _new in fixture.LAB_JS_MUTATIONS.values():
        assert source.count(old) == 1, old


# --- names and defaults the card spells out ---

def _lab_html(client):
    return client.get("/lab").text


def test_card_named_action_deck_and_kbd_hint_exist(client):
    html = _lab_html(client)
    assert re.search(r'<div class="action-deck">', html)
    assert re.search(r'<kbd class="nc-kbd">Ctrl\+N</kbd>', html)
    assert "engine-deck" not in html
    css = client.get("/lab/assets/lab_components.css").text
    assert ".action-deck {" in css and "engine-deck" not in css


def test_new_chat_title_states_the_browser_tab_limit(client):
    title = re.search(r'id="btn-new"[^>]*title="([^"]+)"', _lab_html(client), re.S).group(1)
    assert "normal browser tab keeps Ctrl+N" in title and "app window" in title


def test_sampling_pill_markup_matches_the_input_defaults(client):
    html = _lab_html(client)
    pill = re.search(r'id="samp-summary-pill"[^>]*>([^<]+)<', html).group(1)
    temp = re.search(r'id="inp-temp"[^>]*value="([^"]+)"', html).group(1)
    topp = re.search(r'id="inp-topp"[^>]*value="([^"]+)"', html).group(1)
    maxtok = re.search(r'id="inp-maxtok"[^>]*value="([^"]+)"', html).group(1)
    assert pill == f"T {float(temp):.2f} · P {float(topp):.2f} · {maxtok}" == "T 0.70 · P 0.95 · 4096"


def test_notes_bound_their_own_height_and_name_stays_out_of_the_tag_block(client):
    css = client.get("/lab/assets/lab_components.css").text
    meta = css.split(".model-meta {")[1].split("}")[0]
    notes = css.split(".model-meta-notes {")[1].split("}")[0]
    assert "max-height" not in meta and "overflow" not in meta
    assert "max-height: 6.5rem" in notes and "overflow-y: auto" in notes
    html = _lab_html(client)
    assert re.search(r'id="model-meta-name"[^>]*></div>\s*<div id="model-meta"', html)
    js = client.get("/lab/assets/lab.js").text
    assert "nameEl.textContent = fullName" in js and 'class="model-meta-name"' not in js


_REAL_ELLIPSIS = {"display": "block", "overflowX": "hidden", "textOverflow": "ellipsis", "scroll": 236,
                  "client": 149, "paddingRight": 8.0, "paddingStripClean": True, "contentPainted": True}


def test_header_pill_is_not_a_flex_container_so_text_overflow_applies(client):
    css = client.get("/lab/assets/lab_components.css").text
    rule = css.split(".card-head > .badge {")[1].split("}")[0]
    assert "display: block;" in rule and "text-overflow: ellipsis;" in rule


@pytest.mark.parametrize("change", [
    {"display": "flex"},                 # the computed value of the old inline-flex rule
    {"paddingStripClean": False},        # glyphs painted through the padding: a plain clip
    {"scroll": 149},                     # nothing overflowed, so nothing proves an ellipsis
    {"contentPainted": False},           # the paint comparison saw no text at all
])
def test_pill_verdict_rejects_a_plain_clip(split_tools, change):
    _, harness = split_tools
    assert harness.pill_ellipsis_verdict(_REAL_ELLIPSIS)
    assert not harness.pill_ellipsis_verdict({**_REAL_ELLIPSIS, **change})

