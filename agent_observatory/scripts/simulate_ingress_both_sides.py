#!/usr/bin/env python3
"""simulate_ingress_both_sides.py — prove BOTH human-turn ingress doors, per CLI, offline.

``scripts/validate_pane_streams.py`` drives a REAL pane and is the ground truth, but it needs a
live agent, a model, and minutes per CLI — so it cannot be run on every change, and it has never
covered the SEND-BOX door at all (it types everything into the terminal). This harness is the
deterministic twin: it replays scripted screens for all nine runtimes through the SAME seams the
observatory runs on a timer, and drives the SAME FastAPI route the Live Sessions composer posts
to. Every CLI is proven on both doors, in one second, with no model involved.

WHAT IS REAL HERE. Nothing about the pipeline is stubbed:

  * the SEND-BOX door is the actual ``POST /api/pane/{addr}/send`` handler
    (``api.pane_actions.api_pane_send``) — including its refusal gate, so a send the PTY layer
    rejects is proven to leave no trace;
  * the TERMINAL door is the actual archive sweep
    (``runtime.loops._archive_chat_history_once``) — real per-CLI parser dispatch, real
    change-watcher, real ``chat_history.store.sync_messages``;
  * all three stores are the real ones (chat_history / tool_calls / code_history), with their
    real dedup, and the real extractor dispatch feeding the latter two.

Exactly three seams are replaced, all of them "where does a byte come from": the ptyd pane list,
the screen capture, and the pane-identity lookup. The PTY write itself is replaced too — there is
no terminal to write into — and that stub is what lets the refused-send case be exercised at all.
The ledger READ (``ptyd_client.input_log``) is the fifth seam: served from the harness's own real
``InputLedger`` so the consumer under test reads the same events the daemon would have committed.

WHAT IT PROVES, per CLI (see ``CHECKS``):
  1. a composer message is recorded once, at ingress, as ``observatory_sendbox``;
  2. its on-screen echo, swept repeatedly afterwards, never becomes a second user turn;
  3. a message typed straight into the terminal is recorded once BY THE LEDGER CONSUMER
     (``chat_history/ledger_consumer.py``) as ``direct_terminal#seq`` — the durable
     heading must carry ptyd's sequence, and with the legacy screen-derived lane armed
     at its PRODUCTION configuration, the echo reconciles onto that turn instead of
     minting a seq-less duplicate;
  4. the SAME text sent twice stays TWO turns (identity is the turn, not the text);
  5. a refused send is recorded nowhere;
  6. an unsubmitted composer draft is recorded nowhere;
  7. one streamed reply is stored once — no growing-prefix duplicates;
  8. the conversation stream holds ONLY user/assistant prose — no tool rows, no code rows;
  9. tool calls land in the tool_calls store, and code changes in the code_history store, from
     the same sweep that produced 8;
 10. re-sweeping an unchanged screen changes not one byte;
 11. the ledger consumer ran through every sweep tick with ZERO errors (a failing
     ``input_log`` seam or a missing consumer hook would fail this AND check 3).

The seams replaced are all "where does a byte come from": the ptyd pane list, the screen
capture, the pane-identity lookup, the PTY write, and the ledger READ (``input_log``),
served from ptyd's own ``InputLedger`` instance so the consumer consumes exactly what the
daemon would have committed.

FIDELITY IS CHECKED, NOT ASSUMED. A scripted screen is only useful if that CLI's real parser
reads it the way the real thing renders it, so every profile is first run through its own parser
and must yield the expected ``❯ user`` / ``● assistant`` marker stream (``_check_profile``), and
its tool/code rows must yield records from that CLI's real extractors. An unfaithful profile
FAILS loudly instead of quietly proving nothing. The row grammars come from the live captures
under ``tests/fixtures/screens/`` and from each CLI's own extractor tests.

Usage::

    python3 scripts/simulate_ingress_both_sides.py                 # all CLIs, table to stdout
    python3 scripts/simulate_ingress_both_sides.py --cli codex      # one CLI, verbose
    python3 scripts/simulate_ingress_both_sides.py --report out.md  # + a markdown report

Exit code 0 = every CLI PASSED, 1 = at least one FAILED, 2 = harness error.
``tests/test_ingress_simulator.py`` runs this same engine inside the suite, so it cannot rot.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List

_PKG_DIR = Path(__file__).resolve().parent.parent      # …/agent_observatory
if str(_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(_PKG_DIR))
#: ptyd's REAL input ledger assembles this harness's writes. A simulator that modelled the
#: assembly itself would only ever prove that it agrees with its own model of ptyd.
_PTYD_DIR = _PKG_DIR.parent / "pty_terminal"
if str(_PTYD_DIR) not in sys.path:
    sys.path.insert(0, str(_PTYD_DIR))


def _new_ledger():
    from ptyd.input_ledger import InputLedger
    return InputLedger()


# ─────────────────────────────────────────────────────────────────────────────
# The scripted talk. Same words for every CLI, so a failure is about the CLI.
# ─────────────────────────────────────────────────────────────────────────────
MARK_SB = "SIMMARKSB"        # sent through the Observatory composer (twice — identical text)
MARK_TT = "SIMMARKTT"        # typed straight into the pane's terminal
MARK_DRAFT = "SIMMARKDRAFT"  # sits UNSENT in the composer — must never be stored
MARK_REFUSED = "SIMMARKREF"  # a composer send the PTY layer refuses — must never be stored
MARK_CAP1 = "SIMMARKCAP1"    # typed while the chat is at its append cap — must queue, never
MARK_CAP2 = "SIMMARKCAP2"    #   be lost, and drain in order once the cap frees

GREETING = "Hello there, operator."
#: The streaming reply, delivered as three growth frames — the shape that produced ten duplicate
#: sections in chat_20260802_153730_08eca863.md. Long enough to clear codex's 200-char
#: tail-overlap merge floor and the stale-representation tiers.
_STORY_PARTS = [
    "The lamp room smelled of brass and cold salt, and the keeper counted the seconds "
    "between one sweep of the beam and the next as if the number could be bargained with.",
    "Below the gallery the sea worked at the rocks with the patience of something that has "
    "never once been in a hurry, and the fog came in behind it like a held breath.",
    "By morning the light had done what it always did, which was nothing anyone could point "
    "to, and everything that mattered, and the boats came home counting themselves.",
]
STORY_FRAMES = [" ".join(_STORY_PARTS[:n]) for n in (1, 2, 3)]
STORY_FULL = STORY_FRAMES[-1]


# ─────────────────────────────────────────────────────────────────────────────
# Per-CLI screen grammar. One profile per runtime; the row shapes are the live
# renderings captured under tests/fixtures/screens/ and pinned by each CLI's own
# transcript/extractor tests — never invented here.
# ─────────────────────────────────────────────────────────────────────────────
_RULE = "─" * 60


@dataclass(frozen=True)
class Profile:
    kind: str
    user: Callable[[str], List[str]]      # rows rendering a SUBMITTED user message
    asst: Callable[[str], List[str]]      # rows rendering an assistant reply
    draft: Callable[[str], List[str]]     # rows rendering an UNSUBMITTED composer draft
    tool_rows: List[str]                  # rows the tool extractor must recognise
    code_rows: List[str]                  # rows the code extractor must recognise
    footer: List[str] = field(default_factory=list)   # chrome painted on every screen
    #: How this runtime's streaming growth is expected to be resolved. ``"collapse"`` — it has a
    #: per-CLI store module, so the growth frames become ONE durable section. ``"fold_at_read"``
    #: — it routes to ``chat_history.cli.claude_store`` (the DEFAULT append-only lane), where the
    #: file deliberately keeps the partials and ``conversation_markers`` folds each adjacent
    #: prefix pair at read time. Both are CHECKED, neither is skipped: a runtime on the default
    #: lane must still SHOW the reply exactly once, which is the property that matters to a
    #: reader. Flipping a runtime to "collapse" is a per-CLI decision backed by evidence, so the
    #: value here records which contract that runtime is currently under.
    stream_store: str = "collapse"


def _lines(*chunks) -> List[str]:
    out: List[str] = []
    for c in chunks:
        out.extend(c)
    return out


PROFILES = {
    # claude: `❯ ` submitted, `● ` reply; the composer is a `❯` row delimited by rule rows
    # (claude_transcript.composer_flags — the shape that made an unsent suggestion a user turn).
    "claude": Profile(
        kind="claude",
        user=lambda t: [f"❯ {t}", ""],
        asst=lambda t: [f"● {t}", ""],
        draft=lambda t: [_RULE, f"❯ {t}", _RULE, "  ? for shortcuts"],
        tool_rows=["● Bash(python3 -m py_compile hello.py)", "  ⎿  COMPILE OK", ""],
        code_rows=["● Write(sim_hello.py)",
                   "  ⎿  Wrote 2 lines to sim_hello.py",
                   "     1  def greet(name):",
                   "     2      print(name)", ""],
    ),
    # codex: `❯ ` submitted; `› ` (U+203A) is the input box — placeholder AND in-progress echo.
    "codex": Profile(
        kind="codex",
        user=lambda t: [f"❯ {t}", ""],
        asst=lambda t: [f"● {t}", ""],
        draft=lambda t: [f"› {t}"],
        tool_rows=["• Ran python3 -m py_compile hello.py", "└ COMPILE OK", ""],
        code_rows=["• Added sim_hello.py (+2 -0)", ""],
    ),
    # qwen: `> ` submitted, `✦ ` reply, composer/idle footer rows close a frame.
    "qwen": Profile(
        kind="qwen",
        user=lambda t: [f"> {t}", "Thought for 0s"],
        asst=lambda t: [f"✦ {t}", ""],
        draft=lambda t: [f"* {t}"],                       # qwen_transcript._COMPOSER_RE
        tool_rows=["   ✓  Shell python3 -m py_compile hello.py [in /tmp/ws]", ""],
        code_rows=["   ✓  WriteFile Writing to sim_hello.py", ""],
        footer=["> Type your message or @path/to/file", "YOLO mode (shift + tab to cycle)"],
    ),
    # grok: `❯ ` submitted; a reply is only complete once its `Worked for …` footer lands
    # (grok_transcript.parse(require_complete=True) — the streaming-partial defence).
    "grok": Profile(
        kind="grok",
        user=lambda t: [f"❯ {t}", ""],
        asst=lambda t: [t, "Worked for 2s.", ""],
        draft=lambda t: ["╭────────────────────╮", f"│ ❯ {t}", "╰────────────────────╯"],
        # grok announces a change AFTER its numbered preview rows (test_grok_extractors:
        # test_code_changes_with_numbered_preview_above); a `Ran`/`Edit` line is a tool call.
        tool_rows=["Edit config.py to add a flag.", ""],
        code_rows=["1  def greet(name):", "2      print(name)",
                   "Created sim_hello.py with two lines.", ""],
    ),
    # hermes: the submitted turn is a `● ` row between two rule rows; the reply is a
    # `╭─ ⚕ Hermes ─╮ … ╰─╯` box (tests/fixtures/screens/hermes_session.txt).
    "hermes": Profile(
        kind="hermes",
        user=lambda t: [_RULE, f"● {t}", _RULE, ""],
        asst=lambda t: ["╭─ ⚕ Hermes " + "─" * 30 + "╮", f"    {t}", "╰" + "─" * 40 + "╯", ""],
        draft=lambda t: [f"› {t}"],
        # hermes' tool gutter (`  ┊ 💻 $ …`) and its `review diff` hunk, verbatim shapes from
        # tests/fixtures/screens/hermes_session.txt.
        tool_rows=["  ┊ 💻 $         python3 -m py_compile hello.py && echo \"COMPILE OK\"  0.1s", ""],
        code_rows=["a/sim_hello.py → b/sim_hello.py", "@@ -0,0 +1,2 @@",
                   "+def greet(name):", "+    print(name)",
                   "  ┊ 🔧 patch     /tmp/ws/sim_hello.py  0.1s", ""],
    ),
    # kimi: `✦ ` submitted, `● ` reply.
    "kimi": Profile(
        kind="kimi",
        user=lambda t: [f"✦ {t}", ""],
        asst=lambda t: [f"● {t}", ""],
        draft=lambda t: ["╭────────────────────╮", f"│ > {t}", "╰────────────────────╯"],
        # kimi renders a settled tool as `• Used <Tool> (<target>)` and a write's body inside a
        # `╭─ +N <path> ─` frame (tests/test_kimi_transcript.py::_SNAKE_CAP).
        tool_rows=["• Used Bash (python3 -m py_compile hello.py)", ""],
        code_rows=["• Used WriteFile (sim_hello.py)",
                   "  ╭─  +2 /tmp/ws/sim_hello.py  ──────────────────",
                   "  │  1 + def greet(name):",
                   "  │  2 +     print(name)",
                   "  ╰─────────────────────────────────────────────", ""],
    ),
    # antigravity: `> ` submitted, indented reply, `? for shortcuts` idle footer proves the
    # reply above it is complete.
    "antigravity": Profile(
        kind="antigravity",
        user=lambda t: [f"> {t}"],
        asst=lambda t: [f"  {t}", "? for shortcuts"],
        # the live input box: a `> ` row with a BORDER row on BOTH sides
        # (antigravity_transcript._BORDER_RE) — that pair is what proves "still being typed".
        draft=lambda t: ["────────────────────", f"> {t}", "────────────────────"],
        tool_rows=["● RunCommand(python3 -m py_compile hello.py)", ""],
        code_rows=["● Create(/tmp/ws/sim_hello.py)", ""],
    ),
    # opencode: user messages live in the `  ┃  ` gutter; assistant prose is indented ≥4.
    "opencode": Profile(
        kind="opencode",
        user=lambda t: [f"  ┃  {t}", ""],
        asst=lambda t: [f"    {t}", ""],
        draft=lambda t: ["  ┃ ┃", f"  ┃  > {t}", "  ┃ ┃"],
        # opencode renders both INLINE in the same `┃` gutter as prose
        # (tests/fixtures/screens/opencode_session.txt).
        tool_rows=["  ┃  $ python3 -m py_compile hello.py", "  ┃  COMPILE OK", ""],
        code_rows=["  ┃  # Wrote sim_hello.py", "  ┃",
                   "  ┃   1 def greet(name):", "  ┃   2     print(name)", "  ┃"],
    ),
    # wavefront: our own soldier — `◆ <model> › <text>` prompt, `● ` reply.
    "wavefront": Profile(
        kind="wavefront",
        user=lambda t: [f"◆ gemma-4-12B-it › {t}", ""],
        asst=lambda t: [t, ""],          # after a ▸/prompt row, plain prose IS the reply
        draft=lambda t: [f"◆ gemma-4-12B-it › "],   # an EMPTY prompt = waiting for input
        tool_rows=["▸ run_shell  python3 -m py_compile hello.py", ""],
        code_rows=["▸ write_file  sim_hello.py", ""],
        stream_store="fold_at_read",     # no STORES row: the DEFAULT append-only lane
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# The simulation engine
# ─────────────────────────────────────────────────────────────────────────────
_TZ = timezone(timedelta(hours=3))
_T0 = datetime(2026, 8, 2, 12, 0, 0, tzinfo=_TZ)

PANE_ID = "sim0ingress01"


@dataclass
class Result:
    kind: str
    checks: list = field(default_factory=list)     # [(name, ok, detail)]
    notes: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c[1] for c in self.checks)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))


def _pane(kind: str) -> dict:
    return {"pane_id": PANE_ID, "addr": PANE_ID, "pid": 31337,
            "process_start_time": 1754138250.0, "created_at": 1754138250.0,
            "runtime": kind, "command": kind, "cwd": "/tmp/ws"}


def _check_profile(profile: Profile, parser, extractors) -> "list[str]":
    """Fidelity gate: complaints about this profile's own rows, empty when it is faithful.

    A scripted screen that the CLI's real parser does not read as a two-role conversation, or
    whose tool/code rows its real extractors do not recognise, would let every downstream check
    "pass" while proving nothing. Fail it here instead."""
    problems: List[str] = []
    screen = _lines(profile.user("AAA"), profile.asst("BBB"),
                    profile.user("CCC"), profile.asst("DDD"), profile.footer)
    try:
        markers = parser.parse(screen, include_tools=False)
    except TypeError:
        markers = parser.parse(screen)
    got = [m for m in markers if m]
    want = ["❯ user", "AAA", "● assistant", "BBB", "❯ user", "CCC", "● assistant", "DDD"]
    if got != want:
        problems.append(f"screen grammar unfaithful: parser gave {got!r}, expected {want!r}")
    if extractors is not None:
        tool_fn, code_fn = extractors
        if not tool_fn(list(profile.tool_rows)):
            problems.append("tool rows are not recognised by this CLI's tool extractor")
        if not code_fn(list(profile.code_rows)):
            problems.append("code rows are not recognised by this CLI's code extractor")
    return problems


class _Sim:
    """One CLI's run: scratch stores, stubbed byte sources, real everything else."""

    #: Every ``observatory.config`` attribute this harness overrides. Listed once, so
    #: ``restore`` can put ALL of them back — leaving even one behind would point the next
    #: caller's stores at a deleted scratch dir or pin its archive kinds to whatever CLI ran
    #: last. That is not hypothetical: it is exactly what broke twelve unrelated tests when the
    #: suite first ran this harness, and it is the "no global mutable state that can
    #: cross-contaminate" rule applying to the proof harness as much as to the product.
    _CONFIG_KEYS = ("CHAT_HISTORY_DIR", "CODE_HISTORY_DIR", "TOOL_CALLS_DIR",
                    "CHAT_HISTORY_ENABLED", "CHAT_HISTORY_ASSISTANT_ENABLED",
                    "CHAT_HISTORY_ARCHIVE_ENABLED", "CHAT_HISTORY_ARCHIVE_KINDS",
                    "CHAT_HISTORY_ASSISTANT_SOURCES", "TOOL_CALLS_ENABLED",
                    "CODE_HISTORY_ENABLED", "CHAT_HISTORY_DIRECT_TERMINAL_KINDS",
                    "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED")

    def __init__(self, kind: str, root: Path):
        from observatory import config
        self.kind = kind
        self.profile = PROFILES[kind]
        self.pane = _pane(kind)
        self.root = root
        self.screen = ""
        self._config = config
        self._config_saved = {k: getattr(config, k, None) for k in self._CONFIG_KEYS}
        config.CHAT_HISTORY_DIR = root / "chat_history"
        config.CODE_HISTORY_DIR = root / "code_history"
        config.TOOL_CALLS_DIR = root / "tool_calls"
        config.CHAT_HISTORY_ENABLED = True
        config.CHAT_HISTORY_ASSISTANT_ENABLED = True
        config.CHAT_HISTORY_ARCHIVE_ENABLED = True
        config.CHAT_HISTORY_ARCHIVE_KINDS = (kind,)
        config.CHAT_HISTORY_ASSISTANT_SOURCES = (kind,)
        config.TOOL_CALLS_ENABLED = True
        config.CODE_HISTORY_ENABLED = True
        # The legacy screen-derived user lane is armed at the PRODUCTION default, not
        # blanked: six of the nine runtimes are armed live (ingress.direct_armed), so the
        # echo of every submitted prompt flows through the lane's real defences
        # (is_human_turn, confirm_sweeps, the assistant-echo test, _pair_matches, ordinal
        # reconciliation) on every sweep, exactly as it does in production. The ledger
        # consumer runs first in the same tick, so the typed turn below reaches the
        # transcript as [direct_terminal#2] through the CONSUMER, and the armed lane's
        # reconciliation of its echo is what keeps that turn to ONE section — a seq-less,
        # screen-minted duplicate fails the turn-count checks, and a dead consumer fails
        # the seq-heading check. Either lane broken fails this harness.
        # THE PRODUCTION LIST, imported — never a copy. A literal here let the simulator go on
        # proving a configuration production had stopped shipping, which is the failure mode the
        # whole "test what SHIPS" rule exists to prevent.
        config.CHAT_HISTORY_DIRECT_TERMINAL_KINDS = config.DEFAULT_DIRECT_TERMINAL_KINDS

    # -- seams -------------------------------------------------------------
    def install(self):
        from chat_history import store as chat_store
        from chat_history import ledger_consumer
        from observatory import actions, holo_terminal
        from runtime import loops
        from observatory import ptyd_client
        self._saved = {
            "list": holo_terminal.list_panes_rich,
            "capture": holo_terminal.capture,
            "resolve": chat_store.resolve_pane,
            "send": actions.send_to_pane_by_id,
            "panes": holo_terminal.list_panes,
            "input": ptyd_client.input,
            "input_log": ptyd_client.input_log,
            "consume": ledger_consumer.consume_panes,
            "notify": getattr(actions, "notify_prompt_submitted", None),
        }
        holo_terminal.list_panes = lambda: [{"pane_id": PANE_ID, "addr": PANE_ID}]
        ptyd_client.input = self._ptyd_input
        ptyd_client.input_log = self._ptyd_input_log
        # The rich row carries the SAME identity (pid + created_at) as ``self.pane`` /
        # ``_pane(kind)``: the consumer builds its store pane from this row, and a row
        # missing the pid/start would key a DIFFERENT chat than the send route — the
        # two-chat defect this whole design exists to prevent, re-created in the harness.
        holo_terminal.list_panes_rich = lambda: [
            {**_pane(self.kind), "agent_kind": self.kind}]
        holo_terminal.capture = lambda addr, **kw: self.screen
        chat_store.resolve_pane = lambda pid: _pane(self.kind)
        self.sent: list = []
        self._ledger = _new_ledger()
        # Spy, not stub: the consumer runs for real; every tick's aggregate is recorded so
        # the checks can FAIL the run on any consumer error (an unreadable ledger, a
        # missing hook). An empty report list means the hook never called the consumer.
        self.consumer_reports: list = []
        real_consume = ledger_consumer.consume_panes

        def _spied_consume(panes, **kw):
            rep = real_consume(panes, **kw)
            self.consumer_reports.append(rep)
            return rep

        ledger_consumer.consume_panes = _spied_consume
        loops._archive_watch.clear()
        chat_store._DEDUP_CACHE.clear()
        return self

    def restore(self):
        """Put every global back — the seams, the config, and the per-process caches."""
        from chat_history import store as chat_store
        from chat_history import ledger_consumer
        from observatory import actions, holo_terminal
        from runtime import loops
        from observatory import ptyd_client
        holo_terminal.list_panes_rich = self._saved["list"]
        holo_terminal.capture = self._saved["capture"]
        chat_store.resolve_pane = self._saved["resolve"]
        actions.send_to_pane_by_id = self._saved["send"]
        holo_terminal.list_panes = self._saved["panes"]
        ptyd_client.input = self._saved["input"]
        ptyd_client.input_log = self._saved["input_log"]
        ledger_consumer.consume_panes = self._saved["consume"]
        for key, value in self._config_saved.items():
            setattr(self._config, key, value)
        loops._archive_watch.clear()
        chat_store._DEDUP_CACHE.clear()

    def _ptyd_input(self, sid, data: bytes, source=None, atomic: bool = False) -> dict:
        """Stand in for ptyd — but only for the PTY itself. The assembly is ptyd's OWN ledger.

        The seam moved down here on purpose. Stubbing ``send_to_pane_by_id`` skipped
        ``actions`` and ``ptyd_client`` entirely and INVENTED the committed event, so the
        simulator agreed with itself about a chain it never ran: the real composer path (text in
        one call, its Enter in a second) recorded nothing at all while this harness reported a
        clean pass. A refused write still refuses — ptyd reports ``written=0``, the ledger sees
        no delivered byte, and no event exists to authorise a turn."""
        from ptyd.input_ledger import is_human
        text = data.decode("utf-8", "replace")
        if MARK_REFUSED in text:
            return {"ok": False, "written": 0, "dropped": len(data),
                    "error": "pane refused the write"}
        self.sent.append(text)
        src = source if is_human(source) else None
        msgs, *_ledger_state = self._ledger.assemble(data, src, atomic=atomic)
        events = self._ledger.commit(msgs, src)
        return {"ok": True, "written": len(data), "dropped": 0, "input_seq": self._ledger.seq,
                "input_events": events, "session_started_at": 1754138250.0}

    def _ptyd_input_log(self, sid, after=0) -> dict:
        """The ledger READ seam, served from the same real InputLedger the writes commit
        to — exactly the daemon's wire shape (``{ok, seq, first_seq, gap,
        session_started_at, events}``), so the consumer under test reads what ptyd would
        have answered. ``session_started_at`` matches ``_pane``'s ``created_at``, keeping
        the (pane row, ledger, chat) identity triangle on ONE session instance."""
        return {"ok": True, "seq": self._ledger.seq, "first_seq": self._ledger.first_seq,
                "gap": self._ledger.gap_after(after),
                "session_started_at": 1754138250.0,
                "events": self._ledger.since(after)}

    # -- the two doors -----------------------------------------------------
    def send_box(self, text: str) -> dict:
        """Door 1: the REAL ``POST /api/pane/{addr}/send`` handler, driven the way the UI drives
        it — the message in one call, its Enter in a second (static/app.js:1322 and :5635)."""
        from api.pane_actions import api_pane_send
        first = asyncio.run(api_pane_send(PANE_ID, {"pane_id": PANE_ID, "text": text}))
        if first.status_code != 200:
            return {"status": first.status_code}
        resp = asyncio.run(api_pane_send(PANE_ID, {"pane_id": PANE_ID, "key": "enter"}))
        return {"status": resp.status_code}

    def type_terminal(self, text: str) -> None:
        """Door 2's INPUT half: keystrokes typed into the pane's own terminal.

        Delivered into ptyd's real ledger exactly as the ``/attach/{sid}`` WebSocket
        would — keystroke semantics (``atomic=False``), declared human source
        ``direct_terminal``, the trailing Enter submitting the line. The CLI's ECHO of the
        submitted prompt is a separate thing entirely: it shows up in the scripted screens
        (each profile's ``user(...)`` rows), where the disarmed screen lane now ignores it
        — so the ONLY way this text reaches the transcript is the consumer."""
        from chat_history import ingress
        data = (text + "\r").encode()
        msgs, *_ledger_state = self._ledger.assemble(data, ingress.DIRECT, atomic=False)
        self._ledger.commit(msgs, ingress.DIRECT)
        self.sent.append(text)

    def sweep(self, rows: List[str], times: int = 2) -> None:
        """Door 2: the REAL archive sweep over a rendered screen, run ``times``.

        Twice by default, because that is what a live pane gets: the sweep fires every ~8 s while
        a screen stays up for far longer, and the store's terminal-side confirmation deliberately
        waits for a candidate to SURVIVE a re-render before writing it (see
        ``chat_history.store._DIRECT_CONFIRM_SWEEPS`` — the live claude lesson). Sweeping each
        scripted screen once would model a cadence no pane has ever had."""
        from runtime import loops
        self.screen = "\n".join(rows)
        for _ in range(max(1, times)):
            loops._archive_watch.clear()      # the watcher skips a byte-identical capture
            loops._archive_chat_history_once()

    # -- reads -------------------------------------------------------------
    def chat(self) -> dict:
        from chat_history import store as chat_store
        cid = chat_store.lookup_chat_id(self.pane)
        return chat_store.read_chat(cid) if cid else {}

    def chat_text(self) -> str:
        rec = self.chat()
        return rec.get("markdown", "") if rec else ""

    def tool_records(self) -> list:
        """The tool_calls store's own JSONL rows for this chat (the sibling stores are
        write-only surfaces — their durable file IS the read API)."""
        from chat_history import store as chat_store
        from tool_calls import store as tstore
        cid = chat_store.lookup_chat_id(self.pane)
        if not cid:
            return []
        path = tstore._path(cid)
        if not path.exists():
            return []
        return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def code_text(self) -> str:
        from chat_history import store as chat_store
        from code_history import store as cstore
        cid = chat_store.lookup_chat_id(self.pane)
        if not cid:
            return ""
        path = cstore._path(cid)
        return path.read_text(encoding="utf-8") if path.exists() else ""


