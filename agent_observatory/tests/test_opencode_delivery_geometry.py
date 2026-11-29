"""An autonomous OpenCode pane boots, is PROVEN ready, and gets its bootstrap exactly once.

Regression cover for the 2026-08-15 R8 stall (crew ``2026-08-15_0001``, RS#2): the crew bootstrap
was visibly held in OpenCode's composer, `prepare_pane` never confirmed the input box, repeated
gated Enter sends were accepted by ptyd, no OpenCode session was created, and RS#2 never joined —
so the crew sat on its 24h all-aboard window with nothing to report.

The pane double here is not invented. It reproduces the geometry measured cold on the production
spawn path and committed under ``tests/fixtures/screens/composer/opencode_composer_300rows_*.txt``:

  * a pane is spawned at ``config.PANE_SPAWN_ROWS`` (300) rows;
  * with no messages yet, OpenCode CENTRES its composer — box at rows ~149-155, 140 blank rows
    below it, only the cwd/version status on the last row;
  * once a message is submitted the transcript takes the top of the grid and the box settles just
    above the footer — and the submitted prompt STAYS on screen, in the transcript, forever.

Against that pane the old fixed 44-row tail reads rows 256-299, which contains no composer at all.
Every test below fails on the pre-fix code, each in its own way:

  * readiness  — the sentinel is typed into a box the probe cannot see -> ready=False after the
                 full timeout, and the crew briefs a pane it never proved ready;
  * landing    — "did my body land?" is a false NO, so the body is typed FIVE times;
  * submission — "is it still in the box?" is a false YES-it-left, so an unsubmitted bootstrap is
                 recorded as delivered;
  * transcript — with the window merely widened and no composer locator, the submitted copy in
                 the transcript reads as a live composer and the next prompt is never typed.

The non-opencode half of each claim is pinned too: those runtimes must keep reading exactly the
rows they read before.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from conveyor_engine import panes as train_panes
from crew import drive
from observatory import config, pane_composer

ROWS = 300
COLS = 300
BOOTSTRAP = (
    "You are RS#2 on research crew 2026-08-15_0001. FIRST run "
    "/home/user/agent_observatory_v1/crew_runs/2026-08-15_0001/bin/rs2 join in your shell, then "
    "read your briefing and follow it. Work only in your slot folder. This wake IS your turn — "
    "begin now and flip your STATUS.txt row when done."
)


class FakeOpencodePane:
    """OpenCode 1.18.18's real 300-row layout, driven by ptyd-shaped send/capture calls.

    ``wedged=True`` renders the pre-TUI blank grid a genuinely stuck process leaves behind, so the
    readiness probe has something honest to fail on.
    ``enters_to_submit`` models a composer that ignores the first Enter(s) — the "prompt visibly
    held in the box" half of the incident.
    """

    BOX_LEFT = "┃"
    RULE = "╹" + "▀" * 78

    def __init__(self, *, wedged: bool = False, enters_to_submit: int = 1,
                 swallow_chunks: int = 0) -> None:
        self.buf = ""
        self.submitted: list = []
        self.transcript: list = []
        self.typed_bodies: list = []       # every complete body that reached the box
        self.enters = 0
        self.wedged = wedged
        self.enters_to_submit = enters_to_submit
        self.swallow_chunks = swallow_chunks
        self._enters_on_current = 0
        self._chunks_since_clear = 0

    # ---- write surface (stands in for observatory.actions.send_to_pane_by_id) ----
    def send(self, pane_id: str, **kw) -> dict:
        key = kw.get("key")
        keys = kw.get("keys")
        if keys:
            for k in keys:
                self.send(pane_id, key=k)
            return {"ok": True, "sent": True}
        if key == "ctrl-u":
            if self.buf:
                self._chunks_since_clear = 0
            self.buf = ""
            self._enters_on_current = 0
        elif key == "enter":
            self.enters += 1
            self._enters_on_current += 1
            if self.buf and self._enters_on_current >= self.enters_to_submit:
                self._take(self.buf)
                self.buf = ""
                self._enters_on_current = 0
        elif "text" in kw and kw["text"] is not None:
            if self._chunks_since_clear < self.swallow_chunks:
                self._chunks_since_clear += 1      # a busy TUI ate this keystroke, zero echo
            else:
                self._chunks_since_clear += 1
                self.buf += kw["text"]
            if kw.get("enter"):
                self._take(self.buf)
                self.buf = ""
        return {"ok": True, "sent": True}

    def _take(self, msg: str) -> None:
        self.submitted.append(msg)
        self.transcript.append(msg)

    # ---- read surface (stands in for observatory.holo_terminal.capture) ----
    def capture(self, pane_id: str, lines: int = None, scrollback: int = None) -> str:
        # Spelled the way ``holo_terminal.capture`` spells it — ``n = int(lines)`` then a tail
        # slice bound by ``n`` — because a stand-in that trims by anything else is exactly what
        # ``test_capture_scrollback_semantics`` sweeps this tree for, and rightly: the budget is
        # ``lines``, never ``scrollback``.
        grid = self._grid()
        if lines is None:
            return "\n".join(grid)
        n = int(lines)
        return "\n".join(grid[-n:])

    def panes_rich(self) -> list:
        return [{"pane_id": "oc-pane", "addr": "oc-pane", "label": "opencode",
                 "command": "opencode", "pane_height": ROWS, "pane_width": COLS}]

    # ---- layout ----
    def _wrap(self, text: str, width: int = 70) -> list:
        return [text[i:i + width] for i in range(0, len(text), width)] or [""]

    def _box(self) -> list:
        rows = [f"{self.BOX_LEFT}"]
        for row in self._wrap(self.buf) if self.buf else [""]:
            rows.append(f"{self.BOX_LEFT}  {row}")
        rows.append(f"{self.BOX_LEFT}")
        rows.append(f"{self.BOX_LEFT}  Build · MiniMax-M3 MiniMax (minimax.io) · thinking")
        rows.append(self.RULE)
        rows.append("tab agents  ctrl+p commands")
        return rows

    def _grid(self) -> list:
        if self.wedged:
            return [""] * ROWS          # a stuck process: a blank grid, nothing painted
        box = self._box()
        status = "~/crew_runs/2026-08-15_0001/2_opencode:main"
        if not self.transcript:
            # No messages yet: OpenCode CENTRES the whole splash+composer block.
            logo = ["", "█▀▀█ █▀▀█ █▀▀█ █▀▀▄ █▀▀▀ █▀▀█ █▀▀█ █▀▀█", ""]
            block = logo + box
            top = max(0, (ROWS - len(block)) // 2 - 6)
            grid = [""] * top + block
            grid += [""] * max(0, ROWS - 1 - len(grid))
            return (grid + [status])[:ROWS]
        # With a transcript: messages at the top, composer settled above the footer.
        head: list = []
        for msg in self.transcript:
            head.append(f"{self.BOX_LEFT}")
            head += [f"{self.BOX_LEFT}  {r}" for r in self._wrap(msg)]
            head.append("")
            head.append("  (assistant replied)")
            head.append("")
        footer = "⬝⬝⬝■■■  esc interrupt                    tab agents  • OpenCode 1.18.18"
        pad = max(0, ROWS - 1 - len(head) - len(box))
        grid = head + [""] * pad + box + [footer]
        return grid[-ROWS:]


@pytest.fixture(autouse=True)
def clean_pending():
    drive._pending.clear()
    yield
    drive._pending.clear()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE", "_LANDED_POLL_S"):
        monkeypatch.setattr(drive, name, 0.0)


@pytest.fixture
def oc_pane(monkeypatch):
    def _install(**kw) -> FakeOpencodePane:
        fp = FakeOpencodePane(**kw)
        monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fp.send)
        monkeypatch.setattr(drive.holo_terminal, "capture", fp.capture)
        monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", fp.panes_rich)
        return fp
    return _install


def _flat(text: str) -> str:
    return " ".join(text.split())


# ------------------------------------------------------------------ readiness (card test 3 + 6)

def test_prepare_pane_confirms_a_300row_opencode_composer(oc_pane):
    """The readiness sentinel is typed into a box 150 rows above the bottom — and PROVEN there.

    Pre-fix this returned ready=False after the full 45s timeout on the real production path
    (measured live 2026-08-18: ``{"ok": true, "ready": false}`` after 48.5s)."""
    fp = oc_pane()
    res = asyncio.run(drive.prepare_pane("oc-pane", is_ai=True, timeout=10.0))
    assert res["ready"] is True, res
    assert res["reason"] == "composer_echo_confirmed"
    assert res["kind"] == "opencode" and res["rows"] == ROWS
    assert fp.buf == "", "the readiness sentinel must be cleared out of the composer"
    assert fp.submitted == [], "the readiness probe must never submit anything"


def test_prepare_pane_on_a_wedged_pane_returns_a_bounded_explicit_failure(oc_pane):
    """A genuinely unready startup says WHY, inside the timeout — not silence for 24 hours."""
    oc_pane(wedged=True)
    res = asyncio.run(drive.prepare_pane("oc-pane", is_ai=True, timeout=3.0))
    assert res["ready"] is False
    assert res["reason"] == "no_screen", res
    assert res["waited_s"] <= 10.0, "the failure verdict must be BOUNDED by the timeout"
    assert res["kind"] == "opencode"


def test_prepare_pane_reports_echo_failure_distinctly(oc_pane, monkeypatch):
    """A pane that paints a screen but never echoes is a DIFFERENT class from one that is dead."""
    fp = oc_pane()
    monkeypatch.setattr(drive.actions, "send_to_pane_by_id",
                        lambda pane_id, **kw: {"ok": True, "sent": True})  # keystrokes go nowhere
    res = asyncio.run(drive.prepare_pane("oc-pane", is_ai=True, timeout=3.0))
    assert res["ready"] is False
    assert res["reason"] == "echo_not_observed", res
    assert fp.submitted == []


# ------------------------------------------------------------- exactly-once delivery (card 4/5)

def test_bootstrap_is_typed_once_and_submitted_once(oc_pane):
    """ONE logical bootstrap -> ONE submitted message, with the body typed a single time.

    Pre-fix the landed-check could not see the composer, so the body was re-typed the full 5
    opencode retries before a single Enter went out."""
    fp = oc_pane()
    res = asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert res["ok"] and res["landed"] is True and res["submitted"] is True, res
    assert len(fp.submitted) == 1, f"expected ONE submitted message, got {len(fp.submitted)}"
    assert fp.submitted[0] == _flat(BOOTSTRAP)
    assert fp.submitted[0].count("You are RS#2") == 1, "the prompt was concatenated with itself"
    assert fp.enters <= 1 + drive._EXTRA_ENTERS, "Enter retries must stay bounded"


def test_a_prompt_held_in_the_composer_gets_one_enter_and_is_reported_not_delivered(oc_pane):
    """A composer that ignores the first Enter: 'the bootstrap was visible in the composer but did
    not submit'. Card 2026-11-28 (audit rework #1): an engine message gets ONE Enter — the bounded
    Enter retry is gone. The box is re-READ (effect-verified) and the message is reported NOT
    DELIVERED: text still in the box, and remembered so nothing is typed over it."""
    fp = oc_pane(enters_to_submit=3)
    res = asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert res["submitted"] is False and res["held"] is True, res
    assert res["delivery"]["line"] == "NOT DELIVERED: text still in the box"
    assert fp.submitted == [] and fp.enters == 1, (fp.submitted, fp.enters)
    assert drive._pending.get("oc-pane") == _flat(BOOTSTRAP)


def test_a_composer_that_never_submits_is_remembered_not_retyped_over(oc_pane):
    """Unprovable submission is REMEMBERED; the next brief flushes it instead of stacking on it."""
    fp = oc_pane(enters_to_submit=99)
    asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert fp.submitted == [], "nothing could have been submitted"
    assert drive._pending.get("oc-pane") == _flat(BOOTSTRAP), (
        "an unproven submission must be remembered so the next brief does not type over it")


def test_a_submitted_prompt_in_the_transcript_is_not_read_as_a_live_composer(oc_pane):
    """The SAME prompt sent twice is typed twice — the transcript copy must not fake a full box.

    Engine B/R hand a role the same turn prompt again; if the transcript copy reads as 'still in
    the composer', brief answers it with a bare Enter and the prompt is never delivered.

    This one guards the FIX rather than reproducing the bug: it is the test that goes red if the
    read window is widened to the pane's real height WITHOUT also locating the box (the obvious
    shortcut), because opencode's 300-row screen carries every prompt it ever took in the
    transcript above the composer. ``test_pane_composer.py`` pins the same claim directly against
    the real captured screen."""
    fp = oc_pane()
    asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert len(fp.submitted) == 1
    res = asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert res["landed"] is True and res["submitted"] is True, res
    assert len(fp.submitted) == 2, (
        "the second delivery was swallowed — a transcript copy was mistaken for a live composer")
    assert fp.submitted[1] == _flat(BOOTSTRAP)


def test_a_swallowed_body_is_never_retyped(oc_pane):
    """A busy TUI that eats the first keystrokes: card 2026-11-28 (audit rework #2) — the body is
    TYPED ONCE (no re-type, clean or not), its one Enter goes in, and what reached the box is never
    reported DELIVERED: the CLI never showed it took the message."""
    fp = oc_pane(swallow_chunks=2)
    res = asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert res["submitted"] is False and res["delivery"]["delivered"] is False, res
    assert fp.enters == 1
    assert len(fp.typed_bodies) <= 1, "the body was typed again"


# ------------------------------------------------------- geometry is what makes the above work

def test_delivery_reads_the_whole_pane_for_opencode_and_a_44_row_tail_otherwise(monkeypatch):
    """PIN the read window per runtime — the one line that separates 'sees the box' from 'blind'."""
    seen: list = []
    fp = FakeOpencodePane()

    def spy(pane_id, lines=None, scrollback=None):
        seen.append(lines)
        return fp.capture(pane_id, lines=lines)

    monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fp.send)
    monkeypatch.setattr(drive.holo_terminal, "capture", spy)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", fp.panes_rich)
    asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    # the COMPOSER reads keep the pane's geometry; the delivery verdict (card 2026-11-28, audit
    # rework #4) reads the WHOLE visible grid — an echo sits at the top of a 300-row pane
    composer = [n for n in seen if n is not None]
    assert composer and set(composer) == {ROWS}, (
        f"opencode must be read at its own height: {set(seen)}")
    assert None in seen, "the delivery verdict must read the whole visible grid"

    seen.clear()
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": "oc-pane", "label": "claude", "command": "claude",
                                  "pane_height": ROWS}])
    drive._pending.clear()
    asyncio.run(drive.brief("oc-pane", BOOTSTRAP))
    assert {n for n in seen if n is not None} == {pane_composer.TAIL_LINES}, (
        f"a bottom-anchored runtime must keep the 44-row tail: {set(seen)}")
    assert None in seen, "the delivery verdict must read the whole visible grid"


def test_pane_profile_reads_kind_and_height_from_one_ptyd_record(monkeypatch):
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": "p", "label": "opencode", "pane_height": 300}])
    assert drive._pane_profile("p") == ("opencode", 300)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
    assert drive._pane_profile("p") == ("", None)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": "p", "label": "opencode", "pane_height": "junk"}])
    assert drive._pane_profile("p") == ("opencode", None)


# -------------------------------------------------------- Crew Train shares the fix (card 9)

def test_crew_train_send_line_reads_the_opencode_composer(monkeypatch):
    """The train's COPY of the send recipe must be covered by the SAME geometry fix.

    Crew Train spawns opencode through the identical autonomous surface, into a train worktree
    nested under the same repository — so the 44-row tail was blind there too. Its landed-check
    read a 10-row tail, which is blinder still."""
    fp = FakeOpencodePane()
    seen: list = []

    def spy(session_id, lines=None, scrollback=None):
        seen.append(lines)
        return fp.capture(session_id, lines=lines)

    monkeypatch.setattr(train_panes.actions, "send_to_pane_by_id", fp.send)
    monkeypatch.setattr(train_panes.holo_terminal, "capture", spy)
    monkeypatch.setattr(train_panes.holo_terminal, "list_panes_rich", fp.panes_rich)
    for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE"):
        monkeypatch.setattr(train_panes, name, 0.0)
    res = train_panes._send_line("oc-pane", BOOTSTRAP, runtime="opencode")
    assert res["ok"] and res["sent"]
    assert len(fp.submitted) == 1, f"train delivered {len(fp.submitted)} messages"
    assert fp.submitted[0] == _flat(BOOTSTRAP)
    assert ROWS in seen, f"the train must read opencode at its own height: {set(seen)}"


def test_crew_train_send_line_tail_reads_are_unchanged_for_other_runtimes(monkeypatch):
    """PIN: a non-opencode train send still reads the exact 10-row / 4-row tails it always did."""
    fp = FakeOpencodePane()
    seen: list = []

    def spy(session_id, lines=None, scrollback=None):
        seen.append(lines)
        return fp.capture(session_id, lines=lines)

    monkeypatch.setattr(train_panes.actions, "send_to_pane_by_id", fp.send)
    monkeypatch.setattr(train_panes.holo_terminal, "capture", spy)
    monkeypatch.setattr(train_panes.holo_terminal, "list_panes_rich",
                        lambda: pytest.fail("a bottom-anchored runtime must not query geometry"))
    for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE"):
        monkeypatch.setattr(train_panes, name, 0.0)
    train_panes._send_line("cl-pane", BOOTSTRAP, runtime="claude")
    assert set(seen) <= {10, 4}, f"unexpected tail sizes for claude: {set(seen)}"


# ------------------------------------------------- launch-scoped opencode config (card 1 + 2)

def test_autonomous_opencode_spawn_is_scoped_without_touching_global_config(monkeypatch):
    """An autonomous opencode pane carries the scoped launch env INLINE — no file is written."""
    from observatory import actions
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(argv=list(argv), cwd=cwd, env=dict(env or {}),
                                     label=label) or {"id": "sid"}))
    res = actions.spawn_crew_agent("opencode", "/home/user/agent_observatory_v1/Research_from_Crew/x/2_opencode")
    assert res["ok"]
    import json
    payload = json.loads(seen["env"]["OPENCODE_CONFIG_CONTENT"])
    assert payload["snapshot"] is False
    assert seen["argv"][0].endswith("opencode"), seen["argv"]


def test_autonomous_opencode_spawn_disables_the_file_watcher(monkeypatch):
    """THE ROOT-CAUSE FIX, pinned at the spawn surface.

    opencode's startup needs ~2 per-user `inotify` INSTANCES. That quota is shared with the whole
    desktop and is small (`fs.inotify.max_user_instances`=128; this machine idles at 124/128 with
    no opencode running). With none free, opencode stops dead at `init`: no session is created,
    a defunct `git` child is left behind, its log's last line is `init` — and yet its TUI has
    already rendered and still ECHOES keystrokes, so the bootstrap lands visibly in the composer
    and every Enter is a no-op. Measured on the production spawn path with an unrelated process
    holding the last 2 instances and NO other opencode alive: baseline wedged, the same spawn
    with this env variable initialised and submitted on the first Enter (2026-08-18)."""
    from observatory import actions
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(env=dict(env or {})) or {"id": "sid"}))
    actions.spawn_crew_agent("opencode", "/tmp")
    assert seen["env"]["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] == "true"


def test_an_operator_export_of_the_watcher_flag_wins(monkeypatch):
    """An operator who exported their own value keeps it — we only ever fill a blank."""
    assert "OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER" not in config.opencode_launch_env(
        {"OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "false"})
    assert config.opencode_launch_env(
        {"OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "false",
         "OPENCODE_CONFIG_CONTENT": '{"snapshot":true}'}) == {}


def test_a_malformed_config_content_still_gets_the_watcher_fix():
    """A config document we refuse to touch must not cost the pane the root-cause fix too."""
    out = config.opencode_launch_env({"OPENCODE_CONFIG_CONTENT": "{not json"})
    assert out == {"OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "true"}


def test_interactive_opencode_keeps_its_snapshots_but_gets_the_root_cause_fix(monkeypatch):
    """The two boundaries are deliberately DIFFERENT, and this pins both.

    The `+ opencode` button is not an Observatory-owned ephemeral workspace, so it keeps
    opencode's snapshots/undo exactly as the operator configured them. It DOES get the file-watcher
    off-switch, because the failure that prevents is silent and total — the pane paints, echoes
    what you type, and answers nothing, forever — and an operator staring at a dead pane is the
    experience this card exists to end."""
    from observatory import actions
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(env=dict(env or {})) or {"id": "sid"}))
    actions.spawn_agent_pane("opencode", cwd="/tmp")
    assert "OPENCODE_CONFIG_CONTENT" not in seen["env"], "interactive panes keep their snapshots"
    assert seen["env"]["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] == "true"


@pytest.mark.parametrize("agent", ["claude", "codex", "opencode", "qwen", "hermes"])
def test_interactive_spawn_envs_are_otherwise_unchanged(agent, monkeypatch):
    """Only opencode's env gains the watcher key; every other button is byte-identical."""
    from observatory import actions
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(env=dict(env or {})) or {"id": "sid"}))
    actions.spawn_agent_pane(agent, cwd="/tmp")
    expected = dict(actions._agent_env())
    if agent == "opencode":
        expected["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] = "true"
    assert seen["env"] == expected, f"{agent} interactive spawn env drifted"


def test_the_watcher_fix_has_its_own_door(monkeypatch):
    """The other direction: switching the watcher fix off leaves the snapshot scoping intact."""
    monkeypatch.setattr(config, "OPENCODE_DISABLE_FILEWATCHER", False)
    assert config.opencode_watcher_env({}) == {}
    import json
    out = config.opencode_launch_env({})
    assert "OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER" not in out
    assert json.loads(out["OPENCODE_CONFIG_CONTENT"])["snapshot"] is False


@pytest.mark.parametrize("runtime", ["claude", "codex", "qwen", "hermes", "grok", "antigravity"])
def test_other_autonomous_spawn_envs_are_unchanged(runtime, monkeypatch):
    """No other runtime's spawn environment gains anything from the opencode scoping."""
    from observatory import actions
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(env=dict(env or {})) or {"id": "sid"}))
    actions.spawn_crew_agent(runtime, "/tmp")
    assert seen["env"] == actions._agent_env(), f"{runtime} spawn env drifted"


