"""SEND GATE: A SLOW SCREEN READ MUST NOT HOLD THE RUN; FINISH THE TRAIN'S OWN SEND
(card ``send-gate-finish-the-train-s-own-send``).

Run 2026-11-27_0006, 15:39, lane 2: the train typed its own turn line into the Codex auditor's
pane, the send gate's read before the Enter failed once (a busy Mac, a 300 x 300 pane, a 5 s
limit), and the run held for a human with nothing wrong in the pane. Run 2026-11-27_0004, 16:3x: a
Codex pane out of quota ("You've hit your usage limit … try again at 7:35 PM") was held as an
ENGINE ERROR.

1. A failed read is RETRIED before the gate refuses; a timeout is said as "timed out after N s".
2. The gate decides on the screen's last rows (whole screen where a CLI floats its dialogs).
3. A held run whose pane reads, shows no pop-up and holds EXACTLY the train's text gets ONE Enter,
   one run-log line, and goes on without a ruling — never a second Enter, never another key.
4. The train, the Crew Deck driver and the loop engine get it from ONE helper.
5. The hold says what is happening.
6. One turn stamp: ``Your turn on <system> <id> (<ROLE>).``
7. A used-up quota is a QUOTA WAIT, never an ENGINE ERROR.

Everything runs the REAL funnel (``observatory.actions``), the REAL train transport and loop, the
REAL Crew Deck driver and loop-engine sender — only ptyd and the pane's screen are stood in for.
"""
from __future__ import annotations

import asyncio
import itertools
import textwrap
import time
from datetime import datetime
from pathlib import Path

import pytest

from common import popup_log, popups, turn_stamp
from test_popup_guard import env_loop  # noqa: F401 — the loop-level tests' environment

_FIX = Path(__file__).resolve().parent / "fixtures" / "popups"
OWN_TURN_SCREEN = (_FIX / "codex_0.171.0_usage_limit_own_turn.txt").read_text(encoding="utf-8")
MIDTURN_EXCERPT = (_FIX / "codex_0.171.0_usage_limit_midturn_excerpt.txt").read_text(
    encoding="utf-8")
#: the train's own turn message as it sat in the 16:42 box (run 2026-11-27_0004, the auditor)
TURN_0004 = " ".join(popups.live_input_box(OWN_TURN_SCREEN, "codex").text)
#: 2026-11-27 16:42, local time — the moment the 0004 screen was seen
AT_1642 = datetime(2026, 11, 27, 16, 42).timestamp()
AT_1938 = datetime(2026, 11, 27, 19, 38).timestamp() + 1      # 19:35 + the rule's 3 min buffer

STATUS = "  gpt-6.2-sol xhigh · ~/project"
HINTS = "  ? for shortcuts"


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    from loop_engine import sender
    from observatory import actions
    monkeypatch.setenv("OBSERVATORY_POPUP_LOG_DIR", str(tmp_path / "popup_log"))
    monkeypatch.setattr(actions, "_GATE_READ_BACKOFF_S", (0.0, 0.0))
    monkeypatch.setattr(actions, "_POPUP_RECHECK_SETTLE_S", 0.0)
    monkeypatch.setattr(actions, "_DELIVERY_POLL_S", 0.0)
    actions.forget_machine_typing()
    actions._engine_lines.clear()
    popup_log.unbind()
    sender._unresolved.clear()
    sender._said_pending.clear()
    yield
    actions.forget_machine_typing()
    actions._engine_lines.clear()
    popup_log.unbind()
    sender._unresolved.clear()
    sender._said_pending.clear()


# ======================================================================== a fake codex pane
class CodexPane:
    """A codex pane over ptyd, as the funnel sees it: its transcript, then its box (``› …``,
    wrapped at ``width``), its status line and hints. Writes land in the box; an Enter submits
    the box (echoed above as ``› …``) unless ``swallow``. ``fail_reads``: how many of the next
    checked reads fail (``whys``: what ptyd says for each, else ``why``); ``fail_enter_reads``:
    how many tries of the look the funnel takes for the engine's next ENTER fail (armed by the
    ``codex`` fixture). ``menu``: rows drawn in place of the box (a pop-up)."""

    def __init__(self, *, top=("• Ran the tests", "  └ 12 passed"), box="", width=120,
                 swallow=False, menu=None, notices=(), runtime="codex", working=False):
        self.top, self.box, self.width, self.swallow = list(top), box, width, swallow
        self.working = working           # codex's busy row above the box, its timer ticking
        self.ticks = 0
        self.menu, self.notices, self.runtime = menu, list(notices), runtime
        self.submitted: list = []
        self.bytes: list = []
        # ptyd's OWN record of the input line (its InputLedger): what is pending, who wrote each
        # run of it ("" = the machine), how many lines were submitted — Enter submits there even
        # when the CLI swallows it on screen
        self.runs: list = [("", box)] if box else []
        self.line = 0
        self.lose_reply = False          # the next write goes in, and its reply is lost
        self.fail_enter_reads = 0        # tries of the next Enter's look that fail
        self.fail_reads = 0              # the next checked reads that fail
        self.whys: list = []
        self.why = "timed out after 5 s"
        self.reads = 0
        self.on_read: dict = {}          # read number -> a change made right before that read

    def _wrap(self, text, lead):
        rows = textwrap.wrap(text, self.width - 2, break_long_words=True) or [""]
        return [f"{lead} {rows[0]}".rstrip()] + [f"  {r}" for r in rows[1:]]

    @property
    def screen(self) -> str:
        out = list(self.top)
        for m in self.submitted:
            out += [""] + self._wrap(m, "›")
        out += [""] + self.notices + [""]
        if self.working:
            out += [f"• Working ({self.ticks}s • esc to interrupt)", ""]
        if self.menu is not None:
            out += list(self.menu)
        else:
            out += self._wrap(self.box, "›") + ["", STATUS, HINTS]
        return "\n".join(out)

    def read(self, *_a, **_k):
        from observatory import ptyd_client
        self.reads += 1
        if self.working:
            self.ticks += 1                      # the timer ticked while this read rendered
        hook = self.on_read.pop(self.reads, None)
        if hook is not None:
            hook(self)
        if self.fail_reads:
            self.fail_reads -= 1
            ptyd_client._read_failure.why = self.whys.pop(0) if self.whys else self.why
            ptyd_client._snapshot_meta.output_seq = None
            return None
        ptyd_client._read_failure.why = ""
        ptyd_client._snapshot_meta.output_seq = self.out_seq()
        from observatory import holo_terminal
        ptyd_client._snapshot_meta.guard = None
        if getattr(holo_terminal._READ_GUARD, "on", False):
            self.guard_origin = self.reads       # ptyd keeps THIS screen as the guard screen
            self.guard_look = [r.rstrip() for r in self.screen.splitlines()]
            ptyd_client._snapshot_meta.guard = {"total": self.reads, "cols": 300, "rows": 300}
        return self.screen

    def out_seq(self) -> int:
        """ptyd's output revision, as a stand-in: anything the pane draws differently is output."""
        import zlib
        return zlib.crc32(self.screen.encode())

    @property
    def pending(self) -> str:
        return "".join(t for _w, t in self.runs)

    def type(self, text: str, writer: str = "direct_terminal") -> None:
        """Someone types into the pane's line (the terminal relay: ``direct_terminal``)."""
        self.box += text
        self.runs.append((writer, text))

    def input_log(self, *_a, **_k) -> dict:
        import hashlib
        pend = self.pending
        return {"ok": True, "seq": 0, "first_seq": 0, "gap": 0, "events": [], "line": self.line,
                "pending_chars": len(pend.strip(" \t\r\n")),
                "pending_sources": sorted({w for w, t in self.runs if t.strip()}),
                "pending_digest": hashlib.sha256(pend.encode()).hexdigest(),
                "line_guards": ["empty", "own", "exact"]}

    def input(self, data: bytes, **kw) -> dict:
        """ptyd's input route, with its ``exact`` line guard (session._line_guard_refusal)."""
        import hashlib
        if kw.get("line_guard") == "exact":
            exp = kw.get("expect") or {}
            if not (exp.get("digest") == hashlib.sha256(self.pending.encode()).hexdigest()
                    and exp.get("line") == self.line
                    and all(w == "" for w, _t in self.runs)):
                return {"ok": False, "written": 0, "dropped": len(data), "refused": "pending_line",
                        "line_guard": "exact", "pending_chars": len(self.pending.strip())}
            if self.working:
                self.ticks += 1                  # it ticked again before the commit
            why = self._screen_refusal(exp.get("screen")) if exp.get("screen") else None
            if why:
                return {"ok": False, "written": 0, "dropped": len(data),
                        "refused": "screen_changed", "why": why, "line_guard": "exact"}
        out = self.write(data)
        if self.lose_reply:
            self.lose_reply = False
            raise __import__("httpx").ReadTimeout("the reply was lost")
        return out

    def _screen_refusal(self, spec: dict):
        """ptyd's guard-screen check (session._guard_screen_refusal), on the fake's live screen."""
        import hashlib
        if spec.get("total") != getattr(self, "guard_origin", None):
            return "no guard screen for that look"
        rows = [r.rstrip() for r in self.screen.splitlines()]
        for key, digest in spec["rows_digest"].items():
            k = int(key)
            now = rows[k] if k < len(rows) else ""
            if hashlib.sha256(now.encode()).hexdigest() != digest:
                return f"screen row {k + 1} changed since the look"
        _daemon, session = _real_ptyd()                 # ptyd's OWN busy-row grammar
        look = getattr(self, "guard_look", [])
        for k in spec.get("volatile") or []:
            was, now = (look[k] if k < len(look) else ""), (rows[k] if k < len(rows) else "")
            if not (session.busy_row(was) and session.busy_row(now)
                    and session.row_skeleton(now) == session.row_skeleton(was)):
                return f"screen row {k + 1} is no longer the busy status line it was"
        if any(r.strip() for r in rows[spec["max_row"] + 1:]):
            return "something appeared below the screen's last row of text since the look"
        return None

    def write(self, data: bytes) -> dict:
        self.bytes.append(data)
        if data == b"\x15":
            self.box = ""
            self.runs = []
        elif data == b"\r":
            self.line += 1
            self.runs = []                       # ptyd submitted the line, whatever the CLI did
            if self.box and not self.swallow and self.menu is None:
                self.submitted.append(self.box)
                self.box = ""
        elif not data.startswith(b"\x1b"):
            text = data.decode("utf-8", "replace")
            self.box += text
            self.runs.append(("", text))
        return {"ok": True, "written": len(data)}

    @property
    def enters(self) -> int:
        return self.bytes.count(b"\r")


@pytest.fixture
def codex(monkeypatch):
    """Install a :class:`CodexPane` as pane ``sid`` behind the REAL funnel."""
    from conveyor_engine import panes
    from observatory import actions, holo_terminal

    def _install(pane: CodexPane, sid: str = "cx1"):
        def _cap(_s=None, lines=None, **_k):
            s = pane.screen
            return "\n".join(s.splitlines()[-int(lines):]) if lines else s
        monkeypatch.setattr(holo_terminal, "capture", _cap)
        monkeypatch.setattr(holo_terminal, "capture_checked", pane.read)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": sid, "command": pane.runtime, "alive": True}])
        monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [
            {"pane_id": sid, "label": pane.runtime, "command": pane.runtime, "pane_height": 60}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        def _input(_s, data, **kw):
            try:
                return pane.input(data, **kw)
            except Exception as exc:  # noqa: BLE001 — ptyd_client.input turns it into this
                return {"ok": False, "error": str(exc)}
        monkeypatch.setattr(actions.ptyd_client, "input", _input)
        monkeypatch.setattr(actions.ptyd_client, "input_log", pane.input_log)
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        orig = actions._popup_write_refusal

        def _refusal(target, data):
            if data == b"\r" and pane.fail_enter_reads:
                pane.fail_reads, pane.fail_enter_reads = pane.fail_enter_reads, 0
            return orig(target, data)
        monkeypatch.setattr(actions, "_popup_write_refusal", _refusal)
        return panes.PaneHandle(role="AU", runtime=pane.runtime, session_id=sid, cwd="/w")
    return _install


MSG = ("Your turn on coding session 2026-11-28_0099 (auditor). Run `/home/user/train_runs/"
       "2026-11-28_0099/bin/auditor status` to see new log entries, do your part in /home/user/wt, "
       "then log your result with `/home/user/train_runs/2026-11-28_0099/bin/auditor`.")


# ================================================================ 1. the read is retried
class TestTheReadIsRetried:
    def test_a_read_that_fails_once_then_succeeds_sends_normally(self, codex):
        """THE 15:39 CASE: the read before the train's Enter fails once — retried, it reads, the
        Enter goes in, DELIVERED, no hold."""
        from conveyor_engine import panes
        pane = CodexPane()
        h = codex(pane)
        pane.fail_enter_reads = 1                        # the Enter's first look fails
        r = panes.LiveTransport().send(h, MSG, kind="turn")
        assert r.get("ok") is True and not r.get("popup"), r
        assert r["delivery"]["line"] == "DELIVERED"
        assert pane.submitted == [MSG] and pane.enters == 1

    def test_the_gate_waits_longer_on_each_try(self, monkeypatch):
        from observatory import actions, holo_terminal, ptyd_client
        seen: list = []

        def _snap(_sid, timeout=None, render=None):
            seen.append(timeout)
            ptyd_client._read_failure.why = f"timed out after {timeout:g} s"
            return None
        monkeypatch.setattr(ptyd_client, "snapshot_checked", _snap)
        screen, why = actions.gate_screen("p")
        assert screen is None and seen == list(actions._GATE_READ_TIMEOUTS_S)
        assert why == "timed out after 12 s (3 tries: 5 s, 8 s, 12 s)"
        assert holo_terminal.capture_checked is not None     # the real reader, not a stand-in

    @pytest.mark.parametrize("fails, says, never", [
        (["timed out after 5 s"] * 3, "timed out after 5 s", ("unreachable", "non-200")),
        (["unreachable (ConnectError)"] * 3, "unreachable (ConnectError) (3 tries)",
         ("timed out", "non-200")),
        (["non-200 (404)"] * 3, "non-200 (404) (3 tries)", ("timed out", "unreachable")),
        (["timed out after 5 s", "unreachable (ConnectError)", "non-200 (404)"],
         "failed 3 times: timed out after 5 s; unreachable (ConnectError); non-200 (404)", ()),
    ])
    def test_a_read_that_keeps_failing_refuses_and_says_what_failed(self, codex, fails, says,
                                                                    never):
        from conveyor_engine import panes
        pane = CodexPane()
        h = codex(pane)
        pane.fail_enter_reads, pane.whys = 3, list(fails)
        r = panes.LiveTransport().send(h, MSG, kind="turn")
        assert r["ok"] is False and pane.enters == 0, r
        assert says in r["error"], r["error"]
        for word in never:
            assert word not in r["error"], r["error"]
        d = r["delivery"]
        assert d["state"] == "still" and d["finish"]["cause"] == "unread"
        assert says in d["why"]

    def test_a_held_run_says_timed_out_after_n_s_in_the_hold_and_the_run_log(self, env_loop,
                                                                             codex):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card
        _write_card(ts, "tmo")
        rid = "2026-11-28_2001"
        _depart(env_loop, "tmo", rid)
        pane = CodexPane()
        h = codex(pane)
        pane.fail_enter_reads = 3                        # every try of the Enter's look fails

        class _Drv(HoldDriver):
            first = True

            def nudge(self, role, text):
                if role == "AU" and _Drv.first:
                    _Drv.first = False
                    self.calls.append((role, text))
                    from conveyor_engine import panes
                    return panes.LiveTransport().send(h, text, kind="turn")
                return super().nudge(role, text)

        held: list = []
        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "ok")]})
        sleep = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: continue"),
                           probe=lambda: held.append((runs.get_hold(rid),
                                                      ts.read_card("tmo").get("verdict"))))
        assert _engine(env_loop, "tmo", rid, drv, sleep=sleep).run() == loop.SHIPPED
        hold, verdict = held[0]
        for said in (hold["question"], str(verdict)):
            assert "timed out after 5 s" in said and "unreachable" not in said, said
            assert "every 20 s" in said and "finishes its own send by itself" in said, said
            assert "press Enter in that pane yourself" in said and 'rule tmo "continue"' in said
        assert hold["finish"]["cause"] == "unread" and hold["finish"]["every_s"] == 20.0
        assert hold["finish"]["spent"] is False and hold["finish"]["text"].startswith(
            "Your turn on coding session 2026-11-28_2001 (auditor).")
        log = runs.log_path(rid).read_text(encoding="utf-8")
        assert "timed out after 5 s" in log and "ENGINE ERROR" not in log


# ======================================================== 2. the gate's window (last rows)
def _fixture_runtime(name: str) -> str:
    return name.split("_", 1)[0]


_POPUP_FIXTURES = sorted(p for p in _FIX.glob("*.txt"))


