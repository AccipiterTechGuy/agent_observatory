"""THE LIVE INPUT BOX, THE POP-UP LOG AND "WAS IT DELIVERED?" (card 2026-11-28).

Run 2026-11-27_0007, 00:06, lane 1, an Antigravity coder pane: the train typed its turn line, a
reader 1.5 s later saw a STALE EMPTY box frame higher up the screen (a leftover of agy's
"Generating..." state), `has_composer` answered "the box is ready", the train's own-typing record
was dropped — and the Enter 4.5 s later was refused as "a pop-up the suite does not recognise"
over a box that held only the train's own text. The run stopped as an ENGINE ERROR.

The screen is the one the guard saw (``fixtures/popups/antigravity_2026-11-28_stale_empty_box_
own_text.txt``, read from ptyd before the Enter; the home path scrubbed to ``/home/user``).

1. ONE live input box everywhere: `has_composer` answers for the LAST framed box only.
2. Diagnostics that tell the truth: a dropped record logs who dropped it and why; a refusal over
   the machine's own text says so, never "a pop-up the suite does not recognise".
3. The pop-up log: one JSON line per pop-up / refusal / hold, the screen saved beside it, no
   flooding, the run's own ``popups.jsonl`` and a short run-log line.
4. "Was it delivered?": DELIVERED / NOT DELIVERED: <why>, a NOT DELIVERED hold of its own, and
   never a second Enter.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

import pytest

from common import popup_log, popups
from test_popup_guard import env_loop  # noqa: F401 — the loop-level HOLD test's environment

#: Written for the guard's STRICT mode (every unknown screen refuses and holds); the default
#: owner rule of 2026-12-15 is tested in test_popup_guard_owner_rule.py.
pytestmark = pytest.mark.usefixtures("strict_unknown")

_FIX = Path(__file__).resolve().parent / "fixtures" / "popups"
SCREEN_0006 = (_FIX / "antigravity_2026-11-28_stale_empty_box_own_text.txt").read_text(
    encoding="utf-8")
_LINES = SCREEN_0006.splitlines()
#: everything above the LIVE box (the stale empty frame at line 43 included), its frame, its
#: status line — taken from the real screen, line for line
TOP, RULE, STATUS = _LINES[:54], _LINES[54], _LINES[58]
#: the train's own turn line exactly as it sat in the live box (two wrapped rows)
TURN = " ".join(" ".join(ln.strip() for ln in _LINES[55:57]).lstrip("> ").split())


def _screen(box: str = "", top=None) -> str:
    """The 00:06 screen with ``box`` in the LIVE input box (``""`` = empty)."""
    return "\n".join(list(TOP if top is None else top) + [RULE, f"> {box}".rstrip(), RULE,
                                                          STATUS])


READY = _screen("")
#: the stale empty frame — the one line the root cause needs
_STALE_ROW = next(i for i, ln in enumerate(_LINES) if ln.strip() == ">")


@pytest.fixture(autouse=True)
def _clean_records(tmp_path, monkeypatch):
    from observatory import actions
    from loop_engine import sender
    monkeypatch.setenv("OBSERVATORY_POPUP_LOG_DIR", str(tmp_path / "popup_log"))
    actions.forget_machine_typing()
    popup_log.unbind()
    sender._unresolved.clear()            # the Loop Engine's per-pane hold (rework #7)
    sender._said_pending.clear()
    yield
    actions.forget_machine_typing()
    popup_log.unbind()
    sender._unresolved.clear()
    sender._said_pending.clear()


def _daily(tmp_path) -> list:
    out = []
    for p in sorted((tmp_path / "popup_log").glob("popups-*.jsonl")):
        out += popup_log.read_lines(p)
    return out


# =============================================================== 1. one live input box
class TestTheLiveBox:
    def test_the_saved_0006_screen_is_the_real_one(self):
        assert _LINES[_STALE_ROW].strip() == ">" and _STALE_ROW < 54
        assert "esc to cancel" in _LINES[_STALE_ROW + 2]
        assert "/Users/" not in SCREEN_0006 and "/home/user/" in SCREEN_0006

    def test_has_composer_is_FALSE_on_the_0006_screen(self):
        """THE ROOT CAUSE: the stale empty frame at row 43 no longer counts — the live box at the
        bottom holds the train's turn line, so the box is NOT ready."""
        assert not popups.has_composer(SCREEN_0006)
        box = popups.live_input_box(SCREEN_0006)
        assert box is not None and not box.ready
        assert box.text[0].startswith("Your turn on coding session 2026-11-27_0007 (coder).")
        assert box.row == 55                       # the live box's prompt row (0-based)

    def test_without_the_stale_line_the_answer_was_always_false(self):
        """The card's proof, kept: with the one stale ``>`` line gone the answer is False too —
        the stale frame was the only thing that ever made it True."""
        cut = "\n".join(ln for i, ln in enumerate(_LINES) if i != _STALE_ROW)
        assert not popups.has_composer(cut)

    def test_input_context_and_detect_read_the_same_live_box(self):
        ic = popups.input_context(SCREEN_0006)
        assert ic is not None and ic[1][0][1] == RULE   # the context ends at the LIVE box
        v = popups.detect(SCREEN_0006, "antigravity")
        assert v.state == "unknown" and popups.flat(v.draft) == popups.flat(
            popups.live_input_box(SCREEN_0006).text[0] + popups.live_input_box(SCREEN_0006).text[1])

    def test_the_same_screen_with_the_live_box_emptied_is_ready(self):
        assert popups.has_composer(READY)
        assert popups.live_input_box(READY).ready

    def test_a_stale_empty_frame_above_an_empty_live_box_is_ready(self):
        claude = "\n".join(["─" * 80, "❯ ", "─" * 80, "  ⎿ wrote 3 files", "● done.",
                            "─" * 80, "❯ ", "─" * 80, "  ? for shortcuts"])
        assert popups.has_composer(claude)

    def test_a_stale_empty_frame_above_a_persons_draft_is_NOT_ready(self):
        draft = _screen("rm -rf the build dir and push")
        assert not popups.has_composer(draft)
        v = popups.detect(draft, "antigravity")
        assert v.state == "unknown" and v.draft == "rm -rf the build dir and push"

    def test_the_preflight_never_relied_on_a_ready_box_anywhere(self):
        """``claude_clean_prompt`` asks ``has_composer`` AND that ``detect`` sees nothing: a
        stale empty frame over a held live box was never clean (detect reads the live box), and
        a stale frame over an empty live box is clean — before and after the fix alike."""
        from conveyor_engine import preflight
        rule = "─" * 80
        head = ["╭───╮", "│ ✻ Welcome to Claude Code v2.1.322 │", "╰───╯", rule, "❯ ", rule,
                "● Earlier reply."]
        held = "\n".join(head + [rule, "❯ do the thing", rule, "  ? for shortcuts"])
        empty = "\n".join(head + [rule, "❯ ", rule, "  ? for shortcuts"])
        assert not popups.has_composer(held) and not preflight.claude_clean_prompt(held)
        assert popups.has_composer(empty) and preflight.claude_clean_prompt(empty)

    def test_a_ready_box_is_read_from_the_live_box_only_not_any_box(self):
        """Before the fix: ANY quiet box on the screen made the pane "ready"."""
        win = popups._nonblank(SCREEN_0006)
        assert any(popups._quiet_composer(win, i) for i in range(len(win))), \
            "the stale frame IS a quiet box shape — only the live box decides now"

    def test_the_machines_pending_draft_stays_owned_after_a_late_reader(self):
        """The train's own line is typed into the live box; a reader 5 s later sees the screen
        with the stale frame: the record stays, and the draft is the machine's own."""
        from observatory import actions
        actions._note_machine_write("agy", TURN.encode(), TURN.encode(), screen=READY)
        actions._machine_typed["agy"]["at"] -= 5.0          # the reader comes 5 s later
        actions.note_input_seen("agy", SCREEN_0006, by="the turn loop's poll (coder)")
        assert "agy" in actions._machine_typed, "the record was dropped by a stale frame"
        v = popups.detect(SCREEN_0006, "antigravity")
        assert actions.owns_draft("agy", v, SCREEN_0006)


# ===================================================== 1. end to end through the send funnel
class _AgyPane:
    """An antigravity pane over the REAL 00:06 screen: the stale frame stays above, the live box
    at the bottom takes what the funnel writes. ``swallow`` = an Enter that does not submit."""

    def __init__(self, *, box: str = "", swallow: bool = False, echo: bool = True):
        self.box, self.swallow, self.echo = box, swallow, echo
        self.bytes: list = []
        self.submitted: list = []

    @property
    def screen(self) -> str:
        # agy ECHOES each message it took above its live box (what positive acceptance reads)
        echoes = [f"> {m}" for m in self.submitted] if self.echo else []
        return _screen(self.box, top=TOP + echoes)

    def write(self, data: bytes) -> None:
        self.bytes.append(data)
        if data == b"\x15":
            self.box = ""
        elif data == b"\r":
            if not self.swallow and self.box:
                self.submitted.append(self.box)
                self.box = ""
        elif not data.startswith(b"\x1b"):
            self.box += data.decode("utf-8", "replace")


@pytest.fixture
def agy_pane(monkeypatch):
    from conveyor_engine import panes
    from observatory import actions, holo_terminal
    made: dict = {}

    def _install(*, box: str = "", swallow: bool = False, late_reader: bool = True,
                 echo: bool = True):
        pane = _AgyPane(box=box, swallow=swallow, echo=echo)
        sid = "6d4170309d07"

        def _read(_sid=None, lines=None, **_kw):
            screen = pane.screen
            if late_reader and pane.box and actions._machine_typed.get(sid) \
                    and not actions._machine_typed[sid]["submitted"] and not made.get("aged"):
                # A READER POLLS MORE THAN 1.5 s AFTER THE TRAIN'S LAST WRITE (the turn loop's
                # poll, run 2026-11-27_0007): exactly what dropped the record before the fix.
                made["aged"] = True
                actions._machine_typed[sid]["at"] -= 5.0
                actions.note_input_seen(sid, screen, by="the turn loop's poll (coder)")
            return "\n".join(screen.splitlines()[-lines:]) if lines else screen

        monkeypatch.setattr(holo_terminal, "capture", _read)
        monkeypatch.setattr(holo_terminal, "capture_checked", _read)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": sid, "command": "antigravity", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        monkeypatch.setattr(actions, "_DELIVERY_POLL_S", 0.0)
        made["pane"] = pane
        return pane, panes.PaneHandle(role="CO", runtime="antigravity", session_id=sid, cwd="/w")

    return _install


class TestEndToEnd:
    def test_the_0006_turn_goes_through_look_once_then_finish(self, agy_pane, caplog):
        """The train types its turn line on the stale-frame screen, a reader polls after more
        than 1.5 s, and the Enter goes through: no refusal, no hold, the line submitted, the
        train's text owned the whole time."""
        from conveyor_engine import panes
        pane, handle = agy_pane()
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        r = panes.LiveTransport().send(handle, TURN, kind="turn")
        assert r.get("ok") is True and not r.get("popup"), r
        assert pane.submitted == [TURN], "the Enter did not submit the train's line"
        assert pane.bytes.count(b"\r") == 1, "never a second Enter"
        assert r["delivery"]["line"] == "DELIVERED"
        dropped = [m for m in caplog.messages if "own-typing record" in m and "dropped" in m]
        assert not any("turn loop's poll" in m for m in dropped), dropped

    def test_under_the_old_any_box_rule_the_same_turn_is_refused(self, agy_pane, monkeypatch,
                                                                 caplog):
        """The regression pin: put back "ANY quiet box on the screen" and the very same send is
        refused at its Enter — the 00:06 ENGINE ERROR, reproduced — and the record's drop is
        logged by the reader that did it."""
        from conveyor_engine import panes

        real = popups.live_input_box

        def _any_box(screen, runtime=""):
            win = popups._nonblank(screen)
            for i in range(len(win)):
                if popups._quiet_composer(win, i):
                    return popups.InputBox(row=i, text=(), prompt=win[i], ready=True)
            return real(screen, runtime)

        monkeypatch.setattr(popups, "live_input_box", _any_box)
        pane, handle = agy_pane()
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        r = panes.LiveTransport().send(handle, TURN, kind="turn")
        assert r.get("ok") is False and r.get("popup"), r
        assert pane.submitted == [] and pane.bytes.count(b"\r") == 0
        dropped = [m for m in caplog.messages if "own-typing record on 6d4170309d07 dropped" in m]
        assert len(dropped) == 1 and "the turn loop's poll (coder)" in dropped[0]
        # …and even then the refusal says what it is, never "a pop-up the suite does not recognise"
        assert "does not recognise" not in r["error"]
        assert "the suite's own typed text" in r["error"] and "forgotten at" in r["error"]

    def test_a_person_s_draft_in_the_live_box_under_a_stale_frame_is_still_refused(
            self, agy_pane):
        """THE SAFETY RULE HOLDS: a stale empty frame never excuses text the machine did not
        type — no automated byte reaches that box."""
        from observatory import actions
        pane, _h = agy_pane(box="git push --force origin main", late_reader=False)
        r = actions.send_to_pane_by_id("6d4170309d07", key="enter")
        assert r["ok"] is False and r["popup_guard"] == "refused" and pane.bytes == []
        assert "text the suite did not type" in r["error"]
        r = actions.send_to_pane_by_id("6d4170309d07", text="continue", enter=True)
        assert r["ok"] is False and pane.bytes == []


# ====================================================== 2. diagnostics that tell the truth
class TestDiagnostics:
    def test_dropping_the_record_logs_who_and_why(self, caplog):
        from observatory import actions
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        actions._note_machine_write("p1", b"go on", b"go on", screen=READY)
        actions._machine_typed["p1"]["at"] -= 5.0
        actions.note_input_seen("p1", READY, by="the turn loop's poll (coder)")
        lines = [m for m in caplog.messages if "own-typing record on p1 dropped" in m]
        assert len(lines) == 1, caplog.messages
        assert "the turn loop's poll (coder)" in lines[0]
        assert "a ready input box was seen at screen row 56 ('>')" in lines[0]
        assert "PENDING" in lines[0] and "5 chars" in lines[0]
        assert "go on" not in lines[0].split("dropped by")[1], "the typed text is never logged"

    @pytest.mark.parametrize("rule, act, want", [
        ("C-u", lambda a: a._note_machine_write("p2", b"\x15", b"\x15"), "C-u cleared the line"),
        ("a person's input",
         lambda a: a.forget_machine_typing("p2", why="a person's input landed", by="the funnel"),
         "a person's input landed"),
        ("a submit",
         lambda a: (a._note_machine_write("p2", b"\r", b"\r", screen=READY),
                    a._note_machine_write("p2", b"next", b"next", screen=READY)),
         "(a submit) and a new line began"),
    ])
    def test_every_rule_that_drops_a_record_names_itself(self, caplog, rule, act, want):
        from observatory import actions
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        actions._note_machine_write("p2", b"go on", b"go on", screen=READY)
        act(actions)
        lines = [m for m in caplog.messages if "own-typing record on p2 dropped" in m]
        assert len(lines) == 1 and want in lines[0], (rule, caplog.messages)

    def test_owns_draft_tells_the_three_cases_apart(self, caplog):
        from observatory import actions
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        v = popups.detect(SCREEN_0006, "antigravity")
        # (a) no record: forgotten at <time>: <why>
        actions._note_machine_write("a", TURN.encode(), TURN.encode(), screen=READY)
        actions.forget_machine_typing("a", why="a ready input box was seen at screen row 44 ('>')",
                                      by="the send funnel")
        owned, why, mine = actions.draft_ownership("a", v, SCREEN_0006)
        assert not owned and mine
        assert re.match(r"no record \(forgotten at \d\d:\d\d:\d\d: a ready input box was seen at "
                        r"screen row 44 \('>'\) — by the send funnel\)$", why), why
        # (b) the record has no starting box
        actions._note_machine_write("b", TURN.encode(), TURN.encode(), screen="just a shell $")
        owned, why, _ = actions.draft_ownership("b", v, SCREEN_0006)
        assert not owned and why.startswith("the record has no starting box"), why
        # (c) the context changed
        actions._note_machine_write("c", TURN.encode(), TURN.encode(), screen=READY)
        asking = _screen(TURN, top=TOP + ["Do you want to overwrite the file?"])
        owned, why, _ = actions.draft_ownership("c", popups.detect(asking, "antigravity"), asking)
        assert not owned and why.startswith("the context changed"), why
        for pid in ("a", "b"):
            assert not actions.owns_draft(pid, v, SCREEN_0006)
        said = " ".join(caplog.messages)
        assert "draft on a not owned: no record (forgotten at" in said
        assert "draft on b not owned: the record has no starting box" in said
        assert "no starting box" not in [m for m in caplog.messages if "draft on a" in m][0]

    def test_a_dropped_record_over_the_trains_own_text_is_said_so_not_a_popup(self, agy_pane):
        """If the record IS lost anyway, the refusal names it in plain words, still refusing."""
        from conveyor_engine import loop as loop_mod
        from observatory import actions
        pane, _h = agy_pane(box=TURN, late_reader=False)
        actions._note_machine_write("6d4170309d07", TURN.encode(), TURN.encode(), screen=READY)
        actions.forget_machine_typing("6d4170309d07", why="a ready input box was seen at screen "
                                      "row 44 ('>')", by="the turn loop's poll (coder)")
        r = actions.send_to_pane_by_id("6d4170309d07", key="enter")
        assert r["ok"] is False and pane.bytes == [], "the safety rule: still refused"
        assert "does not recognise" not in r["error"]
        assert ("the input box holds the suite's own typed text, but the guard no longer counts "
                "it as its own: no record (forgotten at") in r["error"]
        assert r["popup"]["own_text"]
        held = loop_mod.ConveyorLoop._popup_text(
            type("L", (), {"_seat": lambda self, r: r, "_stop_what": {}, "_stop_screen": {}})(),
            "CO", r)
        assert held.startswith("pop-up guard: the coder pane — the box holds the train's text, "
                               "but the guard no longer counts it as the train's own: no record "
                               "(forgotten at")
        assert "a ready input box was seen at screen row 44 ('>')" in held

    def test_popup_refused_line_for_own_text(self):
        from conveyor_engine import panes
        v = popups.View(state="unknown", draft=TURN, own_text="no record (forgotten at 00:06:31: "
                        "a ready input box was seen at screen row 44 ('>') — by the send funnel)")
        h = panes.PaneHandle(role="CO", runtime="antigravity", session_id="x", cwd="/w")
        line = panes.PopupRefused("CO", h, v, "the briefing").line()
        assert "the box holds the train's text, but the guard no longer counts it as the " \
               "train's own: no record (forgotten at 00:06:31" in line
        assert "does not recognise" not in line


# ================================================================== 3. the pop-up log
UNKNOWN_MENU = "\n".join(["● Done.", "", " Turn on the experimental memory sync?",
                          " ❯ 1. Yes, sync it", "   2. Not this time", "",
                          " Enter to confirm · Esc to cancel"])