def test_scoped_override_merges_with_an_operator_value_and_never_replaces_it():
    """Existing settings are PRESERVED; an explicit operator choice WINS; junk fails safe."""
    import json
    merged = config.opencode_launch_env(
        {"OPENCODE_CONFIG_CONTENT": '{"model":"minimax/MiniMax-M3","permission":"allow"}'})
    payload = json.loads(merged["OPENCODE_CONFIG_CONTENT"])
    assert payload["model"] == "minimax/MiniMax-M3" and payload["permission"] == "allow"
    assert payload["snapshot"] is False
    # the operator asked for snapshots explicitly -> we do not override them (the independent
    # env-only watcher fix is unaffected; it has its own opt-out, tested above)
    for junk in ('{"snapshot":true}', "{not json", '"a string"', "[1,2]"):
        assert "OPENCODE_CONFIG_CONTENT" not in config.opencode_launch_env(
            {"OPENCODE_CONFIG_CONTENT": junk}), junk


def test_crew_train_opencode_spawn_goes_through_the_same_fixed_surface(monkeypatch):
    """PINNING TEST for the Crew Train half of the conclusion (card requirement 9).

    Crew Train does NOT have its own spawn: ``conveyor_engine.panes.LiveTransport.spawn`` calls
    ``actions.spawn_crew_agent`` — the same autonomous surface crews use. So a train opencode pane
    is covered by the launch-scoped fixes by construction, not by a second copy of them. This test
    exists so that stays true: if the train ever grows its own spawn, it goes red."""
    from observatory import actions
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(env=dict(env or {}), cwd=cwd, argv=list(argv))
                         or {"id": "train-sid"}))
    handle = train_panes.LiveTransport().spawn(
        role="CO", runtime="opencode",
        cwd="/home/user/agent_observatory_v1/.train-worktrees/2026-08-18_0004")
    assert handle is not None and handle.session_id == "train-sid"
    assert seen["env"]["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] == "true"
    import json
    assert json.loads(seen["env"]["OPENCODE_CONFIG_CONTENT"])["snapshot"] is False
    assert seen["cwd"].endswith("/.train-worktrees/2026-08-18_0004")


def test_snapshot_scoping_can_be_switched_off_without_costing_the_watcher_fix(monkeypatch):
    """The two doors are INDEPENDENT, and this is the direction that was wrong.

    `opencode_launch_env` used to answer the snapshot switch FIRST and return early, so
    `OBSERVATORY_OPENCODE_SCOPED_SNAPSHOTS=0` also stripped the watcher key — silently re-arming
    the proven inotify init wedge on exactly the autonomous crew/train panes this card exists to
    protect, while the watcher's own switch still read as ON. An operator statement about their
    REPOSITORY must not reach through and disable a fix about a PROCESS QUOTA."""
    monkeypatch.setattr(config, "OPENCODE_SCOPED_SNAPSHOTS", False)
    out = config.opencode_launch_env({})
    assert out == {"OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "true"}, (
        "the snapshot door must not gate the root-cause fix")
    assert "OPENCODE_CONFIG_CONTENT" not in out


@pytest.mark.parametrize("snapshots,watcher,expect_snapshot_key,expect_watcher_key", [
    (True,  True,  True,  True),
    (True,  False, True,  False),
    (False, True,  False, True),
    (False, False, False, False),
])
def test_both_doors_are_independent_in_both_directions(
        snapshots, watcher, expect_snapshot_key, expect_watcher_key, monkeypatch):
    """All four toggle combinations, so neither switch can ever be reached through the other."""
    monkeypatch.setattr(config, "OPENCODE_SCOPED_SNAPSHOTS", snapshots)
    monkeypatch.setattr(config, "OPENCODE_DISABLE_FILEWATCHER", watcher)
    out = config.opencode_launch_env({})
    assert ("OPENCODE_CONFIG_CONTENT" in out) is expect_snapshot_key
    assert ("OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER" in out) is expect_watcher_key
    # the interactive surface only ever carries the watcher door, whatever snapshots say
    assert ("OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER" in config.opencode_watcher_env({})
            ) is expect_watcher_key


def test_a_wedge_proof_autonomous_spawn_survives_the_snapshot_door_being_off(monkeypatch):
    """End of the chain: with snapshot scoping OFF, a crew/train pane still gets the wedge fix."""
    from observatory import actions
    monkeypatch.setattr(config, "OPENCODE_SCOPED_SNAPSHOTS", False)
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, env=None, label=None, cols=120, rows=34:
                        (seen.update(env=dict(env or {})) or {"id": "sid"}))
    actions.spawn_crew_agent("opencode", "/tmp")
    assert seen["env"]["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] == "true"
    assert "OPENCODE_CONFIG_CONTENT" not in seen["env"]


def test_scoped_override_writes_no_file(monkeypatch, tmp_path):
    """The mechanism is an ENV VAR: proving it is inline is proving it mutates nothing on disk."""
    import ast
    import inspect
    src = inspect.getsource(config.opencode_launch_env)
    tree = ast.parse(src.lstrip())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = getattr(fn, "attr", None) or getattr(fn, "id", None)
            assert name not in {"open", "write_text", "write_bytes", "mkdir", "makedirs"}, (
                f"the launch-scoped override must not touch the filesystem (found {name})")


# --------------------------------------- the spawn env is expressed THROUGH the shipped seam

def test_opencode_env_comes_from_config_spawn_env_and_not_a_parallel_mechanism():
    """The declaration lives in the ONE place ``spawn_argv``'s partner already occupies.

    This repository ships ``config.SPAWN_ENV`` / ``config.spawn_env(lane, name)`` — executable
    policy keyed by the same allowlisted (lane, CLI) pair as argv, with kimi's Chokidar watcher
    settings declared there for the SAME inotify-instance root cause. opencode's watcher and
    snapshot keys are that policy too, so they are registered there rather than added as a second
    `if name == "opencode"` branch beside it: a second mechanism is how one lane comes to ship a
    key the other silently drops.

    Two things opencode needs that a fixed mapping cannot express — a value MERGED into what the
    operator already exports, and a key that may only fill a blank — are why ``spawn_env`` takes
    the environment; see ``config.SPAWN_ENV_RESOLVERS``."""
    from observatory import config

    assert config.spawn_env("interactive", "opencode") == {
        "OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "true"}
    autonomous = config.spawn_env("autonomous", "opencode")
    assert autonomous["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] == "true"
    assert json.loads(autonomous["OPENCODE_CONFIG_CONTENT"])["snapshot"] is False
    # …and the lane boundary is the SEAM's, not a caller's: interactive never gets the scoping.
    assert "OPENCODE_CONFIG_CONTENT" not in config.spawn_env("interactive", "opencode")


def test_the_seam_merges_an_operator_config_and_never_replaces_it():
    from observatory import config

    got = config.spawn_env("autonomous", "opencode",
                           env={"OPENCODE_CONFIG_CONTENT": '{"model":"my-model"}'})
    payload = json.loads(got["OPENCODE_CONFIG_CONTENT"])
    assert payload == {"model": "my-model", "snapshot": False}
    # An operator who ASKS for snapshots keeps them, and the strongest form of that is what
    # happens here: the merge changes nothing, so the key is not emitted AT ALL and their own
    # exported value reaches the process verbatim — we never rewrite a document we agree with.
    kept = config.spawn_env("autonomous", "opencode",
                            env={"OPENCODE_CONFIG_CONTENT": '{"snapshot":true}'})
    assert "OPENCODE_CONFIG_CONTENT" not in kept
    # an operator export of a plain key wins outright
    assert config.spawn_env(
        "interactive", "opencode",
        env={"OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "false"}) == {}


@pytest.mark.parametrize("lane", ["interactive", "autonomous"])
def test_the_seams_other_declarations_are_untouched(lane):
    """kimi's Chokidar declaration is a fixed mapping and must stay one — adding an env-aware
    resolver for opencode may not change what any other CLI receives, with or without `env`."""
    from observatory import config

    kimi = {"CHOKIDAR_USEPOLLING": "1", "CHOKIDAR_INTERVAL": "1000"}
    assert config.spawn_env(lane, "kimi") == kimi
    assert config.spawn_env(lane, "kimi", env={"CHOKIDAR_USEPOLLING": "0"}) == kimi
    for name in ("claude", "codex", "qwen", "grok", "hermes", "antigravity", "local", "nope"):
        assert config.spawn_env(lane, name) == {}
        assert config.spawn_env(lane, name, env={"ANYTHING": "1"}) == {}


def test_opencode_is_declared_watcher_heavy_so_the_budget_preflight_tells_the_truth():
    """The shipped preflight is diagnostic: it reports a scarce host inotify budget for the CLIs
    named here. opencode's startup takes ~2 instances — the measured root cause of the init wedge
    — so leaving it out made the diagnostic silent on exactly the spawn it describes."""
    from observatory import config

    assert "opencode" in config.WATCHER_HEAVY_CLIS
    assert "kimi" in config.WATCHER_HEAVY_CLIS