def _bounded(screen: str, rt: str) -> str:
    """What the gate's bounded read hands it: the last rows of text ptyd (or the client) keeps."""
    return popups.text_tail(screen, popups.gate_read_rows(rt))


class TestTheGatesWindow:
    @pytest.mark.parametrize("path", _POPUP_FIXTURES, ids=lambda p: p.name)
    def test_every_fixture_reads_the_same_in_the_window(self, path):
        """Every pop-up fixture — every CATALOGUE pop-up the suite has a screen of, and the
        unknown screens — reads the same through the gate's BOUNDED read and window as on the
        whole screen, also under 300 rows of transcript."""
        rt = _fixture_runtime(path.name)
        screen = path.read_text(encoding="utf-8")
        filler = [f"  line {k} of earlier output · 1. not a menu" for k in range(300)]
        whole = popups.detect(screen, rt)
        for s in (screen, "\n".join(filler + screen.splitlines())):
            win = popups.gate_detect(_bounded(s, rt), rt)
            assert (win.state, win.id, win.target, win.cursor, popups.flat(win.draft)) == (
                whole.state, whole.id, whole.target, whole.cursor, popups.flat(whole.draft)), \
                (path.name, whole.describe(), win.describe())

    def test_every_catalogue_entry_with_a_fixture_is_still_known(self):
        named = {p.id: p for p in popups.CATALOGUE}
        checked = set()
        for path in _POPUP_FIXTURES:
            rt = _fixture_runtime(path.name)
            v = popups.gate_detect(_bounded(path.read_text(encoding="utf-8"), rt), rt)
            if v.state == "known":
                checked.add(v.id)
        assert checked and checked <= set(named), checked
        assert {"codex-rate-limit-model-switch", "codex-content-filter-rewrite"} & checked

    def test_the_inline_unknown_screens_are_still_unknown(self):
        from test_popup_guard import BARE_SELECTOR, TALL_UNKNOWN, UNKNOWN
        for screen, rt in ((UNKNOWN, "claude"), (BARE_SELECTOR, "claude"),
                           (TALL_UNKNOWN, "claude"), (TALL_UNKNOWN, "opencode")):
            assert popups.gate_detect(_bounded(screen, rt), rt).state == "unknown", rt

    def test_the_read_is_the_last_100_rows_of_text_and_whole_for_floating_clis(self):
        rows = [f"row {k}" for k in range(200)]
        s = "\n".join(rows[:150] + [""] * 50 + rows[150:])
        assert popups.gate_lines("codex") == 80 and popups.gate_read_rows("codex") == 100
        cut = popups.text_tail(s, popups.gate_read_rows("codex")).splitlines()
        assert len([r for r in cut if r.strip()]) == 100 and cut[0] == "row 100"
        assert popups.gate_read_rows("opencode") is None and popups.gate_read_rows("") is None
        assert popups.text_tail(s, None) == s

    @pytest.mark.parametrize("runtime, asked", [("claude", 100), ("codex", 100),
                                                ("opencode", None), ("", None)])
    def test_the_funnel_asks_ptyd_for_only_the_rows_it_checks(self, monkeypatch, runtime,
                                                               asked):
        """THE READ ITSELF IS BOUNDED: the funnel asks ptyd for the last rows of text it checks
        (``tail_rows``), and cuts an older ptyd's whole answer the same way — whole for a CLI that
        floats its dialogs, or an unknown one."""
        from observatory import actions, holo_terminal, ptyd_client
        screen = "\n".join([f"old {k}" for k in range(250)] + ["", "❯ ", ""])
        seen: list = []

        def _snap(sid, timeout=None, render=None, tail_rows=None):
            seen.append(tail_rows)
            return screen                                # an older ptyd: the whole screen
        monkeypatch.setattr(ptyd_client, "snapshot_checked", _snap)
        monkeypatch.setattr(ptyd_client, "input", lambda *_a, **_k: {"ok": True, "written": 1})
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "b1", "command": runtime or "zsh",
                                      "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        with holo_terminal.read_rows(100):
            assert len(holo_terminal.capture_checked("b1").splitlines()) <= 103
        seen.clear()
        actions.send_to_pane_by_id("b1", key="enter")
        assert seen == [asked]

    def test_a_value_wrapped_into_the_window_is_redacted_in_every_sink(self, monkeypatch,
                                                                      tmp_path):
        """THE REDACTION SEES ABOVE THE WINDOW: a credential's first row sits just above the gate's
        80-row window, its wrapped tail is the window's first row, and an unknown menu fills the
        window under it. The funnel's refusal, its pop-up log line and the saved screen never
        carry the head or the tail (the bounded read keeps a margin above the window, and the
        detector redacts the whole RECEIVED screen before it looks at its window)."""
        import json

        from observatory import actions, holo_terminal, ptyd_client
        popup_log.install()
        head = "API_TOKEN=FAKEtok0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH"
        tail = "IJKLMNOPQRSTFAKETAIL9876543210"
        menu = [" Pick the profile to load:",
                *[f" {'❯' if k == 1 else ' '} {k}. profile {k}" for k in range(1, 78)],
                " Enter to confirm · Esc to cancel"]
        rows = [f"older {k}" for k in range(40)] + [head, tail, *menu]
        assert len([r for r in [tail, *menu]]) == popups.GATE_LINES
        screen = "\n".join(rows)
        monkeypatch.setattr(ptyd_client, "snapshot_checked",
                            lambda sid, timeout=None, render=None, tail_rows=None: screen)
        writes: list = []
        monkeypatch.setattr(ptyd_client, "input", lambda *_a, **_k: writes.append(1) or {"ok": 1})
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "rd", "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        r = actions.send_to_pane_by_id("rd", text="continue", enter=True)
        assert r["ok"] is False and writes == [] and r["popup"]["state"] == "unknown"
        log_rows = []
        for f in sorted((tmp_path / "popup_log").glob("popups-*.jsonl")):
            log_rows += popup_log.read_lines(f)
        saved = [Path(x["screen"]).read_text(encoding="utf-8") for x in log_rows
                 if x.get("screen")]
        for blob in (r["error"], json.dumps(r["popup"]), json.dumps(log_rows), *saved):
            assert "FAKEtok" not in blob and "FAKETAIL" not in blob, blob[:400]


# =================================================== 3. finish the train's own send (helper)
def _typed_with_enter_refused(codex, pane: CodexPane, text: str = MSG):
    """The train types ``text``; its Enter's look fails every try: the line is in the box,
    its Enter never went in (the 15:39 state)."""
    from conveyor_engine import panes
    h = codex(pane)
    pane.fail_enter_reads = 3
    r = panes.LiveTransport().send(h, text, kind="turn")
    assert r["ok"] is False and pane.box == text and pane.enters == 0, r
    return h, r


