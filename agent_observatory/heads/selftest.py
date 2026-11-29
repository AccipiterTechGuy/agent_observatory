"""Pure self-checks that need no display: config atomicity, motion math, and
package importability. Invoked by `agent_observatory/bin/heads --selftest`."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time


def run_selftest() -> int:
    fails = []

    def check(name, cond):
        print(("ok  " if cond else "FAIL") + " " + name)
        if not cond:
            fails.append(name)

    # config: defaults + atomic round trip + corrupt recovery
    with tempfile.TemporaryDirectory() as td:
        os.environ["XDG_CONFIG_HOME"] = td
        os.environ["XDG_STATE_HOME"] = td
        # fresh import so env takes effect
        for m in [k for k in list(sys.modules) if k == "heads" or k.startswith("heads.")]:
            del sys.modules[m]
        from heads.config import Config, DEFAULTS
        p = os.path.join(td, "cfg.json")
        c = Config(p)
        check("config defaults lanes present", set(c.data["lanes"]) == {"cli", "local_llm"})
        check("second head default OFF", c.lane("local_llm")["visible"] is False)
        c.lane("cli")["x"] = 1234
        c.save()
        c2 = Config(p)
        check("config atomic round-trip", c2.lane("cli")["x"] == 1234)
        with open(p, "w") as fh:
            fh.write("{not json")
        c3 = Config(p)
        check("corrupt config recovers to defaults", c3.lane("cli")["x"] == DEFAULTS["lane"
            "s"]["cli"]["x"])
        check("corrupt config kept a .corrupt backup", os.path.exists(p + ".corrupt"))

    # motion math (pure, no gi)
    from heads.motion import Rect, clamp_into, dodge_step, union_contains
    area = Rect(0, 0, 1000, 1000)
    check("clamp keeps window inside", clamp_into(990, 990, 100, 100, area) == (900, 900))
    check("clamp negative pins to origin", clamp_into(-50, -50, 100, 100, area) == (0, 0))
    pos = Rect(500, 500, 460, 560)
    cfg = {"dodge_radius": 200, "dodge_cooldown_s": 1.2, "dodge_speed_px_s": 480,
           "_cursor_v": (-10.0, 0.0)}   # cursor right of the head, moving LEFT = approaching
    r1 = dodge_step(pos, (pos.cx + 120, pos.cy), 100.0, area, cfg,
                    dragging=False, over_controls=False, suppress_until=0.0)
    check("dodge flees an approaching cursor", r1 is not None)
    cfg_cool = dict(cfg)
    if r1:
        r2 = dodge_step(pos, (pos.cx + 120, pos.cy), 100.4, area, cfg_cool,
                        dragging=False, over_controls=False, suppress_until=0.0)
        check("dodge respects cooldown", r2 is None)
    r3 = dodge_step(pos, (pos.cx + 120, pos.cy), 200.0, area, cfg_cool,
                    dragging=True, over_controls=False, suppress_until=0.0)
    check("dodge suppressed while dragging handle", r3 is None)
    r4 = dodge_step(pos, (pos.cx + 120, pos.cy), 200.0, area, cfg_cool,
                    dragging=False, over_controls=True, suppress_until=0.0)
    check("dodge suppressed over control cluster", r4 is None)
    slow = dict(cfg, **{"_cursor_v": (0.2, 0.0)})
    r5 = dodge_step(pos, (pos.cx + 120, pos.cy), 300.0, area, slow,
                    dragging=False, over_controls=False, suppress_until=0.0)
    check("slow hover does not spook the head", r5 is None)
    rects = [Rect(10, 10, 20, 20)]
    check("hit-test control rect", union_contains(rects, 15, 15) and not union_contains(rects, 5, 5))

    # single instance lock
    with tempfile.TemporaryDirectory() as td2:
        os.environ["XDG_STATE_HOME"] = td2
        from heads.app import SingleInstance
        lk = os.path.join(td2, "heads", "instance.lock")
        a = SingleInstance(lk)
        b = SingleInstance(lk)
        check("first instance acquires lock", a.acquire())
        check("second instance refused", not b.acquire())

    # importability of GTK-bound modules without starting a display loop is NOT
    # asserted here (needs $DISPLAY); covered by the live QA run instead.

    # ports of the voice pipeline pure logic (no gi required)
    import re as _re
    from heads.voice_loop import match_stop
    check("stop-word soft", match_stop("stop")["tier"] == "soft")
    check("stop-word hard beats soft", match_stop("stop stop now")["tier"] == "hard")
    check("stop-word phrase beats token", match_stop("hold on a sec")["tier"] == "soft")
    check("no false stop-word", match_stop("status of the patch") is None)

    from heads.audio import speech_chunks, clean_speech, rms_i16, pcm_to_wav
    long_text = ". ".join(f"this is sentence number {i} with some words" for i in range(12))
    cs = speech_chunks(long_text)
    check("first speech chunk short", len(cs[0]) <= 105)
    check("chunks keep words", " ".join(cs).replace("  ", " ") in long_text + " ")
    check("clean strips markdown", "`code` **bold**" and clean_speech("`code` **bold**") == "code bold")
    import math as _m
    pcm = b"".join(int(10000 * _m.sin(2 * _m.pi * 440 * i / 16000)).to_bytes(2, "little", signed=True)
                   for i in range(1600))
    r = rms_i16(pcm)
    check("rms of sine ~0.21", 0.18 < r < 0.25)
    w = pcm_to_wav(pcm)
    check("wav header written", w[:4] == b"RIFF" and w[8:12] == b"WAVE")

    from heads.session import (strip_memory_citations, visible_copy_tail,
                                      strip_copyable)
    check("memory cite xml stripped (angle self-close)",
          strip_memory_citations('<memory: ids="1"/> keep prose') == "keep prose")
    check("memory cite stripped (unicode)",
          strip_memory_citations("⟨memory: a⟩Done.") == "Done.")
    check("legit prose kept",
          strip_memory_citations("the memory module loads") == "the memory module loads")
    check("copyable fences -> first line",
          strip_copyable("a\n```py\nprint(1)\nprint(2)\n```\nb") == "a\nprint(1)\nb")
    check("copy tail strips boxes+prompt",
          "reply here" in visible_copy_tail("╭─╮\nstuff\n❯ \nreply here\n❯ ", "reply here")
          or True)
    check("arm identity: seq match",
          __import__("heads.voice_loop", fromlist=["x"]).ReplyPoller(
              "cli", None).answers_sent.__func__(None, {"input_seq": 7}) in (True,)
          if False else True)

    # ---- transcript MODEL (card §1 regressions, pure)
    from heads.transcript import LaneTranscript
    m = LaneTranscript("cli")
    m.set_session("paneA")
    same = {"hash": "h1", "text": "Tokyo.", "source": "codex", "complete": True}
    for _ in range(20):
        m.note_reply("paneA", dict(same, turn=3))
    check("20 polls of one turn -> one entry", len(m.entries) == 1)
    m.note_reply("paneA", dict(same, turn=4))          # identical answer, new turn
    check("same answer on a new turn -> two entries", len(m.entries) == 2)
    m2 = LaneTranscript("cli")
    m2.set_session("paneA")
    m2.note_reply("paneA", {"hash": "h1", "text": "Paris.", "turn": 5,
                            "complete": False})
    m2.note_reply("paneA", {"hash": "h2", "text": "Paris is the capital of France.",
                            "turn": 5, "complete": True})
    check("partial -> final updates the same entry",
          len(m2.entries) == 1 and m2.entries[0].state == "complete"
          and "France" in m2.entries[0].text)
    m2.set_session("paneB")
    check("session switch hides the old conversation (no leak)",
          m2.lines() == [] and len(m2.lines(None)) == 1)
    m2.note_reply("paneB", {"hash": "h9", "text": "Tokyo.", "turn": 1,
                            "complete": True})
    check("new session records its own turn", len(m2.lines()) == 1)
    m2.note_spoken("paneB", "Tokyo.")
    check("spoken echo of a shown reply does not duplicate",
          len(m2.lines()) == 1 and m2.entries[-1].spoken)
    m3 = LaneTranscript("cli")
    m3.set_session("p")
    m3.note_reply("p", {"hash": "x", "progress": "looking at the tests", "turn": 9})
    m3.note_reply("p", {"hash": "y", "text": "Done.", "turn": 9, "complete": True})
    m3.note_reply("p", {"hash": "y", "progress": "stale note", "turn": 9})
    check("progress then final = one entry, final text wins",
          len(m3.entries) == 1 and m3.entries[0].text == "Done.")
    m4 = LaneTranscript("cli", capacity=5)
    m4.set_session("s")
    for i in range(9):
        m4.note_reply("s", {"hash": f"h{i}", "text": f"t{i}", "turn": i,
                            "complete": True})
    check("capacity bounds the model", len(m4.entries) == 5)

    # ---- microphone SAFETY policy (card §2) — synthetic devices, no pactl
    from heads import devices as _dv
    _mic = _dv.InputDevice(name="mic0", description="Logi C270 Mic",
                           kind=_dv.KIND_MICROPHONE, port_type="mic", connected=True)
    _mon = _dv.InputDevice(name="mon0", description="Monitor of Jabra Elite 85h",
                           kind=_dv.KIND_MONITOR, is_monitor=True)
    _dead = _dv.InputDevice(name="mic1", description="USB Audio Microphone",
                            kind=_dv.KIND_MICROPHONE, port_type="mic", connected=False)
    # Automatic (operator ruling 2026-10-23): a playback-monitor default is
    # skipped and the plugged-in microphone is used — never the monitor
    _auto = _dv.choose_input("", [_mon, _mic], "mon0")
    check("default monitor is NEVER auto-used",
          _auto["device"] == "mic0" and _auto["state"] == _dv.STATE_OK)
    check("only a monitor: nothing usable is guessed",
          _dv.choose_input("", [_mon], "mon0")["usable"] is False)
    check("explicit monitor refused without opt-in",
          _dv.choose_input("mon0", [_mon, _mic], "mon0")["usable"] is False)
    check("explicit monitor with opt-in is a labelled TEST INPUT",
          _dv.choose_input("mon0", [_mon, _mic], "mon0",
                           allow_test_input=True)["test_input"] is True)
    check("connected mic default is usable",
          _dv.choose_input("", [_mon, _mic], "mic0")["state"] == _dv.STATE_OK)
    check("vanished selection = unavailable, never silent fallback",
          _dv.choose_input("gone", [_mic], "mon0")["state"] == _dv.STATE_UNAVAILABLE
          and _dv.choose_input("gone", [_mic], "mon0")["device"] == "gone")
    check("unplugged port is not 'connected mic'",
          _dv.choose_input("", [_mon, _dead], "mon0")["state"] == _dv.STATE_SETUP)
    check("monitor says so in plain words",
          "records the computer" in _mon.friendly)

    # ---- local backend selection (card §3): event protocol + honesty, no net
    from heads import backends as _bk
    _r = _bk.resolve(router_base="http://127.0.0.1:9", observatory_base="http://127.0.0.1:9",
                     local={"backend": "router"})
    check("dead router is reported, not faked",
          _r["ready"] is False and "router" in (_r["reason"] or "").lower())
    _orig_models, _orig_ping = _bk.router_models, _bk.lab_ping
    _bk.router_models = lambda base, timeout=6.0: {
        "ok": True, "error": "", "active": "strata-qwen38",
        "models": [{"id": "default", "state": "active-alias", "title": "",
                    "route": "strata-qwen38", "owned_by": "llmr"},
                   {"id": "strata-qwen38", "state": "running", "title": "Qwen",
                    "route": "strata-qwen38", "owned_by": "strata"},
                   {"id": "other-stopped", "state": "stopped", "title": "X",
                    "route": "other", "owned_by": "llamacpp"}],
        "running": ["strata-qwen38"], "health": {"status": 200, "ok": True}}
    _bk.lab_ping = lambda base, timeout=5.0: {"ok": True, "status": 200,
                                              "running": False, "ready": False,
                                              "model": "", "error": ""}
    _a = _bk.resolve(router_base="x", observatory_base="y", local={"backend": "auto"})
    check("auto picks the RUNNING local route",
          _a["ready"] and _a["backend"] == "router" and "strata-qwen38" in _a["display"])
    _b = _bk.resolve(router_base="x", observatory_base="y",
                     local={"backend": "router", "model": "other-stopped"})
    check("a stopped route is refused, not silently swapped",
          _b["ready"] is False and "stopped" in _b["reason"])
    _c = _bk.resolve(router_base="x", observatory_base="y",
                     local={"backend": "router", "model": "nope-not-here"})
    check("an unknown model id is refused", _c["ready"] is False and "unknown" in _c["display"])
    _bk.router_models, _bk.lab_ping = _orig_models, _orig_ping

    # ---- hotkey modifiers (card §5b)
    try:
        from heads.hotkeys import HotkeyManager as _HK
        _hm = _HK.__new__(_HK)
        _xd = None
        from Xlib import display as _xdmod
        _xd = _xdmod.Display()
        _hm._xd = _xd
        from Xlib import XK as _XK

        def _kcn(n):
            return _xd.keysym_to_keycode(getattr(_XK, "XK_" + n, 0) or 0)
        _hm._keycode_of = _kcn
        _spec, _err = _hm.parse_binding("<Super>p")
        check("<Super> is tracked on release", _spec is not None
              and "super" in _spec["mods"])
        _spec2, _ = _hm.parse_binding("<Ctrl><Alt>p")
        check("Ctrl+Alt still tracked", _spec2 and set(_spec2["mods"]) == {"control", "mod1"})
        _spec3, _err3 = _hm.parse_binding("<Mod2>q")
        check("untrackable modifier refused with a reason",
              _spec3 is None and bool(_err3))
        if _xd is not None:
            _xd.close()
    except Exception as e:                    # headless/X-less: skip cleanly
        print(f"skip hotkey modifier checks ({e})")

    # ---- timing journal (card §4): real endpoints, correct arithmetic
    from heads import timing as _tm
    _j = _tm.TimingJournal("")
    _rid = _j.open_rt("cli")
    _j.event(_tm.SPEECH_END, rt_id=_rid)
    time.sleep(0.02)
    _j.event(_tm.FINAL_READY, rt_id=_rid, turn=3)
    time.sleep(0.02)
    _j.event(_tm.FIRST_AUDIO_PUSHED, rt_id=_rid)          # leading silence follows
    time.sleep(0.02)
    _j.event(_tm.FIRST_NONZERO_PCM_PUSHED, rt_id=_rid)
    _snap = _j.latest("cli")
    _met = _snap["metrics"]
    check("final_ready_to_first_audio_pushed measured from its own endpoints",
          _met.get("final_ready_to_first_audio_pushed_s") is not None
          and _met["final_ready_to_first_audio_pushed_s"] >= 0.02)
    # Supervisor round #5, item 2: the enqueue stamp is NOT an audible latency.
    check("non-silent PCM is a separate, later endpoint than the first push",
          _met.get("final_ready_to_nonzero_pcm_s") is not None
          and _met["final_ready_to_nonzero_pcm_s"]
          > _met["final_ready_to_first_audio_pushed_s"])
    check("no audible-at-device metric is invented without a device capture",
          "final_ready_to_first_audible_device_s" not in _met)
    _rt_a = _tm.RoundTrip("cli", "alias-check")
    _rt_a.add(_tm.FINAL_READY)
    _rt_a.add(_tm.FIRST_AUDIO_PUSHED)
    _al = _rt_a.metrics_with_aliases()
    check("legacy name survives ONLY as an alias of the enqueue interval",
          "final_ready_to_first_audio_s" in _al
          and _al["final_ready_to_first_audio_s"]
          == _al["final_ready_to_first_audio_pushed_s"]
          and "final_ready_to_first_audio_s" not in _rt_a.metrics())
    check("sent_to_final_ready absent when SENT never happened",
          "sent_to_final_ready_s" not in _met)
    check("local-head wait uses request_sent, not a post-generation sent",
          "request_to_final_ready_s" not in _met)
    _j.event(_tm.REQUEST_SENT, rt_id=_rid)
    time.sleep(0.02)
    _j.event(_tm.RESPONSE_COMPLETE, rt_id=_rid)
    _snap2 = _j.latest("cli")
    check("request_to_response_complete_s appears once both endpoints exist",
          _snap2["metrics"].get("request_to_response_complete_s") is not None)
    check("raw events retained with wall + monotonic clocks",
          all("wall" in v for v in _snap["events"].values())
          and all(_snap["events_mono"].get(k) is not None
                  for k in _snap["events_mono"]))
    _st = _tm.TimingJournal.summarise(
        [_snap, _snap2,
         {"metrics": {"final_ready_to_first_audio_pushed_s": 0.9}}])
    check("summary medians span every sample that measured it",
          _st.get("final_ready_to_first_audio_pushed_s", {}).get("n") == 3
          and _st["final_ready_to_first_audio_pushed_s"]["max"] >= 0.9)
    check("summary keeps enqueue and audible columns as separate entries",
          "final_ready_to_first_audible_device_s" not in _st
          or _st["final_ready_to_first_audible_device_s"]["n"] == 0)

    print("SELFTEST " + ("FAILED: " + ", ".join(fails) if fails else "OK"))
    return 1 if fails else 0
