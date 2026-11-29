"""Server + head-renderer contracts that outlived the browser HologramChat (/talk).

The browser conversation product (talk.html + app.js startTalk + the voice.js mic/playback
channels) was RETIRED on 2026-10-30 (train 2026-10-30_0001; inventory in
docs/train/hologramchat_voice_settings_install_2026-10/BROWSER_RETIREMENT.md). Its page/JS
contracts went with it. What stays pinned here is what the desktop app and the HGC Gallery
still use: the /talk route itself (now the desktop activation page — see
test_talk_browser_retired.py), the stored-chat latest_reply endpoint, the /api/terminals
talk_kind memo, and the WebGL head shell (shell_lab) that the native WebKit view renders.
"""
from __future__ import annotations

import re

import app
from route_introspect import route_paths

_ROOT = app._PKG_ROOT

# The de-bundled v2 head shell (shell_lab/): a tiny HTML doc + avatar_controller.js, rendered by
# the Gallery and by the desktop app's WebKit head view. Assert over the COMBINED served source.
_SHELL_LAB = _ROOT / "head_animator" / "shell_lab"
_AVATAR_HTML = ((_SHELL_LAB / "lumencore_avatar_v2.html").read_text(encoding="utf-8")
                + "\n" + (_SHELL_LAB / "avatar_controller.js").read_text(encoding="utf-8"))
# executable code only — strip the doc-comment header that NAMES the removed ball/demo/bundler paths,
# so absence checks below prove they are gone from CODE, not merely unmentioned.
_AVATAR_CODE = re.sub(r"(?m)//.*$", "", re.sub(r"/\*.*?\*/", "", _AVATAR_HTML, flags=re.DOTALL))


def test_talk_route_registered():
    paths = route_paths(app.app)
    assert "/talk" in paths, "GET /talk not registered"


def test_terminals_talk_kind_is_legacy_none_without_a_proc_walk():
    # The /api/terminals half of the old talk-target contract (its client half, talkKindOf in
    # startTalk, retired with the browser product). The behavioural half is pinned in
    # tests/test_agent_process_memo.py::test_terminals_does_no_proc_walk_and_keeps_legacy_talk_kind.
    # Capacity card 2026-11-20_0001: the per-pane walk whose answer fed nothing is gone; the
    # memo wrapper stays for the endpoints that DO read it (session_log, latest_reply).
    from observatory import transcript
    assert hasattr(transcript, "_agent_process"), "transcript._agent_process missing"
    assert hasattr(transcript, "agent_process_for"), "transcript.agent_process_for (memo wrapper) missing"
    _src = (_ROOT / "api" / "pane_live.py").read_text(encoding="utf-8")
    # The whole terminals path: the shared builder, its per-pane rows, the single-flight and the
    # route itself (the route sits below its builder since capacity card 2026-11-20_0001).
    start = _src.find("def _build_terminals_shared")
    end = _src.find("async def api_terminals")
    assert 0 <= start < end, "the /api/terminals builder and route not found in api/pane_live.py"
    terminals_src = _src[start:]
    assert "agent_process_for(" not in terminals_src, \
        "/api/terminals must not walk /proc per pane: its result fed nothing"
    assert 'row["talk_kind"] = None' in _src, \
        "/api/terminals must expose the legacy talk_kind value (None) — no payload diff"
    assert _src.count("transcript_mod.agent_process_for(addr, pid)") == 2, \
        "session_log and latest_reply keep resolving the kind themselves"


# A11: the /api/session_log lanes live in api/pane_live.py (routes hang off `pane_live_router`).
_PANE_LIVE_PY = (_ROOT / "api" / "pane_live.py").read_text(encoding="utf-8")


def _latest_reply_endpoint_src() -> str:
    start = _PANE_LIVE_PY.find("async def api_session_log_latest_reply")
    assert start >= 0, "api_session_log_latest_reply not found in api/pane_live.py"
    seg = _PANE_LIVE_PY[start:]
    nxt = seg.find("\n@pane_live_router.")
    return seg[:nxt] if nxt > 0 else seg