class TestFinishOwnSend:
    def test_the_box_holding_only_the_trains_text_gets_one_enter(self, codex):
        from observatory import actions
        pane = CodexPane()
        _h, r = _typed_with_enter_refused(codex, pane)
        res = actions.finish_own_send("cx1", text=r["delivery"]["finish"]["text"],
                                      runtime="codex", kind="turn")
        assert res["pressed"] and res["delivered"], res
        assert pane.enters == 1 and pane.submitted == [MSG]
        again = actions.finish_own_send("cx1", text=MSG, runtime="codex", kind="turn")
        assert not again["pressed"] and again["state"] == "entered"
        assert pane.enters == 1, "never a second Enter for one message"

    def test_the_funnel_remembers_what_the_engine_typed(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        rec = actions.engine_line("cx1")
        assert rec["text"] == MSG and rec["entered"] is False
        assert actions.finish_own_send("cx1", runtime="codex")["delivered"]   # from memory

    @pytest.mark.parametrize("extra", [" x", "x ", "please also push. "])
    def test_extra_or_different_text_gets_no_enter(self, codex, extra):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        pane.box = (MSG + extra) if not extra.endswith(" ") else (extra + MSG)
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "other-text", res
        pane.box = MSG.replace("auditor status", "auditor  status")[:-1]   # one char gone
        assert not actions.finish_own_send("cx1", text=MSG, runtime="codex")["pressed"]
        assert pane.enters == 0

    @pytest.mark.parametrize("menu, state", [
        (["  Approaching rate limits", "  Switch to gpt-6-luna for lower credit usage?", "",
          "› 1. Switch to gpt-6-luna         Fast and affordable model.",
          "  2. Keep current model",
          "  3. Keep current model (never show again)  Hide future reminders", "",
          "  enter select · esc back"], "known"),
        (["  Delete the build directory?", "› 1. Yes", "  2. No", "",
          "  enter to confirm · esc to cancel"], "unknown"),
    ])
    def test_a_known_or_unknown_pop_up_gets_no_enter(self, codex, menu, state):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        pane.menu = menu
        assert popups.detect(pane.screen, "codex").state == state
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "popup", res
        assert pane.enters == 0

    def test_an_unreadable_screen_gets_no_enter(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        pane.fail_reads = 3
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "unread"
        assert "timed out after 5 s" in res["why"] and pane.enters == 0

    def test_a_submit_that_does_not_take_is_never_pressed_again(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        pane.swallow = True
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex", kind="turn")
        assert res["pressed"] and not res["delivered"]
        assert res["line"].startswith("NOT DELIVERED: text still in the box")
        for _ in range(3):
            assert not actions.finish_own_send("cx1", text=MSG, runtime="codex")["pressed"]
        assert pane.enters == 1

    @pytest.mark.parametrize("change, why", [
        (lambda p: setattr(p, "menu", ["  Delete it?", "› 1. Yes", "  2. No", "",
                                       "  enter to confirm"]), "the pane is showing"),
        (lambda p: setattr(p, "box", ""), "no longer holds exactly"),
        (lambda p: setattr(p, "box", p.box + "x"), "no longer holds exactly"),
        (lambda p: setattr(p, "box", p.box.replace("auditor status", "auditor  status")),
         "no longer holds exactly"),
    ], ids=["pop-up", "cleared", "operator-char", "extra-space"])
    def test_a_change_between_the_first_look_and_the_final_one_gets_no_enter(self, codex,
                                                                             change, why):
        """THE FINAL LOOK DECIDES (audit rework of this card): a pop-up, a cleared box, one
        character the operator added, an extra space — made after the helper's first look and
        before its final look (inside the input hold) — and the Enter is refused on that look."""
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        actions._machine_typed.clear()                   # no "look once, then finish" shortcut
        pane.on_read[pane.reads + 2] = change            # read 1: the first look; 2: the final
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "refused", res
        assert why in res["why"], res["why"]
        assert pane.enters == 0
        assert actions.engine_line("cx1")["entered"] is False   # nothing pressed: not spent

    def test_the_final_look_is_the_delivery_baseline_and_ptyd_guards_the_line(
            self, codex, monkeypatch):
        """The Enter goes to ptyd through the ``exact`` guard — the pending line's digest and the
        submitted-line count checked at the commit, under ptyd's input lock — and the delivery
        check is judged against the final look."""
        import hashlib

        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        seen: dict = {}
        real_confirm = actions.confirm_delivery

        def _confirm(pid, text, **kw):
            seen["before"] = kw.get("before")
            seen["landed"] = kw.get("landed")
            return real_confirm(pid, text, **kw)
        monkeypatch.setattr(actions, "confirm_delivery", _confirm)
        real_input = actions.ptyd_client.input

        def _input(sid, data, **kw):
            seen.setdefault("writes", []).append((data, kw.get("line_guard"), kw.get("expect")))
            return real_input(sid, data, **kw)
        monkeypatch.setattr(actions.ptyd_client, "input", _input)
        pane.on_read[pane.reads + 2] = lambda p: p.top.append("• the final look saw this")
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert res["pressed"] and res["delivered"]
        assert "the final look saw this" in seen["before"]
        # the final look proved the box held exactly the message: an emptied box after this Enter
        # is the delivery gate's OR sign (audit 2026-11-28)
        assert seen["landed"] is True
        [(data, guard, expect)] = seen["writes"]
        assert (data, guard) == (b"\r", "exact")
        assert expect["digest"] == hashlib.sha256(MSG.encode()).hexdigest() and expect["line"] == 0
        spec = expect["screen"]                          # the final look's own rows, checked
        assert spec["rows_digest"] and spec["max_row"] >= 0 and spec["cols"] == 300

    @pytest.mark.parametrize("edit, why", [
        (lambda p: p.type(" "), "a space counts"),                      # trailing: not on screen
        (lambda p: p.type("x"), "a space counts"),
    ], ids=["operator-trailing-space", "operator-char"])
    def test_operator_input_the_screen_cannot_show_is_refused_by_the_pty(self, codex, edit, why):
        """A trailing space the operator typed is trimmed from every rendered row — the screen
        cannot show it; ptyd's own record of the line can. No Enter, nothing spent."""
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        edit(pane)
        if pane.box.endswith("x"):
            pane.box = pane.box[:-1]                    # (say the CLI did not draw it yet)
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "other-text" and why in res["why"], res
        assert pane.enters == 0 and actions.engine_line("cx1")["entered"] is False

    def test_a_leading_space_after_the_prompt_glyph_is_no_wrap(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        pane.box = " " + pane.box                        # "›  Your turn …" — two spaces
        pane.runs.insert(0, ("direct_terminal", " "))
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and pane.enters == 0
        assert not popups.box_holds_exactly(popups.live_input_box(pane.screen, "codex"), MSG)

    def test_an_edit_while_the_enter_is_on_its_way_is_refused_at_the_commit(self, codex,
                                                                           monkeypatch):
        """The pane changes after every look, while the write is queued: ptyd's exact guard
        refuses it under its input lock — nothing written, the claim given back."""
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        real = pane.input

        def _late_edit(data, **kw):
            pane.runs.append(("direct_terminal", " "))   # arrives just before the Enter
            return real(data, **kw)
        pane.input = _late_edit
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "refused" and "changed" in res["why"]
        assert pane.enters == 0 and actions.engine_line("cx1")["entered"] is False

    def test_an_older_ptyd_without_the_exact_guard_gets_no_enter(self, codex, monkeypatch):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        old = dict(pane.input_log())
        old.pop("pending_digest")
        old["line_guards"] = ["empty", "own"]
        monkeypatch.setattr(actions.ptyd_client, "input_log", lambda *_a, **_k: old)
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and res["state"] == "unsupported" and pane.enters == 0

    def test_a_supplied_hold_that_expired_is_never_written_through(self, monkeypatch):
        """``_send_bytes`` with a hold token it no longer owns writes NOTHING (it used to take the
        ordinary unheld path)."""
        from observatory import actions, input_hold
        writes: list = []
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda *_a, **_k: writes.append(1) or {"ok": True, "written": 1})
        h = input_hold.hold("hx")
        input_hold.release("hx", h)                      # expired / taken over
        sink: dict = {}
        assert actions._send_bytes("hx", b"\r", sink=sink, hold_token=h) is False
        assert writes == [] and sink.get("hold_lost") is True

    def test_a_lost_reply_is_never_pressed_again(self, codex):
        """THE FIRST ENTER WENT IN AND ITS REPLY WAS LOST (a swallowing CLI keeps the text on
        screen): the outcome is unknown — spent; the next recovery finds ptyd's line empty and
        presses nothing, even with the funnel's memory gone (a restart)."""
        from observatory import actions
        pane = CodexPane(swallow=True)
        _typed_with_enter_refused(codex, pane)
        pane.lose_reply = True
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex", kind="turn")
        assert res["pressed"] and not res["delivered"] and res["state"] == "unknown", res
        assert pane.enters == 1 and pane.box == MSG
        again = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not again["pressed"] and again["state"] == "entered"
        actions._engine_lines.clear()                   # an Observatory restart
        stamp = {"system": "train", "id": "2026-11-28_0099", "role": "auditor",
                 "bodies": (MSG.split(" (auditor). ", 1)[1],)}
        third = actions.finish_own_send("cx1", text=MSG, runtime="codex", stamp=stamp)
        assert not third["pressed"] and third["state"] == "entered", third
        assert pane.enters == 1

    def test_the_claim_is_kept_before_the_write_and_given_back_only_on_zero_bytes(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        order: list = []
        real = pane.input

        def _input(data, **kw):
            order.append("write")
            return real(data, **kw)
        pane.input = _input
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex",
                                      on_commit=lambda: order.append("claim"),
                                      on_uncommit=lambda: order.append("unclaim"))
        assert res["pressed"] and order == ["claim", "write"]

    def test_a_slow_screen_read_is_waited_for_on_both_looks(self, codex, monkeypatch):
        """THE 3.3 s READ, UNCACHED: the screen changes on every read and each takes 3.3 s — the
        final look uses the gate's own read (5 s, then longer), not a short cap."""
        from observatory import actions, holo_terminal, ptyd_client
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        limits: list = []
        real = pane.read

        def _slow(*a, **k):
            limit = getattr(holo_terminal._READ_TIMEOUT, "s", None) or holo_terminal._PTYD_TIMEOUT_S
            limits.append(limit)
            pane.top.append(f"• tick {len(limits)}")    # never the same screen twice
            if limit < 3.3:
                ptyd_client._read_failure.why = f"timed out after {limit:g} s"
                return None
            return real(*a, **k)
        monkeypatch.setattr(holo_terminal, "capture_checked", _slow)
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert res["pressed"] and res["delivered"], res
        assert limits[:2] == [5.0, 5.0], limits

    def test_two_concurrent_recoveries_press_one_enter(self, codex, monkeypatch):
        """THE ONE-SHOT IS CHECKED AT THE COMMIT, under a per-pane lock: two recoveries racing on
        a pane whose CLI swallows the Enter press it ONCE between them."""
        import threading

        from observatory import actions
        pane = CodexPane(swallow=True)
        _typed_with_enter_refused(codex, pane)
        gate = threading.Barrier(2)
        real = actions.gate_screen

        def _slow(pid, **kw):
            try:
                gate.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
            return real(pid, **kw)
        monkeypatch.setattr(actions, "gate_screen", _slow)
        out: list = []
        threads = [threading.Thread(target=lambda: out.append(actions.finish_own_send(
            "cx1", text=MSG, runtime="codex"))) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert pane.enters == 1, pane.bytes
        assert sorted(bool(r["pressed"]) for r in out) == [False, True]
        for _ in range(2):
            assert not actions.finish_own_send("cx1", text=MSG, runtime="codex")["pressed"]
        assert pane.enters == 1

    def test_a_persons_draft_is_never_finished(self, codex):
        """Text the engine never typed into this pane gets no Enter — even when a caller names
        it: the funnel's own memory of the engine's line must agree."""
        from observatory import actions
        pane = CodexPane(box="git push --force origin main")
        codex(pane)
        assert not actions.finish_own_send("cx1", runtime="codex")["pressed"]
        res = actions.finish_own_send("cx1", text="git push --force origin main", runtime="codex")
        assert not res["pressed"] and "no turn stamp" in res["why"]
        stamp = {"system": "train", "id": "R1", "role": "auditor", "bodies": ("x",)}
        res = actions.finish_own_send("cx1", text="git push --force origin main", runtime="codex",
                                      stamp=stamp)
        assert not res["pressed"] and "does not carry this pane's own turn stamp" in res["why"]
        assert pane.enters == 0

    def test_a_line_typed_since_is_not_the_one_finished(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        res = actions.finish_own_send("cx1", text="an older message", runtime="codex")
        assert not res["pressed"] and pane.enters == 0


# ============================================ 3. the train's hold finishes its own send itself
class _Clock:
    """A fake wall clock the loop's sleep advances."""

    def __init__(self, t: float, step: float = 5.0):
        self.t, self.step = t, step

    def now(self) -> float:
        return self.t

    def sleep(self, *_a) -> None:
        self.t += self.step


def _finishing_driver(rid, script, h, *, respond_on_finish=True, live_au=False):
    from conveyor_engine import loop, panes
    from test_conveyor_hold_resume import HoldDriver

    class _Drv(HoldDriver):
        first = True
        finishes: list = []

        def pane_id(self, role):
            return h.session_id if role == "AU" else f"pane:{role}"

        def nudge(self, role, text):
            if role == "AU" and (self.first or live_au):
                # the LIVE TRANSPORT (types, looks, re-checks, then a separate Enter) — with
                # ``live_au`` every auditor message goes this way, the standalone ruling too
                self.first = False
                self.calls.append((role, text))
                return panes.LiveTransport().send(h, text, kind="turn")
            return super().nudge(role, text)

        def finish_send(self, pane_id, **kw):
            r = loop.LiveDriver.finish_send(self, pane_id, **kw)
            self.finishes.append(r)
            if r.get("delivered") and respond_on_finish:
                self._respond("AU")              # the auditor works the turn it now has
            return r

        def pane_ready(self, pane_id, runtime=""):
            return loop.LiveDriver.pane_ready(self, pane_id, runtime)

    return _Drv(rid, script)


class TestTheHoldFinishesItsOwnSend:
    def _run(self, env_loop, codex, slug, rid, pane, *, respond_on_finish=True, rule_at=None,
             hook=None, au=(("verdict", "PASS"),), sensor=None, live_au=False, drv_hook=None):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, slug)
        _depart(env_loop, slug, rid)
        h = codex(pane)
        if hook is not None:
            hook(pane, rid)
        pane.fail_enter_reads = 3                        # the Enter's look fails every try
        drv = _finishing_driver(rid, {"CO": [("done", "v1")], "AU": list(au),
                                      "SU": [("verdict", "PASS", "ok")]}, h,
                                respond_on_finish=respond_on_finish, live_au=live_au)
        if drv_hook is not None:
            drv_hook(drv, pane)
        clock = _Clock(time.time())
        held: list = []

        def _sleep(*_a):
            clock.sleep()
            if runs.is_held(rid):
                held.append(runs.get_hold(rid))
                if rule_at is not None and len(held) == rule_at:
                    from test_conveyor_hold_resume import operator_rules
                    operator_rules(rid, "OPERATOR RULING: I pressed Enter")
        eng = loop.ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=sensor(drv, pane) if sensor else FakeSensor(),
                                clock=clock.now, sleep=_sleep)
        status = eng.run()
        return status, drv, held, runs.log_path(rid).read_text(encoding="utf-8")

    def test_one_enter_the_trace_line_and_the_run_goes_on_without_a_ruling(self, env_loop,
                                                                           codex):
        from conveyor_engine import loop
        pane = CodexPane()
        status, drv, held, log = self._run(env_loop, codex, "fin1", "2026-11-28_2101", pane)
        assert status == loop.SHIPPED
        assert pane.enters == 1 and pane.submitted[0].startswith("Your turn on coding session "
                                                                 "2026-11-28_2101 (auditor).")
        typed = b"".join(b for b in pane.bytes if b not in (b"\x15", b"\r")).decode()
        assert typed == pane.submitted[0], "the line was typed again"
        line = ("pressed Enter for the train's own message on the AU pane: the box held only the "
                "train's text, no pop-up")
        assert log.count(line) == 1, log
        assert "OPERATOR RULING" not in log
        assert held and held[0]["source"] == "not_delivered" and held[0]["finish"]["cause"] == \
            "unread"
        au_turns = [c for c in drv.calls if c[0] == "AU"]
        assert len(au_turns) == 1, "the finished turn was typed again"

    def test_a_submit_that_does_not_take_stays_held_and_is_never_pressed_again(self, env_loop,
                                                                              codex):
        from conveyor_engine import loop
        pane = CodexPane(swallow=True)
        status, drv, held, log = self._run(env_loop, codex, "fin2", "2026-11-28_2102", pane,
                                           rule_at=12)
        assert status == loop.SHIPPED                     # the operator's ruling still works
        assert pane.enters == 1
        assert sum(1 for f in drv.finishes if f.get("pressed")) == 1
        assert "it is never pressed again; the run stays held for you" in log
        assert "OPERATOR RULING: I pressed Enter" in log

    def test_extra_text_typed_into_the_box_gets_no_enter_and_stays_held(self, env_loop, codex,
                                                                        monkeypatch):
        from conveyor_engine import loop
        pane = CodexPane()
        real_finish = loop.LiveDriver.finish_send

        def _operator_typed(self, pane_id, **kw):
            if pane.box and not pane.box.endswith(" x"):
                pane.box += " x"                          # one character the operator added
            return real_finish(self, pane_id, **kw)
        monkeypatch.setattr(loop.LiveDriver, "finish_send", _operator_typed)
        status, drv, held, log = self._run(env_loop, codex, "fin3", "2026-11-28_2103", pane,
                                           rule_at=12)
        assert status == loop.SHIPPED and pane.enters == 0
        assert drv.finishes and not any(f.get("pressed") for f in drv.finishes)
        assert {f["state"] for f in drv.finishes} == {"other-text"}
        assert "pressed Enter for the train's own message" not in log
        assert "OPERATOR RULING: I pressed Enter" in log

    def test_a_pop_up_on_the_pane_gets_no_enter_and_stays_held(self, env_loop, codex,
                                                               monkeypatch):
        from conveyor_engine import loop
        pane = CodexPane()
        real_finish = loop.LiveDriver.finish_send

        def _menu(self, pane_id, **kw):
            pane.menu = ["  Delete it?", "› 1. Yes", "  2. No", "", "  enter to confirm"]
            return real_finish(self, pane_id, **kw)
        monkeypatch.setattr(loop.LiveDriver, "finish_send", _menu)
        status, drv, held, log = self._run(env_loop, codex, "fin4", "2026-11-28_2104", pane,
                                           rule_at=12)
        assert status == loop.SHIPPED
        assert pane.enters == 0 and not any(f.get("pressed") for f in drv.finishes)
        assert [f["state"] for f in drv.finishes][:1] == ["popup"]


class TestNothingTypedResumesByItself:
    def test_a_read_that_failed_before_the_first_write_sends_the_line_once_it_reads(
            self, env_loop, codex):
        """The gate could not read the screen before the train's FIRST write (its C-u): nothing
        of the turn went in. The hold says so, looks every 20 s, and once the pane reads with no
        pop-up and an empty box the turn goes on — its message is typed then, once."""
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import HoldDriver
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, "res1")
        rid = "2026-11-28_2301"
        _depart(env_loop, "res1", rid)
        pane = CodexPane()
        h = codex(pane)
        pane.fail_reads = 3                              # the C-u's look: every try fails

        class _Drv(HoldDriver):
            sends = 0

            def pane_id(self, role):
                return h.session_id if role == "AU" else f"pane:{role}"

            def nudge(self, role, text):
                if role != "AU":
                    return super().nudge(role, text)
                self.calls.append((role, text))
                _Drv.sends += 1
                r = panes.LiveTransport().send(h, text, kind="turn")
                if r.get("ok"):
                    self._respond("AU")
                return r

            def finish_send(self, pane_id, **kw):
                return loop.LiveDriver.finish_send(self, pane_id, **kw)

            def pane_ready(self, pane_id, runtime=""):
                return loop.LiveDriver.pane_ready(self, pane_id, runtime)

        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "ok")]})
        clock = _Clock(time.time())
        held: list = []

        def _sleep(*_a):
            clock.sleep()
            if runs.is_held(rid):
                held.append((runs.get_hold(rid), ts.read_card("res1").get("verdict")))
        eng = loop.ConveyorLoop(card=ts.read_card("res1"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), clock=clock.now, sleep=_sleep)
        assert eng.run() == loop.SHIPPED
        hold, verdict = held[0]
        assert hold["finish"]["cause"] == "resume"
        assert "timed out after 5 s" in hold["question"] and "nothing of the turn message was " \
            "typed" in hold["question"] and "every 20 s" in hold["question"], hold["question"]
        assert _Drv.sends == 2 and pane.enters == 1 and len(pane.submitted) == 1
        log = runs.log_path(rid).read_text(encoding="utf-8")
        assert "the AU pane reads again, shows no pop-up and its box is empty" in log
        assert "OPERATOR RULING" not in log


# ===================================================== 4. the same helper for every sender
class TestEverySenderTheSame:
    def test_the_loop_engine_word_is_retried_and_finished_by_the_shared_helper(self, codex,
                                                                               monkeypatch):
        from loop_engine import sender
        from observatory import actions
        pane = CodexPane()
        codex(pane)
        pane.fail_enter_reads = 1                        # once: the retry reads it
        r = sender.send_word("cx1", "continue", ["continue"])
        assert r["ok"] and r["delivery"]["line"] == "DELIVERED" and pane.enters == 1
        # every try fails: NOT DELIVERED, unresolved, then FINISHED by the shared helper
        pane.fail_enter_reads = 3
        r = sender.send_word("cx1", "continue", ["continue"])
        assert r["reason"] == "not_delivered" and pane.box == "continue" and pane.enters == 1
        calls: list = []
        real = actions.finish_own_send
        monkeypatch.setattr(actions, "finish_own_send",
                            lambda *a, **k: calls.append(k) or real(*a, **k))
        r = sender.send_word("cx1", "continue", ["continue"])     # too soon: not looked yet
        assert r["reason"] == "not_delivered" and not calls
        sender._unresolved["cx1"]["looked"] -= actions.FINISH_EVERY_S
        r = sender.send_word("cx1", "continue", ["continue"])
        assert r["ok"] and r["reason"] == "finished" and r["delivery"]["delivered"], r
        assert pane.enters == 2 and pane.submitted == ["continue", "continue"]
        assert calls and calls[0]["by"] == "the loop engine"
        assert "cx1" not in sender._unresolved

    def test_the_crew_deck_driver_is_retried_and_finished_by_the_shared_helper(self, codex,
                                                                               monkeypatch):
        from crew import drive
        from observatory import actions
        for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE",
                     "_LANDED_POLL_S"):
            monkeypatch.setattr(drive, name, 0.0)
        monkeypatch.setattr(actions, "FINISH_EVERY_S", 0.0)
        drive._pending.clear()
        drive._finishable.clear()
        msg = MSG.replace("coding session 2026-11-28_0099", "crew crew-1")
        pane = CodexPane()
        codex(pane)
        pane.fail_enter_reads = 1
        r = asyncio.run(drive.brief("cx1", msg))
        assert r["ok"] and r["delivery"]["line"] == "DELIVERED" and pane.enters == 1
        calls: list = []
        real = actions.finish_own_send
        monkeypatch.setattr(actions, "finish_own_send",
                            lambda *a, **k: calls.append(k) or real(*a, **k))
        pane.fail_enter_reads = 3
        r = asyncio.run(drive.brief("cx1", msg))
        assert r["ok"] and r["delivery"]["delivered"], r
        assert pane.enters == 2 and pane.submitted == [msg, msg]
        assert calls and calls[0]["by"] == "the Crew Deck driver"

    def test_the_crew_deck_driver_never_presses_twice(self, codex, monkeypatch):
        from crew import drive
        from observatory import actions
        for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE",
                     "_LANDED_POLL_S"):
            monkeypatch.setattr(drive, name, 0.0)
        monkeypatch.setattr(actions, "FINISH_EVERY_S", 0.0)
        drive._pending.clear()
        drive._finishable.clear()
        pane = CodexPane(swallow=True)
        codex(pane)
        pane.fail_enter_reads = 3
        r = asyncio.run(drive.brief("cx1", "carry on with the plan"))
        assert not r["ok"] and r["held"] and pane.enters == 1
        r = asyncio.run(drive.brief("cx1", "carry on with the plan"))
        assert not r["ok"] and pane.enters == 1, "a second Enter for one message"

    def test_all_three_senders_use_the_one_helper(self):
        import inspect

        from conveyor_engine import loop
        from crew import drive
        from loop_engine import sender
        for mod in (loop, drive, sender):
            src = inspect.getsource(mod)
            assert "finish_own_send" in src, mod.__name__
            assert "box_holds_exactly" not in src, f"{mod.__name__} keeps its own copy"


# ===================================================================== 6. the turn stamp
class TestTheTurnStamp:
    def test_the_train_and_the_crew_deck_start_with_the_stamp(self, tmp_path):
        from conveyor_engine import briefings, loop
        import types

        from crew import roles
        ctx = loop.RunContext(run_id="2026-11-28_0002", run_dir=str(tmp_path), workspace="/w")
        t = briefings.turn_prompt("AU", ctx, "a note")
        assert t.startswith("Your turn on coding session 2026-11-28_0002 (auditor). Run `")
        assert turn_stamp.parse(t) == turn_stamp.Stamp("train", "2026-11-28_0002", "auditor")
        crew = types.SimpleNamespace(crew_id="crew-2026-11-28_0001", workspace="/w")
        c = roles.turn_prompt("coder", crew, tmp_path, is_ai=True)
        assert c.startswith("Your turn on crew crew-2026-11-28_0001 (coder). Run `")
        assert turn_stamp.parse(c).system == "crew"
        assert not roles.turn_prompt("tester", crew, tmp_path, is_ai=False).startswith("Your")

    def test_the_wording_after_the_stamp_is_unchanged(self, tmp_path):
        from conveyor_engine import briefings, loop
        from common.role_cli import role_command
        ctx = loop.RunContext(run_id="R1", run_dir=str(tmp_path), workspace="/w")
        cmd = role_command(ctx.run_dir, "coder")
        assert briefings.turn_prompt("CO", ctx) == (
            f"Your turn on coding session R1 (coder). Run `{cmd} status` to see new log entries, "
            f"do your part in /w, then log your result with `{cmd}`.")

    BODY = "Run `x status` to see new log entries, do your part in /w, then log your result with `x`."

    def _rec(self, text, *, rid="R1", role="auditor"):
        return turn_stamp.recognise(text, "train", rid, role, bodies=(self.BODY,))

    def test_the_recogniser_accepts_this_panes_own_stamp_only(self):
        own = turn_stamp.stamped("train", "R1", "auditor", self.BODY)
        assert self._rec(own)
        assert self._rec(own.replace(" do your", "\ndo your"))          # wrapped by the CLI
        assert not self._rec(turn_stamp.stamped("train", "R2", "auditor", self.BODY))
        assert not self._rec(turn_stamp.stamped("train", "R1", "coder", self.BODY))
        assert not self._rec(turn_stamp.stamped("crew", "R1", "auditor", self.BODY))
        assert not self._rec("ok " + own)
        assert not self._rec(own + " and push")
        assert not self._rec(own + " " + own)
        assert not turn_stamp.recognise(own, "train", "R1", "auditor")   # no wording: nothing

    def test_a_stamp_quoted_above_the_box_is_not_the_boxs_text(self, codex):
        from observatory import actions
        own = turn_stamp.stamped("train", "R1", "auditor", self.BODY)
        pane = CodexPane(top=["• The train wrote:", f"  {own}"], box="")
        codex(pane)
        stamp = {"system": "train", "id": "R1", "role": "auditor", "bodies": (self.BODY,)}
        res = actions.finish_own_send("cx1", runtime="codex", stamp=stamp)
        assert not res["pressed"] and res["state"] == "empty"
        pane.box = "fix the tests"
        assert not actions.finish_own_send("cx1", runtime="codex", stamp=stamp)["pressed"]
        assert pane.enters == 0

    def test_with_the_memory_gone_one_own_stamped_message_is_finished(self, codex):
        from observatory import actions
        own = turn_stamp.stamped("train", "R1", "auditor", self.BODY)
        pane = CodexPane(box=own)
        codex(pane)
        stamp = {"system": "train", "id": "R1", "role": "auditor", "bodies": (self.BODY,)}
        other = dict(stamp, id="R2")
        assert not actions.finish_own_send("cx1", runtime="codex", stamp=other)["pressed"]
        res = actions.finish_own_send("cx1", runtime="codex", stamp=stamp)
        assert res["pressed"] and res["delivered"] and pane.enters == 1
        pane.box = own                                    # back in the box: never again
        assert not actions.finish_own_send("cx1", runtime="codex", stamp=stamp)["pressed"]
        assert pane.enters == 1