def _rendered_turns(markers) -> "list[tuple[str, str]]":
    """``[(role, body)]`` from a ``❯ user`` / ``● assistant`` marker stream — what a READER sees."""
    turns: List[tuple] = []
    role, buf = None, []
    for ln in markers:
        if ln in ("❯ user", "● assistant"):
            if role:
                turns.append((role, "\n".join(buf).strip()))
            role, buf = ("user" if ln == "❯ user" else "assistant"), []
        elif role is not None:
            buf.append(ln)
    if role:
        turns.append((role, "\n".join(buf).strip()))
    return [(r, b) for r, b in turns if b]


def _screens(p: Profile):
    """The scripted screen sequence, in the order a live pane would paint it."""
    u, a, f = p.user, p.asst, p.footer
    s1 = _lines(u(MARK_SB), a(GREETING), f)
    stream = [_lines(u(MARK_SB), a(GREETING), u(MARK_TT), a(frame), f)
              for frame in STORY_FRAMES]
    s_repeat = _lines(u(MARK_SB), a(GREETING), u(MARK_TT), a(STORY_FULL),
                      u(MARK_SB), a("Same question, second answer."), f)
    s_tools = _lines(u(MARK_SB), a(GREETING), u(MARK_TT), a(STORY_FULL),
                     u(MARK_SB), a("Same question, second answer."),
                     p.tool_rows, p.code_rows, f)
    s_draft = _lines(u(MARK_SB), a(GREETING), u(MARK_TT), a(STORY_FULL),
                     u(MARK_SB), a("Same question, second answer."),
                     p.draft(MARK_DRAFT), f)
    return s1, stream, s_repeat, s_tools, s_draft