class TestPopupLog:
    def test_a_refusal_writes_one_line_and_saves_the_whole_screen(self, agy_pane, tmp_path,
                                                                  monkeypatch):
        from observatory import actions, holo_terminal
        popup_log.install()
        pane, _h = agy_pane(late_reader=False)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: UNKNOWN_MENU)
        r = actions.send_to_pane_by_id("6d4170309d07", text="continue", enter=True)
        assert r["ok"] is False
        rows = _daily(tmp_path)
        assert len(rows) == 1, rows
        row = rows[0]
        assert (row["what"], row["decision"], row["pane"]) == ("unknown", "refused", "6d4170309d07")
        assert row["cli"] == "antigravity" and "does not recognise" in row["reason"]
        assert row["utc"].endswith("Z") and re.search(r"[+-]\d\d:\d\d$", row["time"])
        assert Path(row["screen"]).read_text(encoding="utf-8") == UNKNOWN_MENU
        if os.name != "nt":   # Windows keeps access in ACLs; chmod sets only the read-only bit
            assert oct(Path(row["screen"]).stat().st_mode & 0o777) == "0o600"

    def test_a_screen_read_that_failed_is_logged_with_its_why(self, agy_pane, tmp_path,
                                                              monkeypatch):
        from observatory import actions, holo_terminal, ptyd_client
        popup_log.install()
        pane, _h = agy_pane(late_reader=False)

        def _fail(*_a, **_k):
            ptyd_client._read_failure.why = "timed out after 5 s"
            return None
        monkeypatch.setattr(holo_terminal, "capture_checked", _fail)
        monkeypatch.setattr(actions, "_GATE_READ_BACKOFF_S", (0.0, 0.0))
        r = actions.send_to_pane_by_id("6d4170309d07", text="continue", enter=True)
        assert r["ok"] is False and pane.bytes == []
        # card send-gate-finish-the-train-s-own-send: retried first, then said as "timed out"
        assert "the read timed out after 5 s (3 tries: 5 s, 5 s, 5 s)" in r["error"]
        row = _daily(tmp_path)[0]
        assert (row["what"], row["decision"]) == (
            "read-failed: timed out after 5 s (3 tries: 5 s, 5 s, 5 s)", "refused")

    @pytest.mark.parametrize("exc, want", [("timeout", "timed out after 5 s"),
                                           ("connect", "unreachable (ConnectError)"),
                                           (404, "non-200 (404)")])
    def test_ptyd_says_why_a_screen_could_not_be_read(self, monkeypatch, exc, want):
        import httpx
        from observatory import ptyd_client

        class _C:
            def get(self, *_a, **_k):
                if exc == "timeout":
                    raise httpx.ReadTimeout("slow")
                if exc == "connect":
                    raise httpx.ConnectError("refused")
                return type("R", (), {"status_code": exc, "json": lambda self: {}})()
        monkeypatch.setattr(ptyd_client, "_c", lambda: _C())
        assert ptyd_client.snapshot_checked("x", timeout=5) is None
        assert ptyd_client.last_read_failure() == want

    def test_the_cli_version_comes_from_its_own_banner_when_known(self, tmp_path):
        popup_log.bind("p", system="crew", cli="codex")
        popup_log.record("p", what="unknown", decision="refused",
                         screen=">_ OpenAI Codex (v0.171.0)\n…\nTurn on sync?")
        assert _daily(tmp_path)[0]["cli_version"] == "0.171.0"
        assert popup_log.banner_version("antigravity", "Antigravity 9.9.9") == ""

    def test_an_unchanged_popup_seen_on_20_polls_writes_one_line(self, tmp_path):
        for _ in range(20):
            popup_log.record("p", what="unknown", decision="waiting", key="Turn on sync? 12:01",
                             screen=UNKNOWN_MENU)
        assert len(_daily(tmp_path)) == 1
        # a ticking clock is not a new pop-up
        popup_log.record("p", what="unknown", decision="waiting", key="Turn on sync? 12:02")
        assert len(_daily(tmp_path)) == 1
        gone = popup_log.seen_none("p")
        rows = _daily(tmp_path)
        assert len(rows) == 2 and gone == rows[1]
        assert rows[1]["decision"] == "gone" and rows[1]["count"] == 21

    def test_an_answer_is_logged_when_its_key_lands_never_when_refused(self, monkeypatch,
                                                                       tmp_path):
        """``answered: <row>`` comes from the send funnel at the moment the key LANDS (audit
        rework #1: the pre-flight used to log "answered: Update now" even when its key was
        refused). An answering pass logs only what it refused to touch."""
        from test_popup_guard import _Pane
        from observatory import actions, holo_terminal
        popup_log.install()
        pane = _Pane("UPSELL")
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _s, lines=None: pane.screen)
        monkeypatch.setattr(holo_terminal, "capture", lambda _s, lines=None, **_k: pane.screen)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "c1", "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _s, data, **_k: pane.write(data) or {"ok": True})
        # the cursor is on "Yes, try it": Enter is REFUSED — no answered line
        assert actions.send_to_pane_by_id("c1", key="enter")["ok"] is False
        assert not [r for r in _daily(tmp_path) if r["decision"].startswith("answered")]
        assert actions.send_to_pane_by_id("c1", keys=["down", "enter"])["ok"] is True
        answered = [r for r in _daily(tmp_path) if r["decision"].startswith("answered")]
        assert [(r["what"], r["decision"]) for r in answered] == [
            ("claude-fullscreen-renderer-upsell", "answered: Not now")]
        # and a pass's own record holds no answers, only what it refused
        popup_log.log_answered("c1", popups.Answered(ok=True, answered=["x"]))
        assert len([r for r in _daily(tmp_path) if r["decision"].startswith("answered")]) == 1

    def test_the_boot_gate_answers_by_text_and_logs_it(self, monkeypatch, tmp_path):
        from test_popup_guard import _Pane                # the real 2.1.322 frames
        from conveyor_engine import panes
        from observatory import actions, holo_terminal
        pane = _Pane("UPSELL")
        monkeypatch.setattr(holo_terminal, "capture", lambda _s, lines=None, **_k: pane.screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _s, lines=None: pane.screen)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "c1", "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _s, data, **_k: pane.write(data) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        popup_log.install()
        res = panes._answer_popups("c1", runtime="claude", ready=lambda _s: True)
        assert res.answered == ["claude-fullscreen-renderer-upsell"]
        rows = _daily(tmp_path)
        assert [r["decision"] for r in rows if r["decision"].startswith("answered")] == [
            "answered: Not now"]
        # its sightings: one "waiting" line per DIFFERENT state of the menu (the cursor on
        # "Yes", then on "Not now"), never one per read
        waits = [r for r in rows if r["what"] == "claude-fullscreen-renderer-upsell"
                 and r["decision"] == "waiting"]
        assert 1 <= len(waits) <= 2, [r["decision"] for r in rows]

    def test_a_train_run_gets_its_own_file_and_a_run_log_line(self, tmp_path, monkeypatch):
        from conveyor_engine import panes, runs
        monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
        rd = runs.run_dir("2026-11-28_0099")
        rd.mkdir(parents=True, exist_ok=True)
        h = panes.PaneHandle(role="CO", runtime="antigravity", session_id="p9", cwd="/w")
        panes.bind_pane(h, "CO", "2026-11-28_0099")
        popup_log.record("p9", what="unknown", decision="held", reason="r", screen=UNKNOWN_MENU)
        mine = popup_log.read_lines(rd / "popups.jsonl")
        assert len(mine) == 1 and mine[0]["system"] == "train" and mine[0]["role"] == "CO"
        assert mine[0]["run"] == "2026-11-28_0099" and Path(mine[0]["screen"]).is_file()
        log = runs.log_path("2026-11-28_0099").read_text(encoding="utf-8")
        assert "conveyor (system): pop-up: unknown on the CO pane -> held" in log

    def test_no_environment_values_and_only_its_own_fields(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SECRET_TOKEN_FOR_TEST", "s3cr3t-value")
        popup_log.record("p", what="unknown", decision="refused", screen="a screen")
        raw = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "popup_log").rglob("*") if p.is_file())
        assert "s3cr3t-value" not in raw
        assert set(_daily(tmp_path)[0]) <= {"time", "utc", "system", "run", "role", "pane", "cli",
                                            "cli_version", "what", "decision", "reason", "screen",
                                            "count"}

    def test_daily_files_are_pruned_after_30_days(self, tmp_path):
        import datetime as dt
        d = tmp_path / "popup_log"
        (d / "screens" / "2026-10-01").mkdir(parents=True)
        (d / "screens" / "2026-10-01" / "x.txt").write_text("s")
        (d / "popups-2026-10-01.jsonl").write_text("{}\n")
        (d / "popups-2026-11-20.jsonl").write_text("{}\n")
        now = dt.datetime(2026, 11, 28, 12, 0).astimezone()
        assert popup_log.prune(now=now) == 2
        assert sorted(p.name for p in d.glob("popups-*")) == ["popups-2026-11-20.jsonl"]
        assert not (d / "screens" / "2026-10-01").exists()

    def test_the_runs_bin_lists_its_popups_read_only(self, tmp_path):
        import subprocess
        import sys
        from common import role_cli
        d = tmp_path / "run"
        (d / "bin").mkdir(parents=True)
        (d / "log.md").write_text("# log\n")
        row = {"time": "2026-11-28T00:06:34.971+02:00", "utc": "2026-11-27T22:06:34.971Z",
               "system": "train", "run": "r", "role": "CO", "pane": "6d4", "cli": "antigravity",
               "what": "own-text-not-recognised", "decision": "refused", "reason": "why",
               "screen": "/tmp/x.txt"}
        (d / "popups.jsonl").write_text(json.dumps(row) + "\n")
        before = sorted((p.name, p.stat().st_mtime_ns) for p in d.rglob("*") if p.is_file())
        # -X utf8 + encoding: the listing holds an em dash, and Windows' default is cp1252.
        out = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", role_cli.__file__, "train",
                              "--obs-root", str(tmp_path), "--dir", str(d), "--role", "supervisor",
                              "--name", "Supervisor", "popups"], capture_output=True, text=True,
                             encoding="utf-8")
        assert out.returncode == 0, out.stderr
        assert ("00:06:34  CO antigravity [train] pane 6d4: own-text-not-recognised -> refused "
                "— why") in out.stdout and "screen: /tmp/x.txt" in out.stdout
        after = sorted((p.name, p.stat().st_mtime_ns) for p in d.rglob("*") if p.is_file())
        assert before == after, "the listing wrote something"


# =========================================================== 4. was it delivered?
class TestDelivery:
    def test_a_send_that_took_says_DELIVERED(self, agy_pane, tmp_path):
        from conveyor_engine import panes
        popup_log.install()
        pane, handle = agy_pane(late_reader=False)
        r = panes.LiveTransport().send(handle, "Your turn: carry on.", kind="turn")
        assert r["delivery"]["line"] == "DELIVERED" and pane.submitted == ["Your turn: carry on."]
        rows = [x for x in _daily(tmp_path) if x["what"].startswith("delivery:")]
        assert [(x["what"], x["decision"]) for x in rows] == [("delivery:turn", "DELIVERED")]

    def test_text_left_in_the_box_gets_one_more_enter_then_NOT_DELIVERED(self, agy_pane,
                                                                           tmp_path):
        from conveyor_engine import panes
        popup_log.install()
        pane, handle = agy_pane(swallow=True, late_reader=False)
        r = panes.LiveTransport().send(handle, "Your turn: carry on.", kind="turn")
        assert r["ok"] is True and r["delivery"]["line"] == "NOT DELIVERED: text still in the box"
        assert panes.undelivered(r) is not None
        # "message from engine and enter" (owner, 2026-11-28): ONE more Enter on the train's own
        # text proven still in the box — never a third, never a retype
        assert pane.bytes.count(b"\r") == 2, "exactly one more Enter"
        assert [b for b in pane.bytes if b not in (b"\x15", b"\r")] == [b"Your turn: carry on."], \
            "and never retypes"
        row = [x for x in _daily(tmp_path) if x["what"] == "delivery:turn"][-1]
        assert row["decision"] == "NOT DELIVERED: text still in the box"
        assert Path(row["screen"]).read_text(encoding="utf-8") == pane.screen

    def test_a_briefing_left_in_the_box_raises_not_delivered(self, agy_pane):
        from conveyor_engine import panes
        pane, handle = agy_pane(swallow=True, late_reader=False)
        tr = panes.LiveTransport()
        tr.wait_ready = lambda h, **_k: True
        with pytest.raises(panes.NotDelivered) as exc:
            panes.spawn_and_brief_role(
                "CO", {"slug": "nd", "loadout": {"CO": {"agent": "antigravity"}}},
                {"run_id": "", "workspace": "/w"}, tr, cfg={"agents": {}}, handle=handle,
                briefing_for=lambda *_a: "BRIEFING: read the goal")
        assert exc.value.line().startswith("the train's briefing is still in the CO box")
        assert "trainctl rule nd" in exc.value.remedy("nd", "CO")
        assert pane.bytes.count(b"\r") == 2, "one more Enter, then the hold"

    def test_the_verdict_of_one_read(self):
        msg = "go on with the audit fixes"
        echoed = _screen("", top=TOP + [f"> {msg}"])
        v = lambda screen, before=READY: popups.delivery_verdict(screen, msg,  # noqa: E731
                                                                  before=before)
        assert v(None) == ("unread", "screen read failed")
        assert v(_screen(msg))[0] == "still"
        # POSITIVE ACCEPTANCE (audit reworks #1, #2): an empty box alone proves nothing
        assert v(READY)[0] == "unknown"
        assert "nothing shows the message was taken" in v(READY)[1]
        assert v(echoed) == ("delivered", "the message echoed above the box")
        # …and the evidence must be NEW against the screen before the send
        assert v(echoed, before=echoed)[0] == "unknown"
        assert v(echoed, before=None)[0] == "unknown", "no before-screen: nothing is new"
        assert v("plain shell $", before="plain shell $") == ("unknown", "no input box found")
        # a real CLI status row (qwen's spinner, as in tests/fixtures/qwen) — never a bare phrase
        spin = "⠼ Just a moment, I'm tuning the algorithms... (25s · ↓ 2.3k tokens · esc to cancel)"
        assert v(f"thinking…\n{spin}", before="idle $") == ("delivered", "a turn started")
        assert v("thinking…\n  esc to interrupt", before="idle $")[0] == "unknown"
        busy = f"old reply\n{spin}"
        assert v(busy, before=busy)[0] == "unknown", "a historical busy line is no evidence"
        assert v(UNKNOWN_MENU)[1].startswith("pop-up: ")
        # an unrelated draft in the live box is no delivery
        assert v(_screen("someone else's half-typed note"))[0] == "unknown"
        # a wrapped echo with a glyph on every row still counts
        wrapped = _screen("", top=TOP + ["> go on with the", "> audit fixes"])
        assert v(wrapped)[0] == "delivered"
        long = "x" * 120 + " the end of the long turn line"
        assert popups.delivery_verdict(_screen("[Pasted text #1 +3 lines]"), long,
                                       before=READY)[0] == "still"
        assert popups.delivery_verdict(_screen(long[-60:]), long, before=READY)[0] == "still"

    @pytest.mark.parametrize("name", sorted(p.name for p in _FIX.glob("codex_*.txt")
                                            if popups.detect(p.read_text(encoding="utf-8"),
                                                             "codex").showing
                                            and not popups.detect(p.read_text(encoding="utf-8"),
                                                                  "codex").draft))
    def test_a_codex_popup_is_never_delivered(self, name):
        """Every committed codex pop-up screen — several with an old EMPTY frame above the menu —
        reads ``pop-up: …`` after a send, never DELIVERED (audit rework #1)."""
        screen = (_FIX / name).read_text(encoding="utf-8")
        state, why = popups.delivery_verdict(screen, "Your turn on coding session 9 (auditor).",
                                             "codex", before=screen)
        assert state == "popup" and why.startswith("pop-up: the known pop-up") \
            or why.startswith("pop-up: a pop-up"), (state, why)


class TestNotDeliveredHold:
    def test_a_turn_message_left_in_the_box_holds_the_run_worded_as_such(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card

        _write_card(ts, "notdel")
        rid = "2026-11-28_0901"
        _depart(env_loop, "notdel", rid)

        class _Drv(HoldDriver):
            first = True

            def nudge(self, role, text):
                if role == "AU" and _Drv.first:
                    _Drv.first = False
                    self.calls.append((role, "<left in the box>"))
                    return {"ok": True, "sent": True,
                            "delivery": {"delivered": False, "state": "still",
                                         "why": "text still in the box",
                                         "line": "NOT DELIVERED: text still in the box"}}
                return super().nudge(role, text)

        held: list = []
        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "branch-ready")]})
        sleep = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: pressed Enter"),
                           probe=lambda: held.append((runs.get_hold(rid),
                                                      ts.read_card("notdel").get("verdict"))))
        status = _engine(env_loop, "notdel", rid, drv, sleep=sleep).run()
        assert status == loop.SHIPPED
        hold, verdict = held[0]
        assert hold["source"] == "not_delivered" and hold["to"] == "AU"
        assert hold["question"].startswith("the train's turn message is still in the AU box")
        assert str(verdict).startswith("NOT DELIVERED: the train's turn message is still in the "
                                       "AU box")
        assert "ENGINE ERROR" not in str(verdict) and "does not recognise" not in str(verdict)
        assert "trainctl rule notdel" in hold["question"]
        resumed = drv.calls[2][1]
        assert "NOT DELIVERED hold" in resumed and "pressed Enter" in resumed


class TestMidTurnPopupLog:
    """The turn loop's polls: a pop-up waited on is logged ONCE (not per poll), an Esc that
    closed the content filter's menu is ``answered: Esc`` — and an Esc that did not close it never
    is (the run-log rule, kept in the pop-up log too)."""

    def test_a_dismiss_waited_on_is_logged_once_then_gone(self, env_loop, tmp_path):
        """Seen on two polls before its Esc: ONE ``waiting`` line, then ``gone`` with the count
        (the Esc itself is logged by the send funnel when it lands — this driver has none)."""
        from test_popup_guard import _FILTER_ID, _filter_turn
        eng, st = _filter_turn(env_loop, "2026-11-28_0951", "filterlogged", role="CO")
        outcome, _ = eng._run_turn("CO")
        assert outcome == "handoff"
        decisions = [r["decision"] for r in _daily(tmp_path) if r["what"] == _FILTER_ID]
        assert decisions.count("waiting") == 1 and decisions[-1] == "gone", decisions

    def test_an_esc_that_does_not_close_it_is_never_logged_answered(self, env_loop, tmp_path):
        from test_popup_guard import _FILTER_ID, _filter_turn
        eng, st = _filter_turn(env_loop, "2026-11-28_0952", "filterstays", esc="stays")
        outcome, _ = eng._run_turn("CO")
        assert outcome == "popup"
        decisions = [r["decision"] for r in _daily(tmp_path) if r["what"] == _FILTER_ID]
        assert "answered: Esc" not in decisions and "waiting" in decisions, decisions


def test_every_screen_is_saved_whole_and_the_same_screen_once(tmp_path):
    """No cap, no cut (audit rework #1: both dropped required evidence). A screen is stored by its
    content, so a pane showing the same screen again points at the same file."""
    big = "\n".join(f"row {k} " + "x" * 200 for k in range(12000))      # ~2.5 MB
    a = popup_log.record("busy", what="unknown", decision="refused", screen=big, dedupe=False)
    b = popup_log.record("busy", what="unknown", decision="refused", screen=big, dedupe=False)
    c = popup_log.record("busy", what="unknown", decision="refused", screen=big + "\nmore",
                         dedupe=False)
    assert Path(a["screen"]).read_text(encoding="utf-8") == big
    assert a["screen"] == b["screen"] != c["screen"]
    for k in range(250):
        row = popup_log.record("busy", what="unknown", decision="waiting", key=f"s{'x' * k}",
                               screen=f"screen {'y' * k}")
        assert Path(row["screen"]).is_file()


# ================================================================== audit rework #1
_LONG_TURN = TURN + " Then re-run the gates and say which commands you ran, and where they ran."