def test_latest_reply_endpoint_sources_stored_chat_not_raw_screen():
    # P1c core: the reply TEXT comes from the pane's STORED clean chat (_convo_from_history → the
    # ❯ user / ● assistant marker stream), NOT a raw-screen parser() re-parse. The stored turn hash
    # is a stable per-turn identity (dedupe survives repaints).
    seg = _latest_reply_endpoint_src()
    assert "_convo_from_history(addr)" in seg, "reply must be sourced from the stored clean chat"
    assert "_latest_reply_from_lines(lines)" in seg, "reply is the latest stored assistant turn"
    assert "parser(cap_lines" not in seg, "must NOT re-parse the raw PTY screen for the reply text"
    # a covered flag → graceful degradation. `covered` is honest about STORED-CHAT coverage: the
    # kind needs a screen parser AND to be in the archive set (else a de-archived kind would show a
    # permanent "working…" instead of the "no transcript" note).
    assert '"covered": False' in seg and '"covered": True' in seg, \
        "endpoint must expose the covered flag"
    assert "if parser is None or source not in archive_kinds:" in seg, \
        "covered must require a parser AND stored-chat archiving"
    assert "CHAT_HISTORY_ARCHIVE_KINDS" in seg, "covered must consult the archive kinds"
    # `complete` stays a working-state gate (a live-tail read), never the reply source
    assert "esc to interrupt" in seg and "config.PANE_VIEW_LINES" in seg


def test_lumencore_avatar_transparent_and_phase_bridge():
    # the avatar background is transparent (Observatory room shows through — no opaque card) and
    # it accepts a holo-phase message that maps to the controller's setPhase (long_idle->sleeping).
    # v2: the backdrop is in the HTML, the bridge/setPhase in avatar_controller.js.
    assert "background: transparent" in _AVATAR_HTML, "avatar body must be transparent"
    assert "#faf9f5" not in _AVATAR_HTML, "no opaque cream backdrop should remain"
    assert "d.type !== 'holo-phase'" in _AVATAR_HTML, "avatar must listen for the holo-phase message"
    assert "window.__ariaComp" in _AVATAR_HTML and "setPhase" in _AVATAR_HTML, \
        "phase bridge must drive the avatar controller"
    assert "p === 'long_idle'" in _AVATAR_HTML and "p = 'sleeping'" in _AVATAR_HTML, \
        "setPhase must map long_idle -> the sleeping mesh"


def test_lumencore_avatar_product_shell_has_no_demo_and_no_ball():
    # Acceptance #8 (no auto-loop/demo in the product flow) + ball-never: unlike the old bundled shell
    # (which needed a monkey-patch to ENGAGE manual mode and STOP its built-in demo cycle, and CSS/rAF
    # guards to hide the procedural ball), the de-bundled v2 product shell has NONE of that code AT
    # SOURCE. So a posted phase is authoritative with nothing to override it, and no ball can paint.
    for gone in ("startCycle", "toThinking", "toSpeaking", "endCycle", "headGroup", "__bundler", "indexedDB"):
        assert gone not in _AVATAR_CODE, f"v2 product shell must contain no executable {gone!r}"
    # the parent bridge drives setPhase DIRECTLY (no engage()/manual dance needed — there is no demo)
    assert "self.setPhase(String(d.phase" in _AVATAR_CODE, "the holo-phase bridge must call setPhase directly"


def test_lumencore_bridge_stamps_speakStart_so_talking_mouth_animates():
    # DEFECT (found by verify_talk_mouth.py): setPhase('talking') never set speakStart — so amp =
    # speechAmp(t - undefined) = NaN, mouthOpenNorm = NaN, and the NaN morph-target influence COLLAPSED
    # the loaded GLB face to a blank head while "talking". v2 folds the guard into setPhase: stamp
    # speakStart on ENTRY to talking (finite amp, animated head), and only on the transition so a
    # re-posted 'talking' does not reset the animation.
    assert "this.speakStart = this.clock.getElapsedTime()" in _AVATAR_HTML, \
        "setPhase must stamp speakStart when entering talking (else amp=NaN blanks the GLB face)"
    assert "p === 'talking' && this.phase !== 'talking'" in _AVATAR_HTML, \
        "speakStart must be stamped only on the transition INTO talking (re-posts must not reset it)"
    # the controller really does derive the mouth amplitude from speakStart (the reason the stamp matters)
    assert "this.speechAmp(t - this.speakStart)" in _AVATAR_HTML, \
        "talking mouth amplitude is speechAmp(t - speakStart) — speakStart must be set"


def test_avatar_per_head_determinism_by_absence_of_indexeddb():
    # v2 reintroduces NONE of the shared-persistence surface — no DB, no keys, no neutralisation needed.
    for gone in ("indexedDB", "openDB", "saveBlob", "getBlob", "aria-3d", "restoreSavedModel"):
        assert gone not in _AVATAR_CODE, f"v2 must not reintroduce the shared-persistence path ({gone!r})"
    # each frame loads ONLY its own ?head straight from heads/<slug> — nothing shared to restore
    assert "this.headSlug = who" in _AVATAR_CODE and "headsBase()" in _AVATAR_CODE, \
        "each frame must load only its own ?head (per-frame isolation by construction)"