# =========================================== 7. a used-up quota is a WAIT, never an ENGINE ERROR
HARD = ("■ You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
        "https://chatgpt.com/settings/usage to purchase more credits or try again at 7:35 PM.")
FIVE = "⚠ Heads up, you have less than 5% of your 5h limit left. Run /status for a breakdown."


class TestTheNoticeRule:
    def test_the_hard_limit_line_is_a_notice_and_the_5_percent_one_still_is(self):
        assert popups.notice_line(HARD) and popups.notice_line(FIVE)
        for line in ("You've reached your usage limit. Try again in 2 hours.",
                     "Usage limit reached — buy more credits at https://example.com/usage",
                     "  ■ Quota limit reached for this account"):
            assert popups.notice_line(line), line

    @pytest.mark.parametrize("asks", [
        "You've hit your usage limit. Upgrade now? (y/n)",
        "You've hit your usage limit — press Enter to upgrade",
        "Usage limit reached. Choose: 1. Upgrade  2. Wait",
        "1. Upgrade to Pro (hit your usage limit)",
    ])
    def test_a_limit_line_that_asks_is_never_excused(self, asks):
        assert not popups.notice_line(asks)

    def test_the_trains_own_text_stays_its_own_when_the_limit_lines_appear(self):
        """The 0004 cause: the banner appeared above the box between the train's writes, read as
        a new context, and the train's own text became "a draft the suite did not type"."""
        from observatory import actions
        lines = OWN_TURN_SCREEN.splitlines()
        before = "\n".join(ln for ln in lines if ln not in (FIVE, HARD))
        box = popups.live_input_box(before, "codex")
        assert box is not None and not box.ready
        start = before.replace("\n".join(lines[-6:-4]), "› ")            # the box before typing
        actions._note_machine_write("q1", TURN_0004.encode(), TURN_0004.encode(), screen=start)
        v = popups.detect(OWN_TURN_SCREEN, "codex")
        assert v.state == "unknown" and popups.flat(v.draft) == popups.flat(TURN_0004)
        owned, why, _mine = actions.draft_ownership("q1", v, OWN_TURN_SCREEN)
        assert owned, why

    def test_a_wrapped_banner_is_excused_row_by_row(self):
        narrow = textwrap.wrap(HARD, 100)
        assert len(narrow) == 2
        screen = "\n".join(["x" * 100, *narrow, "› go on", "", STATUS])
        above, _below = popups.input_context(screen)
        assert all("credits" not in ln and "usage" not in ln for ln in above), above


class TestQuotaDetection:
    def test_the_0004_screen_is_codex_usage_limit_resets_at_19_35(self):
        from conveyor_engine import quota
        q = quota.used_up_quota(OWN_TURN_SCREEN, "codex", now=AT_1642)
        assert q is not None and q.from_reset
        assert q.label("AU") == "codex on the AU pane, usage limit, resets at 19:35"
        assert q.resume_at == pytest.approx(datetime(2026, 11, 27, 19, 38).timestamp(), abs=1)
        assert quota.used_up_quota(MIDTURN_EXCERPT, "codex", now=AT_1642).label("AU") == \
            "codex on the AU pane, usage limit, resets at 19:35"

    def test_a_wrapped_banner_still_yields_its_reset_time(self):
        """The terminal wrapped the banner at the pane's margin (a narrow tile): the loop
        engine's merged soft-wrapped lines read it as one line, so its clock is found."""
        from conveyor_engine import quota
        rows = [HARD[:100], HARD[100:]]
        assert "try again" not in rows[0] and "7:35 PM" in rows[1]
        screen = "\n".join(["─" * 100, *rows, "", "› ", "", STATUS])
        q = quota.used_up_quota(screen, "codex", now=AT_1642)
        assert q is not None and q.resets() == "resets at 19:35", rows

    def test_no_reset_time_waits_the_back_off(self):
        from conveyor_engine import quota
        s = "■ You've hit your usage limit. Upgrade to Plus to continue using Codex.\n› \n\n" + STATUS
        q0 = quota.used_up_quota(s, "codex", now=AT_1642)
        q1 = quota.used_up_quota(s, "codex", now=AT_1642, attempt=1)
        assert q0.reset_at is None and q0.wait_s == 3 * 3600 and q1.wait_s == 6 * 3600
        assert q0.resets() == "no reset time on screen — waiting 3 h (back-off)"

    @pytest.mark.parametrize("line", [
        "⚠ weekly limit: 18% left · /status",
        "  5h limit: [████████░░] 80% used (resets 22:41)",
        FIVE,
        "The tests hit a timeout; the API usage page explains rate limits.",
    ])
    def test_a_status_of_what_is_left_is_no_quota_wait(self, line):
        from conveyor_engine import quota
        assert quota.used_up_quota(f"{line}\n› \n\n{STATUS}", "codex", now=AT_1642) is None

    def test_claudes_session_limit_banner_drives_the_same_wait(self):
        from conveyor_engine import quota
        s = "● You've hit your session limit · resets 9pm (Europe/Athens)\n\n─────\n❯ \n─────"
        q = quota.used_up_quota(s, "claude", now=AT_1642)
        assert q is not None and q.kind == "session limit" and q.from_reset

    def test_the_claude_limit_panel_stays_a_pop_up_answered_stop_and_wait(self):
        p = popups.entry("claude-limit-panel")
        assert p is not None and p.answer == "Stop and wait for limit to reset"
        assert p.kind in popups.ANSWERABLE


class _QuotaPane(CodexPane):
    """The 0004 screen: the banner above codex's box, which the train's turn went into."""

    def __init__(self):
        super().__init__(top=OWN_TURN_SCREEN.splitlines()[:9], notices=[FIVE, "", HARD],
                         width=298)


class TestTheQuotaWait:
    def test_the_0004_screen_is_a_quota_wait_and_the_reset_finishes_the_send(self, env_loop,
                                                                           codex, monkeypatch):
        """The guard did not count the box's text as the train's (its record was gone): the hold
        is a QUOTA WAIT — codex, the AU pane, 19:35 — never an ENGINE ERROR, and at the (fake)
        reset the train presses Enter ONCE on its own text and the run goes on by itself."""
        import train_store as ts
        from conveyor_engine import loop, runs
        from observatory import actions
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, "quota")
        rid = "2026-11-27_0004"
        _depart(env_loop, "quota", rid)
        pane = _QuotaPane()
        h = codex(pane)
        real_send = actions.send_to_pane_by_id

        def _send(pid, **kw):
            r = real_send(pid, **kw)
            if kw.get("key") == "enter" and pane.box and not pane.submitted and \
                    not getattr(actions._finishing, "decl", None):
                actions.forget_machine_typing(pid, why="(the record was gone at 16:42)")
            return r
        drv = _finishing_driver(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                                      "SU": [("verdict", "PASS", "ok")]}, h)
        drv.screen = lambda role: pane.screen if role == "AU" else ""
        clock = _Clock(AT_1642, step=600.0)
        holds: list = []

        def _sleep(*_a):
            clock.sleep()
            if runs.is_held(rid):
                holds.append((runs.get_hold(rid), ts.read_card("quota").get("verdict")))
        # the Enter is refused as "text the suite did not type": its record was dropped right
        # before the Enter's look (the 16:42 state), and the screen shows the used-up quota
        monkeypatch.setattr(actions, "_own_typing_in_progress", lambda *_a: False)
        orig_refusal = actions._popup_write_refusal

        def _refusal(target, data):
            if data == b"\r" and not getattr(actions._finishing, "decl", None):
                actions.forget_machine_typing(target, why="a ready input box was seen")
            return orig_refusal(target, data)
        monkeypatch.setattr(actions, "_popup_write_refusal", _refusal)
        eng = loop.ConveyorLoop(card=ts.read_card("quota"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), clock=clock.now, sleep=_sleep)
        assert eng.run() == loop.SHIPPED
        hold, verdict = holds[0]
        assert hold["source"] == "quota", hold
        assert str(verdict).startswith(
            "WAITING FOR QUOTA: codex on the AU pane, usage limit, resets at 19:35"), verdict
        assert "ENGINE ERROR" not in str(verdict) and "ENGINE ERROR" not in \
            runs.log_path(rid).read_text(encoding="utf-8")
        assert hold["quota"]["resume_at"] == pytest.approx(
            datetime(2026, 11, 27, 19, 38).timestamp(), abs=1)
        assert pane.enters == 1 and len(pane.submitted) == 1
        log = runs.log_path(rid).read_text(encoding="utf-8")
        assert log.count("pressed Enter for the train's own message on the AU pane: the box held "
                         "only the train's text, no pop-up") == 1
        assert "quota back on the AU pane" in log and "OPERATOR RULING" not in log
        presses = [f for f in drv.finishes if f.get("pressed")]
        assert len(presses) == 1 and clock.t >= AT_1938 - 600

    def test_the_midturn_excerpt_is_a_quota_wait_never_an_engine_error(self, env_loop):
        """The guard's own excerpt of 16:42 (a transcript row read as a box): mid-turn, the
        pane is a QUOTA WAIT; at the reset its box is no ready box, so it stays held for the
        operator (the safety rule) — and the operator's ruling works."""
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, operator_rules
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, "qmid")
        rid = "2026-11-28_2201"
        _depart(env_loop, "qmid", rid)

        class _Drv(HoldDriver):
            silent = True

            def nudge(self, role, text):
                if role == "AU" and _Drv.silent:
                    _Drv.silent = False
                    self.calls.append((role, text))
                    return {"ok": True, "sent": True,
                            "delivery": {"delivered": True, "line": "DELIVERED"}}
                return super().nudge(role, text)

            def screen(self, role):
                return MIDTURN_EXCERPT if role == "AU" and not _Drv.silent else ""

            def pane_ready(self, pane_id, runtime=""):
                return loop.LiveDriver.pane_ready(self, pane_id, runtime)

        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "ok")]})
        clock = _Clock(AT_1642, step=600.0)
        holds: list = []

        def _sleep(*_a):
            clock.sleep()
            if runs.is_held(rid):
                holds.append((runs.get_hold(rid), ts.read_card("qmid").get("verdict")))
                if clock.t > AT_1938 + 3600 and len(holds) and not any(
                        "RULING" in str(h) for h in holds[-1:]):
                    operator_rules(rid, "OPERATOR RULING: continue")

        import observatory.actions as actions
        actions_gate = actions.gate_screen
        actions.gate_screen = lambda pid: (MIDTURN_EXCERPT, "")
        try:
            eng = loop.ConveyorLoop(card=ts.read_card("qmid"), ctx=_ctx(env_loop, rid),
                                    driver=drv, sensor=FakeSensor(), clock=clock.now,
                                    sleep=_sleep)
            assert eng.run() == loop.SHIPPED
        finally:
            actions.gate_screen = actions_gate
        hold, verdict = holds[0]
        assert hold["source"] == "quota" and str(verdict).startswith(
            "WAITING FOR QUOTA: codex on the AU pane, usage limit, resets at 19:35")
        log = runs.log_path(rid).read_text(encoding="utf-8")
        assert "ENGINE ERROR" not in log
        assert "the reset time has passed, but the AU pane cannot take the train's line yet" in log


# ============================================ audit rework #1 — findings 3, 4, 5 of the audit
class TestExactStampAfterARestart:
    BODY = TestTheTurnStamp.BODY

    def _box(self, codex, box):
        pane = CodexPane(box=box)
        codex(pane)
        return pane, {"system": "train", "id": "R1", "role": "auditor", "bodies": (self.BODY,)}

    @pytest.mark.parametrize("edit", [
        lambda t: t.replace("see new", "see  new"),               # an extra internal space
        lambda t: t.replace("see new", "seenew"),                 # a deleted word separator
        lambda t: t.replace("(auditor).", "(auditor). "),         # a space more at a join
    ], ids=["extra-space", "deleted-separator", "space-at-join"])
    def test_no_memory_an_edited_stamped_message_gets_no_enter(self, codex, edit):
        from observatory import actions
        own = turn_stamp.stamped("train", "R1", "auditor", self.BODY)
        pane, stamp = self._box(codex, edit(own))
        assert not actions.finish_own_send("cx1", runtime="codex", stamp=stamp)["pressed"]
        assert not actions.finish_own_send("cx1", text=own, runtime="codex",
                                           stamp=stamp)["pressed"]
        assert pane.enters == 0

    def test_no_memory_the_remembered_stamped_text_is_finished_exactly(self, codex):
        """The train remembers its text (its hold, run.json) but the funnel's memory is gone: the
        text must carry THIS pane's stamp and the box must hold exactly it."""
        from observatory import actions
        own = turn_stamp.stamped("train", "R1", "auditor", self.BODY + " A ruling note.")
        pane, stamp = self._box(codex, own)
        other = dict(stamp, role="coder")
        assert not actions.finish_own_send("cx1", text=own, runtime="codex",
                                           stamp=other)["pressed"]
        res = actions.finish_own_send("cx1", text=own, runtime="codex", stamp=stamp)
        assert res["pressed"] and res["delivered"] and pane.enters == 1