class TestNoSecondEnterAndEveryNotDeliveredStops:
    def test_a_long_train_line_whose_enter_is_swallowed_gets_one_more_enter(self, agy_pane):
        from conveyor_engine import panes
        assert len(_LONG_TURN) > 180
        pane, handle = agy_pane(swallow=True, late_reader=False)
        r = panes.LiveTransport().send(handle, _LONG_TURN, kind="turn")
        assert r["delivery"]["line"] == "NOT DELIVERED: text still in the box"
        assert pane.bytes.count(b"\r") == 2, "exactly one more Enter, never a third"
        typed = b"".join(b for b in pane.bytes if b not in (b"\x15", b"\r"))
        assert typed == _LONG_TURN.encode(), "the line was retyped"

    def test_a_setup_line_left_in_the_box_stops_with_no_resend(self, agy_pane):
        """Setup lines: verification FIRST — no settle-then-resend (it typed /model twice)."""
        from conveyor_engine import panes
        pane, handle = agy_pane(swallow=True, late_reader=False)
        handle = panes.PaneHandle(role="CO", runtime="claude", session_id=handle.session_id,
                                  cwd="/w")
        tr = panes.LiveTransport()
        tr.wait_ready = lambda h, **_k: True
        card = {"slug": "nd", "loadout": {"CO": {"agent": "claude", "model": "opus"}}}
        with pytest.raises(panes.SetupNotDelivered) as exc:
            panes.spawn_and_brief_role("CO", card, {"run_id": "", "workspace": "/w"}, tr,
                                       cfg={"agents": {"claude": {"setup_template":
                                                                  ["/model {model}"]}}},
                                       handle=handle, briefing_for=lambda *_a: "BRIEF")
        assert exc.value.stage == "setup (/model opus)" and exc.value.kind == "setup"
        assert exc.value.step_index == 0
        assert exc.value.line().startswith(
            "the train's setup step `/model opus` is still in the CO box")
        assert [b for b in pane.bytes if b not in (b"\x15", b"\r")] == [b"/model opus"]
        assert pane.bytes.count(b"\r") == 2, "one more Enter, then the hold"

    def test_a_box_that_empties_after_it_held_the_message_is_delivered_by_the_or_gate(
            self, agy_pane):
        """Owner, 2026-11-28 ("AND, then after a few seconds OR"): no echo and no busy line, but
        the message WAS in the box before the Enter and the box emptied — that one sign is enough;
        the brief goes on, one Enter."""
        from conveyor_engine import panes
        pane, handle = agy_pane(late_reader=False, echo=False)     # the box empties, no echo
        tr = panes.LiveTransport()
        tr.wait_ready = lambda h, **_k: True
        panes.spawn_and_brief_role("CO", {"slug": "nd", "loadout": {"CO": {"agent": "x"}}},
                                   {"run_id": "", "workspace": "/w"}, tr, cfg={"agents": {}},
                                   handle=handle, briefing_for=lambda *_a: "BRIEFING: go")
        assert pane.bytes.count(b"\r") == 1

    def test_a_turn_with_no_sign_either_way_carries_on(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card
        _write_card(ts, "nd2")
        rid = "2026-11-28_0902"
        _depart(env_loop, "nd2", rid)

        class _Drv(HoldDriver):
            first = True

            def nudge(self, role, text):
                r = super().nudge(role, text)        # the message went (the seat acts on it)
                if role == "AU" and _Drv.first:
                    _Drv.first = False
                    return {"ok": True, "sent": True,
                            "delivery": {"delivered": False, "state": "unknown",
                                         "why": "no input box found",
                                         "line": "NOT DELIVERED: no input box found"}}
                return r

        held: list = []
        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "branch-ready")]})
        sleep = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: not needed"),
                           probe=lambda: held.append(runs.get_hold(rid)))
        # owner, 2026-11-28: the message was sent and its Enter went in; nothing PROVES it was
        # lost, so the run carries on — no NOT DELIVERED hold
        assert _engine(env_loop, "nd2", rid, drv, sleep=sleep).run() == loop.SHIPPED
        assert not any(h and h.get("source") == "not_delivered" for h in held), held

    def test_a_picker_setup_step_reports_its_delivery(self, tmp_path):
        from conveyor_engine import panes
        popup_log.install()
        h = panes.PaneHandle(role="CO", runtime="codex", session_id="pk", cwd="/w")
        t = panes.LiveTransport()
        ok = t._picker_delivered(h, "/model gpt-6", {"ok": True, "sent": True})
        assert ok["delivery"]["line"] == "DELIVERED"
        stall = t._picker_delivered(h, "/model gpt-6", {
            "ok": False, "stalled": True, "error": "the pop-up guard refused the Enter — so its "
            "picker never opened, and the suite's own /model is still in the pane's input box"})
        assert stall["delivery"]["line"] == "NOT DELIVERED: text still in the box"
        before = t._picker_delivered(h, "/model gpt-6", {"ok": False, "sent": False,
                                                          "error": "refused"})
        assert "delivery" not in before, "nothing typed: no delivery line"
        rows = [r for r in _daily(tmp_path) if r["what"] == "delivery:setup"]
        assert [r["decision"] for r in rows] == ["DELIVERED", "NOT DELIVERED: text still in the box"]

    def test_the_loop_engine_word_not_delivered_does_not_advance_nor_retype(self, monkeypatch,
                                                                             tmp_path):
        import sys
        import types
        from loop_engine import runner, sender
        from loop_engine.models import (EngineConfig, PaneSnapshot, Rule, RuleSet,
                                        compile_match_patterns)

        def _ruleset():          # the one rule loop_engine/tests/test_runner.py uses
            return RuleSet(errors=(Rule(name="rate_limit", category="x", action="continue",
                                        match=("rate limit",),
                                        _compiled=compile_match_patterns(("rate limit",),
                                                                         False)),))
        typed: list = []
        mod = types.ModuleType("observatory.actions")
        mod.send_to_pane_by_id = lambda pid, **kw: typed.append(kw) or {"ok": True, "sent": True}
        mod.confirm_delivery = lambda pid, text, **kw: {
            "delivered": False, "state": "still", "why": "text still in the box",
            "line": "NOT DELIVERED: text still in the box"}
        pkg = sys.modules.get("observatory") or types.ModuleType("observatory")
        monkeypatch.setitem(sys.modules, "observatory.actions", mod)
        monkeypatch.setattr(pkg, "actions", mod, raising=False)
        res = sender.send_word("p1", "continue", ["continue"])
        assert res["ok"] is False and res["reason"] == "not_delivered" and res["sent"] is True
        monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
        cfg = EngineConfig(enabled=True, auto_enroll=True, dry_run=False, continue_word="continue",
                           allowed_words=("continue",))
        sends: list = []
        deps = runner.Deps(gather_panes=lambda: [PaneSnapshot("p1", visual_state="idle")],
                           read_tail=lambda sid: "Error: rate limit",
                           stat=lambda sid: {"size": 10, "mtime": 1.0}, load_config=lambda: cfg,
                           send=lambda pid, w, a, d: sends.append(w) or dict(res),
                           now=lambda: 1000.0)
        records, ram = {}, {}
        runner.run_tick(deps, _ruleset(), records, ram)
        assert records["p1"].retry_count == 0, "a NOT DELIVERED word advanced the ladder"
        assert records["p1"].match_fingerprint is not None, "the same screen is not locked"
        runner.run_tick(deps, _ruleset(), records, {})       # the SAME screen, read again
        assert sends == ["continue"], "the word was typed a second time onto the same screen"


class TestDepartureHoldsANotDelivered:
    def test_the_departure_holds_instead_of_refusing(self, tmp_path, monkeypatch):
        import importlib
        import train_store as ts
        from conveyor_engine import (departure, loop, panel_error_antigravity as panel_error,
                                     panes, preflight, runs, transitions, workspace)
        monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
        monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "runs"))
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        (tmp_path / "train").mkdir()
        importlib.reload(ts)
        ts._cards_dir().mkdir(parents=True, exist_ok=True)
        card = {"slug": "ndd", "title": "ndd", "status": "on_rails", "sealed": True,
                "repo_path": str(tmp_path), "order": 0, "spec": "x",
                "loadout": {"CO": {"agent": "claude", "model": "opus", "effort": "high"}}}
        ts._card_file("ndd").write_text(json.dumps(card), encoding="utf-8")
        monkeypatch.setattr(preflight, "check_departure",
                            lambda *_a, **_k: preflight.PreflightResult(runtime="claude",
                                                                         state="clean"))
        wt = tmp_path / "wt"
        wt.mkdir()
        monkeypatch.setattr(workspace, "prepare", lambda *_a, **_k: workspace.WorkspacePlan(
            path=str(wt), branch="train/x", is_worktree=True, repo_root=str(tmp_path),
            base_ref="HEAD"))
        torn, departed, closed, seen = [], [], [], {}
        monkeypatch.setattr(workspace, "teardown", lambda plan, **kw: torn.append(kw) or {})
        monkeypatch.setattr(transitions, "depart", lambda *a, **k: departed.append(a))

        class _T:
            def close(self, h):
                closed.append(h.session_id)
                return {"ok": True}
        monkeypatch.setattr(panes, "LiveTransport", _T)
        handle = panes.PaneHandle(role="CO", runtime="claude", session_id="co-1", cwd=str(wt))
        lost = {"delivered": False, "state": "still", "why": "text still in the box",
                "line": "NOT DELIVERED: text still in the box", "screen": "> BRIEFING"}

        def _boot(*_a, **_k):
            raise panes.NotDelivered("CO", handle, "the briefing", kind="brief", delivery=lost)
        monkeypatch.setattr(panes, "spawn_and_brief_role", _boot)

        def _run(self):
            seen["hold"], seen["handles"] = self._initial_hold, dict(self.pane_handles)
            return loop.HELD
        monkeypatch.setattr(loop.ConveyorLoop, "run", _run)
        status, run_id = departure.depart_and_run(ts.read_card("ndd"), run_id=runs.new_run_id(),
                                                  lane=1)
        assert status == loop.HELD and departed, "the card must depart and HOLD"
        assert torn == [] and closed == [], "no teardown, no closed pane"
        assert runs.read_run(run_id)["status"] != "aborted"
        assert isinstance(seen["hold"], panes.NotDelivered)
        assert seen["handles"]["CO"].session_id == "co-1"
        assert (panel_error.read() or {}).get("kind") != "popup_refused"

    def test_the_run_holds_then_waits_for_the_join_and_never_briefs_again(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _ctx, operator_rules
        from test_conveyor_loop import FakeSensor, _depart, _write_card
        _write_card(ts, "ndj")
        rid = "2026-11-28_0903"
        _depart(env_loop, "ndj", rid)
        h = panes.PaneHandle(role="CO", runtime="claude", session_id="co-x", cwd="/w")
        lost = {"delivered": False, "state": "still", "why": "text still in the box",
                "line": "NOT DELIVERED: text still in the box", "screen": "> BRIEFING"}
        exc = panes.NotDelivered("CO", h, "the briefing", kind="brief", delivery=lost)
        briefed: list = []

        class _T:
            def send(self, *a, **k):
                briefed.append(a)
                return {"ok": True}

        held: list = []
        drv = HoldDriver(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                               "SU": [("verdict", "PASS", "ok")]})
        sleep = OperatorAt(rid, lambda: (operator_rules(rid, "OPERATOR RULING: pressed Enter"),
                                         drv.act("CO", ("join",)) if hasattr(drv, "act") else None),
                           probe=lambda: held.append(runs.get_hold(rid)))
        eng = loop.ConveyorLoop(card=ts.read_card("ndj"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), sleep=sleep, transport=_T(),
                                pane_handles={"CO": h}, initial_hold=exc)
        eng._wait_aboard()
        assert held and held[0]["source"] == "not_delivered" and held[0]["to"] == "CO"
        assert held[0]["question"].startswith("the train's briefing is still in the CO box")
        assert briefed == [], "the CO pane was briefed a second time"
        assert eng.pane_handles["CO"] is h


class TestOwnTextThroughTheTrainsGate:
    def test_the_send_gate_carries_the_drop_reason_into_refusal_hold_and_json(self, agy_pane,
                                                                              tmp_path):
        """The incident's text with a FORGOTTEN record, through the normal Train pre-send gate
        (``clear_popups``): ``own-text-not-recognised`` with the drop reason — never "text the
        suite did not type" (audit rework #1)."""
        from conveyor_engine import panes
        from observatory import actions
        popup_log.install()
        pane, handle = agy_pane(box=TURN, late_reader=False)
        actions._note_machine_write(handle.session_id, TURN.encode(), TURN.encode(), screen=READY)
        actions.forget_machine_typing(handle.session_id, by="the turn loop's poll (coder)",
                                      why="a ready input box was seen at screen row 43 ('>')")
        r = panes.LiveTransport().send(handle, "Your turn: next", kind="turn")
        assert r["ok"] is False and pane.bytes == []
        assert r["popup"]["own_text"].startswith("no record (forgotten at")
        assert "did not type" not in r["error"]
        assert "the suite's own typed text, which the guard no longer counts as its own" in r["error"]
        line = panes.PopupRefused("CO", handle, r["popup_view"], "a turn",
                                  screen=r["screen_text"]).line()
        assert "the box holds the train's text, but the guard no longer counts it as the " \
               "train's own: no record (forgotten at" in line
        whats = {row["what"] for row in _daily(tmp_path)}
        assert "own-text-not-recognised" in whats
        refused = [row for row in _daily(tmp_path) if row["decision"] == "refused"]
        assert refused and refused[0]["what"] == "own-text-not-recognised"
        assert "a ready input box was seen at screen row 43" in refused[0]["reason"]


class TestPreflightOutcomes:
    def test_an_unrecognized_codex_screen_is_logged_refused_with_its_screen(self, tmp_path,
                                                                           monkeypatch):
        from conveyor_engine import preflight
        from test_conveyor_preflight import FakeTransport
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 0.05)
        monkeypatch.setattr(preflight, "_POLL_S", 0.0)
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True})
        r = preflight._codex_preflight(FakeTransport([UNKNOWN_MENU]))
        assert r.state in ("unknown_screen", "timeout")
        rows = [x for x in _daily(tmp_path) if x["decision"] == "refused"]
        assert rows and rows[-1]["system"] == "preflight" and Path(rows[-1]["screen"]).is_file()

    def test_a_refused_update_enter_is_never_logged_answered(self, tmp_path, monkeypatch):
        from conveyor_engine import preflight
        from test_conveyor_preflight import MENU_SCREEN, FakeTransport
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True})
        t = FakeTransport([MENU_SCREEN, MENU_SCREEN])
        t.send_key = lambda h, k: {"ok": False, "error": "refused: the pane is showing …"}
        r = preflight._codex_preflight(t)
        assert r.state == "update_refused"
        assert not [x for x in _daily(tmp_path) if x["decision"].startswith("answered")]


class TestSightingsAndEvidence:
    def test_a_gate_read_that_failed_is_logged_with_ptyds_why(self, tmp_path, monkeypatch):
        from conveyor_engine import panes
        from observatory import ptyd_client
        ptyd_client._read_failure.why = "timed out after 5 s"
        panes._gate_view("g1", "", "claude", by="the boot gate")
        assert [(r["what"], r["decision"]) for r in _daily(tmp_path)] == [
            ("read-failed: timed out after 5 s", "waiting")]
        ptyd_client._read_failure.why = ""
        panes._gate_view("g1", "", "claude")             # read fine, blank: no failure line
        assert len(_daily(tmp_path)) == 1

    def test_a_clear_read_at_any_gate_closes_a_sighting_with_its_count(self, tmp_path):
        from conveyor_engine import panes
        for _ in range(3):
            panes._gate_view("g2", UNKNOWN_MENU, "claude")
        panes._gate_view("g2", READY, "antigravity")
        rows = _daily(tmp_path)
        assert [r["decision"] for r in rows] == ["waiting", "gone"] and rows[1]["count"] == 3

    def test_a_meaningful_number_is_a_new_sighting_a_clock_is_not(self, tmp_path):
        popup_log.record("n", what="unknown", decision="waiting", key="weekly limit 18% left 12:01")
        popup_log.record("n", what="unknown", decision="waiting", key="weekly limit 18% left 12:02")
        popup_log.record("n", what="unknown", decision="waiting", key="weekly limit 17% left 12:02")
        rows = _daily(tmp_path)
        # the clock change was the same sighting (counted); the percentage was a new one
        assert [r["decision"] for r in rows] == ["waiting", "gone", "waiting"]
        assert rows[1]["count"] == 2 and "17%" not in rows[0]["reason"] + rows[1]["reason"]

    def test_a_lazy_spawn_hold_carries_its_own_pane_and_capture(self, env_loop, tmp_path):
        """A pane spawned mid-run that met a pop-up at its boot is NOT in the driver: the hold
        carries its pane id and the capture it was refused on (audit rework #1)."""
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import _ctx
        from test_conveyor_loop import FakeSensor, ScriptDriver, _depart, _write_card
        _write_card(ts, "lzh")
        rid = "2026-11-28_0904"
        _depart(env_loop, "lzh", rid)
        h = panes.PaneHandle(role="AU", runtime="claude", session_id="au-lazy", cwd="/w")
        exc = panes.PopupRefused("AU", h, popups.detect(UNKNOWN_MENU, "claude"), "the boot gate",
                                 screen=UNKNOWN_MENU)
        eng = loop.ConveyorLoop(card=ts.read_card("lzh"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: runs.request_stop(rid, "test")
                                if hasattr(runs, "request_stop") else None)
        hold = eng._popup_hold(exc.line(), step="AU", exc=exc)
        assert hold.pane == "au-lazy" and hold.screen == UNKNOWN_MENU
        eng.abort_check = lambda: True
        eng._hold_for_operator(hold)
        row = [r for r in _daily(tmp_path) if r["decision"] == "held"][0]
        assert row["pane"] == "au-lazy" and Path(row["screen"]).read_text(encoding="utf-8") == UNKNOWN_MENU


class TestRedaction:
    def test_secrets_on_a_saved_screen_and_in_a_reason_are_redacted(self, tmp_path):
        """SAFETY (audit rework #1, medium): synthetic credential-shaped values only."""
        fake = {
            "env": "OPENAI_API_KEY=sk-proj-FAKEfakeFAKEfake0123456789",
            "json": '"anthropic_api_key": "sk-ant-FAKE-0123456789abcdefghij"',
            "bearer": "Authorization: Bearer FAKE.TOKEN.0123456789abcdef",
            "gh": "token ghp_FAKEfakeFAKEfakeFAKEfake0123456789",
            "aws": "AKIAFAKEFAKEFAKE0123",
            "url": "https://bot:FAKEPASSWORD123@example.invalid/repo.git",
            "query": "https://example.invalid/cb?code=FAKECODE123&state=x",
            "pem": "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEKEYDATAFAKEKEYDATA\n"
                   "-----END OPENSSH PRIVATE KEY-----",
        }
        screen = "\n".join(["Turn on the experimental memory sync?", *fake.values()])
        row = popup_log.record("sec", what="unknown", decision="refused", screen=screen,
                               reason="saw " + fake["env"] + " and " + fake["bearer"])
        saved = Path(row["screen"]).read_text(encoding="utf-8")
        raw = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "popup_log").rglob("*") if p.is_file())
        for secret in ("sk-proj-FAKEfake", "sk-ant-FAKE", "FAKE.TOKEN.0123", "ghp_FAKEfake",
                       "AKIAFAKEFAKEFAKE0123", "FAKEPASSWORD123", "FAKECODE123",
                       "FAKEKEYDATAFAKEKEYDATA"):
            assert secret not in saved and secret not in raw, secret
        assert "OPENAI_API_KEY=[redacted]" in saved and "Turn on the experimental memory sync?" \
            in saved
        assert "[redacted]" in row["reason"]


# ================================================================== audit rework #2
_DELIVERED = {"delivered": True, "state": "delivered", "why": "the message echoed above the box",
              "line": "DELIVERED", "proven": True}