def run_one(kind: str, root: Path) -> Result:
    """Drive one CLI through the whole scripted talk and grade it."""
    from chat_history import ingress
    from observatory import history_extractors
    from runtime import loops

    res = Result(kind=kind)
    profile = PROFILES[kind]
    parser = {
        "claude": "claude_transcript_mod", "codex": "codex_transcript_mod",
        "qwen": "qwen_transcript_mod", "grok": "grok_transcript_mod",
        "hermes": "hermes_transcript_mod", "kimi": "kimi_transcript_mod",
        "antigravity": "antigravity_transcript_mod", "opencode": "opencode_screen_mod",
        "wavefront": "wavefront_transcript_mod",
    }[kind]
    parser_mod = getattr(loops, parser)
    problems = _check_profile(profile, parser_mod, history_extractors.extractors_for(kind))
    res.add("profile is faithful to the real parser + extractors", not problems,
            "; ".join(problems))
    if problems:
        return res

    sim = _Sim(kind, root).install()
    try:
        s1, stream, s_repeat, s_tools, s_draft = _screens(profile)

        # 1) composer send, then its echo swept three times over a growing reply.
        sim.send_box(MARK_SB)
        sim.sweep(s1)
        # 1b) the operator types the next turn straight into the terminal — the ledger
        # commits it as seq 2 (direct_terminal); the screens below carry only its ECHO.
        sim.type_terminal(MARK_TT)
        for frame in stream:
            sim.sweep(frame)
        # 2) a refused composer send — the route must record nothing.
        refused = sim.send_box(MARK_REFUSED)
        # 3) the SAME text sent again through the composer: a real second turn.
        sim.send_box(MARK_SB)
        sim.sweep(s_repeat)
        # 4) tool + code rows on the same pane, same sweep.
        sim.sweep(s_tools)
        # 5) the size-cap queue, FOR REAL: the chat fills, and two typed turns must queue
        #    full-text in the overflow sidecar (never dropped, never truncated) instead of
        #    dying at the cap — then drain, oldest first, the moment the cap frees.
        from chat_history import store as chat_store
        cap_saved = chat_store._APPEND_SIZE_CAP
        chat_store._APPEND_SIZE_CAP = 1
        try:
            sim.type_terminal(MARK_CAP1)
            sim.type_terminal(MARK_CAP2)
            sim.sweep(s_tools)                    # the consumer queues both at the cap
        finally:
            chat_store._APPEND_SIZE_CAP = cap_saved
        sim.sweep(s_tools)                        # the drain inserts them, oldest first
        # 6) an unsubmitted draft sitting in the composer.
        sim.sweep(s_draft)
        # 6) idempotence: the identical screen again (the watcher is bypassed by re-clearing it,
        #    so this is the STORE's idempotence being measured, not the change-gate's).
        before = sim.chat_text()
        loops._archive_watch.clear()
        sim.sweep(s_draft)
        loops._archive_watch.clear()
        sim.sweep(s_draft)
        after = sim.chat_text()

        rec = sim.chat()
        turns = rec.get("turns_detail") or []
        users = [t for t in turns if t["role"] == "user"]
        asst = [t for t in turns if t["role"] == "assistant"]
        text = rec.get("markdown", "")

        # --- CHECKS ---------------------------------------------------------
        res.add("composer turn recorded once at ingress, as observatory_sendbox",
                sum(1 for t in users if MARK_SB in t["text"]
                    and t["source"] == ingress.SENDBOX) == 2,
                f"users={[(t['text'][:24], t['source']) for t in users]}")
        res.add("its terminal echo never became an extra user turn",
                sum(1 for t in users if MARK_SB in t["text"]) == 2)
        res.add("terminal-typed turn recorded once by the LEDGER CONSUMER, with its seq",
                sum(1 for t in users if MARK_TT in t["text"]
                    and t["source"] == ingress.DIRECT and t.get("input_seq") == 2) == 1
                and "- user [direct_terminal#2]" in text,
                f"users={[(t['text'][:24], t['source'], t.get('input_seq')) for t in users]}")
        res.add("identical text sent twice stays two turns",
                len([t for t in users if MARK_SB in t["text"]]) == 2
                and users[0]["text"].strip() == users[2]["text"].strip())
        res.add("refused send recorded nowhere",
                MARK_REFUSED not in text and refused["status"] == 409)
        res.add("unsubmitted composer draft recorded nowhere", MARK_DRAFT not in text)
        res.add("streamed reply stored exactly once",
                sum(1 for t in asst if t["text"].strip() == STORY_FULL) == 1,
                f"assistant lens={[len(t['text']) for t in asst]}")
        prefixes = sum(1 for i in range(1, len(asst))
                       if asst[i]["text"].startswith(asst[i - 1]["text"])
                       and asst[i]["text"] != asst[i - 1]["text"])
        if profile.stream_store == "collapse":
            res.add("no growing-prefix duplicates", prefixes == 0, f"prefix pairs={prefixes}")
        else:
            # DEFAULT append-only lane: the FILE keeps the growth partials on purpose, and the
            # read-time fold is what a reader sees. Check the property that matters — the reply
            # renders exactly once, and no partial of it renders at all.
            from chat_history import store as chat_store
            shown = _rendered_turns(chat_store.conversation_markers(rec["chat_id"]))
            bodies = [b for role, b in shown if role == "assistant"]
            # Compare whole rendered TURNS, never substrings: every growth frame is a literal
            # prefix of the completed reply, so "is the partial in the text" is true by
            # construction and would grade nothing.
            full = bodies.count(STORY_FULL)
            partials = sum(1 for b in bodies if b in STORY_FRAMES[:-1])
            res.add("streamed reply renders exactly once (read-time fold, DEFAULT lane)",
                    full == 1 and partials == 0,
                    f"stored partials={prefixes}, rendered full={full}, rendered partials={partials}")
        leaks = [row.strip() for row in (profile.tool_rows + profile.code_rows)
                 if row.strip() and row.strip() in text]
        res.add("conversation holds no tool/code rows",
                not leaks and "[tool:" not in text and "[result:" not in text,
                f"leaked={leaks[:3]}")
        res.add("tool calls landed in the tool_calls store", bool(sim.tool_records()),
                f"records={len(sim.tool_records())}")
        res.add("code changes landed in the code_history store",
                "sim_hello" in sim.code_text())
        cap_users = [(t["text"][:20], t.get("input_seq")) for t in users
                     if "CAP" in t["text"]]
        res.add("a full chat queues turns full-text and drains them in order once freed",
                sum(1 for t in users if MARK_CAP1 in t["text"]
                    and t["source"] == ingress.DIRECT and t.get("input_seq") == 4) == 1
                and sum(1 for t in users if MARK_CAP2 in t["text"]
                    and t["source"] == ingress.DIRECT and t.get("input_seq") == 5) == 1
                and "- user [direct_terminal#4]" in text
                and "- user [direct_terminal#5]" in text
                and sum(r["overflowed"] for r in sim.consumer_reports) == 2
                and sum(r["drained"] for r in sim.consumer_reports) == 2,
                f"cap users={cap_users}, "
                f"overflowed={sum(r['overflowed'] for r in sim.consumer_reports)}, "
                f"drained={sum(r['drained'] for r in sim.consumer_reports)}")
        res.add("re-sweeping an unchanged screen changes nothing", before == after,
                f"delta={len(after) - len(before)} bytes")
        # The consumer is a proof target of this harness, not a passenger: it must have
        # been CALLED (a removed archiver hook yields an empty report list), every tick
        # must be error-free (a broken input_log seam surfaces here), it must have
        # WRITTEN the typed turn itself (exactly one event-loop append — the sendbox
        # events are replays of what the route already wrote, and the cap turns arrive
        # through the DRAIN, counted separately above), and its durable cursor must have
        # consumed the whole committed stream (seqs 1-5 across both sources, never
        # filtered). A cursor alone would pass on quarantines.
        from chat_history import ledger_consumer
        errors = sum(r["errors"] for r in sim.consumer_reports)
        appended = sum(r["appended"] for r in sim.consumer_reports)
        state_path = ledger_consumer._state_path(PANE_ID, 1754138250.0)
        cursor = (json.loads(state_path.read_text(encoding="utf-8")).get("cursor")
                  if state_path.exists() else None)
        res.add("the ledger consumer ran clean through every sweep, cursor at the stream head",
                bool(sim.consumer_reports) and errors == 0 and appended == 1 and cursor == 5,
                f"ticks={len(sim.consumer_reports)}, errors={errors}, "
                f"appended={appended}, cursor={cursor}")
    finally:
        sim.restore()
    return res