class TestTheResumedDriver:
    """``trainctl resume`` after an Observatory restart: the last driver's hold record (run.json)
    says the AU pane still holds the train's own turn message, its Enter never pressed (or
    pressed once). The resumed driver looks at that pane before anything is typed."""

    def _resume(self, env_loop, codex, slug, rid, *, box_edit=None, spent=False, note="",
                au=(("verdict", "PASS"),), respond_on_finish=True, drv_hook=None):
        import train_store as ts
        from conveyor_engine import briefings, loop, runs
        from test_conveyor_hold_resume import operator_rules
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        from observatory import actions
        _write_card(ts, slug)
        _depart(env_loop, slug, rid)
        ctx = _ctx(env_loop, rid)
        text = briefings.turn_prompt("AU", ctx)
        pane = CodexPane(box=box_edit(text) if box_edit else text)
        h = codex(pane)
        actions._engine_lines.clear()                    # the restart: no funnel memory
        runs.set_hold(rid, {"question": "q", "to": "AU", "grant": 0, "index": 0,
                            "source": "not_delivered",
                            "finish": {"cause": "unread", "kind": "turn", "runtime": "codex",
                                       "pane": h.session_id, "spent": spent, "text": text}},
                      status="blocked")
        drv = _finishing_driver(rid, {"AU": list(au),
                                      "SU": [("verdict", "PASS", "ok")]}, h,
                                respond_on_finish=respond_on_finish)
        if drv_hook is not None:
            drv_hook(drv, pane)
        if note:
            drv.first = False             # what the loop sends next is answered by the script
        clock = _Clock(time.time())
        holds: list = []

        def _sleep(*_a):
            clock.sleep()
            if runs.is_held(rid):
                holds.append(runs.get_hold(rid))
                if len(holds) == 3:
                    operator_rules(rid, "OPERATOR RULING: handled by hand")
        eng = loop.ConveyorLoop(card=ts.read_card(slug), ctx=ctx, driver=drv,
                                sensor=FakeSensor(), clock=clock.now, sleep=_sleep)
        status = eng.resume("AU", note=note)
        return status, pane, drv, holds, runs.log_path(rid).read_text(encoding="utf-8")

    def test_an_intact_message_gets_one_enter_and_is_not_typed_again(self, env_loop, codex):
        from conveyor_engine import loop, runs
        status, pane, drv, holds, log = self._resume(env_loop, codex, "res-ok",
                                                     "2026-11-28_2401")
        assert status == loop.SHIPPED and pane.enters == 1 and len(pane.submitted) == 1
        assert "(left there before the resume)" in log and not holds
        assert not [c for c in drv.calls if c[0] == "AU"], "the turn was typed again"
        assert runs.get_hold("2026-11-28_2401")["finish"]["spent"] is True

    def test_a_ruling_the_resume_carries_reaches_the_role_on_its_own(self, env_loop, codex):
        """audit rework #9: the resume carries an operator ruling AND the pane still holds the
        train's own turn message. Its one Enter goes in — and the ruling is not dropped with the
        finished turn: it goes to the auditor as its OWN message (the turn is not typed again)."""
        from conveyor_engine import loop
        rid = "2026-11-28_2409"
        note = "The OPERATOR ruled on the HOLD — follow this ruling verbatim: re-check fixture B"
        status, pane, drv, holds, log = self._resume(
            env_loop, codex, "res-rul", rid, note=note,
            au=(("verdict", "PASS"), ("verdict", "PASS")))
        assert status == loop.SHIPPED and pane.enters == 1 and len(pane.submitted) == 1
        au = [text for role, text in drv.calls if role == "AU"]
        assert len(au) == 1, au
        assert au[0].startswith(f"Your turn on coding session {rid} (auditor).")
        assert "re-check fixture B" in au[0] and "to see new log entries" not in au[0], au[0]

    def test_an_edited_message_gets_no_enter(self, env_loop, codex):
        from conveyor_engine import loop
        status, pane, drv, holds, log = self._resume(
            env_loop, codex, "res-ed", "2026-11-28_2402",
            box_edit=lambda t: t.replace("see new", "see  new"))
        assert status == loop.SHIPPED and pane.enters == 0
        assert not any(f.get("pressed") for f in drv.finishes)
        assert holds, "the box held other text: the operator decides"

    def test_an_already_entered_message_is_never_pressed_again(self, env_loop, codex):
        from conveyor_engine import loop
        status, pane, drv, holds, log = self._resume(env_loop, codex, "res-sp",
                                                     "2026-11-28_2403", spent=True)
        assert status == loop.SHIPPED and pane.enters == 0
        assert not drv.finishes, "a spent finish was looked at again"


_EXHAUSTED = {
    "individual_quota_reached_relative_reset": "Individual quota reached. Resets in 4h59m.",
    "session_limit_with_clock_reset": "⚠ Session limit reached · resets 9:00 PM",
    "session_limit_no_reset_time": "API Error: 429 — usage limit exceeded for this account",
    "quota_limit_with_reset_text": "Usage quota exceeded. Try again in 2h.",
    "plan_or_subscription_limit": "Subscription limit reached for this workspace.",
    "claude_code_session_limit_with_clock_reset":
        "You've hit your session limit · resets 5:50pm (Europe/Athens)",
    "codex_cli_session_limit_with_clock_reset": HARD,
    "opencode_zen_free_tier_limit": "Free usage exceeded, subscribe to Go",
    "opencode_zen_go_limit_with_retry_after": "Go limit reached. It will reset in 3 hours",
    "opencode_subscription_quota_429": "Error: 429 subscription-quota: try later",
    "antigravity_starter_quota_no_reset": "Model quota exhausted (Antigravity Starter Quota)",
    "gemini_cli_usage_limit_clock_reset":
        "Usage limit reached for gemini-2.5-pro. Access resets at 4:00 PM.",
    "gemini_cli_resource_exhausted_429":
        "RESOURCE_EXHAUSTED: Resource has been exhausted (e.g. check quota).",
    "hermes_usage_limit_or_billing": "API Error: 402 Payment Required",
    "hermes_provider_plan_quota_exhausted": "Token Plan usage limit reached",
    "grok_credits_or_monthly_spend_limit": "Your team has used all available credits",
    "kimi_tpd_rate_limit": "request reached organization TPD rate limit",
    "kimi_monthly_limit": "You've reached kimi monthly usage limit",
}


class TestEveryExhaustedRuleIsAQuotaWait:
    def test_every_waiting_limit_rule_has_a_sample_here(self):
        from loop_engine import patterns
        from conveyor_engine import quota
        waiting = {r.name for r in patterns.load_ruleset().limits
                   if r.enabled and r.category == "session_limit"
                   and r.action in quota._WAIT_ACTIONS
                   and r.action != "wait_or_stop_for_manual_model_change"}
        # three rules are shadowed by an earlier, generic one for the same banner (document
        # order) — still a QUOTA WAIT, through that rule
        shadowed = {"kimi_5h_period_limit", "kimi_billing_cycle_limit",
                    "antigravity_individual_quota_relative_reset"}
        assert waiting - set(_EXHAUSTED) - shadowed == set()

    @pytest.mark.parametrize("rule, banner", sorted(_EXHAUSTED.items()))
    def test_the_banner_is_a_quota_wait(self, rule, banner):
        from conveyor_engine import quota
        q = quota.used_up_quota(f"{banner}\n› \n\n{STATUS}", "x", now=AT_1642)
        assert q is not None and q.rule == rule, (rule, q)
        assert q.wait_s > 0

    @pytest.mark.parametrize("line", [
        "You've reached your usage limit for this period",
        "You've reached your usage limit for this billing cycle",
    ])
    def test_a_shadowed_rule_is_still_a_wait(self, line):
        from conveyor_engine import quota
        assert quota.used_up_quota(f"{line}\n› ", "kimi", now=AT_1642) is not None

    def test_the_end_to_end_wait_for_an_opencode_subscription_quota(self, env_loop):
        """A rule other than codex's, through the loop: mid-turn, a quiet OpenCode pane showing
        its subscription-quota error is a QUOTA WAIT with the rule's back-off."""
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, operator_rules
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, "qoc")
        rid = "2026-11-28_2501"
        _depart(env_loop, "qoc", rid)
        screen = "  ┃ Error: 429 subscription-quota: try later\n\n  ┃ \n"

        class _Drv(HoldDriver):
            sent = False

            def nudge(self, role, text):
                if role == "AU" and not _Drv.sent:
                    _Drv.sent = True
                    self.calls.append((role, text))
                    return {"ok": True, "sent": True, "delivery": {"delivered": True}}
                return super().nudge(role, text)

            def screen(self, role):
                return screen if role == "AU" and _Drv.sent else ""

        holds: list = []

        def _sleep(*_a):
            if runs.is_held(rid):
                holds.append((runs.get_hold(rid), ts.read_card("qoc").get("verdict")))
                if len(holds) == 2:
                    operator_rules(rid, "OPERATOR RULING: switched the plan")
        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "ok")]})
        eng = loop.ConveyorLoop(card=ts.read_card("qoc"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), clock=lambda: AT_1642, sleep=_sleep)
        assert eng.run() == loop.SHIPPED
        hold, verdict = holds[0]
        assert hold["source"] == "quota" and hold["quota"]["rule"] == "opencode_subscription_quota_429"
        assert str(verdict).startswith("WAITING FOR QUOTA:") and "3 h (back-off)" in str(verdict)


# the Claude limit panel, verbatim from loop_engine/tests/test_claude_limit_panel.py
CLAUDE_PANEL = (
    "● Confirmed a real defect in the at HH:MM path. Let me now run the full e2e myself.\n\n"
    "  Made 1 scratchpad edit +191, read 3 files, ran 3 shell commands\n"
    "  ⎿ \xa0You've hit your session limit · resets 5:50pm (Europe/Athens)\n"
    + "▔" * 68 + "\n   What do you want to do?\n\n"
    "   ❯ 1. Stop and wait for limit to reset\n     2. Upgrade your plan\n\n"
    "   Enter to confirm · Esc to cancel\n")
CLAUDE_BANNER = "  ⎿ \xa0You've hit your session limit · resets 5:50pm (Europe/Athens)\n" \
                + "─" * 60 + "\n❯ \n" + "─" * 60 + "\n"


class TestClaudesLimitPanel:
    def _loop(self, env_loop, slug, rid, drv):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, slug)
        _depart(env_loop, slug, rid)
        return loop.ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env_loop, rid), driver=drv,
                                 sensor=FakeSensor(), clock=lambda: AT_1642,
                                 sleep=lambda *_a: None)

    def test_the_panel_is_answered_by_the_catalogue_mid_turn(self):
        from conveyor_engine import loop
        assert "claude-limit-panel" in loop._MIDTURN_ANSWER_IDS
        v = popups.detect(CLAUDE_PANEL, "claude")
        assert (v.state, v.id) == ("known", "claude-limit-panel")
        assert v.rows[v.target].startswith("stop and wait")

    def test_no_quota_wait_while_the_panel_is_up_then_its_banner_drives_it(self, env_loop):
        from test_conveyor_loop import ScriptDriver
        screens = {"SU": CLAUDE_PANEL}

        class _D(ScriptDriver):
            def screen(self, role):
                return screens.get(role, "")
        eng = self._loop(env_loop, "cpanel", "2026-11-28_2601", _D("2026-11-28_2601", {}))
        eng.card["loadout"]["SU"]["agent"] = "claude"
        assert eng._quota_now("SU") is None              # the panel first ("Stop and wait")
        screens["SU"] = CLAUDE_BANNER
        q = eng._quota_now("SU")
        assert q is not None and q.kind == "session limit" and q.from_reset

    def test_at_the_reset_the_panel_gets_the_catalogue_answer_never_a_recovery_enter(
            self, env_loop):
        from conveyor_engine import loop, quota
        from test_conveyor_loop import ScriptDriver
        view = popups.detect(CLAUDE_PANEL, "claude")
        calls: list = []

        class _D(ScriptDriver):
            def finish_send(self, pane_id, **kw):
                calls.append(("finish", kw.get("text")))
                return {"pressed": False, "state": "popup", "why": "pop-up"}

            def pane_ready(self, pane_id, runtime=""):
                return False, "pop-up: the known pop-up 'claude-limit-panel'", view

            def answer_popup(self, role, v):
                calls.append(("answer", role, v.id))
                return {"ok": True}
        eng = self._loop(env_loop, "cpanel2", "2026-11-28_2602", _D("2026-11-28_2602", {}))
        q = quota.used_up_quota(CLAUDE_BANNER, "claude", now=AT_1642)
        hold = eng._quota_hold(q, step="SU")
        assert eng._end_hold_by_itself(hold, loop.QUOTA_WAIT_LABEL) is None
        assert ("answer", "SU", "claude-limit-panel") in calls
        assert not [c for c in calls if c[0] == "finish" and c[1]]

    def test_a_spent_quota_hold_stays_pinned_even_when_the_box_empties(self, env_loop):
        from conveyor_engine import loop, quota
        from test_conveyor_loop import ScriptDriver
        looked: list = []

        class _D(ScriptDriver):
            def finish_send(self, pane_id, **kw):
                looked.append("finish")
                return {"pressed": False, "state": "empty", "why": "the input box is empty"}

            def pane_ready(self, pane_id, runtime=""):
                looked.append("ready")
                return True, "", None
        eng = self._loop(env_loop, "cspent", "2026-11-28_2603", _D("2026-11-28_2603", {}))
        q = quota.used_up_quota(OWN_TURN_SCREEN, "codex", now=AT_1642)
        hold = eng._quota_hold(q, step="AU")
        hold.finish = {"cause": "own-text", "text": TURN_0004, "spent": True}
        assert eng._end_hold_by_itself(hold, loop.QUOTA_WAIT_LABEL) is None
        assert looked == [], "a spent hold was looked at (and could have sent again)"


_COMPOSER = Path(__file__).resolve().parent / "fixtures" / "screens" / "composer"


class TestOpenCodesFloatingComposer:
    TYPED = (_COMPOSER / "v2_opencode_composer_300rows_typed.txt").read_text(encoding="utf-8")
    IDLE = (_COMPOSER / "v2_opencode_composer_300rows_idle.txt").read_text(encoding="utf-8")

    def test_the_composer_is_found_and_read_exactly(self):
        from observatory import actions
        rows = actions._own_box_rows(self.TYPED, "opencode")
        assert rows and rows[0].startswith("PROBEHEAD") and rows[-1].endswith("PROBETAIL")
        text = " ".join(rows)
        assert popups.box_holds_exactly(rows, text)
        assert not popups.box_holds_exactly(rows, text + " x")
        assert actions._box_ready(self.IDLE, "opencode")
        assert not actions._box_ready(self.TYPED, "opencode")

    def test_its_own_draft_is_finished_and_an_empty_composer_is_ready(self, monkeypatch):
        from observatory import actions, holo_terminal, ptyd_client
        rows = actions._own_box_rows(self.TYPED, "opencode")
        text = " ".join(rows)
        state = {"screen": self.TYPED}
        writes: list = []

        def _input(_s, data, **kw):
            writes.append((data, kw.get("line_guard")))
            if data == b"\r":
                state["screen"] = self.IDLE
            return {"ok": True, "written": len(data)}
        import hashlib
        monkeypatch.setattr(ptyd_client, "input_log", lambda *_a, **_k: {
            "ok": True, "seq": 0, "events": [], "line": 0, "pending_chars": len(text),
            "pending_sources": [], "pending_digest": hashlib.sha256(text.encode()).hexdigest(),
            "line_guards": ["empty", "own", "exact"]})
        def _checked(*_a, **_k):
            ptyd_client._snapshot_meta.output_seq = len(state["screen"])
            ptyd_client._snapshot_meta.guard = (
                {"total": 1, "cols": 300, "rows": 300}
                if getattr(holo_terminal._READ_GUARD, "on", False) else None)
            return state["screen"]
        monkeypatch.setattr(holo_terminal, "capture_checked", _checked)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: state["screen"])
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "oc", "command": "opencode", "alive": True}])
        monkeypatch.setattr(ptyd_client, "input", _input)
        actions._engine_lines["oc"] = {"text": text, "entered": False, "at": 0.0}
        ok, why, _v = actions.pane_ready("oc", "opencode")
        assert not ok and "not empty" in why
        res = actions.finish_own_send("oc", text=text, runtime="opencode", kind="turn")
        assert res["pressed"] and writes == [(b"\r", "exact")]
        assert actions.pane_ready("oc", "opencode")[0] is True


class TestSetupAndBriefingKeepTheirTimeout:
    def _brief(self, codex, cfg, briefing="BRIEFING: go"):
        from conveyor_engine import panes
        pane = CodexPane(runtime="claude")
        h = codex(pane)
        h = panes.PaneHandle(role="CO", runtime="claude", session_id=h.session_id, cwd="/w")
        tr = panes.LiveTransport()
        tr.wait_ready = lambda _h, **_k: True
        pane.fail_reads = 3                              # the FIRST write's look: every try fails
        card = {"slug": "tmo", "loadout": {"CO": {"agent": "claude", "model": "opus"}}}
        with pytest.raises(panes.PopupRefused) as exc:
            panes.spawn_and_brief_role("CO", card, {"run_id": "", "workspace": "/w"}, tr,
                                       cfg=cfg, handle=h, briefing_for=lambda *_a: briefing)
        assert pane.bytes == [], "something was typed"
        return exc.value

    @pytest.mark.parametrize("cfg, stage, what", [
        ({"agents": {}}, "the briefing", "briefing"),
        ({"agents": {"claude": {"setup_template": ["/model {model}"]}}}, "setup (/model opus)",
         "setup line"),
    ], ids=["briefing", "setup"])
    def test_the_hold_line_and_remedy_say_timed_out(self, codex, env_loop, cfg, stage, what):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card
        exc = self._brief(codex, cfg)
        assert exc.stage == stage and exc.finish["cause"] == "resume"
        assert "timed out after 5 s (3 tries: 5 s, 5 s, 5 s)" in exc.line(), exc.line()
        assert f"nothing of the {what} was typed" in exc.remedy("tmo", "coder")
        _write_card(ts, f"tmo-{what[:5]}")
        rid = f"2026-11-28_27{0 if what == 'briefing' else 1}1"
        _depart(env_loop, f"tmo-{what[:5]}", rid)
        eng = loop.ConveyorLoop(card=ts.read_card(f"tmo-{what[:5]}"), ctx=_ctx(env_loop, rid),
                                driver=ScriptDriver(rid, {}), sensor=FakeSensor(),
                                sleep=lambda *_a: None)
        hold = eng._popup_hold(exc.line(), step="CO", exc=exc)
        assert hold.finish["cause"] == "resume"
        assert hold.question.count("timed out after 5 s") >= 2, hold.question
        assert "every 20 s" in hold.question