class TestNeverTheSameMessageTwice:
    def test_a_body_with_zero_echo_is_typed_once_and_reported(self, agy_pane, monkeypatch):
        """The landed-check sees nothing (the pane eats the body): ONE body write, ONE Enter, and
        a NOT DELIVERED — never the old three writes of the same message."""
        from conveyor_engine import panes
        pane, handle = agy_pane(late_reader=False)
        real = pane.write

        def eat_text(data):              # the pane swallows typed text, takes keys
            pane.bytes.append(data)
            if data in (b"\x15", b"\r") or data.startswith(b"\x1b"):
                real(data)
                pane.bytes.pop()
        monkeypatch.setattr(pane, "write", eat_text)
        r = panes.LiveTransport().send(handle, "Your turn: carry on with the audit.", kind="turn")
        typed = [b for b in pane.bytes if b not in (b"\x15", b"\r")]
        assert typed == [b"Your turn: carry on with the audit."], typed
        assert pane.bytes.count(b"\r") == 1
        assert r["delivery"]["delivered"] is False

    def test_a_verified_but_quiet_turn_is_never_sent_again(self, env_loop, monkeypatch):
        """DELIVERED, then a silent agent: the 120 s net must NOT send the same prompt again."""
        import train_store as ts
        from conveyor_engine import loop
        from observatory import config
        from test_conveyor_loop import (FakeClock, FakeSensor, ScriptDriver, _ctx, _depart,
                                        _write_card)
        monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 5.0)
        monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 40.0)
        _write_card(ts, "quiet")
        rid = "2026-11-28_0905"
        _depart(env_loop, "quiet", rid)

        class _Quiet(ScriptDriver):
            def nudge(self, role, text):
                self.calls.append((role, text))
                return {"ok": True, "sent": True, "delivery": dict(_DELIVERED)}

        drv = _Quiet(rid, {})
        eng = loop.ConveyorLoop(card=ts.read_card("quiet"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), clock=FakeClock(step=1.0),
                                sleep=lambda *_: None)
        outcome, _ = eng._run_turn("CO")
        assert outcome == "timeout"
        assert len([c for c in drv.calls if c[0] == "CO"]) == 1, drv.calls

    def test_a_crew_engine_never_redelivers_a_verified_prompt_and_stops_on_not_delivered(self):
        import asyncio
        from crew.delivery import TurnDelivery

        class _Eng(TurnDelivery):
            def __init__(self, verdict):
                self.audits, self.verdict = [], verdict

                class _D:
                    async def nudge(_s, pane, text):
                        return {"ok": True, "sent": True, "delivery": verdict}
                self.drive = _D()
                self.clock = lambda: 0.0

            async def _is_done(self, pane, now):
                return True, "IDLE"

            async def sleep(self, _s):
                return None

            def _audit(self, text):
                self.audits.append(text)

        lost = {"delivered": False, "state": "still", "why": "text still in the box",
                "line": "NOT DELIVERED: text still in the box"}
        bad = asyncio.run(_Eng(lost)._nudge_when_settled("p", "Your turn"))
        assert bad["ok"] is False and bad["error"] == "NOT DELIVERED: text still in the box"
        good = asyncio.run(_Eng(_DELIVERED)._nudge_when_settled("p", "Your turn"))
        assert good["ok"] is True and good["delivery"]["delivered"]


class TestEvidenceIsTheCurrentSends:
    def test_the_loop_engine_judges_against_the_screen_before_its_word(self, monkeypatch):
        import sys
        import types
        from loop_engine import sender
        seen: dict = {}
        mod = types.ModuleType("observatory.actions")
        mod.send_to_pane_by_id = lambda pid, **kw: {"ok": True, "sent": True}
        mod.delivery_before = lambda pid: {"screen": "BEFORE", "runtime": "claude"}

        def confirm(pid, text, **kw):
            seen.update(kw)
            return dict(_DELIVERED)
        mod.confirm_delivery = confirm
        pkg = sys.modules.get("observatory") or types.ModuleType("observatory")
        monkeypatch.setitem(sys.modules, "observatory.actions", mod)
        monkeypatch.setattr(pkg, "actions", mod, raising=False)
        assert sender.send_word("p1", "continue", ["continue"])["ok"] is True
        assert seen["before"] == "BEFORE" and seen["runtime"] == "claude"

    def test_the_crew_driver_takes_no_other_draft_for_a_delivery(self, monkeypatch):
        """After its one Enter the box holds a DIFFERENT, non-empty text (no echo of the message):
        not DELIVERED, not submitted (audit rework #2 — it used to read as "the box emptied")."""
        import asyncio
        from crew import drive
        from test_crew_prompt_delivery import TURN_PROMPT, FakeComposer
        for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE", "_LANDED_POLL_S"):
            monkeypatch.setattr(drive, name, 0.0)
        monkeypatch.setattr(drive.actions, "_DELIVERY_POLL_S", 0.0)
        fc = FakeComposer(clear="all", render="box")
        raw = fc.send

        def _send(pid, **kw):
            if kw.get("key") == "enter":
                fc.buf = "someone else's note"          # the CLI ate it; another text sits there
                return {"ok": True}
            return raw(pid, **kw)
        monkeypatch.setattr(drive.actions, "send_to_pane_by_id", _send)
        monkeypatch.setattr(drive.holo_terminal, "capture", fc.capture)
        monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
        drive._pending.clear()
        r = asyncio.run(drive.brief("pane-x", TURN_PROMPT))
        assert r["submitted"] is False and r["delivery"]["delivered"] is False, r["delivery"]

    def test_a_refused_enter_after_the_body_landed_is_reported(self, agy_pane, monkeypatch,
                                                               tmp_path):
        from conveyor_engine import panes
        popup_log.install()
        pane, handle = agy_pane(late_reader=False)
        real = panes.actions.send_to_pane_by_id

        def refuse_enter(pid, **kw):
            if kw.get("key") == "enter":
                return {"ok": False, "sent": False, "popup_guard": "refused",
                        "popup": {"state": "unknown", "id": "", "screen": "X"},
                        "error": "refused: the pane is showing a pop-up — the pane shows: X",
                        "screen_text": pane.screen}
            return real(pid, **kw)
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", refuse_enter)
        r = panes.LiveTransport().send(handle, "Your turn: go.", kind="turn")
        assert r["ok"] is False and r["popup"]
        assert r["delivery"]["line"].startswith("NOT DELIVERED: text still in the box — its "
                                                "Enter was refused")
        rows = [x for x in _daily(tmp_path) if x["what"] == "delivery:turn"]
        assert rows and rows[0]["decision"].startswith("NOT DELIVERED: text still in the box")


class TestSetupNotDeliveredResumes:
    def _setup_exc(self, seat="CO", idx=0):
        from conveyor_engine import panes
        h = panes.PaneHandle(role=seat, runtime="claude", session_id=f"{seat}-p", cwd="/w")
        lost = {"delivered": False, "state": "still", "why": "text still in the box",
                "line": "NOT DELIVERED: text still in the box"}
        return h, panes.SetupNotDelivered(seat, h, "setup (/model opus)", step="/model opus",
                                          step_index=idx, delivery=lost)

    def test_the_initial_co_resumes_after_the_failed_setup_step_and_is_briefed(
            self, env_loop, monkeypatch):
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, operator_rules
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, "ndsetup")
        rid = "2026-11-28_0906"
        _depart(env_loop, "ndsetup", rid)
        h, exc = self._setup_exc()
        calls: list = []

        def fake_spawn(role, card, ctx, transport, briefing_for=None, **kw):
            calls.append((role, kw.get("handle"), kw.get("resume_after")))
            return kw.get("handle")
        monkeypatch.setattr(panes, "spawn_and_brief_role", fake_spawn)
        held: list = []
        drv = HoldDriver(rid, {"CO": [("done", "v1")]})
        sleep = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: ran it by hand"),
                           probe=lambda: held.append(runs.get_hold(rid)))
        eng = loop.ConveyorLoop(card=ts.read_card("ndsetup"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), sleep=sleep, transport=object(),
                                pane_handles={"CO": h}, initial_hold=exc)
        eng._wait_aboard()
        assert held and held[0]["source"] == "not_delivered"
        assert held[0]["question"].startswith("the train's setup step `/model opus` is still in "
                                              "the CO box")
        assert "the run goes on with the REST of the setup" in held[0]["question"]
        assert calls == [("CO", h, 0)], "the CO must be set up from the NEXT step, then briefed"
        assert eng.pane_handles["CO"] is h

    def test_a_lazy_seat_is_kept_for_the_ruling_not_adopted(self, env_loop, monkeypatch):
        import train_store as ts
        from conveyor_engine import loop, panes
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "ndlazy")
        rid = "2026-11-28_0907"
        _depart(env_loop, "ndlazy", rid)
        h, exc = self._setup_exc("AU", idx=1)
        calls: list = []

        def fake_spawn(role, card, ctx, transport, briefing_for=None, **kw):
            calls.append((role, kw.get("handle"), kw.get("resume_after")))
            if len(calls) == 1:
                raise exc
            return kw.get("handle")
        monkeypatch.setattr(panes, "spawn_and_brief_role", fake_spawn)
        eng = loop.ConveyorLoop(card=ts.read_card("ndlazy"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: None, transport=object())
        with pytest.raises(panes.SetupNotDelivered):
            eng._spawn_role("AU")
        assert "AU" not in eng.pane_handles, "a pane stopped at setup is not a briefed seat"
        assert eng._spawn_role("AU") is True
        assert calls == [("AU", None, None), ("AU", h, 1)]

    def test_a_picker_stall_with_its_own_command_in_the_box_takes_the_delivery_hold(
            self, env_loop):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "ndpick")
        rid = "2026-11-28_0908"
        _depart(env_loop, "ndpick", rid)
        _h, exc = self._setup_exc()
        eng = loop.ConveyorLoop(card=ts.read_card("ndpick"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: None)
        hold = eng._popup_hold(exc.line(), step="CO", exc=exc)
        assert hold.source == "not_delivered" and hold.what == "delivery:setup"

    @pytest.mark.parametrize("state, why, says, never", [
        ("still", "text still in the box", "press Enter in that pane", "answer it by hand"),
        ("popup", "pop-up: a pop-up the suite does not recognise", "answer it by hand",
         "press Enter"),
        ("unread", "screen read failed: timeout after 5 s", "could not be read", "press Enter"),
        ("unknown", "no input box found", "no input box was found", "press Enter"),
        ("unknown", "the input box emptied, but nothing shows the message was taken",
         "showed no sign it took the message", "press Enter"),
    ])
    def test_the_remedy_follows_the_evidence(self, state, why, says, never):
        from conveyor_engine import panes
        text = panes.not_delivered_remedy("slug", "coder", {"state": state, "why": why},
                                          kind="turn")
        assert says in text and never not in text, text


class TestRedactionEverywhere:
    @pytest.mark.parametrize("raw, gone", [
        ('DB_PASSWORD="two words here"', "words here"),
        ("db_password: 'quoted with spaces'", "with spaces"),
        ("PIN=12", "=12"),
        ("token=abc", "abc"),
        ("export API_KEY=FAKEFAKEFAKE12345678901234567890FAKEFAKE\nCONTINUEDFAKE0123456789",
         "CONTINUEDFAKE0123456789"),
        ("HOME=/home/fake\nSOME_VALUE=plain-but-environment", "plain-but-environment"),
    ])
    def test_quoted_short_wrapped_and_environment_values(self, raw, gone):
        from common.redact import redact
        assert gone not in redact(raw), redact(raw)

    def test_every_persisted_field_and_the_funnels_diagnostics(self, tmp_path, caplog):
        from observatory import actions
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        popup_log.bind("rp", system="train", run_id="r token=FAKEFAKE1", role="CO")
        row = popup_log.record("rp", what="read-failed: AUTH=FAKE9", decision="NOT DELIVERED: "
                               "PASSWORD=FAKE8", reason="SECRET_X='FAKE7 FAKE6'",
                               screen="FOO=FAKE5", save=True)
        blob = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "popup_log").rglob("*") if p.is_file())
        for s in ("FAKEFAKE1", "FAKE9", "FAKE8", "FAKE7", "FAKE6", "FAKE5"):
            assert s not in blob, s
        assert row["what"].startswith("read-failed: AUTH=")
        actions.report_delivery("rp", "Your turn — API_TOKEN=FAKEPROMPT4", state="unknown",
                                why="no input box found", kind="turn")
        actions._note_machine_write("rp", b"secret=FAKETYPED3", b"secret=FAKETYPED3",
                                    screen=READY)
        actions.forget_machine_typing("rp", why="a person typed", by="test")
        logged = " ".join(caplog.messages)
        assert "FAKEPROMPT4" not in logged and "FAKETYPED3" not in logged


# ================================================================== audit rework #3
class TestDeliveredMeansThisMessageTaken:
    def _v(self, screen, text, before=READY, runtime=""):
        return popups.delivery_verdict(screen, text, runtime, before=before)

    def test_an_assistant_sentence_holding_the_word_is_no_echo(self):
        said = _screen("", top=TOP + ["● I will continue with the tests now."])
        assert self._v(said, "continue")[0] == "unknown"
        echoed = _screen("", top=TOP + ["> continue"])
        assert self._v(echoed, "continue")[0] == "delivered"

    def test_another_prompt_with_the_same_ending_is_no_echo(self):
        ending = "then log your result with the run's own bin and stop there."
        other = _screen("", top=TOP + [f"> A DIFFERENT turn: {ending}"])
        assert self._v(other, f"Your turn on the card: {ending}")[0] == "unknown"

    def test_a_busy_line_counts_only_in_the_status_area_and_only_when_new(self):
        far = _screen("", top=["✻ Working… (esc to interrupt)"] + TOP)          # transcript
        assert self._v(far, "go on")[0] == "unknown"
        near = _screen("", top=TOP + ["✻ Working… (3s · esc to interrupt)"])     # by the box
        assert self._v(near, "go on") == ("delivered", "a turn started")
        assert self._v(near, "go on", before=near)[0] == "unknown"              # not new

    def test_a_popup_is_seen_before_any_busy_line(self):
        menu_busy = UNKNOWN_MENU + "\n  esc to interrupt"
        assert self._v(menu_busy, "go on", before="idle")[0] == "popup"

    def test_a_codex_model_whose_picker_never_opened_is_not_delivered(self):
        """Bytes written is not acceptance: `/model` typed and entered, no echo, no picker."""
        from conveyor_engine import panes
        h = panes.PaneHandle(role="AU", runtime="codex", session_id="cxp", cwd="/w")
        res = {"ok": False, "sent": True, "stage": "open", "accepted": False,
               "error": "/model was submitted, but its picker never opened"}
        out = panes.LiveTransport()._picker_delivered(h, "/model gpt-6", res)
        assert out["delivery"]["delivered"] is False
        assert out["delivery"]["line"].startswith("NOT DELIVERED: no sign the command was taken")
        opened = {"ok": False, "sent": True, "stage": "model", "error": "not in picker"}
        assert panes.LiveTransport()._picker_delivered(h, "/model x", opened)["delivery"][
            "delivered"] is True


class TestTheHoldKeepsItsEvidence:
    def test_a_not_delivered_beats_the_refusal_of_its_enter(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "ndfirst")
        rid = "2026-11-28_0910"
        _depart(env_loop, "ndfirst", rid)

        class _D(ScriptDriver):
            def nudge(self, role, text):
                return {"ok": False, "sent": False, "stalled": True, "typed": True,
                        "popup": {"state": "unknown", "id": "", "screen": "X"},
                        "error": "refused: the pane is showing a pop-up",
                        "delivery": {"delivered": False, "state": "still",
                                     "why": "text still in the box — its Enter was refused",
                                     "line": "NOT DELIVERED: text still in the box"}}

        eng = loop.ConveyorLoop(card=ts.read_card("ndfirst"), ctx=_ctx(env_loop, rid),
                                driver=_D(rid, {}), sensor=FakeSensor(), sleep=lambda *_a: None)
        outcome, text = eng._run_turn("CO")
        assert outcome == "not_delivered", (outcome, text)
        hold = eng._not_delivered_hold(text, step="CO")
        assert hold.source == "not_delivered" and "press Enter in that pane" in hold.question
        assert "emptied" not in hold.question, "the remedy contradicts the evidence"

    @pytest.mark.parametrize("state, why, says", [
        ("popup", "pop-up: a pop-up the suite does not recognise", "answer it by hand"),
        ("lost", "the message never showed in the input box, and nothing shows it was taken",
         "type it by hand"),
    ])
    def test_the_hold_question_follows_the_evidence(self, env_loop, state, why, says):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, f"ndev{state}")
        rid = f"2026-11-28_09{11 if state == 'popup' else 12}"
        _depart(env_loop, f"ndev{state}", rid)
        lost = {"delivered": False, "state": state, "why": why, "line": f"NOT DELIVERED: {why}"}
        eng = loop.ConveyorLoop(card=ts.read_card(f"ndev{state}"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: None)
        outcome, text = eng._send_stopped("CO", {"ok": True, "delivery": lost}, "turn message")
        hold = eng._not_delivered_hold(text, step="CO")
        assert says in hold.question and "press Enter" not in hold.question, hold.question

    @pytest.mark.parametrize("n, state, why", [
        (21, "unread", "screen read failed: timeout after 5 s"),
        (22, "unknown", "no input box found"),
        (23, "unknown", "the input box holds other text, and nothing shows the message was taken"),
    ])
    def test_a_sent_message_with_no_sign_either_way_does_not_stop_the_turn(self, env_loop, n,
                                                                           state, why):
        """Owner, 2026-11-28: the engine sends and presses Enter; only a recognised pop-up, the
        text still in the box, or a message never seen in it stops the step."""
        import train_store as ts
        from conveyor_engine import loop, panes
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        slug = f"ndgo{n}"
        _write_card(ts, slug)
        rid = f"2026-11-28_08{n}"
        _depart(env_loop, slug, rid)
        lost = {"delivered": False, "state": state, "why": why, "line": f"NOT DELIVERED: {why}"}
        eng = loop.ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: None)
        assert eng._send_stopped("CO", {"ok": True, "delivery": lost}, "turn message") is None
        assert panes.undelivered({"ok": True, "delivery": lost}) is None
        assert panes.undelivered({"ok": False, "delivery": lost}) is not None, \
            "a send that did not go in still stops"

    def test_the_train_card_never_says_press_enter_for_every_hold(self):
        js = (Path(__file__).resolve().parent.parent / "static" / "train" / "card.js").read_text(encoding="utf-8")
        line = [ln for ln in js.splitlines() if "notDelivered ?" in ln][0]
        assert "press Enter" not in line and "the hold says" in line

    def test_research_prompts_typed_but_not_delivered_are_never_retried(self):
        from crew import engine_r
        typed = {"ok": False, "sent": True, "delivery": {"delivered": False}}
        occupied = {"ok": False, "sent": False, "error": "composer still holds a prompt"}
        assert engine_r._typed(typed) is True and engine_r._typed(occupied) is False