def run_all(kinds=None) -> "list[Result]":
    out = []
    for kind in (kinds or list(PROFILES)):
        root = Path(tempfile.mkdtemp(prefix=f"sim-ingress-{kind}-"))
        try:
            out.append(run_one(kind, root))
        finally:
            shutil.rmtree(root, ignore_errors=True)
    return out


def _render(results, verbose=False) -> str:
    rows = ["| CLI | verdict | checks |", "| --- | --- | --- |"]
    for r in results:
        passed = sum(1 for c in r.checks if c[1])
        rows.append(f"| {r.kind} | {'PASS' if r.ok else 'FAIL'} | {passed}/{len(r.checks)} |")
    body = ["\n".join(rows), ""]
    for r in results:
        if r.ok and not verbose:
            continue
        body.append(f"### {r.kind} — {'PASS' if r.ok else 'FAIL'}")
        for name, ok, detail in r.checks:
            body.append(f"  {'ok  ' if ok else 'FAIL'}  {name}"
                        + (f"    [{detail}]" if detail and (verbose or not ok) else ""))
        body.append("")
    return "\n".join(body)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cli", action="append", choices=sorted(PROFILES),
                    help="limit to one CLI (repeatable); default: all")
    ap.add_argument("--report", help="also write a markdown report here")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    results = run_all(args.cli)
    text = _render(results, verbose=args.verbose)
    print(text)
    if args.report:
        Path(args.report).write_text(
            f"# Ingress simulation — both doors, per CLI\n\n{text}\n", encoding="utf-8")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                                    # harness failure, not a verdict
        print(f"simulator error: {exc}", file=sys.stderr)
        sys.exit(2)