# ============================================ audit rework #2 — the rest of its six findings
class TestAuditRework2:
    def test_an_operator_space_at_a_wrap_point_is_refused_by_the_pty(self, codex):
        """A space typed exactly where the CLI wraps can leave every drawn row unchanged; ptyd's
        record of the line still has it."""
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        cut = MSG.index(" ", 100)
        pane.runs = [("", MSG[:cut]), ("direct_terminal", " "), ("", MSG[cut:])]
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and pane.enters == 0

    def test_the_trains_claim_is_in_run_json_when_the_enter_is_written(self, env_loop, codex):
        """THE ONE-SHOT IS PERSISTED BEFORE THE WRITE: at the instant ptyd writes the Enter, the
        run's hold record already says ``spent`` — a driver that dies right after the write never
        presses again (its successor reads ``spent``; ptyd's empty line says the same)."""
        from conveyor_engine import loop, runs
        pane = CodexPane()
        seen: list = []
        real = pane.input

        def _input(data, **kw):
            if data == b"\r" and kw.get("line_guard") == "exact":
                seen.append(dict(runs.get_hold("2026-11-28_2801").get("finish") or {}))
            return real(data, **kw)
        pane.input = _input
        status, drv, held, log = TestTheHoldFinishesItsOwnSend()._run(
            env_loop, codex, "claim1", "2026-11-28_2801", pane)
        assert status == loop.SHIPPED and seen and seen[0]["spent"] is True
        assert pane.enters == 1

    def _quoted_screen(self):
        value = 'export NOTES="' + " ".join(f"FAKEq{k:02d} FAKEw" for k in range(64)) + ' FAKEend"'
        rows = [value[i:i + 40] for i in range(0, len(value), 40)]
        # longer than the gate's 20-row margin, within redact's own 24-row reach for a quoted
        # value (common.redact._OPEN_QUOTE_ROWS — a limit of every screen sink, not of the gate)
        assert popups.GATE_MARGIN + 2 < len(rows) <= 24
        menu = [" Pick the profile to load:",
                *[f" {'❯' if k == 1 else ' '} {k}. profile {k}" for k in range(1, 78)],
                " Enter to confirm · Esc to cancel"]
        return "\n".join(["older output", *rows, *menu])

    @pytest.mark.parametrize("whole_read", [True, False], ids=["whole-reread", "reread-fails"])
    def test_a_long_quoted_credential_above_the_margin_never_leaves(self, monkeypatch, tmp_path,
                                                                    whole_read):
        """A quoted value wrapped over more rows than the margin: the bounded read cannot redact
        its tail, so what leaves the guard is rebuilt from the WHOLE screen — or carries no excerpt
        when the whole screen cannot be read."""
        import json

        from observatory import actions, holo_terminal, ptyd_client
        popup_log.install()
        screen = self._quoted_screen()

        def _snap(sid, timeout=None, render=None, tail_rows=None):
            if tail_rows:
                return popups.text_tail(screen, tail_rows)
            return screen if whole_read else None
        monkeypatch.setattr(ptyd_client, "snapshot_checked", _snap)
        writes: list = []
        monkeypatch.setattr(ptyd_client, "input", lambda *_a, **_k: writes.append(1) or {"ok": 1})
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "qd", "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        bounded = popups.text_tail(screen, popups.gate_read_rows("claude"))
        leaked = popups.gate_detect(bounded, "claude").excerpt
        assert "FAKEq" in leaked, "the fixture no longer shows the edge it guards against"
        r = actions.send_to_pane_by_id("qd", text="continue", enter=True)
        assert r["ok"] is False and writes == [] and r["popup"]["state"] == "unknown"
        rows = []
        for f in sorted((tmp_path / "popup_log").glob("popups-*.jsonl")):
            rows += popup_log.read_lines(f)
        for blob in (r["error"], json.dumps(r["popup"]), json.dumps(rows)):
            assert "FAKEq" not in blob, blob[:300]
        if not whole_read:
            assert r["popup"]["screen"] == "" and "the pane shows:" not in r["error"]


class TestKimisWeeklyWindowIsAQuotaHold:
    def test_the_live_kimi_screen_is_a_quota_that_needs_the_operator(self):
        from conveyor_engine import quota
        from loop_engine.tests.test_kimi_weekly_7day_limit import LIVE_SCREEN
        q = quota.used_up_quota(LIVE_SCREEN, "kimi", now=AT_1642)
        assert q is not None and q.rule == "kimi_weekly_7day_limit" and q.auto is False
        assert q.label("CO") == ("kimi on the CO pane, usage limit, no reset the train can wait "
                                 "for — it needs you")

    def test_mid_turn_it_holds_for_the_operator_never_an_engine_error_or_a_timeout(
            self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from loop_engine.tests.test_kimi_weekly_7day_limit import LIVE_SCREEN
        from test_conveyor_hold_resume import HoldDriver, operator_rules
        from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
        _write_card(ts, "kimi7")
        rid = "2026-11-28_2901"
        _depart(env_loop, "kimi7", rid)

        class _Drv(HoldDriver):
            sent = False

            def nudge(self, role, text):
                if role == "AU" and not _Drv.sent:
                    _Drv.sent = True
                    self.calls.append((role, text))
                    return {"ok": True, "sent": True, "delivery": {"delivered": True}}
                return super().nudge(role, text)

            def screen(self, role):
                return LIVE_SCREEN if role == "AU" and _Drv.sent else ""

            def finish_send(self, *_a, **_k):
                raise AssertionError("an operator quota hold must not look for a finish")

            def pane_ready(self, *_a, **_k):
                raise AssertionError("an operator quota hold must not resume by itself")
        clock = _Clock(AT_1642, step=3600.0)
        holds: list = []

        def _sleep(*_a):
            clock.sleep()
            if runs.is_held(rid):
                holds.append((runs.get_hold(rid), ts.read_card("kimi7").get("verdict")))
                if len(holds) == 5:
                    operator_rules(rid, "OPERATOR RULING: bought more quota")
        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "ok")]})
        eng = loop.ConveyorLoop(card=ts.read_card("kimi7"), ctx=_ctx(env_loop, rid), driver=drv,
                                sensor=FakeSensor(), clock=clock.now, sleep=_sleep)
        assert eng.run() == loop.SHIPPED
        hold, verdict = holds[0]
        assert hold["source"] == "quota" and hold["quota"]["auto"] is False
        assert str(verdict).startswith("WAITING FOR QUOTA: codex on the AU pane, usage limit, "
                                       "no reset the train can wait for — it needs you")
        assert "goes on only when you rule" in str(verdict)
        log = runs.log_path(rid).read_text(encoding="utf-8")
        assert "ENGINE ERROR" not in log, "an exhausted quota is never an engine error"
        assert "turn timeout for" not in log and "failed to" not in log
        assert "OPERATOR RULING: bought more quota" in log


# ============================================ audit rework #3 — its four findings
class TestAuditRework3:
    def _menu(self, pane):
        from test_popup_guard import UNKNOWN
        pane.menu = UNKNOWN.splitlines()

    def test_a_modal_opening_while_the_claim_is_persisted_gets_no_enter(self, codex):
        """THE ENTER IS TIED TO THE SCREEN IT WAS DECIDED ON: a pop-up drawn after the final look —
        here while the one-shot is being persisted — is output, so ptyd refuses the commit; the
        fresh look then sees the pop-up and presses nothing."""
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex",
                                      on_commit=lambda: self._menu(pane))
        assert not res["pressed"] and pane.enters == 0, res
        assert actions.engine_line("cx1")["entered"] is False

    def test_a_modal_opening_while_the_enter_is_queued_gets_no_enter(self, codex):
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        real = pane.input

        def _input(data, **kw):
            self._menu(pane)                             # drawn just before ptyd takes the write
            return real(data, **kw)
        pane.input = _input
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and pane.enters == 0, res

    def test_a_harmless_print_between_look_and_commit_is_looked_at_again(self, codex):
        """A pane that printed once after the final look (a status tick): ptyd refuses that
        commit, the recovery looks again on the fresh revision and finishes — one Enter."""
        from observatory import actions
        pane = CodexPane()
        _typed_with_enter_refused(codex, pane)
        real, ticks = pane.input, []

        def _input(data, **kw):
            if not ticks:
                ticks.append(1)
                pane.top.append("• Working (1s • esc to interrupt)")
            return real(data, **kw)
        pane.input = _input
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert res["pressed"] and res["delivered"] and pane.enters == 1, res

    def _quoted_into_option(self):
        value = 'export NOTES="' + " ".join(f"FAKEq{k:02d} FAKEw" for k in range(62))
        rows = [value[i:i + 40] for i in range(0, len(value), 40)]
        assert popups.GATE_MARGIN < len(rows) <= 23
        menu = [" Pick the profile to load:", ' ❯ 1. profile FAKEend"',
                *[f"   {k}. profile {k}" for k in range(2, 78)],
                " Enter to confirm · Esc to cancel"]
        return "\n".join(["older output", *rows, *menu])

    def test_a_quoted_value_closing_in_an_option_row_never_leaves_through_the_rows(self):
        v = popups.detect(self._quoted_into_option(), "claude")
        assert v.state == "unknown" and "FAKE" in v.rows[0].upper()   # the guard reads it raw
        out = v.as_dict()
        assert out["rows"][0] == "[redacted]" and "FAKE" not in str(out).upper()

    @pytest.mark.parametrize("whole_read", [True, False], ids=["whole-reread", "reread-fails"])
    def test_through_the_funnel_rows_draft_and_excerpt_are_clean(self, monkeypatch, tmp_path,
                                                                 whole_read):
        import json

        from observatory import actions, holo_terminal, ptyd_client
        popup_log.install()
        screen = self._quoted_into_option()

        def _snap(sid, timeout=None, render=None, tail_rows=None):
            if tail_rows:
                return popups.text_tail(screen, tail_rows)
            return screen if whole_read else None
        monkeypatch.setattr(ptyd_client, "snapshot_checked", _snap)
        writes: list = []
        monkeypatch.setattr(ptyd_client, "input", lambda *_a, **_k: writes.append(1) or {"ok": 1})
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "qo", "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        r = actions.send_to_pane_by_id("qo", text="continue", enter=True)
        assert r["ok"] is False and writes == []
        rows = []
        for f in sorted((tmp_path / "popup_log").glob("popups-*.jsonl")):
            rows += popup_log.read_lines(f)
        for blob in (r["error"], json.dumps(r["popup"]), json.dumps(r.get("popup", {}).get("rows")),
                     json.dumps(rows)):
            assert "FAKE" not in blob.upper(), blob[:300]
        assert r["popup"]["rows"][0] == "[redacted]"
        if not whole_read:
            assert set(r["popup"]["rows"]) == {"[redacted]"} and r["popup"]["screen"] == ""

    def test_a_draft_a_quoted_value_reached_goes_out_redacted(self):
        screen = "\n".join(['export K="FAKEaaaa bbbb', "─" * 60, '❯ cccc FAKEtail" and more',
                            "─" * 60])
        v = popups.detect(screen, "claude")
        assert v.state == "unknown" and v.draft
        assert "FAKE" not in str(v.as_dict()).upper()

    CLAUDE = (_COMPOSER / "claude_composer_typed_300rows.txt").read_text(encoding="utf-8")

    def test_claudes_real_composer_with_its_no_break_space_is_finished(self, monkeypatch):
        """claude draws ``❯`` + U+00A0 before the box's text (its real 300-row capture): the
        separator is structure; the text after it must still match exactly."""
        import hashlib

        from observatory import actions, holo_terminal, ptyd_client
        box = popups.live_input_box(self.CLAUDE, "claude")
        assert box.raw[0].startswith("❯\xa0")
        text = " ".join(box.text)
        state = {"screen": self.CLAUDE, "pending": text}
        writes: list = []

        def _checked(*_a, **_k):
            ptyd_client._snapshot_meta.output_seq = len(state["screen"])
            ptyd_client._snapshot_meta.guard = (
                {"total": 1, "cols": 300, "rows": 300}
                if getattr(holo_terminal._READ_GUARD, "on", False) else None)
            return state["screen"]

        def _input(_s, data, **kw):
            writes.append((data, kw.get("line_guard")))
            if data == b"\r":
                state["screen"] = self.CLAUDE.replace(box.raw[0], "❯\xa0")
            return {"ok": True, "written": len(data)}
        monkeypatch.setattr(holo_terminal, "capture_checked", _checked)
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: state["screen"])
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "cl", "command": "claude", "alive": True}])
        monkeypatch.setattr(ptyd_client, "input", _input)
        monkeypatch.setattr(ptyd_client, "input_log", lambda *_a, **_k: {
            "ok": True, "seq": 0, "events": [], "line": 0, "pending_chars": len(state["pending"]),
            "pending_sources": [], "line_guards": ["empty", "own", "exact"],
            "pending_digest": hashlib.sha256(state["pending"].encode()).hexdigest()})
        actions._engine_lines["cl"] = {"text": text, "entered": False, "at": 0.0}
        res = actions.finish_own_send("cl", text=text, runtime="claude", kind="turn")
        assert res["pressed"] and writes == [(b"\r", "exact")], res
        # the control: an edited draft — one character more in the box and in ptyd's line
        state.update(screen=self.CLAUDE.replace(box.raw[0], box.raw[0] + "x"),
                     pending=text + "x")
        actions._engine_lines["cl"] = {"text": text, "entered": False, "at": 0.0}
        writes.clear()
        assert not actions.finish_own_send("cl", text=text, runtime="claude")["pressed"]
        assert writes == []

    def test_a_status_row_above_the_banner_does_not_hide_it(self):
        from conveyor_engine import quota
        screen = f"⚠ weekly limit: 18% left · /status\n{HARD}\n› \n\n{STATUS}"
        q = quota.used_up_quota(screen, "codex", now=AT_1642)
        assert q is not None and q.label("AU") == \
            "codex on the AU pane, usage limit, resets at 19:35"
        both = f"  5h limit: [████████░░] 80% used (resets 22:41)\n{HARD}\n› "
        assert quota.used_up_quota(both, "codex", now=AT_1642).resets() == "resets at 19:35"

    def test_the_card_never_promises_a_reset_for_a_quota_that_needs_a_person(self):
        js = (Path(__file__).resolve().parent.parent / "static" / "train" / "card.js").read_text(encoding="utf-8")
        human = [ln for ln in js.splitlines() if "quotaHuman ?" in ln]
        assert human and "by itself" not in human[0] and "rule" in human[0]
        assert "hold.quota.auto === false" in js


# ============================================ audit rework #4 — its four findings
class TestAuditRework4:
    def _slow(self, pane, monkeypatch):
        """Every read takes 3.3 s (and is never cached): a try with a shorter limit fails."""
        from observatory import holo_terminal, ptyd_client
        real = pane.read

        def _read(*a, **k):
            limit = getattr(holo_terminal._READ_TIMEOUT, "s", None) or holo_terminal._PTYD_TIMEOUT_S
            if limit < 3.3:
                ptyd_client._read_failure.why = f"timed out after {limit:g} s"
                return None
            return real(*a, **k)
        monkeypatch.setattr(holo_terminal, "capture_checked", _read)

    def test_a_working_pane_whose_timer_ticks_on_every_read_and_commit_is_finished(
            self, codex, monkeypatch):
        """THE 15:39 PANE: codex `Working (…)` on an earlier turn, its timer ticking during every
        3.3 s render AND before the commit, the box holding only the train's text. The commit is
        checked on the screen brought up to date — its busy STATUS row may change, nothing else —
        so it goes in: one Enter."""
        from observatory import actions
        pane = CodexPane(working=True)
        _typed_with_enter_refused(codex, pane)
        self._slow(pane, monkeypatch)
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex", kind="turn")
        assert res["pressed"] and pane.enters == 1, res
        assert pane.ticks >= 3

    def test_the_same_pane_with_a_modal_drawn_after_the_look_gets_no_enter(self, codex,
                                                                           monkeypatch):
        from observatory import actions
        from test_popup_guard import UNKNOWN
        pane = CodexPane(working=True)
        _typed_with_enter_refused(codex, pane)
        self._slow(pane, monkeypatch)
        real = pane.input

        def _input(data, **kw):
            pane.menu = UNKNOWN.splitlines()             # drawn while the Enter is on its way
            return real(data, **kw)
        pane.input = _input
        res = actions.finish_own_send("cx1", text=MSG, runtime="codex")
        assert not res["pressed"] and pane.enters == 0, res

    def test_a_changed_context_is_said_in_counts_never_in_screen_text(self, codex, tmp_path):
        """The train typed its line; a quoted assignment then appeared above the box, so the
        guard no longer counts the box as the train's own. The refusal, the popup's own_text and
        the pop-up log say WHY in counts and row positions — never the rows' text."""
        import json

        from observatory import actions
        popup_log.install()
        pane = CodexPane()
        codex(pane)
        assert actions.send_to_pane_by_id("cx1", text=MSG)["ok"]      # typed, no Enter yet
        actions._machine_typed["cx1"]["at"] -= 60                     # no "look once" shortcut
        pane.top += ['export NOTES="synthetic FAKEnote value that wraps', "across the boundary "
                     "with FAKEwords in", 'the tail FAKEtail"']
        r = actions.send_to_pane_by_id("cx1", key="enter")
        assert r["ok"] is False and r["popup"].get("own_text"), r
        assert "new line(s) above the box" in r["popup"]["own_text"]
        rows = []
        for f in sorted((tmp_path / "popup_log").glob("popups-*.jsonl")):
            rows += popup_log.read_lines(f)
        for blob in (r["error"], json.dumps(r["popup"]), json.dumps(rows)):
            assert "FAKE" not in blob, blob[:300]

    def test_a_full_width_status_row_on_a_narrow_pane_does_not_hide_the_banner(self):
        from conveyor_engine import quota
        w = 49
        status = "weekly limit: 18% left (resets 22:41) · /status".rjust(w)
        banner = [HARD[i:i + w] for i in range(0, len(HARD), w)]
        assert len(status) == w and "try again" not in banner[0]
        q = quota.used_up_quota("\n".join([status, *banner, "› "]), "codex", now=AT_1642)
        assert q is not None and q.resets() == "resets at 19:35", q