class TestTheSetupCheckpointHolds:
    def _exc(self, idx):
        from conveyor_engine import panes
        h = panes.PaneHandle(role="AU", runtime="claude", session_id="AU-p", cwd="/w")
        lost = {"delivered": False, "state": "still", "why": "text still in the box",
                "line": "NOT DELIVERED: text still in the box"}
        return h, panes.SetupNotDelivered("AU", h, "setup (x)", step="x", step_index=idx,
                                          delivery=lost)

    def _engine(self, env_loop, slug, rid, **kw):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        if not ts.read_card(slug):
            _write_card(ts, slug)
            _depart(env_loop, slug, rid)
        return loop.ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env_loop, rid),
                                 driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                 sleep=lambda *_a: None, transport=object(), **kw)

    def test_successive_holds_keep_and_advance_the_checkpoint(self, env_loop, monkeypatch):
        from conveyor_engine import panes, runs
        h, first = self._exc(0)
        _h, later = self._exc(1)
        boot = panes.PopupRefused("AU", h, popups.detect(UNKNOWN_MENU, "claude"), "the boot gate")
        script = [first, boot, later, None]
        calls: list = []

        def fake_spawn(role, card, ctx, transport, briefing_for=None, **kw):
            calls.append((kw.get("handle"), kw.get("resume_after")))
            step = script.pop(0)
            if step is not None:
                raise step
            return kw.get("handle")
        monkeypatch.setattr(panes, "spawn_and_brief_role", fake_spawn)
        rid = "2026-11-28_0913"
        eng = self._engine(env_loop, "ckpt", rid)
        for _ in range(3):
            with pytest.raises(panes.PopupRefused):
                eng._spawn_role("AU")
            if calls[-1][1] is None:
                assert runs.get_setup_checkpoints(rid) == {"AU": {"pane": "AU-p", "after": 0}}
        assert eng._spawn_role("AU") is True
        assert calls == [(None, None), (h, 0), (h, 0), (h, 1)], calls
        assert runs.get_setup_checkpoints(rid) == {}, "a briefed pane keeps no checkpoint"

    def test_a_resumed_run_sets_the_pane_up_from_its_checkpoint(self, env_loop, monkeypatch):
        """A NEW driver (``trainctl resume``) re-attaches the live pane: it is NOT taken for
        briefed — its setup goes on after the recorded step, then its briefing."""
        from conveyor_engine import panes, runs
        h, _exc = self._exc(2)
        rid = "2026-11-28_0914"
        self._engine(env_loop, "ckres", rid)          # departs the run
        runs.set_setup_checkpoints(rid, {"AU": {"pane": "AU-p", "after": 2}})
        calls: list = []
        monkeypatch.setattr(panes, "spawn_and_brief_role",
                            lambda role, card, ctx, transport, briefing_for=None, **kw:
                            calls.append((kw.get("handle"), kw.get("resume_after")))
                            or kw.get("handle"))
        eng = self._engine(env_loop, "ckres", rid, pane_handles={"AU": h})
        assert "AU" not in eng.pane_handles, "a pane stopped mid-setup was taken for briefed"
        assert eng._spawn_role("AU") is True
        assert calls == [(h, 2)]
        assert runs.get_setup_checkpoints(rid) == {}


class TestRedactionShapesRound3:
    @pytest.mark.parametrize("raw, gone", [
        ("aws_secret_access_key=FAKElowercase123", "FAKElowercase123"),
        ("my_db_url=postgres://fake", "postgres://fake"),
        ("setenv API_KEY FAKEcshvalue99", "FAKEcshvalue99"),
        ("Authorization: Bearer FAKEonlyletters", "FAKEonlyletters"),
        ('the config has password="ab\\"FAKE quoted" and more', "FAKE quoted"),
    ])
    def test_the_shapes_the_audit_found(self, raw, gone):
        from common.redact import redact
        assert gone not in redact(raw), redact(raw)

    def test_report_delivery_writes_no_raw_reason_anywhere(self, tmp_path, caplog):
        from observatory import actions
        popup_log.install()
        caplog.set_level(logging.INFO, logger="agent_observatory.actions")
        actions.report_delivery("rd", "Your turn", state="unknown",
                                why="no input box found; PASSWORD=FAKEWHY42", kind="turn")
        assert "FAKEWHY42" not in " ".join(caplog.messages)
        blob = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "popup_log").rglob("*") if p.is_file())
        assert "FAKEWHY42" not in blob


# ================================================================== audit rework #4
_CLAUDE_300 = (Path(__file__).resolve().parent / "fixtures" / "screens" / "composer"
               / "claude_composer_300rows_after_model_command.txt").read_text(encoding="utf-8")


class TestCrewDeckJudgesTheWholeGrid:
    def test_the_real_300_row_claude_grid_is_delivered_through_the_crew_deck(self, monkeypatch):
        """claude echoes `/model opus` at row 7 while its composer sits at row ~298: the verdict
        must read the WHOLE grid (the composer reads keep their 44-row geometry)."""
        import asyncio
        from crew import drive
        from observatory import pane_composer
        rows = _CLAUDE_300.splitlines()
        echo_at = next(i for i, ln in enumerate(rows) if ln.startswith("❯ /model opus"))
        box_at = max(i for i, ln in enumerate(rows) if ln.rstrip() == "❯")
        before = list(rows)
        before[echo_at] = before[echo_at + 1] = ""           # not echoed yet
        state = {"screen": before, "typed": ""}
        reads: list = []

        def grid():
            g = list(state["screen"])
            g[box_at] = "❯ " + state["typed"] if state["typed"] else "❯"
            return g

        def capture(_pid, lines=None, scrollback=None):
            reads.append(lines)
            g = grid()
            if lines is None:                 # spelled the way holo_terminal.capture spells it
                return "\n".join(g)
            n = int(lines)
            return "\n".join(g[-n:])

        def send(_pid, **kw):
            if kw.get("key") == "ctrl-u":
                state["typed"] = ""
            elif kw.get("key") == "enter":
                state["typed"], state["screen"] = "", rows           # taken: the real grid
            elif kw.get("text"):
                state["typed"] += kw["text"]
            return {"ok": True, "sent": True}
        for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE", "_LANDED_POLL_S"):
            monkeypatch.setattr(drive, name, 0.0)
        monkeypatch.setattr(drive.actions, "_DELIVERY_POLL_S", 0.0)
        monkeypatch.setattr(drive.actions, "send_to_pane_by_id", send)
        monkeypatch.setattr(drive.holo_terminal, "capture", capture)
        monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [
            {"pane_id": "cl", "label": "claude", "command": "claude", "pane_height": 300}])
        drive._pending.clear()
        r = asyncio.run(drive.brief("cl", "/model opus"))
        assert r["ok"] is True and r["delivery"]["line"] == "DELIVERED", r["delivery"]
        assert None in reads, "the verdict read the whole grid"
        assert {n for n in reads if n is not None} == {pane_composer.TAIL_LINES}

    def test_an_assistant_line_that_mentions_esc_is_no_busy_row(self):
        said = _screen("", top=TOP + ["Press Esc to interrupt the test if it hangs, then rerun."])
        assert popups.delivery_verdict(said, "go on", before=READY)[0] == "unknown"
        busy = _screen("", top=TOP + ["✻ Thinking… (3s · esc to interrupt)"])
        assert popups.delivery_verdict(busy, "go on", before=READY)[0] == "delivered"
        for row in ("Press Esc to interrupt the test now", "● Press Esc to interrupt (slow)",
                    "│ (Use Enter to select, Esc to cancel) │"):
            assert not popups.activity_row(row), row


class TestAdjudicationHolds:
    def test_a_not_delivered_adjudication_prompt_holds_and_resumes_the_wait(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card
        _write_card(ts, "adjnd")
        rid = "2026-11-28_0920"
        _depart(env_loop, "adjnd", rid)
        ruling = "the spec answers it: stdlib only"
        still = {"delivered": False, "state": "still", "why": "text still in the box",
                 "line": "NOT DELIVERED: text still in the box"}

        class _Drv(HoldDriver):
            lost = False

            def nudge(self, role, text):
                if role == "SU" and "blocker-overruled" in text and not _Drv.lost:
                    _Drv.lost = True
                    self.calls.append((role, text))
                    return {"ok": True, "sent": True, "delivery": dict(still)}
                return super().nudge(role, text)

        drv = _Drv(rid, {"CO": [("blocker", "needs sudo"), ("done", "resumed per ruling")],
                         "AU": [("verdict", "PASS")],
                         "SU": [("adjudicate", "OVERRULED", ruling), ("verdict", "PASS", "ok")]})
        held: list = []

        def operator():                       # presses Enter in the SU pane, then rules
            drv._respond("SU")
            operator_rules(rid, "OPERATOR RULING: submitted the adjudication prompt by hand")
        sleep = OperatorAt(rid, operator, probe=lambda: held.append(runs.get_hold(rid)))
        status = _engine(env_loop, "adjnd", rid, drv, sleep=sleep).run()
        assert status == loop.SHIPPED, status
        assert held and held[0]["source"] == "not_delivered" and held[0]["to"] == "SU"
        assert "adjudication prompt" in held[0]["question"]
        assert "needs sudo" in held[0]["question"], "the pending blocker is named"
        adj_prompts = [t for r, t in drv.calls if r == "SU" and "blocker-overruled" in t
                       and "Adjudicate now" not in t]
        assert len(adj_prompts) == 1, "the typed adjudication prompt was sent again"

    def test_the_follow_up_nudge_and_the_lazy_judge_take_the_same_holds(self, env_loop,
                                                                        monkeypatch):
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "adjlazy")
        rid = "2026-11-28_0921"
        _depart(env_loop, "adjlazy", rid)
        blocker = {"index": 3, "text": "cannot reach the registry"}
        still = {"delivered": False, "state": "still", "why": "text still in the box",
                 "line": "NOT DELIVERED: text still in the box"}

        class _NoSU(ScriptDriver):
            def pane_exists(self, role):
                return role != "SU"

        eng = loop.ConveyorLoop(card=ts.read_card("adjlazy"), ctx=_ctx(env_loop, rid),
                                driver=_NoSU(rid, {}), sensor=FakeSensor(), sleep=lambda *_a: None,
                                transport=object())
        hold = eng._adjudication_stopped({"ok": True, "sent": True, "delivery": dict(still)},
                                         blocker, "message", prompted=True)
        # the hold's ruling floor is the log NOW — never the blocker's index (rework #5)
        from conveyor_engine import sensing
        assert hold.source == "not_delivered"
        assert hold.grant == sensing.newest_entry_index(runs.log_path(rid)) != 3
        assert eng._pending_adjudication == {"blocker": blocker, "prompted": True, "nudged": True}
        assert runs.get_pending_adjudication(rid) == eng._pending_adjudication
        eng._pending_adjudication = None
        h = panes.PaneHandle(role="SU", runtime="claude", session_id="SU-p", cwd="/w")
        exc = panes.SetupNotDelivered("SU", h, "setup (/model x)", step="/model x", step_index=0,
                                      delivery=still)
        monkeypatch.setattr(panes, "spawn_and_brief_role",
                            lambda *a, **k: (_ for _ in ()).throw(exc))
        hold = eng._adjudicate_blocker(blocker)
        assert isinstance(hold, loop.OperatorHold) and hold.source == "not_delivered"
        assert eng._unbriefed["SU"] is h and eng._resume_after["SU"] == 0
        assert eng._pending_adjudication == {"blocker": blocker, "prompted": False,
                                             "nudged": False}
        assert runs.get_setup_checkpoints(rid) == {"SU": {"pane": "SU-p", "after": 0}}


class TestSetupProgressIsTheCheckpoint:
    def _rig(self, env_loop, monkeypatch, slug, rid, *, brief_ok):
        import train_store as ts
        from conveyor_engine import loop, panes
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        if not ts.read_card(slug):
            _write_card(ts, slug)
            _depart(env_loop, slug, rid)
        card = ts.read_card(slug)
        card["loadout"]["AU"] = {"agent": "claude", "model": "opus", "effort": "high"}
        monkeypatch.setattr(panes, "resolve_setup_lines",
                            lambda entry, cfg=None: ["/model opus", "/effort high"])
        sent: list = []

        class _T:
            def wait_ready(self, h, **_k):
                return True

            def popup_blocked(self, h):
                return None

            def send(self, h, text, *, kind="brief", effort=None):
                sent.append(text)
                if kind == "brief" and not brief_ok["ok"]:
                    v = popups.detect(UNKNOWN_MENU, "claude")
                    return {"ok": False, "sent": False, "popup": v.as_dict(), "popup_view": v,
                            "error": "refused: a pop-up"}
                return {"ok": True, "sent": True, "delivery": dict(_DELIVERED)}
        return card, _T(), sent

    def test_a_popup_at_the_briefing_after_progress_never_retypes_an_accepted_step(
            self, env_loop, monkeypatch):
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx
        rid = "2026-11-28_0922"
        brief_ok = {"ok": False}
        card, tr, sent = self._rig(env_loop, monkeypatch, "ckprog", rid, brief_ok=brief_ok)
        h = panes.PaneHandle(role="AU", runtime="claude", session_id="AU-p", cwd="/w")
        eng = loop.ConveyorLoop(card=card, ctx=_ctx(env_loop, rid), driver=ScriptDriver(rid, {}),
                                sensor=FakeSensor(), sleep=lambda *_a: None, transport=tr)
        eng._unbriefed["AU"], eng._resume_after["AU"] = h, 0    # step 0 resolved by a ruling
        with pytest.raises(panes.PopupRefused):
            eng._spawn_role("AU")
        # step 1 (/effort) taken, then the briefing refused by an ordinary pop-up
        assert len(sent) == 2 and sent[0] == "/effort high" and not sent[1].startswith("/"), sent
        assert runs.get_setup_checkpoints(rid) == {"AU": {"pane": "AU-p", "after": 1}}
        sent.clear()
        brief_ok["ok"] = True
        assert eng._spawn_role("AU") is True
        assert len(sent) == 1 and not sent[0].startswith("/"), sent   # ONLY the briefing
        assert runs.get_setup_checkpoints(rid) == {}

    def test_the_restored_driver_resumes_after_the_last_accepted_step(self, env_loop,
                                                                     monkeypatch):
        from conveyor_engine import loop, panes, runs
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx
        rid = "2026-11-28_0923"
        card, tr, sent = self._rig(env_loop, monkeypatch, "ckrest", rid, brief_ok={"ok": True})
        runs.set_setup_checkpoints(rid, {"AU": {"pane": "AU-p", "after": 1}})
        h = panes.PaneHandle(role="AU", runtime="claude", session_id="AU-p", cwd="/w")
        eng = loop.ConveyorLoop(card=card, ctx=_ctx(env_loop, rid), driver=ScriptDriver(rid, {}),
                                sensor=FakeSensor(), sleep=lambda *_a: None, transport=tr,
                                pane_handles={"AU": h})
        assert eng._spawn_role("AU") is True
        assert len(sent) == 1 and not sent[0].startswith("/"), sent


class TestRefusalSinksAreRedacted:
    def test_the_departure_refusal_writes_no_secret_to_the_log_or_the_panel(self, env_loop,
                                                                            monkeypatch,
                                                                            tmp_path):
        from conveyor_engine import departure, panel_error_antigravity as panel_error, panes, runs
        from conveyor_engine import workspace
        from test_conveyor_loop import _depart, _write_card
        import train_store as ts
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        _write_card(ts, "refsec")
        rid = "2026-11-28_0924"
        _depart(env_loop, "refsec", rid)
        monkeypatch.setattr(workspace, "teardown", lambda plan, **kw: {})
        screen = "\n".join(["DB_PASSWORD=FAKEPW123secret", "export API_TOKEN=FAKETOK456",
                            UNKNOWN_MENU])
        view = popups.detect(screen, "claude")
        assert "FAKEPW123" not in view.excerpt and "FAKETOK456" not in view.excerpt
        h = panes.PaneHandle(role="CO", runtime="claude", session_id="co-s", cwd="/w")

        class _T:
            def close(self, _h):
                return {"ok": True}
        said: list = []
        departure._refuse_on_popup(panes.PopupRefused("CO", h, view, "the boot gate"),
                                   run_id=rid, plan=None, lane=1, transport=_T(),
                                   say=said.append)
        logged = runs.log_path(rid).read_text(encoding="utf-8")
        panel = str((panel_error.read() or {}).get("detail") or "")
        for blob in (logged, panel, " ".join(said)):
            assert "FAKEPW123" not in blob and "FAKETOK456" not in blob
        assert "DEPARTURE REFUSED" in logged and "Turn on the experimental memory sync?" in panel


# ================================================================== audit rework #5
class TestPendingAdjudicationRework5:
    def test_one_ruling_releases_one_hold_and_the_follow_up_is_never_issued_twice(self,
                                                                                env_loop):
        """The follow-up nudge NOT DELIVERED -> hold 1. The operator submits it by hand and rules.
        The adjudication resumes while the judge is still thinking: the SAME earlier SU entry never
        makes the follow-up go out again. The judge then answers with blocker-hold, and its HOLD
        (rulings counted from the blocker entry) is NOT released by the ruling that hold 1 already
        consumed — only a NEW one releases it."""
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card
        _write_card(ts, "adj5a")
        rid = "2026-11-28_0930"
        _depart(env_loop, "adj5a", rid)
        still = {"delivered": False, "state": "still", "why": "text still in the box",
                 "line": "NOT DELIVERED: text still in the box"}

        class _Drv(HoldDriver):
            def nudge(self, role, text):
                if role == "SU" and text.startswith("Adjudicate now"):
                    self.calls.append((role, text))
                    return {"ok": True, "sent": True, "delivery": dict(still)}
                return super().nudge(role, text)

        drv = _Drv(rid, {"CO": [("blocker", "needs a decision on the vendored lib"),
                                ("done", "went with the operator's call")],
                         "AU": [("verdict", "PASS")],
                         "SU": [("log", "reading the blocker first"),
                                ("hold", "CO", "keep or drop the vendored lib?"),
                                ("verdict", "PASS", "ok")]})
        seen: list = []
        state = {"polls": 0, "after1": 0, "total": 0}

        def sleep(*_a):
            state["total"] += 1
            if state["total"] > 400:
                raise RuntimeError(f"runaway: {seen}")
            hold = runs.get_hold(rid) if runs.is_held(rid) else None
            if not hold:
                if len(seen) == 1:              # hold 1 released: the judge answers LATER, so the
                    state["after1"] += 1        # resumed wait sees only its earlier entry first
                    if state["after1"] == 4:
                        drv._respond("SU")      # ... then the judge's blocker-hold
                return
            key = (hold["source"], hold["since"])
            if not seen or seen[-1][0] != key:
                seen.append([key, 0, dict(runs.get_pending_adjudication(rid))])
                state["polls"] = 0
            seen[-1][1] += 1
            state["polls"] += 1
            if len(seen) == 1 and state["polls"] == 2:       # hold 1: Enter by hand, then rule
                operator_rules(rid, "OPERATOR RULING: I pressed Enter in the SU pane")
            if len(seen) == 2 and state["polls"] == 5:       # hold 2: a NEW ruling
                operator_rules(rid, "OPERATOR RULING: drop the vendored lib")
        status = _engine(env_loop, "adj5a", rid, drv, sleep=sleep).run()
        assert status == loop.SHIPPED, status
        assert [k[0] for k, _n, _p in seen] == ["not_delivered", "adjudication"], seen
        assert seen[0][2]["nudged"] is True and seen[0][2]["prompted"] is True
        assert seen[1][1] >= 5, "the judge's HOLD waited for a NEW ruling"
        su = [t for r, t in drv.calls if r == "SU"]
        assert sum(t.startswith("Adjudicate now") for t in su) == 1, "follow-up typed twice"
        assert sum("blocker-overruled" in t and not t.startswith("Adjudicate now")
                   for t in su) == 1, "the adjudication prompt typed twice"
        co = [t for r, t in drv.calls if r == "CO"]
        assert "drop the vendored lib" in co[-1]
        assert runs.get_pending_adjudication(rid) == {}

    def test_a_resumed_driver_goes_back_to_the_pending_adjudication(self, env_loop):
        """The driver stopped while the judge's (typed) adjudication was pending: a new driver
        (``trainctl resume``) restores it — no ordinary SU turn, nothing retyped — and the
        judge's ruling decides, exactly as if the run had never stopped."""
        import subprocess
        import train_store as ts
        from conveyor_engine import loop, runs, sensing
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "adj5b")
        rid = "2026-11-28_0931"
        _depart(env_loop, "adj5b", rid)
        d = runs.run_dir(rid)
        subprocess.run([str(d / "bin" / "coder"), "blocker", "the schema is ambiguous"],
                       check=True)
        idx = sensing.newest_entry_index(runs.log_path(rid))
        runs.set_pending_adjudication(rid, {"blocker": {"index": idx,
                                                        "text": "BLOCKER: the schema is ambiguous"},
                                            "prompted": True, "nudged": False})
        ruling = "the card's schema section answers it: use v2"
        drv = ScriptDriver(rid, {"SU": [("adjudicate", "OVERRULED", ruling),
                                        ("verdict", "PASS", "ok")],
                                 "CO": [("done", "used v2")], "AU": [("verdict", "PASS")]})
        polls = {"n": 0}

        def sleep(*_a):                     # the judge rules on its own, a few polls later
            polls["n"] += 1
            if polls["n"] == 3:
                drv._respond("SU")
        eng = loop.ConveyorLoop(card=ts.read_card("adj5b"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), sleep=sleep)
        status = eng.resume("SU", "RESUMED by the operator — re-check", None)
        assert status == loop.SHIPPED, status
        assert drv.calls[0][0] == "CO", "the first move after the resume was not the adjudication"
        assert f"ADJUDICATION: OVERRULED — {ruling}" in drv.calls[0][1]
        assert not any("blocker-overruled" in t for r, t in drv.calls if r == "SU")
        assert "resumes first" in runs.log_path(rid).read_text(encoding="utf-8")
        assert runs.get_pending_adjudication(rid) == {}

    def test_a_delivered_adjudication_prompt_is_persisted_as_pending(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "adj5c")
        rid = "2026-11-28_0932"
        _depart(env_loop, "adj5c", rid)
        seen: list = []
        from conveyor_engine import sensing
        drv = ScriptDriver(rid, {})                  # the judge never rules
        blocker = {"index": sensing.newest_entry_index(runs.log_path(rid)), "text": "BLOCKER: x"}
        want = {"blocker": blocker, "prompted": True, "nudged": False}

        def sleep(*_a):                              # a driver that dies while the judge thinks
            seen.append(runs.get_pending_adjudication(rid))
            if seen[-1] == want:
                eng.abort_check = lambda: True
        eng = loop.ConveyorLoop(card=ts.read_card("adj5c"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), sleep=sleep)
        assert eng._adjudicate_blocker(blocker) is None              # the STOP ended it
        assert want in seen, seen
        assert [r for r, _t in drv.calls] == ["SU"]  # the prompt, once


    def test_a_new_judge_pane_gets_the_prompt_even_if_an_old_one_was_typed(self, env_loop):
        """A resumed run whose SU pane is gone: the re-spawned judge never saw the earlier pane's
        prompt — it is typed to the new pane (a pending ``prompted`` is no excuse)."""
        import train_store as ts
        from conveyor_engine import loop, panes, runs, sensing
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "adj5d")
        rid = "2026-11-28_0934"
        _depart(env_loop, "adj5d", rid)
        ruling = "use the v2 schema"

        class _GoneSU(ScriptDriver):
            spawned = False

            def pane_exists(self, role):
                return role != "SU" or _GoneSU.spawned
        drv = _GoneSU(rid, {"SU": [("adjudicate", "OVERRULED", ruling)]})
        eng = loop.ConveyorLoop(card=ts.read_card("adj5d"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), sleep=lambda *_a: None, transport=object())
        h = panes.PaneHandle(role="SU", runtime="claude", session_id="SU-new", cwd="/w")

        def spawn(seat, _fn):
            _GoneSU.spawned = True
            return h
        eng._spawn_and_brief = spawn
        eng._wait_role_aboard = lambda _role: True
        idx = sensing.newest_entry_index(runs.log_path(rid))
        nxt = eng._settle_blocker(pending={"blocker": {"index": idx, "text": "BLOCKER: schema"},
                                           "prompted": True, "nudged": True})
        assert nxt == loop.ORDER.index("CO")
        su = [t for r, t in drv.calls if r == "SU"]
        assert len(su) == 1 and "blocker-overruled" in su[0], "the new judge got no prompt"
        assert runs.get_pending_adjudication(rid) == {}

    def test_a_stop_mid_adjudication_keeps_it_pending_for_the_resume(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs, sensing
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "adj5e")
        rid = "2026-11-28_0935"
        _depart(env_loop, "adj5e", rid)
        blocker = {"index": sensing.newest_entry_index(runs.log_path(rid)), "text": "BLOCKER: y"}
        stop = {"on": False}

        def sleep(*_a):
            if runs.get_pending_adjudication(rid):
                stop["on"] = True                    # the operator presses ⏹ STOP
        eng = loop.ConveyorLoop(card=ts.read_card("adj5e"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(), sleep=sleep,
                                abort_check=lambda: stop["on"])
        assert eng._settle_blocker(blocker) is None
        assert runs.get_pending_adjudication(rid) == {"blocker": blocker, "prompted": True,
                                                      "nudged": False}


class TestRedactionKeepsTheRowsRework5:
    WRAPPED = ["API_TOKEN=FAKEtok0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH",
               "IJKLMNOPQRSTFAKETAIL9876543210", UNKNOWN_MENU]

    def test_the_excerpt_redacts_a_wrapped_value_before_folding(self):
        out = popups.excerpt("\n".join(self.WRAPPED).splitlines())
        assert "FAKEtok" not in out and "FAKETAIL" not in out
        assert "API_TOKEN=[redacted]" in out and "Turn on the experimental memory sync?" in out

    def test_the_departure_refusal_has_no_wrapped_tail(self, env_loop, monkeypatch, tmp_path):
        from conveyor_engine import departure, panel_error_antigravity as panel_error, panes, runs
        from conveyor_engine import workspace
        from test_conveyor_loop import _depart, _write_card
        import train_store as ts
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        _write_card(ts, "refsec5")
        rid = "2026-11-28_0933"
        _depart(env_loop, "refsec5", rid)
        monkeypatch.setattr(workspace, "teardown", lambda plan, **kw: {})
        view = popups.detect("\n".join(self.WRAPPED), "claude")
        h = panes.PaneHandle(role="CO", runtime="claude", session_id="co-s5", cwd="/w")

        class _T:
            def close(self, _h):
                return {"ok": True}
        said: list = []
        departure._refuse_on_popup(panes.PopupRefused("CO", h, view, "the boot gate"),
                                   run_id=rid, plan=None, lane=1, transport=_T(), say=said.append)
        logged = runs.log_path(rid).read_text(encoding="utf-8")
        panel = str((panel_error.read() or {}).get("detail") or "")
        for blob in (logged, panel, " ".join(said)):
            assert "FAKEtok" not in blob and "FAKETAIL" not in blob, blob

    def test_the_preflight_refusal_line_and_panel_carry_no_secret(self, monkeypatch, tmp_path):
        from conveyor_engine import departure, panel_error_antigravity as panel_error, preflight
        from conveyor_engine import transitions, workspace
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        screen = "\n".join(["DB_PASSWORD=FAKEpw0123456789", *self.WRAPPED])
        refusal = preflight.PreflightResult(runtime="codex", state="unknown_screen",
                                            detail="codex showed an unknown screen", screen=screen)
        line = refusal.line()
        assert "REFUSING to depart" in line and "Turn on the experimental memory sync?" in line
        for secret in ("FAKEpw", "FAKEtok", "FAKETAIL"):
            assert secret not in line, line
        monkeypatch.setitem(preflight._PREFLIGHTS, "codex", lambda _t: refusal)
        monkeypatch.setattr(workspace, "prepare", lambda *a, **k: pytest.fail("prepared"))
        monkeypatch.setattr(transitions, "depart", lambda *a, **k: pytest.fail("departed"))
        said: list = []
        card = {"slug": "pf5", "repo_path": "", "loadout": {
            r: {"agent": "codex", "model": "", "effort": ""} for r in ("CO", "AU", "SU")}}
        status, rid = departure.depart_and_run(card, audit=said.append)
        assert rid is None and status.startswith("refused: ")
        panel = str((panel_error.read() or {}).get("detail") or "")
        for blob in (status, panel, " ".join(said)):
            for secret in ("FAKEpw", "FAKEtok", "FAKETAIL"):
                assert secret not in blob, blob


class TestBusyRowGrammarRework5:
    REAL = [
        "✻ Thinking… (12s · esc to interrupt)",
        "✽ Cogitating… (3s · ↑ 1.2k tokens · esc to interrupt)",
        "• Working (5s • esc to interrupt)",
        "⠼ Just a moment, I'm tuning the algorithms... (25s · ↓ 2.3k tokens · esc to cancel)",
        "⠼ It's not a bug, it's a feature... of this loading screen. "
        "(1m 3s · ↓ 4.0k tokens · esc to cancel)",
        "⠼ Thinking (esc to cancel, 5s)",
        "⬝⬝⬝⬝⬝■■■  esc interrupt",
        "■■■⬝⬝⬝⬝⬝  esc interrupt                          9.9K (2%) · $0.01  ctrl+p commands",
        "esc to cancel         auto · Gemini 4 · high",
        "⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← 5 agents",
    ]
    PROSE = [
        "● To stop the recording safely (press Esc to interrupt)",
        "• To stop the recording safely (press Esc to interrupt)",
        "⏺ The runner stops on its own (or press esc to interrupt it, 5s grace)",
        "Press Esc to interrupt the test now",
        "✻ Done (press esc to interrupt it)",
        "│ (Use Enter to select, Esc to cancel) │",
        "←/→ to adjust · Enter to confirm · Esc to cancel",
        "⏵⏵ bypass permissions on (shift+tab to cycle)",
        "esc to cancel the run, see the docs",
        "  esc to interrupt",
    ]

    @pytest.mark.parametrize("row", REAL)
    def test_every_real_status_row_still_counts(self, row):
        assert popups.activity_row(row), row

    @pytest.mark.parametrize("row", PROSE)
    def test_assistant_prose_and_key_hints_never_count(self, row):
        assert not popups.activity_row(row), row

    def test_the_assistant_parenthetical_by_the_box_is_not_delivered(self):
        said = _screen("", top=TOP + ["● To stop the recording safely (press Esc to interrupt)"])
        assert popups.delivery_verdict(said, "go on", before=READY)[0] == "unknown"


# ================================================================== audit rework #6
class _LoopPane:
    """A pane the Loop Engine keeps going: the rate-limit evidence above the live box, the box
    taking what the funnel writes. ``fail_enter_read``: the guard's read before the FIRST Enter
    fails (ptyd unreachable for that read) — the body is already in the box. Since card
    send-gate-finish-the-train-s-own-send the gate RETRIES a failed read: a read that keeps
    failing fails every one of its tries (``True``), a number fails that many reads."""

    def __init__(self, *, evidence="Error: rate limit", fail_enter_read=True, swallow=False,
                 extra_top=(), fail_enter_write=False):
        from observatory import actions
        self.evidence, self.box, self.swallow = evidence, "", swallow
        self.fail_enter_write = fail_enter_write          # ptyd fails the Enter: written 0
        self.extra_top = list(extra_top)
        self.fail_enter_read = (len(actions._GATE_READ_TIMEOUTS_S) if fail_enter_read is True
                                else int(fail_enter_read or 0))
        self.bytes: list = []
        self.submitted: list = []

    @property
    def screen(self) -> str:
        return _screen(self.box, top=TOP + self.extra_top + [f"> {m}" for m in self.submitted]
                       + [self.evidence])

    def read(self, *_a, **_k):
        if self.fail_enter_read and self.box:
            self.fail_enter_read -= 1
            return None                       # THE Enter's guard read (each of its tries)
        return self.screen

    def write(self, data: bytes) -> dict:
        self.bytes.append(data)
        if data == b"\r" and self.fail_enter_write:
            return {"ok": False, "written": 0}
        if data == b"\r":
            if self.box and not self.swallow:
                self.submitted.append(self.box)
                self.box = ""
        elif data == b"\x15":
            self.box = ""
        elif not data.startswith(b"\x1b"):
            self.box += data.decode("utf-8", "replace")
        return {"ok": True, "written": len(data)}


@pytest.fixture
def loop_rig(monkeypatch, tmp_path):
    """The REAL runner -> sender -> send funnel over a fake pane (only ptyd and the screen are
    stood in for)."""
    from loop_engine import runner, sender, watcher
    from loop_engine.models import (EngineConfig, PaneSnapshot, Rule, RuleSet,
                                    compile_match_patterns)
    from observatory import actions, holo_terminal

    def _install(pane):
        monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path / "loop"))
        monkeypatch.setattr(holo_terminal, "capture_checked", pane.read)
        def _cap(_s, lines=None, **_k):        # the watcher's read (the actual read_evidence)
            screen = pane.screen
            if lines is None:
                return screen
            n = int(lines)
            return "\n".join(screen.splitlines()[-n:])
        monkeypatch.setattr(holo_terminal, "capture", _cap)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "lp", "command": "antigravity", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input", lambda _s, data, **_k: pane.write(data))
        monkeypatch.setattr(actions, "_POPUP_RECHECK_SETTLE_S", 0.0)
        monkeypatch.setattr(actions, "_DELIVERY_POLL_S", 0.0)
        monkeypatch.setattr(actions, "_GATE_READ_BACKOFF_S", (0.0, 0.0))
        sender._said_pending.clear()
        sender._unresolved.clear()
        rule = Rule(name="rate_limit", category="x", action="continue", match=("rate limit",),
                    _compiled=compile_match_patterns(("rate limit",), False))
        cfg = EngineConfig(enabled=True, auto_enroll=True, dry_run=False,
                           continue_word="continue", allowed_words=("continue",))
        results: list = []

        def send(sid, word, allowed, dry_run):
            results.append(runner._default_send(sid, word, allowed, dry_run))
            return results[-1]
        clock = {"t": 1000.0, "mtime": 1.0}
        deps = runner.Deps(
            gather_panes=lambda: [PaneSnapshot("lp", visual_state="idle", command="antigravity")],
            read_tail=watcher.read_evidence,
            stat=lambda _sid: {"size": len(pane.screen), "mtime": clock["mtime"], "exists": True},
            load_config=lambda: cfg, send=send, now=lambda: clock["t"])
        records, ram = {}, {}

        def tick(*, advance=60.0):
            clock["t"] += advance
            clock["mtime"] += 1.0                 # the watcher saw the screen change
            return runner.run_tick(deps, RuleSet(errors=(rule,)), records, ram)
        return tick, results, records
    return _install


def _incidents(tmp_path) -> list:
    import json
    p = tmp_path / "loop" / "incidents.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()] \
        if p.exists() else []


class TestLoopEngineTypesOnce:
    def test_a_body_whose_enter_could_not_look_is_never_typed_again(self, loop_rig, tmp_path):
        """Tick 1: the word goes in, the guard's read before its Enter fails -> NOT DELIVERED
        with that reason (sent: the body is in the box), no Enter. Tick 2 (the screen changed,
        the same rate-limit evidence) and tick 3 (new evidence): nothing typed — the copy in the
        box is never doubled, and no Enter submits a two-copy draft."""
        pane = _LoopPane()
        tick, results, _records = loop_rig(pane)
        tick()
        assert pane.bytes == [b"continue"], pane.bytes
        r1 = results[-1]
        assert r1["ok"] is False and r1["sent"] is True and r1["reason"] == "not_delivered"
        assert r1["delivery"]["line"].startswith("NOT DELIVERED: the word was typed but its "
                                                 "Enter was refused — refused: the pane's screen "
                                                 "could not be read")
        tick()
        pane.evidence = "Error: rate limit (retry in 30s)"
        tick()
        assert pane.bytes == [b"continue"], f"typed again: {pane.bytes}"
        assert pane.box == "continue"
        later = results[1:]
        assert all(r["reason"] == "not_delivered" and r.get("pending") for r in later), later
        rows = [r for r in _incidents(tmp_path) if r.get("verdict") == "send"]
        assert rows and rows[0]["send_result"]["delivery"]["state"] == "unread"

    def test_the_word_goes_again_once_the_box_is_clear(self, loop_rig):
        """The withholding lasts only while the word is IN the box: once a reader sees the live
        box ready (the operator cleared it), the next send types it — once, with its Enter."""
        pane = _LoopPane()
        tick, results, _records = loop_rig(pane)
        from observatory import actions
        tick()
        pane.box = ""                                   # the operator cleared the box by hand
        actions._machine_typed["lp"]["at"] -= 15.0      # ... and the next tick comes 12 s later
        pane.evidence = "Error: rate limit (again)"
        tick()
        assert pane.bytes == [b"continue", b"continue", b"\r"], pane.bytes
        assert pane.submitted == ["continue"]

    def test_the_funnel_says_sent_from_committed_bytes(self, loop_rig):
        from observatory import actions
        pane = _LoopPane()
        loop_rig(pane)
        res = actions.send_to_pane_by_id("lp", text="continue", enter=True)
        assert res["ok"] is False and res["sent"] is True and pane.box == "continue"
        actions.forget_machine_typing()
        pane2 = _LoopPane(fail_enter_read=False)
        pane2.box = "zzz"                               # someone else's draft: nothing goes in
        loop_rig(pane2)
        res2 = actions.send_to_pane_by_id("lp", text="continue", enter=True)
        assert res2["ok"] is False and res2["sent"] is False and pane2.bytes == []


class TestIncidentRowsCarryNoRawScreen:
    SECRET = ["export DB_PASSWORD=FAKEpw0123456789",
              "API_TOKEN=FAKEtok0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH",
              "IJKLMNOPQRSTFAKETAIL9876543210"]

    def _clean(self, blob: str):
        for s in ("FAKEpw", "FAKEtok", "FAKETAIL"):          # option rows are lower-cased
            assert s.lower() not in blob.lower(), blob

    def test_a_failed_delivery_capture_never_reaches_incidents(self, loop_rig, tmp_path):
        import json
        pane = _LoopPane(fail_enter_read=False, swallow=True, extra_top=self.SECRET)
        tick, results, _records = loop_rig(pane)
        tick()
        assert results[-1]["reason"] == "not_delivered", results[-1]
        assert "screen" not in results[-1]["delivery"]
        self._clean(json.dumps(results[-1], ensure_ascii=False))
        self._clean((tmp_path / "loop" / "incidents.jsonl").read_text(encoding="utf-8"))

    def test_a_popup_refusal_view_never_reaches_incidents(self, loop_rig, tmp_path,
                                                          monkeypatch):
        """The runner read the rate-limit screen; by the time the word goes, a menu (with secrets
        in its rows and above them) is up: the funnel refuses, and neither the send's nor a
        keypress's refusal view puts a secret into a result or an incident row."""
        import json
        from loop_engine import sender
        from observatory import holo_terminal
        pane = _LoopPane(fail_enter_read=False)
        tick, results, _records = loop_rig(pane)
        # credential SHAPES (a bare word cannot be told from prose — none is invented here)
        menu = "\n".join([*self.SECRET, " Store api_key=FAKEtok0123456789abcdefghij for later?",
                          " ❯ 1. Yes, password: FAKEpw0123456789", "   2. No", "",
                          " Enter to confirm · Esc to cancel"])
        # the watcher read the rate-limit screen; the funnel's look (a moment later) sees the menu
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: menu)
        tick()
        assert results[-1]["reason"] == "popup_guard", results[-1]
        assert pane.bytes == []
        key = sender.press_key("lp", "enter")
        assert key["reason"] == "popup_guard"
        self._clean(json.dumps([results[-1], key], ensure_ascii=False))
        self._clean((tmp_path / "loop" / "incidents.jsonl").read_text(encoding="utf-8"))

    def test_the_incident_log_sanitizes_whatever_it_is_handed(self, monkeypatch, tmp_path):
        import json
        from loop_engine import incidents
        from loop_engine.decisions import Decision
        monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path / "loop"))
        raw = "\n".join(self.SECRET + ["> continue"])
        d = Decision.send("lp", "continue", "rate_limit", matched_text=raw)
        incidents.append(d, now=1.0, extra={"send_result": {
            "delivery": {"line": "NOT DELIVERED: x", "screen": raw},
            "popup": {"screen": "API_TOKEN=FAKEtok0123456789 ⏎ x", "rows": [self.SECRET[0]],
                      "draft": self.SECRET[1]},
            "screen_text": raw}})
        text = (tmp_path / "loop" / "incidents.jsonl").read_text(encoding="utf-8")
        self._clean(text)
        row = json.loads(text.splitlines()[-1])
        assert row["send_result"]["delivery"] == {"line": "NOT DELIVERED: x"}
        assert "screen_text" not in row["send_result"]
        assert row["send_result"]["popup"]["screen"].startswith("API_TOKEN=[redacted]")