# ============================================ audit rework #5 — its two findings
def _real_ptyd():
    import sys
    root = str(Path(__file__).resolve().parents[2] / "pty_terminal")
    if root not in sys.path:
        sys.path.insert(0, root)
    from ptyd import daemon, session
    return daemon, session


class _NonBlockingPty:
    blocking_write = False
    asyncio_fd = True

    def __init__(self):
        self.writes: list = []

    def write(self, fd, view):
        self.writes.append(bytes(view))
        return len(view)


class _RealCommit:
    """THE REAL COMMIT: ptyd's own PtySession.deliver_input with the exact guard, its guard screen
    rendered by ptyd's own pyte renderer, and the expectation the Observatory builds from the final
    look (``actions._screen_expectation``) — only the PTY backend is a stand-in."""

    LOOK = (b"\x1b[1;1H\xe2\x80\xa2 Ran the tests\r\n\r\n"
            b"\xe2\x80\xa2 Working (32m 10s \xe2\x80\xa2 esc to interrupt)\r\n\r\n"
            b"\xe2\x80\xba go on\r\n\r\n  gpt-6.2-sol xhigh \xc2\xb7 ~/project")

    def _session(self):
        import asyncio
        import hashlib

        from observatory import actions
        daemon, session = _real_ptyd()
        from ptyd.input_ledger import InputLedger
        sess = session.PtySession.__new__(session.PtySession)
        sess.id, sess._pty, sess.master_fd, sess.exit_code = "s1", _NonBlockingPty(), 99, None
        sess._input_ledger = InputLedger()
        sess._input_lock, sess._write_lock = asyncio.Lock(), asyncio.Lock()
        sess._ring, sess._ring_cap, sess._ring_total, sess._ring_seq = bytearray(), 1 << 20, 0, 0
        sess._guard, sess.cols, sess.rows, sess.last_activity = None, 80, 12, 0.0
        sess._input_ledger.assemble(b"go on", None)
        sess._append_ring(self.LOOK)
        text, scr, stream = daemon._render_guard(bytes(sess._ring), sess.cols, sess.rows)
        sess.set_guard_screen(scr, stream, sess.ring_total(), sess.cols, sess.rows,
                              daemon._display_lines, look=text)
        guard = {"total": sess.ring_total(), "cols": sess.cols, "rows": sess.rows}
        spec = actions._screen_expectation(text, "codex", guard)
        expect = {"digest": hashlib.sha256(b"go on").hexdigest(), "line": 0, "screen": spec}
        return sess, expect

    def _commit(self, sess, expect):
        import asyncio
        return asyncio.run(sess.deliver_input(b"\r", None, line_guard="exact", expect=expect))


class TestAuditRework5(_RealCommit):
    def test_the_busy_row_is_named_by_its_number_only(self):
        """audit rework #6: the Observatory sends ROW NUMBERS — nothing ptyd would run."""
        sess, expect = self._session()
        assert expect["screen"]["volatile"] == [2], expect["screen"]
        assert "2" not in expect["screen"]["rows_digest"], "…and no digest"

    def test_a_ticking_timer_passes_the_commit(self):
        sess, expect = self._session()
        sess._append_ring("\x1b[3;1H• Working (32m 11s • esc to interrupt)".encode())
        res = self._commit(sess, expect)
        assert res["written"] == 1 and sess._pty.writes == [b"\r"], res

    def test_a_confirmation_in_place_of_the_busy_row_gets_zero_bytes(self):
        """audit rework #5's reproduction: output replaces ONLY the Working row with a
        confirmation — a pop-up the guard does not know — and the real commit refuses it."""
        sess, expect = self._session()
        sess._append_ring(b"\x1b[3;1H\x1b[2KApply these changes? [y/n]")
        res = self._commit(sess, expect)
        assert res["written"] == 0 and res["refused"] == "screen_changed", res
        assert "no longer the busy status line" in res["why"] and sess._pty.writes == []
        from test_popup_guard import UNKNOWN  # noqa: F401 — the overlay case below
        assert popups.detect("Apply these changes? [y/n]", "codex").state == "unknown"

    def test_an_unknown_menu_over_the_decided_rows_gets_zero_bytes(self):
        sess, expect = self._session()
        sess._append_ring(b"\x1b[5;1H\x1b[2K  1. Yes\r\n\x1b[2K  2. No")
        res = self._commit(sess, expect)
        assert res["written"] == 0 and res["refused"] == "screen_changed", res


class TestAHardBannerThatStatesAnAmount:
    def test_100_percent_used_with_a_reset_is_still_the_quota(self):
        from conveyor_engine import quota
        banner = HARD.replace("usage limit.", "usage limit (100% used).")
        q = quota.used_up_quota(f"{banner}\n› \n\n{STATUS}", "codex", now=AT_1642)
        assert q is not None and q.label("AU") == \
            "codex on the AU pane, usage limit, resets at 19:35"

    def test_the_status_controls_still_hold(self):
        from conveyor_engine import quota
        for line in ("⚠ weekly limit: 18% left · /status",
                     "  5h limit: [████████░░] 80% used (resets 22:41)"):
            assert quota.used_up_quota(f"{line}\n› \n\n{STATUS}", "codex", now=AT_1642) is None
            assert quota.used_up_quota(f"{line}\n{HARD}\n› ", "codex",
                                       now=AT_1642).resets() == "resets at 19:35"


# ============================================ audit rework #6 — its three findings
class TestAuditRework6(_RealCommit):
    """The same REAL commit (ptyd's PtySession + its pyte renderer + the Observatory's
    expectation); the busy row is judged by ptyd's OWN grammar, the Observatory sends row numbers."""

    LOOK_BELOW = (b"\x1b[1;1H\xe2\x80\xa2 Ran the tests\r\n\r\n"
                  b"\xe2\x80\xba go on\r\n\r\n"
                  b"\xe2\x80\xa2 Working (32m 10s \xe2\x80\xa2 esc to interrupt)")

    def test_a_choice_over_only_the_working_word_gets_zero_bytes(self):
        """THE AUDITOR'S REPRODUCTION: only the cells of `Working` are overwritten with a
        bracketed choice; the elapsed-time suffix stays as rendered. The Observatory's own
        detector calls it an unknown pop-up — and the real commit writes nothing."""
        sess, expect = self._session()
        sess._append_ring(b"\x1b[3;3H[y/N]? (32m 11s")
        res = self._commit(sess, expect)
        assert res["written"] == 0 and res["refused"] == "screen_changed", res
        assert "no longer the busy status line" in res["why"] and sess._pty.writes == []

    def test_below_the_composer_too(self):
        type(self).LOOK, saved = self.LOOK_BELOW, type(self).LOOK
        try:
            sess, expect = self._session()
            assert expect["screen"]["volatile"] == [4], expect["screen"]
            sess._append_ring(b"\x1b[5;3H[Y] Yes [N] No (32m 11s")
            res = self._commit(sess, expect)
            assert res["written"] == 0 and sess._pty.writes == [], res
            sess, expect = self._session()
            sess._append_ring(b"\x1b[5;12H32m 11s")                # the positive control
            assert self._commit(sess, expect)["written"] == 1
        finally:
            type(self).LOOK = saved

    def test_ptyd_runs_nothing_the_caller_sends(self):
        """A pattern where a row number belongs is a malformed spec: zero bytes."""
        sess, expect = self._session()
        expect["screen"] = {**expect["screen"], "volatile": {"2": "(a+)+$"}}
        res = self._commit(sess, expect)
        assert res["written"] == 0 and "malformed" in res["why"], res


class TestAnUpsellIsNoEvidence:
    def test_a_low_quota_status_with_an_upgrade_offer_is_no_wait(self):
        from conveyor_engine import quota
        for line in ("⚠ weekly limit: 18% left · /status · Upgrade to Pro for more usage",
                     "⚠ weekly limit: 18% left · /status · purchase more credits"):
            assert quota.used_up_quota(f"{line}\n› \n\n{STATUS}", "codex", now=AT_1642) is None
            assert quota.used_up_quota(f"{line}\n{HARD}\n› ", "codex",
                                       now=AT_1642).resets() == "resets at 19:35"

    def test_the_hard_banner_controls_still_hold(self):
        from conveyor_engine import quota
        banner = HARD.replace("usage limit.", "usage limit (100% used).")
        assert quota.used_up_quota(f"{banner}\n› ", "codex", now=AT_1642).resets() == \
            "resets at 19:35"
        w = 49
        status = "weekly limit: 18% left (resets 22:41) · /status".rjust(w)
        rows = [HARD[i:i + w] for i in range(0, len(HARD), w)]
        assert quota.used_up_quota("\n".join([status, *rows, "› "]), "codex",
                                   now=AT_1642).resets() == "resets at 19:35"


# ============================================ audit rework #7 — its two findings
def _look_with(row: str) -> bytes:
    return ("\x1b[1;1H• Ran the tests\r\n\r\n" + row
            + "\r\n\r\n› go on\r\n\r\n  gpt-6.2-sol xhigh · ~/project").encode()


class TestAuditRework7Labelled(_RealCommit):
    """THE AUDITOR'S REPRODUCTION, on the real commit: a status-shaped row with a two-digit
    bracketed label; only the label's number changes (and the timer ticks). The whole row must
    parse and only its genuine moving parts are abstracted — the label is literal: zero bytes."""

    LOOK = _look_with("• Working [12] (32m 10s • esc to interrupt)")

    def test_a_number_changed_outside_the_timer_gets_zero_bytes(self):
        sess, expect = self._session()
        assert expect["screen"]["volatile"] == [2], expect["screen"]
        sess._append_ring("\x1b[3;1H\x1b[2K• Working [1] (32m 11s • esc to interrupt)".encode())
        res = self._commit(sess, expect)
        assert res["written"] == 0 and res["refused"] == "screen_changed", res
        assert sess._pty.writes == []

    def test_the_same_row_with_only_its_timer_ticking_gets_its_enter(self):
        sess, expect = self._session()
        sess._append_ring("\x1b[3;1H\x1b[2K◑ Working [12] (32m 11s • esc to interrupt)".encode())
        res = self._commit(sess, expect)
        assert res["written"] == 1 and sess._pty.writes == [b"\r"], res


class TestAuditRework7ClaudeRotation(_RealCommit):
    LOOK = _look_with("✻ Thinking… (12s · ↓ 2.3k tokens · esc to interrupt)")

    def test_claudes_rotating_verb_timer_and_counter_pass(self):
        sess, expect = self._session()
        assert expect["screen"]["volatile"] == [2], expect["screen"]
        sess._append_ring(
            "\x1b[3;1H\x1b[2K✽ Pondering… (13s · ↓ 2.4k tokens · esc to interrupt)".encode())
        res = self._commit(sess, expect)
        assert res["written"] == 1, res

    def test_a_choice_in_place_of_the_verb_gets_zero_bytes(self):
        sess, expect = self._session()
        sess._append_ring(
            "\x1b[3;1H\x1b[2K✽ [y/n]… (13s · ↓ 2.4k tokens · esc to interrupt)".encode())
        res = self._commit(sess, expect)
        assert res["written"] == 0 and sess._pty.writes == [], res


class TestAuditRework7MalformedSpec(_RealCommit):
    def test_raw_types_are_checked_before_anything_is_converted(self):
        for bad in ({"rows_digest": []}, {"volatile": ""}, {"total": "x"}, {"cols": "80"},
                    {"total": True}):
            sess, expect = self._session()
            expect["screen"] = {**expect["screen"], **bad}
            res = self._commit(sess, expect)                # no exception: a refusal
            assert res["written"] == 0 and res["refused"] == "malformed_spec", (bad, res)
            assert sess._pty.writes == []


# ============================================ audit rework #8 — OpenCode's spinner, whole stack
class TestOpenCodesSpinnerThroughTheWholeStack:
    """THE AUDITOR'S REPRODUCTION, end to end: the shared ``actions.finish_own_send`` helper
    talking to ptyd's REAL routes (snapshot with its guard screen, input_log, input with the exact
    guard) through the REAL ``ptyd_client``, on a real ``PtySession`` — only the PTY backend is a
    stand-in. The screen is the captured OpenCode draft (opencode_composer_300rows_typed.txt) with
    its real busy footer (…_after_submit.txt, row 299), whose spinner bar redraws before EVERY
    read and EVERY commit."""

    TYPED = (_COMPOSER / "opencode_composer_300rows_typed.txt").read_text(encoding="utf-8")
    BUSY = (_COMPOSER / "opencode_composer_300rows_after_submit.txt").read_text(
        encoding="utf-8").splitlines()[298]
    IDLE = (_COMPOSER / "opencode_composer_300rows_idle.txt").read_text(encoding="utf-8")
    FRAMES = ["⬝⬝⬝⬝⬝■■■", "⬝⬝⬝⬝■■■⬝", "⬝⬝⬝■■■⬝⬝", "⬝⬝■■■⬝⬝⬝", "⬝■■■⬝⬝⬝⬝", "■■■⬝⬝⬝⬝⬝"]

    @staticmethod
    def _paint(rows) -> bytes:
        return ("\x1b[2J\x1b[H" + "\r\n".join(rows)).encode()

    def _stack(self, monkeypatch, *, at_commit=None):
        from starlette.testclient import TestClient

        from observatory import actions, holo_terminal, ptyd_client
        daemon, session = _real_ptyd()
        rows = self.TYPED.splitlines()
        rows += [""] * (300 - len(rows))
        assert "esc interrupt" in self.BUSY and "PROBETAIL" in self.TYPED
        rows[298] = self.BUSY                          # its real busy footer, on row 299
        text = " ".join(actions._own_box_rows(self.TYPED, "opencode"))
        sess = session.PtySession("oc", ["opencode"], "/w", cols=300, rows=300)
        sess._pty, sess.master_fd = _NonBlockingPty(), 99
        sess._append_ring(self._paint(rows))
        sess._input_ledger.assemble(text.encode(), None)   # the machine typed exactly this
        monkeypatch.setitem(daemon.manager._sessions, "oc", sess)
        monkeypatch.setattr(ptyd_client, "_client", TestClient(daemon.app))
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "oc", "command": "opencode", "alive": True}])
        monkeypatch.setitem(actions._engine_lines, "oc",
                            {"text": text, "entered": False, "at": 0.0})
        frame = {"n": 0, "replies": []}

        def redraw():
            frame["n"] += 1
            sess._append_ring(
                f"\x1b[299;4H{self.FRAMES[frame['n'] % len(self.FRAMES)]}".encode())
        real_read, real_input = ptyd_client.snapshot_checked, ptyd_client.input

        def _read(*a, **k):
            redraw()                                   # the spinner moved while it rendered
            return real_read(*a, **k)

        def _input(sid, data, **kw):
            redraw()                                   # …and again before the commit
            if at_commit:
                sess._append_ring(at_commit.encode())
            res = real_input(sid, data, **kw)
            frame["replies"].append(res)
            if data == b"\r" and res.get("written"):
                sess._append_ring(self._paint(self.IDLE.splitlines()))     # it took the line
            return res
        monkeypatch.setattr(ptyd_client, "snapshot_checked", _read)
        monkeypatch.setattr(ptyd_client, "input", _input)
        return actions, sess, text, frame

    def test_a_redrawing_spinner_does_not_stop_one_enter(self, monkeypatch):
        actions, sess, text, frame = self._stack(monkeypatch)
        res = actions.finish_own_send("oc", text=text, runtime="opencode", kind="turn")
        assert res["pressed"], res
        assert sess._pty.writes == [b"\r"], sess._pty.writes        # ONE Enter, nothing else
        assert frame["n"] >= 3                                      # it redrew on every look

    def test_a_modal_over_the_footer_at_the_commit_gets_zero_bytes(self, monkeypatch):
        actions, sess, text, frame = self._stack(
            monkeypatch, at_commit="\x1b[299;1H\x1b[2K   Allow this command? [y/n]")
        res = actions.finish_own_send("oc", text=text, runtime="opencode", kind="turn")
        assert not res["pressed"] and sess._pty.writes == [], res
        first = frame["replies"][0]
        assert first["written"] == 0 and first["refused"] == "screen_changed", first
        # ptyd's own reason now reaches the Observatory (the route and the client forward it)
        assert "row 299" in first["why"] and "row 299" in first["error"], first

    def test_a_changed_footer_text_at_the_commit_gets_zero_bytes(self, monkeypatch):
        actions, sess, text, frame = self._stack(
            monkeypatch, at_commit="\x1b[299;14Hesc approve  ")
        res = actions.finish_own_send("oc", text=text, runtime="opencode", kind="turn")
        assert not res["pressed"] and sess._pty.writes == [], res
        assert frame["replies"] and all(r["written"] == 0 for r in frame["replies"])