class TestDetectorEvidenceIsRedactedInContext:
    def test_a_wrapped_value_split_by_the_excerpt_slice_is_redacted(self):
        """Screen-shaped: the assignment row lies just OUTSIDE detect's excerpt slice, its
        wrapped tail just inside — the excerpt the refusal carries has neither."""
        rows = ["some output", "API_TOKEN=FAKEtok0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH",
                "IJKLMNOPQRSTFAKETAIL9876543210", "filler line 0", *UNKNOWN_MENU.splitlines()]
        v = popups.detect("\n".join(rows), "claude")
        assert v.state == "unknown"
        assert v.excerpt.startswith("[redacted] ⏎ filler line 0"), v.excerpt   # the tail, cut
        assert "FAKEtok" not in v.excerpt and "FAKETAIL" not in v.excerpt
        # detection reads the RAW screen: the same view as without any secret
        plain = popups.detect("\n".join(["some output", "a", "b", "filler line 0",
                                         *UNKNOWN_MENU.splitlines()]), "claude")
        assert (v.state, v.rows, v.cursor) == (plain.state, plain.rows, plain.cursor)

    def test_a_key_block_keeps_its_rows(self):
        from common.redact import redact
        text = "a\n-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEKEY1\nFAKEKEY2\n" \
               "-----END OPENSSH PRIVATE KEY-----\nb"
        out = redact(text)
        assert len(out.split("\n")) == len(text.split("\n")) and "FAKEKEY" not in out


# ================================================================== audit rework #7
class TestLoopEngineUnresolvedPane:
    def test_an_enter_that_crossed_the_pty_but_left_the_word_is_never_typed_over(self,
                                                                               loop_rig):
        """Live shape: tick 1 writes the word AND its Enter (ptyd took the byte), the CLI keeps
        the text in its box -> NOT DELIVERED (still). Tick 2 sees the CHANGED screen (the word in
        the live box), tick 3 new evidence: nothing is written — never `continuecontinue`."""
        pane = _LoopPane(fail_enter_read=False, swallow=True)
        tick, results, _records = loop_rig(pane)
        tick()
        assert pane.bytes == [b"continue", b"\r"], pane.bytes
        assert results[0]["reason"] == "not_delivered"
        assert results[0]["delivery"]["state"] == "still"
        tick()
        pane.evidence = "Error: rate limit (again)"
        tick()
        assert len(results) >= 2, "the runner never tried again: the hold went untested"
        assert pane.bytes == [b"continue", b"\r"], f"typed over: {pane.bytes}"
        assert pane.box == "continue"
        assert all(r["reason"] == "not_delivered" and r.get("pending") for r in results[1:])

    def test_the_pane_is_released_when_its_box_is_seen_clear(self, loop_rig):
        pane = _LoopPane(fail_enter_read=False, swallow=True)
        tick, results, _records = loop_rig(pane)
        tick()
        pane.box, pane.swallow = "", False          # the operator submitted it by hand
        pane.submitted.append("continue")
        pane.evidence = "Error: rate limit (again)"
        tick()
        assert pane.bytes == [b"continue", b"\r", b"continue", b"\r"], pane.bytes
        assert results[-1]["ok"] is True

    def test_a_persons_keystroke_releases_it_and_their_box_is_still_never_typed_into(
            self, loop_rig):
        """The operator steps in (a keystroke through the terminal relay) while the box still
        shows text: the engine's own hold ends — and the funnel refuses to type onto a box whose
        text is no longer the machine's. Nothing is concatenated either way."""
        from loop_engine import sender
        from observatory import actions
        pane = _LoopPane(fail_enter_read=False, swallow=True)
        tick, results, _records = loop_rig(pane)
        tick()
        actions.forget_machine_typing("lp")       # what api/ws.py does on a relay keystroke
        pane.evidence = "Error: rate limit (later)"
        tick()
        assert "lp" not in sender._unresolved
        assert results[-1]["reason"] == "popup_guard", results[-1]
        assert pane.bytes == [b"continue", b"\r"], pane.bytes

    def test_an_enter_ptyd_failed_after_the_body_is_reported_and_held(self, loop_rig, tmp_path):
        """The body committed, ptyd failed the Enter (ok False, written 0): NOT DELIVERED with the
        actual reason — in the result and the pop-up log — and the next tick types nothing."""
        pane = _LoopPane(fail_enter_read=False, fail_enter_write=True)
        tick, results, _records = loop_rig(pane)
        tick()
        r = results[0]
        assert r["ok"] is False and r["sent"] is True and r["reason"] == "not_delivered", r
        assert r["delivery"]["line"].startswith(
            "NOT DELIVERED: the word was typed but the rest of the send failed — "
            "ptyd input failed"), r["delivery"]
        logged = [x for x in _daily(tmp_path) if x["what"] == "delivery:message"]
        assert logged and logged[-1]["decision"].startswith("NOT DELIVERED: the word was typed")
        pane.evidence = "Error: rate limit (again)"
        tick()
        assert pane.bytes == [b"continue", b"\r"], pane.bytes
        assert results[-1].get("pending") is True

    def test_the_funnel_says_sent_when_a_later_write_fails(self, loop_rig):
        from observatory import actions
        pane = _LoopPane(fail_enter_read=False, fail_enter_write=True)
        loop_rig(pane)
        res = actions.send_to_pane_by_id("lp", text="continue", enter=True)
        assert res["ok"] is False and res["sent"] is True and res["error"] == "ptyd input failed"


class TestCrewDeckPartlyTypedMessage:
    def test_a_refused_second_chunk_keeps_the_first_chunks_evidence(self, monkeypatch,
                                                                    tmp_path):
        """The Crew Deck types a long message in chunks: the first commits, the funnel's look
        before the second cannot read the screen -> NOT DELIVERED with that reason (obs.log + the
        pop-up log), `sent` True with a delivery, so no caller (research engine_r) retypes it."""
        import asyncio
        import logging
        from crew import drive, engine_r
        from observatory import actions, holo_terminal
        pane = _LoopPane(fail_enter_read=False, evidence="")
        state = {"failed": 0}

        def _checked(*_a, **_k):
            if pane.box and state["failed"] < len(actions._GATE_READ_TIMEOUTS_S):
                state["failed"] += 1
                return None                             # the look before chunk 2, every try
            return pane.screen
        monkeypatch.setattr(actions, "_GATE_READ_BACKOFF_S", (0.0, 0.0))
        monkeypatch.setattr(holo_terminal, "capture_checked", _checked)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: pane.screen)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "cd", "command": "antigravity", "alive": True}])
        monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [
            {"pane_id": "cd", "label": "agy", "command": "antigravity", "pane_height": 59}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input", lambda _s, data, **_k: pane.write(data))
        monkeypatch.setattr(actions, "_POPUP_RECHECK_SETTLE_S", 0.0)
        for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE", "_LANDED_POLL_S"):
            monkeypatch.setattr(drive, name, 0.0)
        drive._pending.clear()
        message = " ".join(f"step{k} of the research plan" for k in range(40))   # > 400 chars
        assert len(drive.inject.chunk(message)) >= 2
        with caplog_at(logging.WARNING) as seen:
            r = asyncio.run(drive.brief("cd", message))
        assert r["ok"] is False and r["sent"] is True, r
        assert r["delivery"]["line"].startswith(
            "NOT DELIVERED: part of the message was typed, then the rest was refused — refused: "
            "the pane's screen could not be read"), r["delivery"]
        assert engine_r._typed(r), "a partly typed message would be retried"
        assert pane.bytes[0] == b"\x15" and len(pane.bytes) == 2, pane.bytes   # C-u, chunk 1
        assert b"\r" not in pane.bytes
        logged = [x for x in _daily(tmp_path) if x["what"] == "delivery:message"]
        assert logged and logged[-1]["decision"].startswith("NOT DELIVERED: part of the message")
        assert any("NOT DELIVERED: part of the message" in m for m in seen)
        assert drive._pending.get("cd"), "the next brief must look before typing"


class caplog_at:
    """The ``observatory`` loggers' records at ``level`` while the block runs (a tiny stand-in for
    pytest's caplog inside a test that also needs other fixtures' ordering)."""

    def __init__(self, level):
        import logging
        self.level, self.records = level, []
        self._h = logging.Handler(level)
        self._h.emit = lambda rec: self.records.append(rec.getMessage())

    def __enter__(self):
        import logging
        logging.getLogger().addHandler(self._h)
        return self.records

    def __exit__(self, *_a):
        import logging
        logging.getLogger().removeHandler(self._h)


class TestDetectorRedactsTheWholeReceivedScreen:
    def test_a_value_wrapped_through_the_default_row_limit_is_redacted(self):
        """A screen taller than the detector's row limit (MAX_SCREEN_LINES — a PTY may be resized
        that tall): the assignment row falls just ABOVE the window, its wrapped tail is the
        window's first row. The excerpt the refusal carries has neither; detection is unchanged."""
        head = "API_TOKEN=FAKEtok0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH"
        tail = "IJKLMNOPQRSTFAKETAIL9876543210"
        menu = [" Pick the profile to load:",
                *[f" {'❯' if k == 1 else ' '} {k}. profile {k}" for k in range(1, 10)],
                " Enter to confirm · Esc to cancel"]
        filler = [f"log line {k}" for k in range(popups.MAX_SCREEN_LINES - len(menu) - 1)]
        rows = ["older output", head, tail, *filler, *menu]
        assert len(rows) - popups.MAX_SCREEN_LINES == 2   # the window starts AT the tail
        v = popups.detect("\n".join(rows), "claude")
        plain = popups.detect("\n".join(["older output", "x", "y", *filler, *menu]), "claude")
        assert (v.state, v.rows, v.cursor) == (plain.state, plain.rows, plain.cursor)
        assert v.state == "unknown"
        for blob in (v.excerpt, str(v.as_dict())):
            assert "FAKEtok" not in blob and "FAKETAIL" not in blob, blob

    def test_the_tail_alone_in_the_window_is_cut_from_the_redacted_screen(self):
        """The same cut, read through the detector's own excerpt slice: a window whose FIRST row
        is the tail of a value above it."""
        head = "export DB_PASSWORD=FAKEpw0123456789abcdefghijklmnopqrstuvwxyz"
        tail = "FAKETAILpw9876543210"
        menu = UNKNOWN_MENU.splitlines()
        nonblank = [ln for ln in menu if ln.strip()]
        rows = ["older output", head, tail, *nonblank]
        v = popups.detect("\n".join(rows), "claude", window=len(nonblank) + 1)
        assert v.state == "unknown"
        assert "FAKEpw" not in v.excerpt and "FAKETAILpw" not in v.excerpt, v.excerpt
        assert v.excerpt.startswith("[redacted]"), v.excerpt


# ================================================================== audit rework #8
class TestTheTrainNeverTakesAPartlyWrittenLineForSent:
    """Through the REAL LiveTransport.send and spawn_and_brief_role over a fake PTY: ptyd fails a
    body write (its own ``written`` count says how much of it went in)."""

    def _rig(self, agy_pane, monkeypatch, fail_at: int, written: int):
        from observatory import actions
        pane, handle = agy_pane(late_reader=False)
        texts = {"n": 0}
        real = actions.ptyd_client.input

        def _input(sid, data, **kw):
            if data not in (b"\x15", b"\r") and not data.startswith(b"\x1b"):
                texts["n"] += 1
                if texts["n"] == fail_at:                 # THIS body write fails in ptyd
                    pane.write(data[:written]) if written else pane.bytes.append(b"")
                    return {"ok": False, "written": written}
            return real(sid, data, **kw)
        monkeypatch.setattr(actions.ptyd_client, "input", _input)
        from conveyor_engine import panes
        tr = panes.LiveTransport()
        tr.wait_ready = lambda h, **_k: True
        return pane, handle, tr

    def _brief(self, handle, tr, text):
        from conveyor_engine import panes
        return panes.spawn_and_brief_role(
            "CO", {"slug": "pw", "loadout": {"CO": {"agent": "antigravity"}}},
            {"run_id": "", "workspace": "/w"}, tr, cfg={"agents": {}}, handle=handle,
            briefing_for=lambda *_a: text)

    def test_a_first_write_that_committed_seven_bytes_holds(self, agy_pane, monkeypatch,
                                                            tmp_path):
        from conveyor_engine import panes
        pane, handle, tr = self._rig(agy_pane, monkeypatch, fail_at=1, written=7)
        with pytest.raises(panes.NotDelivered) as exc:
            self._brief(handle, tr, "BRIEFING: read the goal and start")
        assert pane.box == "BRIEFIN", pane.box                 # the seven committed characters
        assert b"\r" not in pane.bytes, "an Enter was pressed on a part"
        d = exc.value.delivery
        assert d["state"] == "partial" and d["why"].startswith(
            "part of the line was typed, then the rest was not written (ptyd input failed)"), d
        assert "nothing more was typed and no Enter was pressed" in exc.value.line()
        assert "never press Enter on the part" in exc.value.remedy("pw", "CO")
        row = [x for x in _daily(tmp_path) if x["what"] == "delivery:briefing"][-1]
        assert row["decision"].startswith("NOT DELIVERED: part of the line was typed")

    def test_a_second_write_that_committed_nothing_after_a_full_chunk_holds(self, agy_pane,
                                                                             monkeypatch):
        from conveyor_engine import panes
        pane, handle, tr = self._rig(agy_pane, monkeypatch, fail_at=2, written=0)
        text = " ".join(f"step{k} of the briefing" for k in range(40))
        assert len(panes._chunk(text)) >= 2
        with pytest.raises(panes.NotDelivered) as exc:
            self._brief(handle, tr, text)
        assert pane.box == panes._chunk(text)[0], "the first chunk is what the box holds"
        assert b"\r" not in pane.bytes
        assert exc.value.delivery["state"] == "partial"

    def test_a_write_that_committed_nothing_is_never_briefed(self, agy_pane, monkeypatch):
        """Nothing of the briefing went in: not briefed, held as a send failure (the ruling sends
        the briefing then — no retype, nothing of it was typed)."""
        from conveyor_engine import panes
        pane, handle, tr = self._rig(agy_pane, monkeypatch, fail_at=1, written=0)
        with pytest.raises(panes.SendFailed) as exc:
            self._brief(handle, tr, "BRIEFING: read the goal")
        assert isinstance(exc.value, panes.PopupRefused)      # every pop-up handler holds it
        assert pane.box == "" and b"\r" not in pane.bytes
        assert exc.value.line().startswith(
            "send failed: the coder pane (antigravity, 6d4170309d07) did not take the write at "
            "the briefing — ptyd input failed — nothing of it was typed")
        assert exc.value.log_what == "send-failed"

    def test_a_turn_line_written_in_part_is_not_delivered(self, agy_pane, monkeypatch):
        from conveyor_engine import panes
        pane, handle, tr = self._rig(agy_pane, monkeypatch, fail_at=1, written=5)
        r = tr.send(handle, "Your turn: carry on with the fixes.", kind="turn")
        assert r["ok"] is False and r["sent"] is True
        lost = panes.undelivered(r)
        assert lost is not None and lost["state"] == "partial", r
        assert b"\r" not in pane.bytes and pane.box == "Your "

    def test_the_loop_names_the_hold_of_a_send_failure(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, panes
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "sendf")
        rid = "2026-11-28_0940"
        _depart(env_loop, "sendf", rid)
        eng = loop.ConveyorLoop(card=ts.read_card("sendf"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: None)
        h = panes.PaneHandle(role="AU", runtime="claude", session_id="au-s", cwd="/w")
        exc = panes.SendFailed("AU", h, "the briefing", error="ptyd input failed")
        hold = eng._popup_hold(exc.line(), step="AU", exc=exc)
        assert hold.what == "send-failed" and hold.source == "popup"
        assert "the line is sent then (nothing of it went in)" in hold.question


# ================================================================== audit rework #9
class TestAPartOfASetupCommandIsNeverEnteredOn:
    """The REAL antigravity `/effort high` setup path (LiveTransport -> _agy_set_effort ->
    _submit_slash_command) over a fake PTY: ptyd commits only `/eff` of the command and fails."""

    def _rig(self, agy_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import actions
        pane, handle = agy_pane(late_reader=False)
        handle = panes.PaneHandle(role="AU", runtime="antigravity",
                                  session_id=handle.session_id, cwd="/w")
        real = actions.ptyd_client.input

        def _input(sid, data, **kw):
            if data == b"/effort high":
                pane.write(data[:4])                     # `/eff` committed, then it failed
                return {"ok": False, "written": 4}
            return real(sid, data, **kw)
        monkeypatch.setattr(actions.ptyd_client, "input", _input)
        monkeypatch.setattr(panes, "resolve_setup_lines", lambda entry, cfg=None: ["/effort high"])
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        tr = panes.LiveTransport()
        tr.wait_ready = lambda h, **_k: True
        return pane, handle, tr

    def test_the_fragment_is_partial_with_its_reason_and_its_screen(self, agy_pane, monkeypatch,
                                                                    tmp_path):
        from conveyor_engine import panes
        pane, handle, tr = self._rig(agy_pane, monkeypatch)
        card = {"slug": "eff", "loadout": {"AU": {"agent": "antigravity", "effort": "high"}}}
        with pytest.raises(panes.SetupNotDelivered) as exc:
            panes.spawn_and_brief_role("AU", card, {"run_id": "", "workspace": "/w"}, tr,
                                       cfg={"agents": {}}, handle=handle,
                                       briefing_for=lambda *_a: "BRIEF")
        assert pane.box == "/eff" and b"\r" not in pane.bytes
        d = exc.value.delivery
        assert d["state"] == "partial", d
        assert d["why"] == ("part of the line was typed, then the rest was not written "
                            "(ptyd input failed)"), d["why"]
        remedy = exc.value.remedy("eff", "AU")
        assert "never press Enter on the part" in remedy
        assert "press Enter in that pane to submit it" not in remedy
        assert "/eff" in exc.value.screen, "the hold carries the pane's screen"
        row = [x for x in _daily(tmp_path) if x["what"] == "delivery:setup"][-1]
        assert row["decision"].startswith("NOT DELIVERED: part of the line was typed")
        assert "> /eff" in Path(row["screen"]).read_text(encoding="utf-8")

    def test_the_operator_hold_of_a_lazy_setup_pane_saves_its_screen(self, agy_pane,
                                                                     monkeypatch, env_loop,
                                                                     tmp_path):
        """A lazy AU seat whose setup meets it: the ACTUAL hold the loop makes (its pane is no
        seat's yet) is logged with the pane's whole screen saved — read by the pane's own id."""
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import operator_rules
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        pane, handle, tr = self._rig(agy_pane, monkeypatch)
        _write_card(ts, "effh")
        rid = "2026-11-28_0950"
        _depart(env_loop, "effh", rid)
        card = ts.read_card("effh")
        card["loadout"]["AU"] = {"agent": "antigravity", "effort": "high"}
        ruled = {"done": False}

        def sleep(*_a):
            if runs.is_held(rid) and not ruled["done"]:
                ruled["done"] = True
                operator_rules(rid, "OPERATOR RULING: cleared the fragment by hand")
        eng = loop.ConveyorLoop(card=card, ctx=_ctx(env_loop, rid), driver=ScriptDriver(rid, {}),
                                sensor=FakeSensor(), sleep=sleep, transport=tr)
        eng._unbriefed["AU"], eng._resume_after["AU"] = handle, -1     # a lazy pane, kept
        with pytest.raises(panes.SetupNotDelivered) as exc:
            eng._spawn_role("AU")
        hold = eng._popup_hold(exc.value.line(), step="AU", exc=exc.value)
        assert hold.source == "not_delivered" and "never press Enter on the part" in hold.question
        assert eng._hold_for_operator(hold) == "AU"
        held = [x for x in _daily(tmp_path) if x["decision"] == "held"][-1]
        assert held["screen"] and "> /eff" in Path(held["screen"]).read_text(encoding="utf-8")
        assert runs.get_setup_checkpoints(rid)["AU"]["pane"] == handle.session_id

    def test_a_hold_with_no_screen_carried_reads_its_pane_by_id(self, env_loop, tmp_path):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import operator_rules
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        _write_card(ts, "effr")
        rid = "2026-11-28_0951"
        _depart(env_loop, "effr", rid)

        class _T:
            def screen_of(self, sid):
                return f"the screen of {sid}\n> /eff"
        eng = loop.ConveyorLoop(card=ts.read_card("effr"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: operator_rules(rid, "OPERATOR RULING: ok")
                                if runs.is_held(rid) else None, transport=_T())
        hold = loop.OperatorHold(question="NOT DELIVERED: x", to="AU", grant=0, index=0,
                                 source="not_delivered", what="delivery:setup", pane="au-pane-9",
                                 screen="")
        eng._hold_for_operator(hold)
        held = [x for x in _daily(tmp_path) if x["decision"] == "held"][-1]
        assert "the screen of au-pane-9" in Path(held["screen"]).read_text(encoding="utf-8")


class TestFramedRowsAreRedactedInTheSavedSnapshot:
    """Synthetic values only — through popup_log.record and the snapshot it saves."""
    SCREEN = "\n".join([
        "╭──────────────────────────────────────────────────────────────────╮",
        "│ DB_HOST=FAKEhost.internal.example                                 │",
        "│ API_TOKEN=FAKEtok0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH     │",
        "│ IJKLMNOPQRSTFAKETAIL9876543210                                    │",
        "╰──────────────────────────────────────────────────────────────────╯",
        "  ⎿  SESSION_KEY=FAKEsess42",
        'export CLIENT_TOKEN="FAKEquo0123456789abcdefghijklmnopqrstuvwxyzABCDEF',
        'GHIJFAKEQTAIL9876543210"',
        "│ export GH_TOKEN=\"FAKEfq0123456789abcdefghijklmnopqrstuvwxyzABCDEFG │",
        "│ HIJFAKEFQTAIL9876543210\"                                          │",
        "| NAME | VALUE |",
        " Turn on the experimental memory sync?",
        " ❯ 1. Yes, sync it", "   2. Not this time", "",
        " Enter to confirm · Esc to cancel"])
    SECRETS = ("FAKEhost", "FAKEtok", "FAKETAIL", "FAKEsess", "FAKEquo", "FAKEQTAIL", "FAKEfq",
               "FAKEFQTAIL")

    def test_the_saved_snapshot_holds_no_framed_or_wrapped_value(self, tmp_path):
        line = popup_log.record("pane-r9", what="unknown", decision="refused",
                                reason="a screen with secrets", screen=self.SCREEN, save=True,
                                dedupe=False)
        saved = Path(line["screen"]).read_text(encoding="utf-8")
        for s in self.SECRETS:
            assert s not in saved, (s, saved)
        assert "│ DB_HOST=[redacted]" in saved and "| NAME | VALUE |" in saved
        assert saved.count("\n") == self.SCREEN.count("\n"), "rows were folded"

    def test_the_refusal_excerpt_has_none_either(self):
        v = popups.detect(self.SCREEN, "claude")
        for s in self.SECRETS:
            assert s not in v.excerpt, (s, v.excerpt)


# ================================================================== audit rework #10
def _hard_wrap(line: str, width: int) -> list:
    """A long line as a terminal draws it: cut at the column, no regard for words."""
    return [line[i:i + width] for i in range(0, len(line), width)] or [""]


def _boxed(rows: list, width: int) -> list:
    return ["╭" + "─" * (width + 2) + "╮"] + [f"│ {r.ljust(width)} │" for r in rows] \
        + ["╰" + "─" * (width + 2) + "╯"]


class TestWrappedValuesCarryTheirContextAcrossRows:
    """Synthetic values only. The value's FIRST row was always redacted; these are its REST — a
    short tail, and a quoted tail with spaces — through popup_log.record's SAVED snapshot."""
    W = 40
    TOKEN = "API_TOKEN=FAKEtok0123456789abcdefghijklmnoTAIL"[:44]      # 40 + a 4-char tail
    QUOTED = ('declare -x NOTES="synthetic FAKEnote value that wraps across the boundary '
              'with FAKEwords in the tail"')
    BOXED_Q = 'export GH_TOKEN="FAKEfq0123 456789 abcdef ghijkl mnopq FAKEtail words"'
    SECRETS = ("FAKEtok", "noTA", "FAKEnote", "FAKEwords", "FAKEfq", "FAKEtail")

    def _screen(self) -> str:
        rows = (_boxed(_hard_wrap(self.TOKEN, self.W), self.W)
                + _hard_wrap(self.QUOTED, self.W)
                + _boxed(_hard_wrap(self.BOXED_Q, self.W), self.W)
                + ["$ echo done", *UNKNOWN_MENU.splitlines()])
        return "\n".join(rows)

    def _saved(self, screen: str) -> str:
        line = popup_log.record("pane-r10", what="unknown", decision="refused",
                                reason="wrapped values", screen=screen, save=True, dedupe=False)
        return Path(line["screen"]).read_text(encoding="utf-8")

    def test_the_screen_carries_the_wraps_this_test_is_about(self):
        rows = self._screen().splitlines()
        assert "│ noTA" in "\n".join(rows), "the 4-char tail of the boxed token"
        assert any(r.startswith("ue that wraps") for r in rows), "the spaced quoted tail"

    def test_the_saved_snapshot_keeps_no_tail(self):
        screen = self._screen()
        saved = self._saved(screen)
        for s in self.SECRETS:
            assert s not in saved, (s, saved)
        assert saved.count("\n") == screen.count("\n"), "rows were folded"
        assert "$ echo done" in saved and "Turn on the experimental memory sync?" in saved
        assert '[redacted]"' in saved, "the closing quote is kept"

    def test_the_refusal_excerpt_keeps_no_tail(self):
        rows = self._screen().splitlines()
        v = popups.detect("\n".join(rows[-12:]), "claude", window=12)   # cut INSIDE the values
        for s in self.SECRETS:
            assert s not in v.excerpt, (s, v.excerpt)

    def test_a_pyte_rendered_wrap_is_redacted_too(self):
        pyte = pytest.importorskip("pyte")
        screen = pyte.Screen(self.W, 12)
        stream = pyte.Stream(screen)
        for ln in (self.TOKEN, self.QUOTED, "$ echo done"):
            stream.feed(ln + "\r\n")
        rendered = "\n".join(r.rstrip() for r in screen.display)
        # the emulator wrapped them: the token's 4-char tail and the quoted value's spaced tail
        # (`F` / `AKEwords` — split at the column) sit on rows of their own
        assert "\nnoTA\n" in rendered and "\nAKEwords in the tail\"" in rendered, rendered
        saved = self._saved(rendered + "\n" + UNKNOWN_MENU)
        for s in ("FAKEtok", "noTA", "FAKEnote", "AKEwords", "boundary"):
            assert s not in saved, (s, saved)

    def test_an_ordinary_quote_is_left_alone(self):
        from common.redact import redact
        text = 'note: the answer is "fine"\nsee "the docs\nfor more" here\nnext row'
        assert redact(text) == text


# ============================================ owner, 2026-11-28: the gate is AND, then OR
#: The CO pane of run 2026-11-28_0002 at 17:32:22, exactly as the delivery check saved it (home path
#: neutralised): claude HAD taken the turn — its echo above the box (drawn without the message's
#: backticks) and its busy footer with "1% until auto-compact" on the right — and the run was held
#: NOT DELIVERED for two hours.
_TAKEN = _FIX / "claude_2026-11-28_turn_taken_auto_compact_footer.txt"
_TAKEN_CMD = "/home/user/Projects/agent_observatory/train_runs/2026-11-28_0002/bin/coder"
_TAKEN_TEXT = ("Your turn on coding session 2026-11-28_0002 (coder). Run "
               f"`{_TAKEN_CMD} status` to see new log entries, do your part in "
               "/home/user/Projects/agent_observatory/.train-worktrees/2026-11-28_0002, then log "
               f"your result with `{_TAKEN_CMD}`.")


class TestTheGateIsAndThenOr:
    def test_the_held_screen_shows_the_turn_was_taken(self):
        screen = _TAKEN.read_text(encoding="utf-8")
        footer = next(ln for ln in screen.splitlines() if "⏵⏵" in ln)
        assert "until auto-compact" in footer
        assert popups.activity_row(footer), "a right-hand note does not hide the busy footer"
        assert popups._turn_started(screen)
        assert popups._echo_count(screen, _TAKEN_TEXT, "claude") == 1, \
            "claude draws `code` without backticks: still this message's echo"
        assert popups.delivery_or_verdict(screen, _TAKEN_TEXT, "claude", landed=True)[0] == \
            "delivered"

    def test_the_held_screen_is_delivered_by_the_check(self):
        from observatory import actions
        screen = _TAKEN.read_text(encoding="utf-8")
        r = actions.confirm_delivery("taken", _TAKEN_TEXT, runtime="claude", polls=2, poll_s=0,
                                     read=lambda: screen, before=None, landed=True)
        assert r["delivered"] is True and r["line"] == "DELIVERED", r

    def test_or_half_one_sign_is_enough_but_nothing_excuses_the_text_or_a_pop_up(self):
        msg = "go on with the audit fixes"
        o = lambda screen, **kw: popups.delivery_or_verdict(screen, msg, **kw)  # noqa: E731
        # the box emptied after the message was SEEN in it: delivered
        assert o(READY, landed=True)[0] == "delivered"
        # never seen in the box: an empty box proves nothing — swallowed
        assert o(READY, landed=False)[0] == "lost"
        assert o(READY)[0] == "unknown", "no look before the Enter: no sign either way"
        # the text still in THE live box, or a pop-up, keep their own answers
        assert o(_screen(msg), landed=True)[0] == "still"
        assert o(UNKNOWN_MENU, landed=True)[0] == "popup"
        # another text in the box: not delivered, not lost — no sign either way
        assert o(_screen("someone else's half-typed note"), landed=True)[0] == "unknown"
        # a NEW busy line or a NEW echo is enough on its own (audit 2026-11-28: with no screen
        # from before and no look in the box, an old one is no sign of this send)
        spin = "⠼ Just a moment, I'm tuning the algorithms... (25s · ↓ 2.3k tokens · esc to cancel)"
        assert o(f"thinking…\n{spin}", before="idle $")[0] == "delivered"
        assert o(_screen("", top=TOP + [f"> {msg}"]), before=READY)[0] == "delivered"
        assert o(f"thinking…\n{spin}")[0] != "delivered"
        assert o(None) == ("unread", "screen read failed")

    def test_a_swallowed_turn_still_holds(self, agy_pane, monkeypatch):
        """The body never showed in the box (the pane ate it): ``lost`` — the step stops."""
        from conveyor_engine import panes
        pane, handle = agy_pane(late_reader=False)
        real = pane.write

        def eat_text(data):
            pane.bytes.append(data)
            if data in (b"\x15", b"\r") or data.startswith(b"\x1b"):
                real(data)
                pane.bytes.pop()
        monkeypatch.setattr(pane, "write", eat_text)
        r = panes.LiveTransport().send(handle, "Your turn: carry on with the audit.", kind="turn")
        assert r["delivery"]["state"] == "lost", r["delivery"]
        assert panes.undelivered(r) is not None
        assert pane.bytes.count(b"\r") == 1, "no second Enter on an empty box"


class TestTheOrHalfNeedsThisSend:
    """Audit 2026-11-28: the train sends the same turn line every turn, so the OR half counts an
    echo or a busy row only when it is NEW, unless the message was SEEN in the box; `landed` is
    three-valued and read in THE live box; opencode's idle hint is an empty composer."""

    def test_an_old_echo_or_busy_row_is_no_sign_of_a_body_never_seen(self):
        msg = "go on with the audit fixes"
        echoed = _screen("", top=TOP + [f"> {msg}"])
        o = lambda screen, **kw: popups.delivery_or_verdict(screen, msg, **kw)  # noqa: E731
        assert o(echoed, before=echoed, landed=False)[0] == "lost"
        assert o(echoed, before=echoed)[0] == "unknown"
        assert o(echoed, before=READY)[0] == "delivered", "a NEW echo is a sign on its own"
        spin = "⠼ Just a moment, I'm tuning the algorithms... (25s · ↓ 2.3k tokens · esc to cancel)"
        busy = f"thinking…\n{spin}"
        assert o(busy, before=busy, landed=False)[0] != "delivered"
        assert o(busy, before="idle $")[0] == "delivered"
        assert o(echoed, before=echoed, landed=True)[0] == "delivered", \
            "seen in the box, then gone: any sign is enough"

    def test_landed_is_three_valued_and_read_in_the_live_box(self, monkeypatch):
        from conveyor_engine import panes
        msg = "here is your briefing for the audit"
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", lambda sid, **kw: {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)

        def boom(sid, lines=10):
            raise RuntimeError("ptyd down")
        monkeypatch.setattr(panes.holo_terminal, "capture", boom)
        assert panes._send_line("s1", msg, runtime="claude")["landed"] is None
        # the same line echoed above an EMPTY live box (an older turn): not landed
        old = _screen("", top=TOP + [f"> {msg}"])
        monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=10: old)
        assert panes._send_line("s1", msg, runtime="claude")["landed"] is False
        monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=10: _screen(msg))
        assert panes._send_line("s1", msg, runtime="claude")["landed"] is True

    def test_opencode_idle_hint_is_an_empty_composer(self):
        from observatory import actions
        assert actions._composer_region_empty(['Ask anything... "Fix a TODO in the codebase"'],
                                              "opencode")
        assert actions._composer_region_empty(["", "   "], "opencode")
        assert not actions._composer_region_empty(["fix the flaky test please"], "opencode")

    def test_an_extra_enter_the_funnel_refuses_leaves_one_enter_and_the_hold(self, agy_pane,
                                                                             monkeypatch):
        from conveyor_engine import panes
        pane, handle = agy_pane(swallow=True, late_reader=False)
        real = panes.actions.send_to_pane_by_id
        enters = []

        def refuse_second_enter(pid, **kw):
            if kw.get("key") == "enter":
                enters.append(1)
                if len(enters) > 1:
                    return {"ok": False, "sent": False, "error": "refused: the screen changed"}
            return real(pid, **kw)
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", refuse_second_enter)
        r = panes.LiveTransport().send(handle, "Your turn: carry on.", kind="turn")
        assert pane.bytes.count(b"\r") == 1 and len(enters) == 2
        assert r["delivery"]["state"] == "still" and not r["delivery"].get("enter_again")
        assert panes.undelivered(r) is not None
        line = panes.not_delivered_line("turn message", "CO", r["delivery"])
        assert "no second Enter was pressed" in line

    def test_the_hold_says_one_more_enter_was_pressed(self, agy_pane):
        from conveyor_engine import panes
        pane, handle = agy_pane(swallow=True, late_reader=False)
        r = panes.LiveTransport().send(handle, "Your turn: carry on.", kind="turn")
        assert pane.bytes.count(b"\r") == 2 and r["delivery"].get("enter_again") is True
        line = panes.not_delivered_line("turn message", "CO", r["delivery"])
        assert "one more Enter was pressed and it is still there" in line
        assert "no second Enter" not in line


#: The bottom of a real qwen screen (cli corpus): its composer is a REGION between two rules, which
#: the guard does not frame as an input box.
_QWEN_RULE = "─" * 80
_QWEN_FOOT = ["  ➜ rig-ws-qwen · MiniMax-M3 high",
              "  Enter to steer · Ctrl+Q to queue · YOLO mode (shift + tab to cycle)"]


def _qwen(composer: str, above=()) -> str:
    return "\n".join(["  Tips: Try /insight.", ""] + list(above)
                     + [_QWEN_RULE, composer, _QWEN_RULE] + _QWEN_FOOT)


class TestComposersTheGuardDoesNotFrame:
    """Audit 2026-11-28, second pass: qwen and kimi draw no framed box either."""

    def test_qwen_and_kimi_idle_composers_are_empty(self):
        from observatory import actions
        assert actions._composer_region_empty(["*   Type your message or @path/to/file"], "qwen")
        assert actions._composer_region_empty([""], "kimi")
        assert not actions._composer_region_empty(["* run it"], "qwen")
        assert not actions._composer_region_empty(["now delete snake_zq.py"], "kimi")

    def test_qwen_landed_reads_the_composer_not_an_older_echo(self, monkeypatch):
        from conveyor_engine import panes
        msg = "Your turn on coding session 2026-11-28_0002 (coder). Carry on with the audit."
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", lambda sid, **kw: {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
        old = _qwen("*   Type your message or @path/to/file", above=[f"  > {msg}", ""])
        assert popups.live_input_box(old, "qwen") is None
        monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=10: old)
        assert panes._send_line("q1", msg, runtime="qwen")["landed"] is False
        typed = _qwen(f"* {msg}")
        monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=10: typed)
        assert panes._send_line("q1", msg, runtime="qwen")["landed"] is True

    def test_no_extra_enter_without_a_framed_box(self, monkeypatch):
        from conveyor_engine import panes
        msg = "Your turn: carry on."
        enters = []
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id",
                            lambda sid, **kw: enters.append(kw) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
        h = panes.PaneHandle(role="CO", runtime="qwen", session_id="q2", cwd="/w")
        still = {"delivered": False, "state": "still", "why": "text still in the box",
                 "line": "NOT DELIVERED: text still in the box", "screen": _qwen(f"* {msg}")}
        monkeypatch.setattr(panes, "_delivery", lambda *a, **k: dict(still))
        r = panes.LiveTransport()._delivered(h, msg, "turn", {"ok": True, "sent": True,
                                                             "landed": True})
        assert enters == [] and r["delivery"]["state"] == "still"
        # the same verdict on a FRAMED box gets its one more Enter
        framed = {**still, "screen": _screen(msg)}
        monkeypatch.setattr(panes, "_delivery", lambda *a, **k: dict(framed))
        h2 = panes.PaneHandle(role="CO", runtime="claude", session_id="c2", cwd="/w")
        r = panes.LiveTransport()._delivered(h2, msg, "turn", {"ok": True, "sent": True,
                                                              "landed": True})
        assert [kw.get("key") for kw in enters] == ["enter"]
        assert r["delivery"].get("enter_again") is True

    def test_the_hold_wording_after_one_more_enter_follows_the_state(self):
        from conveyor_engine import panes
        pop = {"delivered": False, "state": "popup", "why": "pop-up: a menu", "enter_again": True}
        line = panes.not_delivered_line("turn message", "CO", pop)
        assert "one more Enter was pressed — nothing more was typed" in line
        assert "still there" not in line and "no second Enter" not in line


def test_the_crew_driver_counts_no_emptied_box_after_a_refused_enter(monkeypatch):
    """Audit 2026-11-28, final pass: the Enter was REFUSED (not one the finish step takes) and a
    person cleared the box meanwhile — the OR half gets no look, so it is not DELIVERED."""
    import asyncio
    from crew import drive
    from test_crew_prompt_delivery import TURN_PROMPT, FakeComposer
    for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE", "_LANDED_POLL_S"):
        monkeypatch.setattr(drive, name, 0.0)
    monkeypatch.setattr(drive.actions, "_DELIVERY_POLL_S", 0.0)
    fc = FakeComposer(clear="all", render="box")
    raw = fc.send

    def _send(pid, **kw):
        if kw.get("key") == "enter":
            fc.buf = ""                                   # a person cleared it; nothing was sent
            return {"ok": False, "sent": False, "error": "refused: a menu is showing",
                    "popup": {"state": "unknown", "rows": ["1. Yes", "2. No"]}}
        return raw(pid, **kw)
    monkeypatch.setattr(drive.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(drive.holo_terminal, "capture", fc.capture)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
    drive._pending.clear()
    r = asyncio.run(drive.brief("pane-y", TURN_PROMPT))
    assert r["delivery"]["delivered"] is False, r["delivery"]