# ============================================ audit rework #9 — a ruling during the recovery
_RULING = "OPERATOR RULING: Review the alternate fixture first"


def _rule_when(when):
    """A hook for ``TestTheHoldFinishesItsOwnSend._run``: the operator files ``_RULING`` through
    the run's real dispatcher on the first screen read for which ``when(pane)`` is true."""
    def hook(pane, rid):
        from observatory import holo_terminal
        from test_conveyor_hold_resume import operator_rules
        real = holo_terminal.capture_checked
        filed: list = []

        def _read(*a, **k):
            if not filed and when(pane):
                filed.append(pane.enters)
                operator_rules(rid, _RULING)
            return real(*a, **k)
        holo_terminal.capture_checked = _read
        pane.filed = filed
    return hook


class TestARulingDuringTheRecoveryIsNeverLost:
    """audit rework #9: an operator ruling works AT ANY TIME — also while the train is finishing
    its own send. The real conveyor loop, the shared send funnel, the run's real dispatcher."""

    _run = TestTheHoldFinishesItsOwnSend._run

    def _hold_record(self, rid):
        from conveyor_engine import runs
        return runs.get_hold(rid)

    def test_one_filed_during_the_final_look_wins_no_enter(self, env_loop, codex, monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        rid = "2026-11-28_2901"
        status, drv, held, log = self._run(
            env_loop, codex, "rul1", rid, pane,
            hook=_rule_when(lambda p: getattr(holo_terminal._READ_GUARD, "on", False)),
            au=(("verdict", "PASS"), ("verdict", "PASS")))
        assert pane.filed == [0], "the ruling was not filed during the final look"
        assert status == loop.SHIPPED
        assert pane.enters == 0, "the train pressed its Enter over a ruling"
        assert not any(f.get("pressed") for f in drv.finishes)
        rec = self._hold_record(rid)
        assert rec.get("ruling_index") and rec.get("resolved_by") != "the train itself", rec
        assert "OPERATOR RULING received — the run resumes at the auditor" in log
        assert "pressed Enter for the train's own message" not in log
        au = [text for role, text in drv.calls if role == "AU"]
        assert len(au) == 2 and "Review the alternate fixture first" in au[1], au
        assert "follow this ruling verbatim" in au[1]

    def test_one_filed_during_the_delivery_check_reaches_the_role_on_its_own(
            self, env_loop, codex, monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        rid = "2026-11-28_2902"
        status, drv, held, log = self._run(
            env_loop, codex, "rul2", rid, pane,
            hook=_rule_when(lambda p: p.enters == 1),        # after the Enter went in
            au=(("verdict", "PASS"), ("verdict", "PASS")))
        assert pane.filed == [1], "the ruling was not filed during the delivery check"
        assert status == loop.SHIPPED
        assert pane.enters == 1, "one Enter, never a second"
        rec = self._hold_record(rid)
        assert rec.get("ruling_index") and rec.get("entered_before_ruling") is True, rec
        assert ("OPERATOR RULING received while the train's own Enter for its message on the "
                "AU pane was already going in") in log
        au = [text for role, text in drv.calls if role == "AU"]
        assert len(au) == 2, au
        ruling_msg = au[1]
        # the ruling, verbatim, on its own — the turn message is NOT typed again
        assert ruling_msg.startswith(f"Your turn on coding session {rid} (auditor).")
        assert "Review the alternate fixture first" in ruling_msg
        assert "to see new log entries" not in ruling_msg, ruling_msg
        typed = b"".join(b for b in pane.bytes if b not in (b"\x15", b"\r")).decode()
        assert typed == pane.submitted[0], "the turn message was typed again"


# ============================================ audit rework #10 — the ruling's entry boundary
class _OldResultDuringTheSettleWait:
    """A sensor: once the ruling is filed, the FIRST settle poll on the auditor's pane is the
    auditor finishing the OLD prompt — it files that prompt's PASS now and is still busy; after
    that the pane is settled. (Every other poll: settled, as FakeSensor.)"""

    def __init__(self, drv, pane):
        self.drv, self.pane, self.fired = drv, pane, False

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if (not self.fired and getattr(self.pane, "filed", None)
                and pane_id == self.drv.pane_id("AU")):
            self.fired = True
            self.drv._respond("AU")                  # the old prompt's PASS, filed DURING the wait
            return (False, "BUSY")
        return (True, "IDLE")


class TestTheRulingsBoundaryIsTakenWhenItIsSent:
    """audit rework #10: the standalone ruling's entry boundary is taken AFTER the train waited
    for the pane, right before the ruling is typed — a result for the old prompt filed during that
    wait never counts as the role acting on the ruling."""

    _run = TestTheHoldFinishesItsOwnSend._run

    def test_an_old_result_filed_during_the_wait_does_not_ship_the_run(self, env_loop, codex,
                                                                       monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        rid = "2026-11-28_2903"
        status, drv, held, log = self._run(
            env_loop, codex, "rul3", rid, pane, respond_on_finish=False,
            hook=_rule_when(lambda p: p.enters == 1),        # during the delivery check
            au=(("verdict", "PASS"),),                       # ONLY the old prompt's result
            sensor=_OldResultDuringTheSettleWait)
        assert pane.filed == [1] and pane.enters == 1
        au = [text for role, text in drv.calls if role == "AU"]
        assert au and "Review the alternate fixture first" in au[-1], au
        assert "DECISION: PASS" in log                      # the old prompt's PASS was filed…
        assert status != loop.SHIPPED, "the old prompt's PASS shipped the run"
        assert not [c for c in drv.calls if c[0] == "SU"], "the supervisor was prompted"

    def test_a_result_filed_after_the_ruling_goes_on(self, env_loop, codex, monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        status, drv, held, log = self._run(
            env_loop, codex, "rul4", "2026-11-28_2904", pane, respond_on_finish=False,
            hook=_rule_when(lambda p: p.enters == 1),
            au=(("verdict", "PASS"), ("verdict", "PASS")),   # the old one, then the ruling's
            sensor=_OldResultDuringTheSettleWait)
        assert status == loop.SHIPPED and pane.enters == 1
        assert log.count("Auditor (auditor): DECISION: PASS") == 2


# ============================================ audit rework #11 — the boundary is the submission
def _respond_on_reads(when_old, when_fast=None):
    """A ``drv_hook``: the auditor files its scripted results at moments of the LIVE send —
    ``when_old(pane)``: the OLD prompt's result (e.g. while the ruling is only a draft in the box,
    before its Enter); ``when_fast(pane)``: a FAST answer to the ruling right after its Enter."""
    def hook(drv, pane):
        from observatory import holo_terminal
        real = holo_terminal.capture_checked
        done: list = []

        def _read(*a, **k):
            if "old" not in done and when_old(pane):
                done.append("old")
                drv._respond("AU")
            elif when_fast is not None and "fast" not in done and when_fast(pane):
                done.append("fast")
                drv._respond("AU")
            return real(*a, **k)
        holo_terminal.capture_checked = _read
        pane.responded = done
    return hook


def _ruling_drafted(pane) -> bool:
    """The standalone ruling is TYPED in the box and its Enter not yet written."""
    return pane.enters == 1 and "Review the alternate fixture first" in (pane.box or "")


class TestTheRulingsAnswerIsBoundToItsSubmission:
    """audit rework #11, through the LIVE TRANSPORT SEAM: the standalone ruling goes through
    ``panes.LiveTransport.send`` like any message (types, looks, re-checks the screen, then ONE
    separate Enter through the funnel). Its answer must be filed after THAT Enter."""

    _run = TestTheHoldFinishesItsOwnSend._run

    def test_a_result_filed_while_the_ruling_is_a_draft_does_not_count(self, env_loop, codex,
                                                                       monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        status, drv, held, log = self._run(
            env_loop, codex, "rul5", "2026-11-28_2905", pane, respond_on_finish=False,
            hook=_rule_when(lambda p: p.enters == 1),        # ruled during the delivery check
            au=(("verdict", "PASS"),),                       # ONLY the old prompt's result
            live_au=True, drv_hook=_respond_on_reads(_ruling_drafted))
        assert pane.filed == [1] and pane.responded == ["old"], pane.responded
        assert pane.enters == 2 and len(pane.submitted) == 2       # the turn, then the ruling
        assert "Review the alternate fixture first" in pane.submitted[1]
        assert "to see new log entries" not in pane.submitted[1]   # the turn was not retyped
        assert status != loop.SHIPPED, "a result filed before the ruling's Enter shipped the run"
        assert not [c for c in drv.calls if c[0] == "SU"], "the supervisor was prompted"

    def test_a_fast_answer_right_after_the_submit_counts(self, env_loop, codex, monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        status, drv, held, log = self._run(
            env_loop, codex, "rul6", "2026-11-28_2906", pane, respond_on_finish=False,
            hook=_rule_when(lambda p: p.enters == 1),
            au=(("verdict", "PASS"), ("verdict", "PASS")),
            live_au=True,
            drv_hook=_respond_on_reads(_ruling_drafted, lambda p: p.enters == 2))
        assert pane.responded == ["old", "fast"], pane.responded
        assert status == loop.SHIPPED and pane.enters == 2
        assert log.count("Auditor (auditor): DECISION: PASS") == 2


class TestTheSubmitHook:
    def test_it_fires_once_at_the_enter_write_never_for_other_keys_or_a_refused_enter(self,
                                                                                    codex):
        from observatory import actions
        pane = CodexPane()
        codex(pane)
        fired: list = []
        with actions.on_submit(lambda: fired.append(len(pane.bytes))):
            actions.send_to_pane_by_id("cx1", key="ctrl-u")
            actions.send_to_pane_by_id("cx1", text="go on", enter=False)
            assert fired == []                               # no Enter yet
            actions.send_to_pane_by_id("cx1", key="enter")
            actions.send_to_pane_by_id("cx1", key="enter")
        assert fired == [2], fired       # once, before the Enter's bytes (ctrl-u + text before)
        pane = CodexPane(menu=["  Delete it?", "› 1. Yes", "  2. No"])
        codex(pane)
        fired.clear()
        with actions.on_submit(lambda: fired.append(True)):
            assert not actions.send_to_pane_by_id("cx1", key="enter")["ok"]
        assert fired == [] and pane.enters == 0           # the gate refused: no submit


# ============================================ audit rework #12 — only the line's OWN Enter
_RATE_MENU = ["  Approaching rate limits", "  Switch to gpt-6-luna for lower credit usage?", "",
              "  1. Switch to gpt-6-luna         Fast and affordable model for easier tasks.",
              "› 2. Keep current model",
              "  3. Keep current model (never show again)  Hide future rate limit reminders",
              "", "  enter select · esc back"]


class _MenuPane(CodexPane):
    """A CodexPane whose Enter on a menu CHOOSES the highlighted row and closes it (codex's own
    catalogued rate-limit menu: `Keep current model` already highlighted)."""

    def write(self, data: bytes) -> dict:
        if data == b"\r" and self.menu is not None:
            self.bytes.append(data)
            self.line += 1
            self.runs = []
            self.menu = None
            return {"ok": True, "written": 1}
        return super().write(data)


def _menu_before_the_ruling(when_fast=None):
    """A ``drv_hook``: codex draws its rate-limit menu right before the standalone ruling is sent
    (the send's own gate answers it first); the auditor files its OLD result while the ruling is a
    draft in the box, and (``when_fast``) a fast answer after the ruling's Enter."""
    def hook(drv, pane):
        _respond_on_reads(lambda p: "Review the alternate fixture first" in (p.box or ""),
                          when_fast)(drv, pane)
        real = drv.nudge

        def _nudge(role, text):
            if role == "AU" and "Review the alternate fixture first" in text:
                pane.menu = list(_RATE_MENU)
            return real(role, text)
        drv.nudge = _nudge
    return hook


class TestACatalogueAnswerNeverTakesTheRulingsBoundary:
    """audit rework #12: the live send answers a CATALOGUED pop-up (codex's rate-limit menu) with
    an Enter of its own before it types the ruling — that Enter is not the ruling's submission."""

    _run = TestTheHoldFinishesItsOwnSend._run

    def test_an_old_result_after_the_menu_answer_does_not_count(self, env_loop, codex,
                                                                monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = _MenuPane()
        status, drv, held, log = self._run(
            env_loop, codex, "rul7", "2026-11-28_2907", pane, respond_on_finish=False,
            hook=_rule_when(lambda p: p.enters == 1),
            au=(("verdict", "PASS"),), live_au=True, drv_hook=_menu_before_the_ruling())
        assert pane.responded == ["old"], pane.responded
        assert pane.enters == 3 and pane.menu is None            # turn, menu answer, ruling
        assert len(pane.submitted) == 2 and "Review the alternate" in pane.submitted[1]
        assert status != loop.SHIPPED, "the old result shipped the run"
        assert not [c for c in drv.calls if c[0] == "SU"], "the supervisor was prompted"

    def test_a_fast_answer_after_the_rulings_own_enter_counts(self, env_loop, codex,
                                                              monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = _MenuPane()
        status, drv, held, log = self._run(
            env_loop, codex, "rul8", "2026-11-28_2908", pane, respond_on_finish=False,
            hook=_rule_when(lambda p: p.enters == 1),
            au=(("verdict", "PASS"), ("verdict", "PASS")), live_au=True,
            drv_hook=_menu_before_the_ruling(lambda p: p.enters == 3))
        assert pane.responded == ["old", "fast"], pane.responded
        assert status == loop.SHIPPED and pane.enters == 3


def _old_during_the_final_look(when_fast=None):
    """A ``drv_hook``: the role files a result while the train takes its FINAL LOOK before its
    own Enter (the message still unsent in the box) — and, ``when_fast``, one after that Enter."""
    def _final_look(_p) -> bool:
        from observatory import holo_terminal
        return bool(getattr(holo_terminal._READ_GUARD, "on", False))
    return lambda drv, pane: _respond_on_reads(_final_look, when_fast)(drv, pane)


class TestTheHoldsOwnEnterIsTheTurnsBoundary:
    """audit rework #12, the same rule for the train's own recovery Enter: a turn the hold (or a
    resumed run) finishes counts its results from THAT Enter's submission — never from the hold,
    while the message sat unsent in the box."""

    _run = TestTheHoldFinishesItsOwnSend._run

    def test_a_result_filed_before_the_holds_enter_does_not_count(self, env_loop, codex,
                                                                 monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        status, drv, held, log = self._run(
            env_loop, codex, "own1", "2026-11-28_3001", pane, respond_on_finish=False,
            au=(("verdict", "PASS"),), drv_hook=_old_during_the_final_look())
        assert pane.responded == ["old"] and pane.enters == 1, pane.responded
        assert "pressed Enter for the train's own message on the AU pane" in log
        assert status != loop.SHIPPED, "a result filed before the Enter shipped the run"
        assert not [c for c in drv.calls if c[0] == "SU"]

    def test_a_result_after_the_holds_enter_counts(self, env_loop, codex, monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        pane = CodexPane()
        status, drv, held, log = self._run(
            env_loop, codex, "own2", "2026-11-28_3002", pane, respond_on_finish=False,
            au=(("verdict", "PASS"), ("verdict", "PASS")),
            drv_hook=_old_during_the_final_look(lambda p: p.enters == 1))
        assert pane.responded == ["old", "fast"] and status == loop.SHIPPED

    def test_a_resumed_runs_leftover_line_counts_from_its_own_enter(self, env_loop, codex,
                                                                    monkeypatch):
        from conveyor_engine import loop
        from observatory import holo_terminal
        monkeypatch.setattr(holo_terminal, "capture_checked", holo_terminal.capture_checked)
        resumed = TestTheResumedDriver()
        status, pane, drv, holds, log = resumed._resume(
            env_loop, codex, "own3", "2026-11-28_3003", respond_on_finish=False,
            drv_hook=_old_during_the_final_look())
        assert pane.responded == ["old"] and pane.enters == 1, pane.responded
        assert status != loop.SHIPPED, "a result filed before the resume's Enter shipped the run"
        assert not [c for c in drv.calls if c[0] == "SU"]
