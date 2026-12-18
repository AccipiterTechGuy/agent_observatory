"""panes.py — the departure TRANSPORT seam: spawn → SETUP SEQUENCE → brief (COPY-adapt).

At departure the engine spawns each role's AGENT in the run worktree, sends the card's
SETUP SEQUENCE exactly as the ⚙ LOADOUT preview showed it (``/model X`` → ``/effort Y``,
with ``auto`` lines OMITTED — never on AGENT), then sends the role briefing. The card's
sealed loadout is the single source of truth; the engine re-resolves nothing.

Everything pane-touching goes through a TRANSPORT so the whole departure is testable
without spawning a single LLM:

* :class:`LiveTransport` — spawns via the SAME ptyd/session surface crews use
  (``observatory.actions.spawn_crew_agent`` — the autonomous auto-accept argv + env
  bootstrap), sends with the Ink-safe recipe COPIED from ``crew/drive.py`` (chunk → clear →
  type → Enter as a SEPARATE keystroke, the codex-critical quirk), reads the tail via
  ``holo_terminal.capture``, and closes with a targeted ptyd ``DELETE /sessions/<id>?force=1``.
* :class:`DryRunTransport` — records the EXACT would-be actions (spawn argv + cwd, each setup
  line, the briefing text) and makes ZERO ptyd calls, so a full 3-role departure can be
  asserted offline and rendered as the board's launch-sequence preview.

⚖ SEPARATION CONTRACT: the send recipe + spawn invocation are COPIED from ``crew/`` and
adapted (sync, train roles) — never imported. Allowed shared surfaces only: ``train_store``,
``train/agent_config.json``, and ``observatory.*`` core (actions / holo_terminal / ptyd_client
/ config / pty_chunk). Every pane-touching def carries a ``# TRAIN-MODULE`` marker for the
grep-map.
"""
from __future__ import annotations

import re
import contextlib
import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

import train_store
from common import popup_log, popups
from observatory import actions, config, holo_terminal, pane_composer, pty_chunk, ptyd_client

from . import panel_error_antigravity as panel_error, runs as _runs, settings as _settings
from .runs import ROLE_KEYS, ROLE_TITLE, ROLE_TOKEN, SEAT_KEYS

# The load-bearing settle sleeps (a COPY of ``crew/drive.py``'s — actions has no delay param).
_CLEAR_SETTLE = 0.2
_PRE_ENTER_SETTLE = 0.35
_POST_ENTER_SETTLE = 0.6
# T4a.3 — boot gate + echo-verified setup (live lesson, run 2026-07-06_0003: the first
# setup line typed into a booting pane vanished; the SU ran the wrong model silently).
_BOOT_READY_MAX_S = 45.0      # max wait for a fresh CLI to settle at its prompt
_BOOT_READY_SETTLE_S = 3.0    # IDLE must hold this long to count as booted
_ECHO_RETRY_SETTLE_S = 2.0    # pause before the single setup-line resend
#: The setup echo check reads the WHOLE visible screen (``None`` = no tail cut), never a tail.
#: claude's fullscreen TUI (``"tui": "fullscreen"``) prints its transcript from the TOP of the
#: 300-row spawn grid and pins the composer to the BOTTOM: the ``❯ /model opus`` echo sat at row
#: 12 while a 60-row tail held only blank rows + the composer, so the echo was never seen and
#: every claude setup line was resent — double /model /effort (reproduced live 2026-11-03).
_ECHO_SCREEN_LINES = None
_CHUNK_BUDGET = 400
#: The AUTO sentinel: a setup value of ``auto`` OMITS that line (the stale-list guard).
_AUTO = train_store.AUTO
#: Plain-shell runtimes the transport may spawn directly (the ptyd bash TEST session — never
#: an LLM). depart_panes only ever uses the card's crew runtimes; ``bash`` is the test seam.
_SHELL_RUNTIMES = {"bash", "shell"}

# THE POP-UP LOG (card 2026-11-28): the send funnel's refusals and delivery checks reach the log
# in this process too (``common.popup_log``; the funnel itself writes no file).
popup_log.install()


# ------------------------------------------------------------- SETUP SEQUENCE resolution
def resolve_setup_lines(loadout_entry: Mapping, cfg: Optional[dict] = None) -> list:
    """The ordered setup commands for one role, ``auto``/missing values OMITTED.

    Mirrors the board's ``static/train.js`` ``resolveSeq``: fill each ``{model}``/``{effort}``
    placeholder from the sealed loadout; a value of ``auto`` (or empty/None) drops the whole
    line — the CLI keeps its own default (the stale-list guard). A literal template step with
    no placeholder is always kept. ``cfg`` defaults to the live ``agent_config.json``.
    """
    cfg = cfg if isinstance(cfg, dict) else train_store.read_agent_config()
    agent = (loadout_entry or {}).get("agent") or ""
    tmpl = (((cfg or {}).get("agents") or {}).get(agent) or {}).get("setup_template") or []
    vals = {"model": (loadout_entry or {}).get("model"),
            "effort": (loadout_entry or {}).get("effort")}
    lines: list = []
    for step in tmpl:
        m = re.search(r"\{(\w+)\}", str(step))
        if m:
            v = vals.get(m.group(1))
            if v is None or v == "" or v == _AUTO:
                continue  # OMIT — auto/missing means the CLI's own default
            lines.append(re.sub(r"\{\w+\}", str(v), str(step)))
        else:
            lines.append(str(step))
    return lines


def codex_picker_plan(loadout_entry: Mapping) -> Optional[dict]:
    """What codex's combined `/model` picker will apply for a loadout entry, or ``None``.

    Codex has no `/effort` command and inline `/model <slug>` does not switch — model AND effort
    are set through ONE picker. So the line-based ``resolve_setup_lines`` (one omit-if-auto step
    per template line) can't represent 'default model but a chosen effort'. This is the codex
    truth instead: ``None`` when BOTH are ``auto`` (the CLI keeps its own defaults, no picker);
    otherwise ``{"model": <slug|None>, "effort": <slug|None>}`` where a ``None`` field means
    'keep the CLI default for that axis'. Used by BOTH the departure and the board preview so they
    never disagree."""
    model = (loadout_entry or {}).get("model") or _AUTO
    effort = (loadout_entry or {}).get("effort") or _AUTO
    if model == _AUTO and effort == _AUTO:
        return None
    return {"model": None if model == _AUTO else model,
            "effort": None if effort == _AUTO else effort}


def _codex_preview_steps(loadout_entry: Mapping) -> list:
    """The board-preview setup step(s) for a codex role — honest about the combined picker."""
    plan = codex_picker_plan(loadout_entry)
    if plan is None:
        return []
    label = f"/model {plan['model']}" if plan["model"] else "/model (current)"
    if plan["effort"]:
        label += f" · {plan['effort']}"
    return [label]


def launch_sequence_line(role: str, loadout_entry: Mapping, cfg: Optional[dict] = None) -> str:
    """One board-preview line for a role, e.g. ``SU · claude → /model opus → /effort high → brief``.

    The exact shape ``static/train.js`` renders per role: ``<role> · <agent>`` then each
    resolved setup step, then the terminal ``brief``. This is the human-readable form of the
    same departure sequence the transport executes. Codex is rendered from :func:`codex_picker_plan`
    (its combined model+effort picker), every other agent from :func:`resolve_setup_lines`.
    """
    agent = (loadout_entry or {}).get("agent") or "?"
    if agent == "codex":
        steps = _codex_preview_steps(loadout_entry)
    elif agent == "kimi":
        steps = _kimi_preview_steps(loadout_entry)
    else:
        steps = resolve_setup_lines(loadout_entry, cfg)
    return " → ".join([f"{role} · {agent}", *steps, "brief"])


# ------------------------------------------------------------------------ pane handle
@dataclass
class PaneHandle:
    """A spawned role pane (or its dry-run placeholder)."""
    role: str
    runtime: str
    session_id: str
    cwd: str


# ------------------------------------------------------------------ the pop-up guard
class PopupRefused(Exception):
    """A role pane is showing a pop-up the suite may not answer, so NOTHING was typed into it.

    Raised by :func:`spawn_and_brief_role` at the boot gate, a setup line or the briefing. The
    departure turns it into a REFUSAL (the card stays on the rails); the loop turns a mid-run one
    into a HOLD for the operator. ``handle`` is the live pane — left open for the operator to read
    (or closed by the departure, by its own id)."""

    def __init__(self, role: str, handle: "PaneHandle", view, stage: str, *,
                 screen: str = "", reason: str = "") -> None:
        self.role, self.handle, self.view, self.stage = role, handle, view, stage
        #: the WHOLE screen the refusal was decided on — the hold's pop-up log line saves it
        self.screen = str(screen or "")
        #: the gate's own reason (a screen read that ``timed out after 12 s (3 tries: …)``) — said
        #: in the hold line and its remedy, never lost (card send-gate-finish-the-train-s-own-send)
        self.reason = str(reason or "")
        #: (set by spawn_and_brief_role) the last setup step the CLI took before this stop
        self.setup_done: Optional[int] = None
        super().__init__(self.line())

    @property
    def finish(self) -> Optional[dict]:
        """What the hold may do BY ITSELF: a screen that could not be read before the line's FIRST
        write (nothing of it went in) — looked at again, and the line sent once the pane reads
        ready (card send-gate-finish-the-train-s-own-send). ``None`` for any other refusal."""
        if getattr(self.view, "state", "") != "unreadable":
            return None
        what = "setup line" if str(self.stage).startswith("setup") else (
            "briefing" if "brief" in str(self.stage) else "message")
        return {"cause": "resume", "why": self.reason, "what": what,
                "runtime": getattr(self.handle, "runtime", "") or ""}

    def line(self) -> str:
        """The ONE line the run log / refusal / HOLD quotes: who, where, what, and the screen."""
        tok = ROLE_TOKEN.get(self.role, self.role)
        if getattr(self.view, "state", "") == "unreadable":
            return (f"pop-up guard: the {tok} pane ({self.handle.runtime}, "
                    f"{self.handle.session_id}) could not be read at {self.stage} — the screen read "
                    f"{_read_failure_words(self.reason)} — nothing was typed into it")
        if getattr(self.view, "own_text", ""):
            # the train's OWN line, no longer counted as its own (card 2026-11-28) — said so in
            # plain words, never "a pop-up the suite does not recognise"
            return (f"pop-up guard: the {tok} pane ({self.handle.runtime}, "
                    f"{self.handle.session_id}) — the box holds the train's text, but the guard no "
                    f"longer counts it as the train's own: {self.view.own_text} — so its Enter was "
                    f"not pressed at {self.stage} · the pane showed: "
                    f"{self.view.excerpt or '(nothing readable)'}")
        return (f"pop-up guard: the {tok} pane ({self.handle.runtime}, {self.handle.session_id}) "
                f"is showing {self.view.describe()} at {self.stage} — nothing was typed into it · "
                f"the pane showed: {self.view.excerpt or '(nothing readable)'}")

    def remedy(self, slug: str, resume_at: str) -> str:
        """What the operator does about it — the second half of the HOLD's question."""
        return popup_remedy(slug, resume_at, finish=self.finish)


class SendFailed(PopupRefused):
    """A briefing whose write FAILED with NOTHING of it typed (ptyd refused or failed the write —
    no pop-up, no text in the box). Never "briefed" (audit rework #8: an ordinary I/O failure was
    dropped and the pane returned as briefed). A :class:`PopupRefused` for every caller — the
    departure refuses, the loop HOLDS and keeps the pane unbriefed, and the ruling sends the
    briefing then (nothing of it went in, so that is no retype)."""

    #: the pop-up log's WHAT for the hold (NotDelivered's ``what()`` is a method — not this)
    log_what = "send-failed"

    def __init__(self, role: str, handle: "PaneHandle", stage: str, *, error: str = "") -> None:
        self.error = str(error or "the write failed")
        super().__init__(role, handle, popups.View(), stage)

    def line(self) -> str:
        tok = ROLE_TOKEN.get(self.role, self.role)
        return (f"send failed: the {tok} pane ({self.handle.runtime}, {self.handle.session_id}) "
                f"did not take the write at {self.stage} — {self.error} — nothing of it was typed "
                f"(no text in the box, no Enter)")

    def remedy(self, slug: str, resume_at: str) -> str:
        return (f"check that the pane is alive and ptyd is up (`bin/supervisor popups`, the pane "
                f"itself); then rule: `trainctl rule {slug} \"continue\"` — the run resumes at "
                f"the {resume_at} and the line is sent then (nothing of it went in)")


#: How often a HELD run looks at the pane again to finish its own send by itself (card
#: send-gate-finish-the-train-s-own-send: "every 15 to 30 seconds") — the funnel's one cadence.
FINISH_EVERY_S = actions.FINISH_EVERY_S


def finishable(r: Mapping) -> Optional[dict]:
    """``{"why", "cause"}`` when a send's result ``r`` is one the train may FINISH BY ITSELF later
    — its whole line went into the box and only its Enter was refused because the gate could not
    finish the suite's own send: the screen could not be read (``cause`` ``unread``), or the guard
    did not count the box's text as the train's own (``own-text``). ``None`` for anything else (a
    pop-up, a partly typed line, a write that failed)."""
    if not isinstance(r, Mapping) or not r.get("typed") or r.get("partial"):
        return None
    cause = actions.finishable_refusal(dict(r))           # the ONE shared rule (the funnel's)
    if not cause:
        return None
    return {"cause": cause, "why": str(r.get("error") or "").split(" — the pane shows:")[0]}


def _read_failure_words(why: str) -> str:
    """``timed out after 12 s (3 tries: 5 s, 8 s, 12 s)`` out of a refusal's reason."""
    w = str(why or "")
    for mark in ("the read ", "screen read failed: "):
        if mark in w:
            w = w.split(mark, 1)[1]
    w = w.split(" — ")[0].strip(" .")
    while w.endswith(")") and w.count(")") > w.count("("):
        w = w[:-1].rstrip(" .")
    return w or "it could not be read"


def finish_remedy(slug: str, resume_at: str, finish: Mapping, *, every_s: float = FINISH_EVERY_S,
                  what: str = "message") -> str:
    """What the HOLD says while the train finishes its OWN send by itself (item 5 of the card):
    why it stopped, that it looks again every ``every_s`` and presses Enter ONCE itself — only on
    a box holding only the train's text with no pop-up — and that the operator may also do it."""
    n = int(every_s)
    cause = str(finish.get("cause") or "")
    if cause == "resume":
        said = (f"the pane's screen read {_read_failure_words(finish.get('why'))}, so nothing of "
                f"the {what} was typed. The train reads that pane again every {n} s and sends the "
                f"{what} by itself once the screen reads, no pop-up shows and its input box is "
                f"empty")
        own = "you may also check the pane yourself and"
    else:
        head = (f"the pane's screen read {_read_failure_words(finish.get('why'))} before the "
                f"train's Enter" if cause == "unread" else
                "the pop-up guard did not count the box's text as the train's own")
        said = (f"{head}, so the train's {what} is typed but not sent. The train reads that pane "
                f"again every {n} s and finishes its own send by itself: ONE Enter, only when "
                f"the screen reads, no pop-up shows and the input box holds only the train's text "
                f"— never a second Enter, never any other key")
        own = "you may also press Enter in that pane yourself and"
    return (f"{said}; {own} rule: `trainctl rule {slug} \"continue\"` — the run resumes at the "
            f"{resume_at}. The pane's screen is in the run's popups.jsonl "
            f"(docs/reference/POPUP_GUARD.md).")


def popup_remedy(slug: str, resume_at: str, *, finish: Optional[Mapping] = None) -> str:
    """The ENGINE ERROR's instruction for a screen the train may not type into: drive the run by
    hand (answer a real pop-up, or submit the train's own text), rule, and fix the code. A hold the
    train FINISHES BY ITSELF (``finish``: a screen read that failed, the train's own text the
    guard no longer counted) says that instead (:func:`finish_remedy`)."""
    if finish:
        return finish_remedy(slug, resume_at, finish, what=str(finish.get("what") or "message"))
    return (f"drive it by hand: answer a real pop-up in that pane (pick the safe option), or, if "
            f"the box holds only the train's own text, press Enter in the pane; then rule: "
            f"`trainctl rule {slug} \"continue\"` — the run resumes at the {resume_at}. Fix the "
            f"code so it never recurs: docs/reference/POPUP_GUARD.md.")


class SetupStalled(PopupRefused):
    """A role pane's SETUP STEP began and could not finish: the suite's OWN command is left in the
    pane's input box, or its own picker is left open — and nothing more is typed into it.

    Card "codex-model-step-blocked-by-pop-up-guard" (run 2026-11-14_0001, codex 0.169.0): codex's
    `/model` was typed, the pop-up guard refused its Enter, and the step said nothing. The briefing
    after it was refused as "an input box holding text the suite did not type" — the suite's own
    `/model` — and the HOLD told the operator to answer a pop-up and rule. They cleared the box and
    ruled; the resumed setup typed `/model` again and stalled again, twice. This names the STEP
    that stalled and why (:meth:`line`), and tells the operator that clearing the box does not
    finish it (:meth:`remedy`)."""

    def __init__(self, role: str, handle: "PaneHandle", view, stage: str, *, step: str,
                 reason: str, unverified: bool = False, screen: str = "") -> None:
        self.step, self.reason, self.unverified = step, reason, unverified
        super().__init__(role, handle, view, stage, screen=screen, reason=reason)

    @property
    def finish(self) -> Optional[dict]:
        """Never sent again by itself: the step BEGAN (its own command is in the box or its picker
        is open) — a setup line left whole in the box is a :class:`SetupNotDelivered` instead."""
        return None

    def line(self) -> str:
        """``unverified``: the step's own reads failed, so whether it finished is UNKNOWN — said
        so ("could not verify"), never claimed either way (audit rework #2)."""
        tok = ROLE_TOKEN.get(self.role, self.role)
        verb = "could not verify" if self.unverified else "could not finish"
        return (f"setup stalled: the {tok} pane ({self.handle.runtime}, {self.handle.session_id}) "
                f"{verb} its setup step `{self.step}` — {self.reason} · the pane "
                f"showed: {self.view.excerpt or '(nothing readable)'}")

    def remedy(self, slug: str, resume_at: str) -> str:
        return (f"this is the suite's OWN setup step, not a pop-up to answer: clearing that pane's "
                f"input box (or closing its picker) will NOT finish it — on a ruling this driver "
                f"runs `{self.step}` on that pane again, with the code it started with, and it "
                f"stalls the same way unless the cause above is gone. A fix in code reaches this "
                f"run only through a new driver: ⏹ STOP the run, close pane {self.handle.session_id} "
                f"by its id, `trainctl rule {slug} \"<what was fixed>\"`, then `trainctl resume "
                f"{slug}` (the pane is spawned again and its setup re-run on the new code).")


#: The pop-up log's ``delivery:<kind>`` by the transport's ``kind``.
_DELIVERY_KIND = {"brief": "briefing"}
#: What a NOT DELIVERED says the message was, by the transport's ``kind``.
_KIND_WORDS = {"setup": "setup line", "brief": "briefing", "turn": "turn message",
               "nudge": "message", "ruling": "ruling"}


class NotDelivered(PopupRefused):
    """The train typed a line into a role pane and pressed its Enter, but the line is STILL IN
    THE PANE'S INPUT BOX: the CLI did not take it (card 2026-11-28, "was it delivered?").

    Proven by the screen (:func:`observatory.actions.confirm_delivery`), never guessed. Nothing
    more is typed and no second Enter is pressed. A line whose Enter the GATE refused (its delivery
    carries ``finish``) is finished by the hold itself: ONE Enter through
    :func:`observatory.actions.finish_own_send` (card send-gate-finish-the-train-s-own-send). A
    HOLD of its own, worded as such:
    ``NOT DELIVERED: the train's briefing is still in the CO box — …``."""

    def __init__(self, role: str, handle: "PaneHandle", stage: str, *, kind: str,
                 delivery: Mapping, step_index: Optional[int] = None) -> None:
        self.kind, self.delivery = kind, dict(delivery or {})
        #: the SETUP step that was not delivered (its index in the setup sequence) — a ruling goes
        #: on with the steps AFTER it and the briefing, never typing it again (audit rework #2);
        #: ``None``: the briefing (the pane then counts as briefed)
        self.step_index = step_index
        view = popups.View(state="unknown", excerpt=str(self.delivery.get("why") or ""))
        super().__init__(role, handle, view, stage, screen=str(self.delivery.get("screen") or ""))

    def what(self) -> str:
        return _KIND_WORDS.get(self.kind, "message")

    def line(self) -> str:
        # the SEAT (CO / AU / SU / CO2), as the card and the pop-up log name it
        return not_delivered_line(self.what(), self.role, self.delivery,
                                  pane=f"the {self.handle.runtime or 'CLI'} pane "
                                       f"({self.handle.session_id})", stage=self.stage)

    def remedy(self, slug: str, resume_at: str) -> str:
        return not_delivered_remedy(slug, resume_at, self.delivery, kind=self.kind)


class SetupNotDelivered(SetupStalled):
    """A SETUP step whose own command the CLI did not take (its text left in the box after its
    one Enter, its Enter refused, the screen unreadable right after it): a NOT DELIVERED, said and
    held as one (audit rework #2) — and still a :class:`SetupStalled` for every caller that stops
    on a stalled setup step. A ruling goes on with the steps AFTER it; it is never typed again."""

    def __init__(self, role: str, handle: "PaneHandle", stage: str, *, step: str,
                 step_index: int, delivery: Mapping, view=None) -> None:
        self.kind, self.delivery, self.step_index = "setup", dict(delivery or {}), step_index
        why = str(self.delivery.get("why") or "")
        super().__init__(role, handle, view or popups.View(state="unknown", excerpt=why), stage,
                         step=step, reason=why, screen=str(self.delivery.get("screen") or ""))

    def what(self) -> str:
        return f"setup step `{self.step}`"

    def line(self) -> str:
        return not_delivered_line(self.what(), self.role, self.delivery,
                                  pane=f"the {self.handle.runtime or 'CLI'} pane "
                                       f"({self.handle.session_id})", stage=self.stage)

    def remedy(self, slug: str, resume_at: str) -> str:
        return not_delivered_remedy(slug, resume_at, self.delivery, kind="setup")


def is_not_delivered(exc) -> bool:
    """``exc`` is a NOT DELIVERED (a briefing, a turn, or a setup step) — the delivery hold."""
    return isinstance(exc, (NotDelivered, SetupNotDelivered))


def not_delivered_line(what: str, seat: str, delivery: Mapping, *, pane: str = "",
                       stage: str = "") -> str:
    """``the train's turn message is still in the CO box — …`` (proven in the box), or ``the
    train's briefing was NOT DELIVERED to the CO pane: <why> — …`` (not shown to be taken)."""
    d = delivery or {}
    where = f" at {stage}" if stage else ""
    again = bool(d.get("enter_again"))
    tail = ("; one more Enter was pressed — nothing more was typed" if again
            else "; nothing more was typed and no second Enter was pressed")
    if d.get("state") == "still":
        if again:
            tail = "; one more Enter was pressed and it is still there — nothing more was typed"
        return (f"the train's {what} is still in the {seat} box — "
                f"{pane or 'the CLI'} did not take its Enter{where}{tail}")
    if d.get("state") == "partial":
        return (f"the train's {what} was NOT DELIVERED to the {seat} pane{where}: "
                f"{d.get('why') or 'only part of it was typed'}; nothing more was typed and no "
                f"Enter was pressed")
    return (f"the train's {what} was NOT DELIVERED to the {seat} pane{where}: "
            f"{d.get('why') or 'nothing shows it was taken'}{tail}")


def not_delivered_remedy(slug: str, resume_at: str, delivery: Optional[Mapping] = None, *,
                         kind: str = "turn") -> str:
    """What the operator does about a NOT DELIVERED — FROM THE EVIDENCE (audit rework #2): the
    text still in the box, a box that emptied with no sign the CLI took it, a pop-up, no input box,
    an unreadable screen each ask for something else. Then the ruling, and what it resumes."""
    d = delivery or {}
    state, why = str(d.get("state") or ""), str(d.get("why") or "")
    if isinstance(d.get("finish"), Mapping) and not d["finish"].get("spent"):
        # the gate could not finish the train's OWN send: the train finishes it by itself (card
        # send-gate-finish-the-train-s-own-send) — and the operator may still do it by hand
        return finish_remedy(slug, resume_at, d["finish"],
                             what=_KIND_WORDS.get(kind, "message"))
    if state == "still":
        act = ("its text is still in the pane's input box: press Enter in that pane to submit it "
               "(or clear the box if it should not go)")
    elif state == "partial":
        act = ("only PART of the train's text is in the pane's input box: clear the box (Ctrl-U in "
               "that pane) — never press Enter on the part — then type the whole message by hand "
               "if it must go")
    elif state == "popup" or why.startswith("pop-up"):
        act = ("a pop-up is showing in that pane: answer it by hand (pick the safe option), then "
               "check whether the message went in — type it by hand if it did not")
    elif state == "clear":
        act = ("the train's own setup line is typed in the pane's input box, but the CLI lit a "
               "different row under it: clear the box (Ctrl-U in that pane) — never press Enter, "
               "it would run the CLI's own pick — then run the setup line by hand if it must run")
    elif state == "lost":
        act = ("the message never showed in the pane's input box and the CLI shows no sign it "
               "took it (it was swallowed): type it by hand in that pane")
    elif state == "unread" or why.startswith("screen read failed"):
        act = (f"the pane's screen could not be read ({why}): check that the pane is alive and "
               f"ptyd is up, then read the pane — type the message by hand if it is not there")
    elif "no input box" in why:
        act = ("no input box was found on that pane: read it — the CLI may have exited, or show a "
               "screen the guard does not frame — and type the message by hand if it can take it")
    else:
        act = ("the box emptied but the CLI showed no sign it took the message (no echo, no busy "
               "line): read the pane — if the message is there it went; if not, type it by hand")
    after = {"setup": "the run goes on with the REST of the setup and then the briefing — this "
                      "setup line is NOT typed again (run it by hand first if it still must run)",
             "brief": "the pane then counts as briefed — the briefing is NOT typed again"}.get(
        kind, f"the run resumes at the {resume_at}")
    return (f"{act}; then rule: `trainctl rule {slug} \"continue\"` — {after}. The pane's screen "
            f"is in the run's popups.jsonl (docs/reference/POPUP_GUARD.md).")


#: Delivery states a send that WENT (its text typed, its Enter in — ``ok``) carries on from: the
#: gate's OR half found no sign either way (no input box, other text in it, or the screen could not
#: be read), so nothing PROVES the message was lost; ``lost`` (never seen in the box) still stops.
#: Owner, 2026-11-28: the engine sends the message to the seat whose turn it is and presses Enter;
#: only a recognised pop-up, or the text still in the box, makes it act differently. The verdict is
#: still logged (``obs.log`` and the pop-up log).
_CARRY_ON_STATES = ("unknown", "unread")


def undelivered(res) -> Optional[dict]:
    """The delivery verdict of a send that was NOT DELIVERED — its text still in the box, part of
    it typed, a pop-up, or a send that did not go in (``None`` for a send that took, one that
    carried no check, or one that went with no sign either way: :data:`_CARRY_ON_STATES`). A
    returned verdict STOPS the step (the NOT DELIVERED hold)."""
    d = res.get("delivery") if isinstance(res, Mapping) else None
    if isinstance(d, Mapping) and not d.get("delivered"):
        if res.get("ok") and str(d.get("state") or "") in _CARRY_ON_STATES:
            return None
        return dict(d)
    return None


def popup_refusal(view, handle: "PaneHandle", kind: str, screen: str = "") -> dict:
    """The result a send returns when the pop-up guard refuses it (``ok`` False, nothing sent);
    ``screen_text``: the whole screen it was refused on."""
    return {"ok": False, "sent": False, "popup": view.as_dict(), "popup_view": view,
            "screen_text": str(screen or ""),
            "error": (f"refused ({kind}): the {handle.runtime or 'pane'} pane {handle.session_id} "
                      f"is showing {view.describe()} — nothing was typed into it · the pane "
                      f"showed: {view.excerpt}")}


# --------------------------------------------------------------- the send recipe (copied)
def _chunk(text: str, budget: int = _CHUNK_BUDGET) -> list:
    """Flatten to one line + split into <=budget pieces.

    One-line flattening is load-bearing on Ink (a multi-line write never submits); chunking
    keeps any single PTY write from tripping the "Pasted Content" grouping.

    B4: no longer a COPY of ``crew/inject.chunk`` — both now call the ONE shared recipe in
    ``observatory.pty_chunk`` (allowed shared surface: ``observatory.*`` core, NOT crew code,
    so the separation contract above is intact). The train's own ``_CHUNK_BUDGET`` stays the
    default HERE; the shared helper deliberately has none."""
    return pty_chunk.chunk_line(text, budget)


def _pane_rows(session_id: str) -> Optional[int]:  # TRAIN-MODULE: pane height for the composer read window
    """The pane's CURRENT PTY height from ptyd's session record, or None.

    Only consulted for a runtime whose composer FLOATS (opencode centres its input box in the
    grid, ~150 rows above the bottom of a 300-row pane) — every other runtime keeps its fixed
    tail read and never pays for this lookup."""
    try:
        for sess in holo_terminal.list_panes_rich():
            if str(sess.get("pane_id") or sess.get("id") or "") == str(session_id):
                return int(sess.get("pane_height") or sess.get("rows") or 0) or None
    except Exception:  # noqa: BLE001 — a ptyd hiccup must degrade to the default window
        return None
    return None


def _composer_view(session_id: str, runtime: str, rows: Optional[int], lines: int) -> str:  # TRAIN-MODULE: geometry-aware composer read
    """The pane text a landed/submitted check may reason about.

    Bottom-anchored TUIs (claude/codex/qwen/antigravity/hermes/grok/kimi) keep the historical
    fixed `lines`-row tail, byte for byte. opencode does NOT pin its composer to the bottom of
    the grid, so its box is read at the pane's own height and then narrowed to the box itself —
    both halves are required: the wider read is the only way to SEE the box, and the narrowing
    is the only way to stop a submitted prompt still visible in the transcript above it from
    reading as a prompt that never left the composer."""
    kind = str(runtime or "").strip().lower()
    if kind not in pane_composer.FLOATING_COMPOSER_KINDS:
        return holo_terminal.capture(session_id, lines=lines)
    scr = holo_terminal.capture(session_id, lines=pane_composer.window_lines(kind, rows))
    return pane_composer.region(scr, kind)


#: The callback armed for the NEXT line :func:`_send_line` submits on this thread (card send-gate-
#: finish-the-train-s-own-send, audit rework #12): handed to the funnel's submit hook
#: (``actions.on_submit``) around THAT line's own Enter only — never the Enter of a catalogued
#: pop-up the same send answered first (``clear_popups``), nor any other write of the send.
_line_submit = threading.local()


@contextlib.contextmanager
def on_line_submit(callback):
    """Call ``callback()`` once, at the instant the next line sent through :func:`_send_line` on
    this thread has ITS OWN submitting Enter written to ptyd (after the funnel's pop-up gate)."""
    prev = getattr(_line_submit, "cb", None)
    _line_submit.cb = callback
    try:
        yield
    finally:
        _line_submit.cb = prev


def _send_line(session_id: str, text: str, *, runtime: str = "") -> dict:  # TRAIN-MODULE: Ink-safe pane send — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Type ONE logical line into a pane and SUBMIT it, Ink-safe (in sync with drive.brief).

    Recipe: clear (ctrl-u) → type the chunked body ONCE (``enter=False``) → look whether it landed
    (``landed`` in the result — a look, never a retype) → Enter as a SEPARATE keystroke, ONCE.

    TYPED ONCE, ONE ENTER (card 2026-11-28, audit reworks #1 and #2): the retype of a body the
    landed-check could not see (it wrote the same message up to three times) and the conditional
    second Enter for long input are both gone. Whether the line was taken is CHECKED afterwards
    (:func:`_delivery`, read-only; the AND-then-OR gate) by :meth:`LiveTransport._delivered`, which
    presses ONE more Enter only when the line is shown still in a framed live box (owner,
    2026-11-28); a line whose Enter the GATE refused is finished later by the hold (one Enter, the
    shared ``actions.finish_own_send``). ``typed``: the body (or
    part of it) reached the pane — a refused Enter after it is a delivery failure, said as one.

    The landed-verify was COPIED from ``crew/drive.brief`` after the train copy omitted it and the
    ANTIGRAVITY brief was lost (run 2026-07-07_0004): the CO pane took ``/model`` but the
    briefing keystrokes, sent while antigravity was still settling after the model change, were
    swallowed with zero echo and never resent — the coder never got its turn. opencode/hermes landed
    on the first try, so only antigravity failed. Synchronous (the train loop owns concurrency)."""
    flat = " ".join(str(text).split())
    chunks = _chunk(flat)
    if not chunks:
        return {"ok": False, "sent": False, "error": "empty text"}
    chunk_sleep = 0.1 if runtime == "opencode" else 0.05
    flat_tail = flat[-28:]
    # Resolved ONCE (one ptyd list) and reused by every composer read below.
    rows = _pane_rows(session_id) if runtime in pane_composer.FLOATING_COMPOSER_KINDS else None

    def _type_body() -> dict:
        r = actions.send_to_pane_by_id(session_id, key="ctrl-u")   # clear the input line
        if not r.get("ok"):
            return r
        time.sleep(_CLEAR_SETTLE)
        typed = False            # any byte of THIS line committed (audit rework #8)
        for ch in chunks:
            r = actions.send_to_pane_by_id(session_id, text=ch, enter=False)
            if not r.get("ok"):
                if typed or r.get("sent"):
                    # PART of the line is in the box — an earlier chunk, or the bytes of this very
                    # write ptyd committed before it failed (its own count, the funnel's `sent`):
                    # the line has begun and cannot finish. Nothing more is written, no Enter; the
                    # delivery check says NOT DELIVERED with the reason, and the step holds.
                    return {**r, "sent": True, "typed": True, "partial": True,
                            "stalled": bool(r.get("popup"))}
                return r                             # nothing of the line went in
            typed = True
            time.sleep(chunk_sleep)
        time.sleep(_PRE_ENTER_SETTLE)
        return {"ok": True}

    def _landed() -> Optional[bool]:
        """Was the line SEEN in the input box before its Enter? True / False, or ``None`` when
        the pane could not be read — the delivery gate's OR half counts an emptied box only on a
        real True (audit 2026-11-28: it used to lean True, which was harmless while it decided
        nothing). A framed CLI is read in THE live box (an older echo of the same turn line in the
        last rows is no landing); a floating composer by its own region."""
        flat_want = "".join(flat_tail.split())
        if not flat_want:
            return True
        import sys
        is_test = "pytest" in sys.modules
        max_polls = 1 if is_test else 10
        floating = runtime in pane_composer.FLOATING_COMPOSER_KINDS
        for _ in range(max_polls):
            try:
                scr = _composer_view(session_id, runtime, rows, 10)   # the same 10-row tail
            except Exception:  # noqa: BLE001 — a capture hiccup must not abort the send
                return None      # unread: no look, no proof either way
            box = None if floating else popups.live_input_box(str(scr or ""), runtime)
            parts = None if floating or box is not None else actions._split_screen(
                str(scr or ""), runtime)
            if box is not None:
                if popups.box_holds_text(box, flat):
                    return True
            elif parts is not None:
                # no framed box (qwen, kimi): the composer REGION between its borders — an older
                # echo of the same line above it is no landing (audit 2026-11-28)
                logical = actions._logical_composer_lines(parts[1], runtime)
                body = "".join("".join(logical).split()).lower()
                if (any(m in body for m in actions._COMPOSER_PASTE_MARKERS)
                        or actions._message_matches_region(flat, logical, anchored=True)):
                    return True
            else:
                tail_rows = str(scr or "").splitlines()[-10:]
                if flat_want in "".join("".join(tail_rows).split()):
                    return True
            if not is_test:
                time.sleep(0.2)
        return False

    # type ONCE, then LOOK whether it landed — the look decides nothing about typing again (the
    # delivery check after the Enter is what reports a line that never took)
    r = _type_body()
    if not r.get("ok"):
        return r
    landed = _landed()      # reported with the send: the delivery gate's OR half needs it
    armed = getattr(_line_submit, "cb", None)
    _line_submit.cb = None                                       # THIS line's submit, once
    with actions.on_submit(armed) if armed is not None else contextlib.nullcontext():
        r = actions.send_to_pane_by_id(session_id, key="enter")  # SEPARATE keystroke (codex)
    if not r.get("ok"):
        # The text IS in the box and its Enter was refused: the line STALLED (not "nothing typed")
        # — card "codex-model-step-blocked-by-pop-up-guard", the qwen-shaped case of requirement 4.
        return {**r, "stalled": True, "typed": True} if r.get("popup") else {**r, "typed": True}
    time.sleep(_POST_ENTER_SETTLE)
    return {"ok": True, "sent": True, "landed": landed}


def _is_picker_step(runtime: str, text: str, kind: str) -> bool:
    """A setup line :meth:`LiveTransport.send` routes through a PICKER navigator (agy ``/model`` and
    ``/effort``, codex and kimi ``/model``): its Enter opens a menu, so it is never finished by a
    lone Enter."""
    t = str(text or "").strip().lower()
    rt = str(runtime or "").strip().lower()
    return kind == "setup" and (
        (rt == "antigravity" and (t.startswith("/model") or t.startswith("/effort")))
        or (rt in ("codex", "kimi") and t.startswith("/model")))


def _delivery(session_id: str, text: str, runtime: str, kind: str,
              before: Optional[str] = None, landed: Optional[bool] = None) -> dict:
    """WAS IT DELIVERED? (card 2026-11-28) The shared, read-only delivery check
    (:func:`observatory.actions.confirm_delivery`) for a line the train just submitted — no key,
    no second Enter, no retype. ``before``: the screen the send gate read before the line (its
    echo must be NEW). A check that cannot run says so and proves nothing."""
    flat = " ".join(str(text).split())
    try:
        return actions.confirm_delivery(session_id, flat, runtime=runtime,
                                        kind=_DELIVERY_KIND.get(kind, kind), before=before,
                                        landed=landed)
    except Exception as exc:  # noqa: BLE001 — a check that failed proves nothing either way
        return {"delivered": False, "state": "unread", "why": f"screen read failed: {exc!r}",
                "line": f"NOT DELIVERED: screen read failed: {exc!r}", "proven": False}


# ------------------------------------------- a picker setup step's OWN keys, every one CHECKED
# Card "codex-model-step-blocked-by-pop-up-guard" (2026-11-15). The picker navigators (codex,
# antigravity, kimi) typed `/model`, sent Enter and never read what the funnel answered. When the
# pop-up guard refused that Enter (codex draws a suggestion row above its box, and the guard's
# rework #9 read it as a new context), the navigator went on as if the picker had opened, the miss
# was filed as "needs calibration", and the briefing after it was refused as "text the suite did
# not type" — the suite's OWN `/model`. Now every write of a picker step is checked: a refusal
# before the step's own text landed is the plain pop-up refusal (nothing typed — PopupRefused); a
# refusal AFTER it landed is a STALL (``stalled`` → :class:`SetupStalled`), said as one.
_STEP_POLL_S = 0.25
_ECHO_POLLS = 8            # ≤ ~2 s for the typed command to show in the box before its Enter
_OPEN_POLLS = 32           # ≤ ~8 s for a picker (or its next stage) to open
_CONFIRM_POLLS = 24        # ≤ ~6 s for a pick's effect to show


def _screen(session_id: str) -> Optional[str]:
    """The pane's whole visible screen, or ``None`` when it could not be read: the capture raised,
    or came back blank — ``holo_terminal.capture`` returns "" on ANY failure, and a live CLI's
    screen is never blank. An unread screen is evidence of nothing — not of a closed picker, not
    of a missing status line (audit rework #2: a failed final read confirmed a no-op pick whose
    picker was still open)."""
    try:
        screen = holo_terminal.capture(session_id, lines=None)
    except Exception:  # noqa: BLE001 — unreadable, said as such
        return None
    return screen if str(screen or "").strip() else None


#: The ``popup`` record of a step whose screen could not be read (``_view_of`` → "unreadable").
_UNREAD = {"state": "unreadable", "id": "", "screen": ""}


def _wait_for(session_id: str, test: Callable[[str], bool], polls: int) -> Optional[str]:
    """The first screen (read every :data:`_STEP_POLL_S`, at most ``polls`` reads) that ``test``
    accepts, else ``None``. Counted reads, never a wall clock — bounded under any clock."""
    for i in range(max(1, polls)):
        s = _screen(session_id)
        if s is not None and test(s):                 # an unread screen satisfies nothing
            return s
        if i < polls - 1:
            time.sleep(_STEP_POLL_S)
    return None


def _guard_reason(r: Mapping) -> str:
    """The funnel's refusal without its trailing screen quote (the stall line quotes the screen)."""
    return str(r.get("error") or "no reason given").split(" — the pane shows:")[0].strip()


def _step_result(session_id: str, r: Mapping, *, what: str, began: bool, stage: str,
                 left: str = "", partial: bool = False) -> dict:
    """The result of a picker setup step one of whose writes did not go through (``r``: the
    funnel's answer).

    ``began`` False — nothing of the step had reached the pane: a guard refusal keeps its
    ``popup`` (the caller raises the plain :class:`PopupRefused`, "nothing was typed into it" —
    true); a transport failure is a plain failed step. ``began`` True — the step's own command is
    in the box or its picker is open (``left`` says which): a STALL, quoting the screen."""
    refused = bool(r.get("popup"))
    why = _guard_reason(r)
    out: dict = {"ok": False, "sent": False, "stage": stage, "why": why}
    if partial:
        # PART of the step's own command is in the box (audit rework #9): typed, never whole —
        # its own state, never "the command is pending" (whose remedy is to press Enter)
        out.update(sent=True, partial=True, refused=refused)
    if refused:
        out["popup"] = r.get("popup")
    if not began:
        out["error"] = f"{what} was refused ({why})" if refused else f"{what} failed ({why})"
        return out
    if not refused:
        out["popup"] = {"state": "unknown", "id": "",
                        "screen": popups.excerpt((_screen(session_id) or "").splitlines()[-12:])}
    out["stalled"] = True
    out["error"] = (f"the pop-up guard refused {what} ({why})" if refused
                    else f"{what} failed ({why})") + (f" — {left}" if left else "")
    return out


def _bail(res: dict, stall: Optional[dict]) -> dict:
    """A failed picker step ``res`` whose bail-out (closing the picker) may itself have STALLED:
    the bail's stall is added to it, never put in its place."""
    if not stall:
        return res
    out = {**res, "ok": False, "stalled": True, "popup": stall.get("popup"),
           "stage": res.get("stage") or stall.get("stage"),
           "error": f"{res.get('error')}; then {stall.get('error')}"}
    if stall.get("unverified"):
        out["unverified"] = True
    return out


def _close_picker(session_id: str, *, is_open: Callable[[str], bool], name: str, runtime: str,
                  stage: str) -> Optional[dict]:
    """Esc out of a picker until a READ screen shows it gone — every Esc checked, and none pressed
    on a screen nobody read. ``None`` once closure is SEEN; else the STALL: the picker still open
    after 3 Esc presses, or (``unverified``) the screen could not be read to see it close."""
    left = f"{name} is left open"
    for _ in range(3):
        s = _screen(session_id)
        if s is not None:
            if not is_open(s):
                return None
            stall = _step_key(session_id, "escape", what=f"the Esc that closes {name}",
                              stage=stage, left=left)
            if stall:
                return stall
        time.sleep(0.5)
    s = _screen(session_id)
    if s is not None and not is_open(s):
        return None
    if s is None:
        return {"ok": False, "stalled": True, "unverified": True, "stage": stage,
                "popup": dict(_UNREAD),
                "error": f"the pane's screen could not be read to see whether {name} closed"}
    return {"ok": False, "stalled": True, "stage": stage,
            "popup": popups.detect(s, runtime).as_dict(),
            "error": f"{name} did not close after 3 Esc presses — it is left open"}


def _step_key(session_id: str, key: str, *, what: str, stage: str, left: str) -> Optional[dict]:
    """Press one key of a picker step that has BEGUN; ``None`` when it went in, else the STALL
    result (:func:`_step_result`) for the caller to return as is."""
    r = actions.send_to_pane_by_id(session_id, key=key)
    if r.get("ok"):
        return None
    return _step_result(session_id, r, what=what, began=True, stage=stage, left=left)


def _submit_slash_command(session_id: str, command: str, *, opened: Callable[[str], bool],
                          runtime: str = "") -> dict:  # TRAIN-MODULE: a picker step's own slash command, every write checked
    """Clear the line, type the suite's own ``command`` (``/model``) and submit it — EVERY write
    checked — then wait for what it opens (``opened(screen)``: the picker's header).

    The Enter goes in once the input box shows exactly the command (or after ~2 s): the funnel
    judges the Enter on the screen it reads then, and a screen still drawing the typing may not
    yet show the CLI's own suggestion row for it. The funnel decides; nothing here retries a write
    it refused. Returns ``{"ok": True, "screen": <the opened screen>}`` or a failed step
    (:func:`_step_result`, ``stage`` "open"): refused before the command landed — the plain pop-up
    refusal; its Enter refused after it landed, or no picker after the Enter while a pop-up the
    guard will not touch is showing — a STALL."""
    r = actions.send_to_pane_by_id(session_id, key="ctrl-u")
    if not r.get("ok"):
        return _step_result(session_id, r, what=f"the C-u before {command}", began=False,
                            stage="open")
    time.sleep(0.2)
    r = actions.send_to_pane_by_id(session_id, text=command, enter=False)
    if not r.get("ok"):
        return _step_result(session_id, r, what=f"typing {command}", began=bool(r.get("sent")),
                            stage="open", left=f"part of {command} is in the input box",
                            partial=bool(r.get("sent")))
    want = popups.flat(command)
    _wait_for(session_id, lambda s: popups.flat(popups.detect(s, runtime).draft) == want,
              _ECHO_POLLS)
    r = actions.send_to_pane_by_id(session_id, key="enter")
    if not r.get("ok"):
        return _step_result(session_id, r, what=f"the Enter that submits the suite's own {command}",
                            began=True, stage="open",
                            left=f"so its picker never opened, and the suite's own {command} is "
                                 f"still in the pane's input box")
    screen = _wait_for(session_id, opened, _OPEN_POLLS)
    if screen is not None:
        return {"ok": True, "screen": screen}
    now = _screen(session_id)
    if now is None:
        return {"ok": False, "sent": True, "stage": "open", "stalled": True, "unverified": True,
                "accepted": False, "popup": dict(_UNREAD),
                "error": f"{command} was submitted, but the pane's screen could not be read "
                         f"afterwards — whether its picker opened is unknown"}
    view = popups.detect(now, runtime)
    # BYTES WRITTEN IS NOT ACCEPTANCE (audit rework #3): the command was typed and its Enter went
    # in, but nothing it opens ever showed — no sign the CLI took it
    out = {"ok": False, "sent": True, "stage": "open", "accepted": False,
           "error": f"{command} was submitted, but its picker never opened"}
    if view.showing:                          # and the pane now waits on something the guard refuses
        out.update(stalled=True, popup=view.as_dict(),
                   error=out["error"] + f" — the pane shows {view.describe()} instead")
    return out


# ------------------------------------------------------- ANTIGRAVITY interactive menus
# Antigravity (unlike claude/codex/opencode/hermes) drives departure through TWO interactive
# menus that a plain type-line send lands INSIDE, silently eating the following brief (run
# 2026-07-07_0004/0005). Recipe PROVEN live across models (Claude Sonnet 4.6 / GPT-OSS 120B /
# Gemini) before wiring: (1) a trust-this-folder menu → confirm the affirmative; (2) `/model`
# opens a PICKER (no inline arg, no type-to-filter) → navigate ↑/↓ to the target row + Enter.
#: Trust/safety-menu wordings by CLI — ONE HOME since 2026-11-12: the pop-up catalogue
#: (:mod:`common.popups`), whose trust entries these names delegate to. By CLI:
#:   claude/antigravity: 'Do you trust the contents…' / '…trust this folder' → 'Yes, I trust…'
#:   codex (LIVE 2026-07-11, run 2026-07-11_0002): 'Do you trust the contents of this directory?'
#:   over a NUMBERED menu ('1. Yes, continue / 2. No, exit') — deadly: the bootstrap's digits act
#:   as number-keys, a stray '2' selects 'No, exit' and QUITS the CLI (that run's AU died so).
_TRUST_MARKERS = popups.TRUST_MARKERS
_TRUST_DECLINE = popups.TRUST_DECLINE
_TRUST_CURSOR = (">", "\u276f", "\u203a")
#: A numbered menu row: "  \u276f 1. Yes, I trust this folder" / "    2. No, exit".
_TRUST_ROW = re.compile(r"^\s*([>\u276f\u203a]\s*)?(\d+)[.)]\s+(\S.*)$")
#: An UNNUMBERED menu row: "> Yes, I trust this folder" / "  No, exit" — antigravity's trust
#: menu, measured live 2026-08-09 (run 2026-08-04_0001). The numbered matcher matched NONE of
#: it: the selection block was skipped and the confirm fell through to a BARE ENTER, clearing
#: the modal only because the cursor happened to start on the affirmative — the exact hazard
#: row selection exists to prevent. The bare form is consulted ONLY when no numbered row
#: matched; a line counts as a row ONLY when it is worded like a menu OPTION (anchored, so the
#: question line "Do you trust the files in this folder?" cannot pose as one), and the parse is
#: refused unless one of those rows carries the cursor — a screen that merely MENTIONS trust in
#: settled text is not a menu and must not be answered as one.
_TRUST_ROW_BARE = re.compile(r"^\s*([>\u276f\u203a]\s*)?(\S.*)$")
_TRUST_OPT = popups.TRUST_OPTION_RE
#: How long a menu must hold still before a key goes in (see :func:`_confirm_trust`).
_TRUST_SETTLE_S = popups.SETTLE_S
#: How many rows the pop-up gates read: ``None`` = the WHOLE visible screen (audit rework #2 — a
#: 40-row tail missed a menu OpenCode centres ~150 rows up a 300-row pane). The catalogue looks at
#: the screen's last non-blank lines, so a tall pane of blank rows costs nothing.
_POPUP_READ_LINES = None


def _trust_menu_rows(s: str):
    """Return ``(rows, cursor_at, affirm_at)`` for the trust menu on screen, ``([], None, None)``
    when no selectable menu is visible.

    Numbered rows (claude, codex) are tried first; antigravity's UNNUMBERED menu is the fallback
    and only counts when an option-worded row carries the cursor. The affirmative is the first
    non-decline row worded as an acceptance — by row, never by a fixed keypress.
    """
    rows, cursor_at, affirm_at = [], None, None
    for line in s.splitlines():
        m = _TRUST_ROW.match(line)
        if not m:
            continue
        text = m.group(3).lower()
        rows.append(text)
        if m.group(1):
            cursor_at = len(rows) - 1
        if affirm_at is None and not any(d in text for d in _TRUST_DECLINE) \
                and ("yes" in text or "trust" in text or "accept" in text):
            affirm_at = len(rows) - 1
    if rows:
        return rows, cursor_at, affirm_at
    for line in s.splitlines():
        m = _TRUST_ROW_BARE.match(line)
        if not m:
            continue
        text = m.group(2).lower()
        if not _TRUST_OPT.match(text):
            continue
        rows.append(text)
        if m.group(1):
            cursor_at = len(rows) - 1
        if affirm_at is None and not any(d in text for d in _TRUST_DECLINE) \
                and text.startswith(("yes", "trust", "accept")):
            affirm_at = len(rows) - 1
    if cursor_at is None:                # no cursor on any option row: not a navigable menu
        return [], None, None
    return rows, cursor_at, affirm_at


#: Last :class:`common.popups.Answered` recorded by :func:`_confirm_trust`, keyed by session id,
#: so :meth:`LiveTransport.wait_ready` does not lose pop-ups answered during initial boot.
_LAST_TRUST_ANSWERED: dict = {}


def _confirm_trust(session_id: str, *, tries: int = 20, runtime: str = "") -> bool:  # TRAIN-MODULE: boot trust-menu confirm (ALL runtimes) — see docs/archive/CREW_TRAIN_PLAN.md
    """Answer a freshly-spawned CLI's 'do you trust this directory/folder?' menu affirmatively.

    Runs for EVERY runtime at the departure boot gate: a CLI without a menu just polls until its
    prompt settles (harmless), one WITH a menu gets the affirmative selected. Robust to the cursor
    sitting on the decline row (a bare Enter there would QUIT the CLI — the antigravity lesson,
    repeated verbatim by codex in run 2026-07-11_0002 where the AU pane died on it).

    IT ANSWERS EVERY DIALOG, AND IT VERIFIES. The old version sent one Enter and returned True —
    "we sent it", not "it worked" — and claude 2.1.222 in a fresh directory asks TWICE, with the
    second menu INVERTED:

        \u276f 1. Yes, I trust this folder     then     \u276f 1. No, exit
          2. No, exit                                     2. Yes, I accept

    So the run reported `trust confirm True` while the pane sat on a second menu whose selected
    row was the one that quits. Every subsequent step typed into a modal dialog, the screen never
    changed again, and a corpus collection captured ONE frame — the dialog — where the shipped
    CLAUDE fixture has 61. Nothing errored anywhere.

    Selection is by ROW rather than by a fixed keypress: the affirmative is item 1 in the first
    menu and item 2 in the second, so "press up if the cursor is on the decline row" is only
    correct by accident. The cursor is moved onto the affirmative row, whichever number it has.

    NUMBERED ROWS ARE NOT THE ONLY SHAPE. antigravity's trust menu carries no numbers at all
    (measured live 2026-08-09, run 2026-08-04_0001):

        > Yes, I trust this folder
          No, exit

    The numbered matcher sees none of it, and the pre-fix loop then sent a BARE ENTER — the
    hazard above, on the CLI the lesson is named after — which cleared the modal only because
    the cursor happened to START on the affirmative. The bare-row fallback in
    :func:`_trust_menu_rows` now parses that shape; the numbered path is tried first and is
    unchanged. Two refusals are deliberate: a marker-matching screen with no selectable rows is
    answered blind ONLY until one dialog has been answered (legacy behaviour, kept for menu
    shapes no runtime has shown yet); once a dialog HAS been answered, a marker match without
    rows is residual TEXT — a settled screen that mentions trust, or the answered menu's echo —
    and the function returns True instead of hammering Enter into a ready prompt twenty times
    and reporting False for a dialog it did dismiss (the live 2026-08-09 report).

    GENERALISED 2026-11-12 (run 2026-11-12_0001, claude 2.1.322). The loop above answered ONE
    family — trust menus — and returned True the moment no TRUST wording was left on screen. claude
    then drew its "Try the new fullscreen renderer?" upsell right behind the trust menu; this
    function reported the dialog gone, and the first setup line's Enter picked "Yes, try it", which
    rewrote the operator's ~/.claude/settings.json. The recipe is unchanged — settle, move by row,
    verify the cursor, Enter, look again — but it now lives ONCE, in :func:`common.popups.answer`,
    and walks the whole pop-up CATALOGUE (trust menus, the upsell, every entry) instead of one
    wording list. A screen that shows a pop-up the catalogue does not know gets NO key (the legacy
    blind Enter on a marker-only screen is gone) and this returns False; :func:`_answer_popups`
    gives the caller the screen to quote.
    """
    res = _answer_popups(session_id, runtime=runtime, tries=tries)
    if res.answered:
        _LAST_TRUST_ANSWERED[session_id] = res
    return res.ok


def _press_popup_key(session_id: str, key: str, view) -> dict:  # TRAIN-MODULE: catalogue pop-up keystroke
    """One key for :func:`common.popups.answer`: an arrow / Enter, or a bracket menu's digit — sent
    through the funnel DECLARING which catalogue pop-up it answers."""
    if key.isdigit():
        return actions.send_to_pane_by_id(session_id, text=key, answering=view.id)
    return actions.send_to_pane_by_id(session_id, key=key, answering=view.id)


def _gate_view(session_id: str, screen: str, runtime: str, *,
               by: str = "the send gate") -> "popups.View":  # TRAIN-MODULE: gate pop-up read (ownership-aware)
    """What a gate sees on ``screen``: :func:`common.popups.detect`, except that an input box
    holding the train's OWN unsubmitted typing (the funnel's ownership record) is no pop-up. Any
    other several-line box stays unknown — it may be a menu drawn like one (audit rework #5). A
    READY live box seen here ends the machine's ownership of whatever it typed before (audit
    rework #7); ``by`` names this reader in the line that says so."""
    actions.note_input_seen(session_id, screen, by=by)
    view = with_ownership(session_id, popups.detect(screen, runtime), screen)
    popup_log.sighting(session_id, view, screen, read_ok=bool(str(screen or "").strip()))
    return view


def with_ownership(session_id: str, view, screen: str):  # TRAIN-MODULE: the ownership reason, carried
    """``view`` as every gate must treat it: no pop-up when the box holds the train's OWN pending
    typing; still unknown, but CARRYING WHY (``own_text``) when the box holds the train's own text
    the record no longer counts — so the refusal, the hold and the pop-up log say
    ``own-text-not-recognised`` and the drop reason, never "text the suite did not type" (audit
    rework #1). Any other view is returned as is."""
    if view is None or not getattr(view, "draft", ""):
        return view
    owned, why, mine = actions.draft_ownership(session_id, view, screen)
    if owned:
        return popups.View()
    actions._log_not_owned(session_id, why)
    if mine:
        import dataclasses
        return dataclasses.replace(view, own_text=why)
    return view


def log_answered(session_id: str, res, *, waiting_as: str = "refused") -> None:
    """The pop-up log's lines for one answering pass (:func:`common.popup_log.log_answered`)."""
    popup_log.log_answered(session_id, res, waiting_as=waiting_as)


def _answer_popups(session_id: str, *, runtime: str = "", tries: int = 20, ready=None,
                   first_screen: Optional[str] = None,
                   only_id: str = "") -> "popups.Answered":  # TRAIN-MODULE: catalogue pop-up answerer (boot + send gates)
    """Answer every catalogued pop-up on a live pane; return what was done, or what blocked it.

    The ONE answering recipe (:func:`common.popups.answer`) driven over this pane: reads through
    ``holo_terminal.capture``, keys through ``actions.send_to_pane_by_id``. ``ready`` — the "no
    pop-up and nothing answered" verdict: default the boot gate's ``? for shortcuts`` rule; the send
    gate passes ``lambda s: True`` (a send only needs the absence of a pop-up). ``only_id`` pins
    answering to that single catalogue id so a replacement pop-up gets zero keys here."""
    def _read() -> str:
        screen = holo_terminal.capture(session_id, lines=_POPUP_READ_LINES)
        actions.note_input_seen(session_id, screen or "",   # a ready box ends ownership (#7)
                                by="the pop-up answerer")
        popup_log.sighting(session_id, with_ownership(session_id, popups.detect(screen or "", runtime),
                                                      screen or ""),
                           screen or "", read_ok=bool(str(screen or "").strip()))
        return screen

    res = popups.answer(
        _read,
        lambda key, view: _press_popup_key(session_id, key, view),
        runtime=runtime, tries=tries, ready=ready, sleep=lambda s: time.sleep(s),
        settle_s=_TRUST_SETTLE_S, move_pause=0.4, enter_pause=3.0, poll=1.0,
        first_screen=first_screen,
        owned=lambda view, screen: actions.owns_draft(session_id, view, screen),   # own typing
        only_id=only_id)
    if res.blocked is not None:      # the reason ownership was lost travels with the refusal
        res.blocked = with_ownership(session_id, res.blocked, res.screen)
    log_answered(session_id, res)
    return res


def _agy_confirm_trust(session_id: str, *, tries: int = 20) -> bool:  # TRAIN-MODULE: antigravity trust-menu confirm (legacy alias)
    """Back-compat alias — the generic :func:`_confirm_trust` handles antigravity's wording."""
    return _confirm_trust(session_id, tries=tries)


def _agy_parse_picker(session_id: str):  # TRAIN-MODULE: antigravity /model picker parse — see docs/archive/CREW_TRAIN_PLAN.md
    """Return ``[(model_name, is_cursor)]`` from an open 'Switch Model' picker, else ``[]``.

    The block ends at the EFFORT SLIDER when there is one. antigravity grew a ``←/→ Effort`` slider
    between the rows and the ``Keyboard:`` hint (same one-screen shape kimi has), and scanning to
    ``Keyboard:`` swallowed its three lines as models — the slider bar, its ``low  high`` labels and
    the blurb under it were stored in agent_config.json as selectable models on 2026-07-28. This is
    the single choke point BOTH calibration and departure navigation read, so the boundary lives
    here: fixing it also stops the row-index math in :func:`_agy_select_model` counting phantom rows.
    """
    try:
        screen = holo_terminal.capture(session_id, lines=30)
    except Exception:  # noqa: BLE001 — unreadable: no rows (the caller fails closed)
        return []
    return agy_picker_rows(screen)


def agy_picker_rows(screen: str):  # TRAIN-MODULE: antigravity /model picker parse (one screen)
    """:func:`_agy_parse_picker` on a screen the caller already read — ``[(name, is_cursor)]``.

    The calibration walk reads ONE screen per step and takes both the cursor row and that row's
    effort slider from it; a second capture for the rows could show a different step."""
    lines = str(screen or "").splitlines()
    heads = [i for i, l in enumerate(lines) if l.strip().startswith("Switch Model")]
    if not heads:
        return []
    i0 = heads[-1]                       # the live picker is the LAST one drawn
    i1 = next((i for i in range(i0 + 1, len(lines)) if "Keyboard:" in lines[i]), None)
    if i1 is None:
        return []
    # first Effort line AFTER the header, when present, wins over the Keyboard hint — and so does
    # the highlighted row's DETAIL line, drawn where the slider goes on a row that cannot be picked
    # ("Unavailable · Gemini 4 Carbon is currently available to Ultra plan subscribers.", 1.5.11):
    # a model name holds no " · ", and the old scan stored that sentence as a model.
    # ... and so does any other PER-ROW CONTROL the keyboard hint names (``←/→ Effort``,
    # ``←/→/tab Planner`` -- antigravity 1.5.12 draws ``Planner   [Neon]    Argon`` under
    # Orchestrator, and the old scan counted it as a tenth model, so the walk refused to store).
    controls = {"effort"} | {c.lower() for c in _AGY_ROW_CONTROL_RE.findall(lines[i1])}
    i_eff = next((i for i, l in enumerate(lines[i0 + 1:i1], start=i0 + 1)
                  if (l.strip().split() or [""])[0].lower() in controls or " · " in l), None)
    if i_eff is not None:
        i1 = i_eff
    # The model rows are ONE UNBROKEN BLOCK of name-shaped lines (antigravity 1.5.32, live
    # 2026-12-18): a blank line or any line that is not a name ends it. 1.5.32 draws the
    # Orchestrator's ``▸ Planner ◂ [Gemini 4 Neon] ▸ … Effort ●━━◉──○ high`` and ``Executor …``
    # controls under the list, and the old scan counted both as models ("walked 6 rows but the
    # picker has 8"). Judged by SHAPE, never by a control's name, so a renamed control ends the
    # list too; a screen whose first line after the chrome is no name gives no rows (fail closed).
    out = []
    for ln in lines[i0 + 1:i1]:
        if not ln.strip():
            if out:
                break
            continue
        if _AGY_PICKER_CHROME_RE.match(ln):
            continue
        name = ln.strip().lstrip(">").replace("(current)", "").strip()
        if not _AGY_ROW_NAME_RE.match(name):
            break
        out.append((name, ln.strip().startswith(">")))
    return out


#: Picker lines that are not model rows (antigravity 1.5.11, live 2026-11-18): the ``Search:``
#: filter box, its underline (a bare rule), and the ``[1–6 of 8 items]`` scroll counter a short pane
#: draws. Before this they were stored in agent_config.json as the models "Search:" and "────…".
#: A per-row control named in the picker's keyboard hint: ``←/→ Effort``, ``←/→/tab Planner``.
_AGY_ROW_CONTROL_RE = re.compile(r"←/→(?:/\w+)*\s+([A-Za-z]+)")

_AGY_PICKER_CHROME_RE = re.compile(
    r"^\s*(?:search:.*|[─━═]+|\[\s*\d+\s*[–-]\s*\d+\s+of\s+\d+(?:\s+items?)?\s*\])\s*$", re.I)

#: A model row's name: starts with a letter or digit; words split by SINGLE spaces (a control row
#: lays out columns with runs of spaces); none of the slider, arrow, bracket or separator glyphs a
#: control row draws. ``GPT-OSS 120B (Medium)``, ``Claude Sonnet 4.6 (Thinking)`` are names.
_AGY_ROW_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[^\s◂▸◀▶●◉○━─═\[\]·│]| (?! ))*$")


#: A row of antigravity's ``/model`` SUGGESTION list (1.5.20, live 2026-11-29): the display name
#: with its effort in brackets, two or more spaces, then the model ID —
#: ``> Gemini 3.8 Flash (Low)      gemini-3.8-flash-low``. ``/model <id>`` sets model AND effort in
#: one step and agy answers ``Model set to <display>``.
_AGY_SUGGESTION_RE = re.compile(r"^\s*(?:[>❯›]\s*)?(\S.*?\))\s{2,}([a-z0-9][a-z0-9.\-]*)\s*$")
#: The card's effort as agy writes it in a model row's brackets.
_AGY_EFFORT_LABEL = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}


def _agy_suggestions(screen: str) -> list:
    """``[(display, id), …]``: the ``/model`` suggestion rows UNDER the input line that holds the
    typed ``/model`` (never a transcript line above it)."""
    lines = str(screen or "").splitlines()
    at = max((i for i, ln in enumerate(lines) if "/model" in ln), default=-1)
    rows = []
    for ln in lines[at + 1:] if at >= 0 else []:
        m = _AGY_SUGGESTION_RE.match(ln)
        if m:
            rows.append((m.group(1).strip(), m.group(2)))
    return rows


def _agy_lit_row(screen: str) -> Optional[tuple]:
    """The ``(display, id)`` suggestion row agy has LIT (its cursor glyph), or ``None``."""
    lines = str(screen or "").splitlines()
    at = max((i for i, ln in enumerate(lines) if "/model" in ln), default=-1)
    for ln in lines[at + 1:] if at >= 0 else []:
        m = _AGY_SUGGESTION_RE.match(ln)
        if m and re.match(r"^\s*[>❯›]", ln):
            return (m.group(1).strip(), m.group(2))
    return None


def _agy_row_for(model_name: str, effort: Optional[str]) -> tuple:
    """``(row, why)``: the whole name of agy's ``/model`` row for the card's model and effort —
    ``Gemini 3.8 Flash (Low)`` — or ``(None, why not)``. Decided BEFORE anything is typed, from
    the calibration (``efforts_by_model``), so the typed line is one agy lists: a line agy does not
    list draws other rows under the box, which the guard reads as a pop-up. A name that carries
    its own brackets (``GPT-OSS 120B (Medium)``) is the row as it is. With no effort on the card
    (auto), the model's ``high`` level, else ``medium``, else its first one."""
    name = " ".join(str(model_name or "").split())
    if not name:
        return None, "no model name"
    if name.endswith(")"):
        return name, ""
    try:
        cfg = train_store.read_agent_config() or {}
    except Exception:  # noqa: BLE001 — no calibration: only the card's own effort can name the row
        cfg = {}
    by = (((cfg.get("agents") or {}).get("antigravity") or {}).get("efforts_by_model") or {})
    offered = next((v for k, v in by.items() if str(k).lower() == name.lower()), None)
    want = str(effort or "").strip().lower()
    if offered == []:
        return None, (f"{name!r} has no effort level in the calibration and no row name of its "
                      f"own, so its /model row cannot be named — recalibrate")
    if want in ("", _AUTO):
        if offered:
            want = next((e for e in ("high", "medium") if e in offered), offered[0])
        else:
            return None, (f"{name!r} has no effort level in the calibration, so its /model row "
                          f"cannot be named — set the card's effort, or recalibrate")
    elif offered is not None and offered and want not in offered:
        return None, f"{name!r} offers no {want!r} effort (calibration: {', '.join(offered)})"
    label = _AGY_EFFORT_LABEL.get(want)
    if not label:
        return None, f"{want!r} is not an antigravity effort level"
    return f"{name} ({label})", ""


def _agy_select_model(session_id: str, model_name: str,
                      effort: Optional[str] = None) -> dict:  # TRAIN-MODULE: antigravity `/model <name>` + Enter
    """Set antigravity's model with ONE command and ONE Enter: ``/model <model> (<Effort>)``.

    Owner, 2026-11-29: "engine first [sends the] model + enter, then it [sends the] effort
    separately". agy 1.5.20 answers ``/model <text>`` with its own rows under the box
    (``> Gemini 4 Neon (Low)      gemini-4-neon-low``); typed as a row's WHOLE name, one Enter runs
    it (``Model set to Gemini 4 Neon (Low)``), while a bare ``/model Gemini 4 Neon`` only completes
    to the first row. The ``/effort <level>`` setup step after it is its own command, as before.
    The old navigator walked the Switch Model menu with the down arrow; its Orchestrator row now
    opens a Planner / Executor panel the pop-up guard refuses, so no model below it could be set
    (runs 2026-11-28_0009 to _0012).

    The row is named before anything is typed (:func:`_agy_row_for`); a model or effort the
    calibration does not offer fails here with nothing typed. Every write goes through the funnel:
    clear the line, type the command, wait (bounded) until agy LIGHTS exactly that row — then the
    guard reads agy's rows as the box's own completion (``popups._without_own_completion``) — and
    Enter, confirmed by agy's NEW ``Model set to`` line. A lit row that never matches (a stale
    calibration) clears the line with Ctrl-U and fails, never an Enter; a Ctrl-U the guard refuses
    there is a stall said as ``clear_only``: clear the box, never press Enter."""
    row, why = _agy_row_for(model_name, effort)
    if row is None:
        return {"ok": False, "stage": "open", "error": f"antigravity /model: {why}"}
    command = f"/model {row}"
    r = actions.send_to_pane_by_id(session_id, key="ctrl-u")
    if not r.get("ok"):
        return _step_result(session_id, r, what=f"the C-u before {command}", began=False,
                            stage="open")
    time.sleep(0.2)
    r = actions.send_to_pane_by_id(session_id, text=command, enter=False)
    if not r.get("ok"):
        return _step_result(session_id, r, what=f"typing {command}", began=bool(r.get("sent")),
                            stage="open", left=f"part of {command} is in the input box",
                            partial=bool(r.get("sent")))
    want = row.lower()
    screen = _wait_for(session_id,
                       lambda sc: (_agy_lit_row(sc) or ("",))[0].lower() == want, _OPEN_POLLS)
    if screen is None:
        now = _screen(session_id) or ""
        rows = _agy_suggestions(now)
        lit = _agy_lit_row(now)
        out = {"ok": False, "stage": "open", "options": [d for d, _i in rows],
               "error": (f"antigravity does not light {row!r} under {command!r}"
                         + (f" (it lit {lit[0]!r})" if lit else " (no row)"))}
        c = actions.send_to_pane_by_id(session_id, key="ctrl-u")   # take the suite's line back
        if not c.get("ok"):
            return {**out, "sent": True, "stalled": True, "clear_only": True,
                    "popup": c.get("popup"),
                    "error": (f"{out['error']}; its Ctrl-U was refused "
                              f"({c.get('error') or 'refused'}) — the suite's own {command} is "
                              f"left typed: clear it with Ctrl-U, never Enter (agy would run its "
                              f"own lit row)")}
        return out
    # agy answers ``Model set to <row>``, or ``Model already set to <row>`` when its saved model
    # (kept for ALL its panes) is that row already — run 2026-11-29_0002's AU pane
    said = re.compile(rf"model (?:already )?set to {re.escape(row.lower())}")
    n0 = len(said.findall(str(_screen(session_id) or "").lower()))
    r = actions.send_to_pane_by_id(session_id, key="enter")
    if not r.get("ok"):
        return _step_result(session_id, r, what=f"the Enter that runs the suite's own {command}",
                            began=True, stage="open",
                            left=f"the suite's own {command} is still in the input box")
    done = _wait_for(session_id, lambda sc: len(said.findall(sc.lower())) > n0, _CONFIRM_POLLS)
    if done is None:
        return {"ok": False, "sent": True, "stage": "confirm", "accepted": False,
                "error": f"{command} was entered, but agy never said 'Model set to {row}'"}
    return {"ok": True, "moves": 0, "set": row}


def _agy_picker_lines(screen: str) -> list:
    """The open 'Switch Model' picker's lines on ``screen`` (``[]`` when none is open)."""
    lines = str(screen or "").splitlines()
    i0 = next((i for i, ln in enumerate(lines) if ln.strip().startswith("Switch Model")), None)
    if i0 is None or not any("Keyboard:" in ln for ln in lines[i0:]):
        return []
    return lines[i0:]


def _agy_close_picker(session_id: str) -> Optional[dict]:
    """Esc out of antigravity's picker, CHECKED; ``None`` once it is SEEN gone, else the STALL."""
    return _close_picker(session_id, is_open=lambda s: bool(_agy_picker_lines(s)),
                         name="antigravity's model picker", runtime="antigravity", stage="model")


#: antigravity's answer to ``/effort <level>`` (1.5.11, live 2026-11-18): ``⎿  Effort set to high``.
_AGY_EFFORT_SET_RE = re.compile(r"\bEffort set to\s+([A-Za-z]+)", re.I)
#: its status line, the screen's LAST non-blank line, drawn right-aligned as ``[mode · ]model ·
#: effort`` (``auto · Gemini 4 Hydrogen · high``; ``? for shortcuts`` before it while the box is
#: empty): its last field is the effort in force. Only that
#: line is read, and only an effort word counts — a transcript line ending ``low · medium · high``
#: is never the status line (audit 2026-11-18 #4).
_AGY_STATUS_EFFORT_RE = re.compile(
    r"^(?:\s*\? for shortcuts)?\s{20,}\S.*·\s*(low|medium|high|xhigh|max|minimal)\s*$", re.I)


def _agy_effort_confirms(screen: str, effort: str) -> int:
    """How many ``Effort set to <effort>`` answers ``screen`` shows."""
    return sum(1 for m in _AGY_EFFORT_SET_RE.finditer(str(screen or ""))
               if m.group(1).lower() == effort)


def _agy_status_effort(screen: str) -> str:
    """The effort antigravity's status line (the last non-blank line) names, else ``""``."""
    last = next((ln for ln in reversed(str(screen or "").splitlines()) if ln.strip()), "")
    m = _AGY_STATUS_EFFORT_RE.match(last)
    return m.group(1).lower() if m else ""


def _agy_set_effort(session_id: str, effort: str) -> dict:  # TRAIN-MODULE: antigravity /effort setup step
    """Set antigravity's reasoning effort with ``/effort <level>`` (1.5.11 takes the level inline).

    Before 2026-11-18 the train never sent it: agy's setup was ``/model`` alone, so the pane ran on
    whatever effort agy itself held for that model (its own default, or the last level anyone set —
    agy saves it GLOBALLY, beside the model, in ``~/.gemini/antigravity-cli/settings.json``), never
    the card's. Runs AFTER the model step: picking a model brings that model's own effort with it.

    Checked by EFFECT, not echo: agy files the submitted line as ``> /effort`` (no level), so the
    echo check could never find ``/effort high`` and would type it twice. Confirmed only once the
    command has LEFT the input box, and then by a NEW ``Effort set to <level>`` answer, or the
    status line moving to the level (a status line that already named it proves nothing). Which
    levels a model has is the calibration's (``efforts_by_model``); the loadout clamps anything else
    to auto before sealing. A miss is said in the run's log (stage ``confirm``, like codex's): a
    recalibration could not fix it, so it never opens the "needs calibration" window."""
    want = str(effort or "").strip().lower()
    command = f"/effort {want}"
    before = _screen(session_id)
    if before is None:
        return {"ok": False, "sent": False, "stage": "open",
                "error": f"the pane's screen could not be read before {command} — nothing typed"}
    n0 = _agy_effort_confirms(before, want)
    was = _agy_status_effort(before)
    typed = popups.flat(command)

    def landed(s: str) -> bool:
        if popups.flat(popups.detect(s, "antigravity").draft) == typed:
            return False                     # still in the box: not run, whatever else shows
        return (_agy_effort_confirms(s, want) > n0
                or (was != want and _agy_status_effort(s) == want))

    r = _submit_slash_command(session_id, command, runtime="antigravity", opened=landed)
    if r.get("ok"):
        return {"ok": True, "effort": want}
    if r.get("stalled") or not r.get("sent"):
        return dict(r)                       # a stall / a refusal before typing: its own stage
    now = _screen(session_id) or ""
    shown = _agy_status_effort(now)
    return {**r, "ok": False, "stage": "confirm", "effort": want, "accepted": False,
            "error": f"{command} was submitted, but antigravity never confirmed it (no "
                     f"'Effort set to {want}') — the pane keeps "
                     f"{('effort ' + shown) if shown else 'its own effort'}",
            "screen": popups.excerpt(now.splitlines()[-12:])}


# --------------------------------------------------- CODEX combined model+effort picker
# Codex (codex-cli 0.144.1, probed live run 2026-07-10_0002) has NO `/effort` command and
# inline `/model <slug>` does NOT switch — bare `/model` opens ONE combined picker in two
# stages: (1) 'Select Model and Effort' — numbered rows ``N. <slug> (current) <desc>``; then
# (2) 'Select Reasoning Level for <slug>' — rows ``N. <Label> (default) <desc>`` where the
# Label maps to an effort slug. Both stages navigate with ↑/↓ + Enter (esc = go back). We
# match by STRUCTURE (the two headers + the numbered rows) and by NAME (exact slug/effort),
# never a bare token that could be a real reply — the antigravity transcript-leak lesson.
#: effort slug -> the picker's display Label (probed from gpt-5.6-sol's full reasoning list).
_CODEX_EFFORT_LABELS = {
    "low": "Low", "medium": "Medium", "high": "High",
    "xhigh": "Extra high", "max": "Max", "ultra": "Ultra",
}
_CODEX_MAX_PICKER_MOVES = 12   # safety bound on arrow presses (6 rows today; never loop forever)
#: The codex picker's cursor glyph is ``›`` (U+203A), not ASCII ``>`` — accept either.
_CODEX_CURSOR = "›>"


def _codex_row_slug(line: str) -> str:  # TRAIN-MODULE: codex model-picker row slug — see docs/archive/CREW_TRAIN_PLAN.md
    """The model SLUG from a stage-1 row like ``› 4. gpt-5.5 (current)  Frontier…`` → ``gpt-5.5``.

    Exact-token extraction (the first word after the ``N.`` number), NOT a substring test — so
    ``gpt-5.4`` never matches the ``gpt-5.4-mini`` row. Lower-cased like the calibration slugs:
    codex 0.156 draws the rows title-cased (``GPT-6-Sol``)."""
    body = line.strip().lstrip(_CODEX_CURSOR).strip()
    body = re.sub(r"^\d+\.\s*", "", body)          # drop the ``N.`` list number
    # The label is the DISPLAY NAME, the run before the 2-space gap to the description — and it can
    # hold a space (``GPT-6.1 Terra`` is slug ``gpt-6.1-terra``), so never just the first word.
    # Same rule as calibration.parsers._codex_label_to_slug, which is what filed the slug.
    label = re.split(r"\s{2,}", body)[0]
    label = re.sub(r"\((?:default|current|recommended)\)", "", label).strip()
    return "-".join(label.lower().split())


def _codex_row_effort(line: str) -> str:  # TRAIN-MODULE: codex effort-picker row label — see docs/archive/CREW_TRAIN_PLAN.md
    """The effort LABEL from a stage-2 row like ``› 4. Extra high  Extra high reasoning…`` →
    ``extra high`` (lower-cased, ``(default)``/``(current)`` stripped) for label-map lookup."""
    body = line.strip().lstrip(_CODEX_CURSOR).strip()
    body = re.sub(r"^\d+\.\s*", "", body)          # drop the ``N.`` list number
    label = re.split(r"\s{2,}", body)[0]           # label is the run before the 2-space gap to desc
    label = re.sub(r"\((?:default|current)\)", "", label).strip()
    return label.lower()


def _codex_parse_picker(session_id: str, *, header: str, row_of):  # TRAIN-MODULE: codex picker parse — see docs/archive/CREW_TRAIN_PLAN.md
    """Return ``[(value, is_cursor)]`` for whichever codex picker stage is open, else ``[]``.

    ``header`` is the stage banner (e.g. 'Select Model and Effort'); ``row_of`` extracts the
    comparable value from a row (:func:`_codex_row_slug` or :func:`_codex_row_effort`). A row
    counts only if it is numbered (``N.``) — the 'Press enter to confirm' footer and blank
    lines are skipped. The cursor row starts with ``>``."""
    out = []
    for ln in _codex_picker_rows(session_id, header=header):
        val = row_of(ln)
        if val:
            out.append((val, ln.strip().startswith(tuple(_CODEX_CURSOR))))
    return out


def _codex_picker_rows(session_id: str, *, header: str) -> list:
    """The numbered option rows of the open codex picker stage under ``header`` (``[]`` if closed)."""
    try:
        lines = holo_terminal.capture(session_id, lines=40).splitlines()
    except Exception:  # noqa: BLE001 — unreadable: no rows (the caller fails closed)
        return []
    try:
        i0 = next(i for i, l in enumerate(lines) if header in l)
    except StopIteration:
        return []
    rows = []
    for ln in lines[i0 + 1:]:
        if "Press enter to confirm" in ln:
            break
        if re.match(r"^\s*[›>]?\s*\d+\.", ln):     # only numbered option rows (cursor optional)
            rows.append(ln)
    return rows


def _codex_current_value(session_id: str, *, header: str, row_of) -> str:
    """The value of the open stage's ``(current)`` row — codex tags the model (stage 1) and the
    reasoning level (stage 2) it is ALREADY on (``› 3. High (current)``, calibration/parsers.py).
    ``""`` when no row is tagged."""
    for ln in _codex_picker_rows(session_id, header=header):
        if "(current)" in ln.lower():
            return row_of(ln)
    return ""


#: The two stage headers of codex's combined picker (0.144.1 … 0.169.0).
_CODEX_MODEL_HEADER = "Select Model and Effort"
_CODEX_EFFORT_HEADER = "Select Reasoning Level"


def _codex_picker_open(screen: str) -> bool:
    """A stage of codex's `/model` picker is drawn on ``screen``."""
    s = str(screen or "")
    return _CODEX_MODEL_HEADER in s or _CODEX_EFFORT_HEADER in s


def _codex_cursor_value(session_id: str, *, header: str, row_of) -> str:
    """The value of the open stage's highlighted row (``""`` if none is highlighted)."""
    return next((v for v, c in _codex_parse_picker(session_id, header=header, row_of=row_of) if c),
                "")


def _codex_close_picker(session_id: str, *, stage: str) -> Optional[dict]:
    """Esc out of codex's picker until it is GONE — checked. Since codex 0.167 Esc on the
    reasoning stage goes BACK to the model stage ("esc back"), so one Esc closes nothing; a picker
    left open would refuse the briefing. ``None`` once closure is SEEN, else the STALL."""
    return _close_picker(session_id, is_open=_codex_picker_open, name="codex's model picker",
                         runtime="codex", stage=stage)


def _codex_navigate(session_id: str, target: str, *, header: str, row_of,
                    max_moves: int = _CODEX_MAX_PICKER_MOVES) -> dict:  # TRAIN-MODULE: codex picker navigate — see docs/archive/CREW_TRAIN_PLAN.md
    """Move an OPEN codex picker's cursor onto the row whose value == ``target`` and Enter.

    STEPS one arrow at a time, re-reading the highlighted row after each press and stopping the
    moment it matches (by-NAME, never a move count — a miscount lands on the wrong option). Bails
    with Esc (never Enter on a wrong row), until the picker is gone, if the target is absent or
    unreachable. Every key is CHECKED: one the pop-up guard refuses is a STALL, returned as is.
    Does NOT verify the outcome — the caller confirms the pick by its effect once."""
    stage = "model" if header == _CODEX_MODEL_HEADER else "effort"
    left = "codex's model picker is left open"
    opts = _codex_parse_picker(session_id, header=header, row_of=row_of)
    if not opts:
        return _bail({"ok": False, "error": f"picker {header!r} did not open"},
                     _codex_close_picker(session_id, stage=stage))
    values = [v for v, _c in opts]
    if target not in values:
        return _bail({"ok": False, "error": f"{target!r} not in picker", "options": values},
                     _codex_close_picker(session_id, stage=stage))
    cur = next((i for i, (_v, c) in enumerate(opts) if c), 0)
    tgt = values.index(target)
    step = "down" if tgt >= cur else "up"
    for i in range(max_moves + 1):
        cursor_val = next((v for v, c in
                           _codex_parse_picker(session_id, header=header, row_of=row_of) if c), "")
        if cursor_val == target:
            stall = _step_key(session_id, "enter", what=f"the Enter on {target!r} in codex's "
                              f"{header!r} stage", stage=stage, left=left)
            if stall:
                return stall
            time.sleep(0.3)
            return {"ok": True, "moves": i}
        if i == max_moves:
            break
        stall = _step_key(session_id, step, what=f"the {step} key in codex's {header!r} stage",
                          stage=stage, left=left)
        if stall:
            return stall
        time.sleep(0.3)
    return _bail({"ok": False, "error": f"{target!r} not reached in {max_moves} moves"},
                 _codex_close_picker(session_id, stage=stage))


def _codex_select_model(session_id: str, model: Optional[str], effort: Optional[str] = None) -> dict:  # TRAIN-MODULE: codex /model combined picker — see docs/archive/CREW_TRAIN_PLAN.md
    """Set codex's model and/or reasoning effort through its combined `/model` picker.

    Opens `/model` (:func:`_submit_slash_command` — every write checked; codex draws the command's
    suggestion row above its box, which the pop-up guard accepts only for the suite's own typing).
    Stage 1: a concrete ``model`` → its row, BY NAME; ``auto``/empty → KEEP the current model: the
    row codex tags ``(current)`` (the highlighted one if none is tagged) — the honest 'default
    model, but a chosen effort' path, since codex has no `/effort` command and effort lives ONLY in
    this picker. Stage 2 (reasoning): a real ``effort`` → its picker Label, by name; ``auto``/empty
    → Enter on the row codex itself highlights (since 0.167: the ``(current)`` effort when the
    model is unchanged, the model's ``(default)`` after a switch). Enter there saves the pick as
    codex's GLOBAL default (``s`` would keep it to the session; it is text, which the guard never
    types into a pop-up).

    CONFIRMED BY ITS EFFECT on this step's own screen, never by the keys sent — and only once the
    picker is GONE: codex's status line under its input row (``GPT-6.1 Terra high · ~/…``,
    display name → slug) naming the requested model and effort — a status line naming others is
    never confirmed — or a ``Model changed to <slug> <effort>`` toast that is NEW since the step
    began (:func:`_codex_effect`); or, for the NO-OP pick with no status line drawn, both picker
    stages having opened with the requested rows already tagged ``(current)``. A picker still
    open after the final Enter is a STALL, the no-op included (audit rework #1). Returns
    ``{ok, ...}``; a failure carries ``stage`` ("open" | "model" | "effort" | "confirm"), and
    ``stalled`` when the step began and could not finish (:class:`SetupStalled`)."""
    want_model = (model or "").strip()
    keep_current = (not want_model) or want_model == _AUTO
    eff = (effort or "").strip().lower()
    label = _CODEX_EFFORT_LABELS.get(eff)
    # The toasts already on screen BEFORE this step: an old "Model changed to …" is not this step's
    # effect (audit rework #1 — a discarded pick was confirmed by a stale toast of the same values).
    # No readable baseline, no toast evidence at all (``None``): only the status line can confirm.
    first = _screen(session_id)
    before = _codex_toasts(first) if first is not None else None
    opened = _submit_slash_command(session_id, "/model", runtime="codex",
                                   opened=lambda s: _CODEX_MODEL_HEADER in s)
    if not opened.get("ok"):
        return {**opened, "ok": False, "stage": "open",
                "error": opened.get("error") or "model picker did not open"}
    # STAGE 1 — by NAME. Codex tags the model it is ALREADY on ``(current)``; it saves every pick as
    # its global default, so a later role of the same card usually opens on the requested model.
    was_model = _codex_current_value(session_id, header=_CODEX_MODEL_HEADER, row_of=_codex_row_slug)
    target = ((was_model or _codex_cursor_value(session_id, header=_CODEX_MODEL_HEADER,
                                                row_of=_codex_row_slug))
              if keep_current else want_model.lower())
    if not target:
        return _bail({"ok": False, "stage": "model", "error": "model picker has no readable rows"},
                     _codex_close_picker(session_id, stage="model"))
    r1 = _codex_navigate(session_id, target, header=_CODEX_MODEL_HEADER, row_of=_codex_row_slug)
    if not r1.get("ok"):
        return {**r1, "ok": False, "stage": "model"}
    # STAGE 2 — the reasoning level, by name (or codex's own highlighted row for an auto effort).
    was_effort = ""
    if _wait_for(session_id, lambda s: _CODEX_EFFORT_HEADER in s, _OPEN_POLLS) is None:
        if label:
            now = _screen(session_id)
            out = {"ok": False, "stage": "effort",
                   "error": f"codex's reasoning stage never opened after the {target!r} pick"}
            if now is None:
                out.update(stalled=True, unverified=True, popup=dict(_UNREAD),
                           error=f"after the {target!r} pick the pane's screen could not be read "
                                 f"— whether codex's reasoning stage opened is unknown")
                return out
            view = popups.detect(now, "codex")
            if view.showing:
                out.update(stalled=True, popup=view.as_dict())
            return out
    else:
        was_effort = _codex_current_value(session_id, header=_CODEX_EFFORT_HEADER,
                                          row_of=_codex_row_effort)
        target2 = label.lower() if label else _codex_cursor_value(
            session_id, header=_CODEX_EFFORT_HEADER, row_of=_codex_row_effort)
        r2 = _codex_navigate(session_id, target2, header=_CODEX_EFFORT_HEADER,
                             row_of=_codex_row_effort)
        if not r2.get("ok"):
            return {**r2, "ok": False, "stage": "effort"}
    # CONFIRM by the pick's EFFECT — on THIS step's screen: the picker gone, and the live status
    # line naming the requested values (a contradicting status line is never confirmed), or a
    # toast that is NEW since the step began (:func:`_codex_effect`).
    want = "" if keep_current else want_model.lower()
    eff_req = eff if label else ""
    shown = _wait_for(session_id, lambda s: not _codex_picker_open(s)
                      and bool(_codex_effect(s, want, eff_req, before=before)), _CONFIRM_POLLS)
    if shown is not None:
        return {"ok": True, "model": want_model or _AUTO, "effort": eff or _AUTO,
                "confirmed_by": _codex_effect(shown, want, eff_req, before=before)}
    s = _screen(session_id)
    if s is None:
        # The last Enter went in and NO screen could be read since: whether the pick took — and
        # whether the picker closed — is unknown. Never a success, never "it closed" (audit
        # rework #2); a named, UNVERIFIED stall.
        return {"ok": False, "stalled": True, "unverified": True, "stage": "confirm", "sent": True,
                "model": want_model or _AUTO, "effort": eff or _AUTO, "popup": dict(_UNREAD),
                "error": "the last Enter in codex's model picker went in, but the pane's screen "
                         "could not be read afterwards — whether the pick took, and whether the "
                         "picker closed, is unknown"}
    if _codex_picker_open(s):
        # The last Enter went in and the picker is STILL up: the pick did not take — the no-op
        # pick included, whose only evidence is a picker that closes (audit rework #1). A STALL:
        # nothing more is pressed into a picker that ignored its Enter, and the HOLD names it.
        return {"ok": False, "stalled": True, "stage": "confirm", "sent": True,
                "model": want_model or _AUTO, "effort": eff or _AUTO,
                "popup": popups.detect(s, "codex").as_dict(),
                "error": "the last Enter in codex's model picker went in, but the picker is still "
                         "open — the pick did not take, and codex's model picker is left open"}
    # The NO-OP pick: both stages opened with the requested rows already tagged (current), the
    # picker has CLOSED, and no status line says otherwise — the pane is on them whether or not a
    # toast renders (run 2026-10-02_0007: the AU opened on gpt-6-luna/low, the coder's saved pick,
    # and "no match" was raised while it ran on luna).
    already = ((keep_current or was_model == want_model.lower())
               and (not label or was_effort == label.lower()))
    if already and _codex_status(s) is None:
        return {"ok": True, "model": want_model or _AUTO, "effort": eff or _AUTO,
                "confirmed_by": "picker (both rows already current)"}
    # Both stages were driven and Enter pressed, and the pane never showed the requested values
    # (or its status line shows others). The model was found, so this is not a picker miss and a
    # recalibration cannot fix it: `stage: "confirm"` keeps it out of the "needs calibration"
    # window (spawn_and_brief_role logs it to the run instead).
    status = _codex_status(s)
    return {"ok": False, "stage": "confirm", "model": want_model or _AUTO, "effort": eff or _AUTO,
            "error": "model/effort picked in the picker, but the pane never confirmed the change"
                     + (f" (its status line shows {status[0]} {status[1]})" if status else "")}


#: codex's confirmation toast: ``• Model changed to gpt-6.1-sol xhigh`` (the slug, then the effort
#: slug — seen live 2026-11-15 on 0.169.0). Older toasts stay on screen: only the NEWEST counts.
_CODEX_TOAST_RE = re.compile(r"model changed to\s+(?P<what>\S.*?)\s*$", re.IGNORECASE)
#: codex's status line under its input row: ``GPT-6.1 Terra high · ~/…`` — the model's DISPLAY name
#: (spaces allowed), its effort slug, `` · `` and the working directory.
_CODEX_STATUS_LINE_RE = re.compile(
    r"^\s*(?P<model>[\w.\-]+(?:\s+[\w.\-]+){0,3}?)\s+(?P<effort>[\w\-]+)\s+·\s+[~/]")


def _codex_effort_names(effort: str) -> set:
    """How codex may name an effort slug: the slug itself (``xhigh``) or its picker label."""
    e = str(effort or "").lower()
    return {e, str(_CODEX_EFFORT_LABELS.get(e, e)).lower()}


def _codex_toasts(screen: str) -> list:
    """Every ``Model changed to …`` toast on ``screen``, top to bottom, lower-cased."""
    return [m.group("what").lower() for ln in str(screen or "").splitlines()
            for m in [_CODEX_TOAST_RE.search(ln)] if m]


def _codex_status(screen: str) -> Optional[tuple]:
    """``(model slug, effort)`` from codex's status line under its input row (the lowest one on
    ``screen``), or ``None`` when none is drawn."""
    for ln in reversed(str(screen or "").splitlines()):
        m = _CODEX_STATUS_LINE_RE.match(ln)
        if m:
            return "-".join(m.group("model").lower().split()), m.group("effort").lower()
    return None


def _codex_names(model_slug: str, effort_word: str, model: str, effort: str) -> bool:
    return ((not model or model_slug == model)
            and (not effort or effort_word.strip() in _codex_effort_names(effort)))


def _codex_effect(screen: str, model: str, effort: str, *, before: Optional[list]) -> str:
    """Which EFFECT on ``screen`` says codex is NOW on ``model`` (a slug; ``""`` = any) at
    ``effort`` (a slug; ``""`` = any): ``"toast"``, ``"status"``, or ``""`` — none does.

    The STATUS LINE under the input row is codex's live state, so when it is drawn it decides: one
    naming other values is never confirmed, whatever toast sits above it (audit rework #1: a pick
    the CLI discarded was confirmed by an old matching toast while the status line still showed the
    previous model). A TOAST counts only when it is this step's: the toasts on screen are not the
    ones that were there before the step began (``before``, :func:`_codex_toasts`) — one more, or
    the list moved on — and the newest one names the requested values. ``before`` ``None`` (the
    step's first read failed): no toast can be told new, so none counts."""
    status = _codex_status(screen)
    if status is not None and not _codex_names(status[0], status[1], model, effort):
        return ""
    toasts = _codex_toasts(screen)
    if before is not None and toasts and toasts != list(before) and len(toasts) >= len(before):
        slug, _sp, rest = toasts[-1].partition(" ")
        if _codex_names(slug, rest, model, effort):
            return "toast"
    return "status" if status is not None else ""


# ---- kimi (Kimi Code: TWO /model picker sessions — model ↑↓, then Thinking effort ←→) --------
_KIMI_EFFORT_ORDER = ("low", "high", "max")
_KIMI_BOX = re.compile(r"[│┃╭╮╰╯─━▐█▛▜▙▟▌]")


def _kimi_read_picker(session_id: str) -> dict:  # TRAIN-MODULE: kimi /model picker read
    """An OPEN Kimi Code /model picker: cursor model (``❯``), the model list, and the Thinking row's
    current + available effort options. Effort is PER-MODEL (K3: low/high/max; K2.7: on/off). Fields
    are empty until the picker has rendered — the navigators re-read until they fill (codex rigor)."""
    try:
        return _kimi_parse_picker(holo_terminal.capture(session_id, lines=45))
    except Exception:  # noqa: BLE001 — unreadable: an empty picker (the caller fails closed)
        return _kimi_parse_picker("")


def _kimi_parse_picker(screen: str) -> dict:
    """:func:`_kimi_read_picker` on a screen already read."""
    lines = [_KIMI_BOX.sub(" ", l).rstrip() for l in str(screen or "").splitlines()]
    cursor, models, eff_cur, eff_opts, in_thinking = "", [], "", [], False
    for ln in lines:
        m = re.search(r"(.+?)\s{2,}Kimi Code\b", ln)
        if m:
            name = re.sub(r"^[\s❯›▶>*]+", "", m.group(1)).strip()
            if name and name.lower() != "all":
                if name not in models:
                    models.append(name)
                if ln.lstrip()[:1] in "❯›▶":
                    cursor = name
        if re.match(r"\s*Thinking\b", ln):
            in_thinking = True
            continue
        if in_thinking:
            for mo in re.finditer(r"(\[)?\s*\b([A-Za-z][A-Za-z0-9]*)\b\s*(\])?", ln):
                tok = mo.group(2).lower()
                if tok in ("low", "high", "max", "on", "off"):
                    if tok not in eff_opts:
                        eff_opts.append(tok)
                    if mo.group(1) or mo.group(3):
                        eff_cur = tok
            if ln.strip() and "thinking" not in ln.lower():
                in_thinking = False
    return {"cursor": cursor, "models": models, "eff_cur": eff_cur, "eff_opts": eff_opts}


def _kimi_status(session_id: str) -> str:
    """Kimi's persistent status bar line (``… K3 thinking: high …``), for effect-verification."""
    for ln in holo_terminal.capture(session_id, lines=45).splitlines():
        if "thinking:" in ln.lower():
            return _KIMI_BOX.sub(" ", ln).strip()
    return ""


def _kimi_open_model(session_id: str) -> dict:
    """Open kimi's ``/model`` picker through :func:`_submit_slash_command` (every write checked):
    ``{"ok": True}`` once its model list or Thinking row is drawn, else the failed/STALLED step."""
    return _submit_slash_command(
        session_id, "/model", runtime="kimi",
        opened=lambda s: bool(_kimi_parse_picker(s)["models"] or _kimi_parse_picker(s)["eff_opts"]))


def _kimi_close_picker(session_id: str, *, stage: str) -> Optional[dict]:
    """Esc out of kimi's picker, CHECKED; ``None`` once it is SEEN gone, else the STALL."""
    def _open(screen: str) -> bool:
        p = _kimi_parse_picker(screen)
        return bool(p["models"] or p["eff_opts"])
    return _close_picker(session_id, is_open=_open, name="kimi's model picker", runtime="kimi",
                         stage=stage)


def _kimi_select_model(session_id: str, model: str, *, max_moves: int = 8) -> dict:  # TRAIN-MODULE: kimi /model select
    """Open ``/model``, STEP ``↑↓`` one arrow at a time re-reading the cursor NAME after each press
    (never a move count), Enter on the target. Bails with ESC if unreachable. Verified by the status
    bar (the change persists to kimi's config, so the bar reflects it). Every write is CHECKED
    (card "codex-model-step-blocked-by-pop-up-guard"): a refused key after `/model` landed is a
    STALL, returned as is."""
    opened = _kimi_open_model(session_id)
    if not opened.get("ok"):
        return {**opened, "ok": False}                   # stage "open": the picker never opened
    left = "kimi's model picker is left open"
    for _ in range(max_moves + 3):
        p = _kimi_read_picker(session_id)
        if not p["models"]:
            time.sleep(0.4)
            continue
        if p["cursor"] == model:
            break
        ml, cur = p["models"], p["cursor"]
        key = "up" if (model in ml and cur in ml and ml.index(model) < ml.index(cur)) else "down"
        stall = _step_key(session_id, key, what=f"the {key} key in kimi's model picker",
                          stage="model", left=left)
        if stall:
            return stall
        time.sleep(0.4)
    if _kimi_read_picker(session_id)["cursor"] != model:
        return _bail({"ok": False, "stage": "model", "error": f"{model!r} not reached in the picker"},
                     _kimi_close_picker(session_id, stage="model"))
    stall = _step_key(session_id, "enter", what=f"the Enter on {model!r} in kimi's model picker",
                      stage="model", left=left)
    if stall:
        return stall
    time.sleep(2.0)
    return {"ok": model.lower() in _kimi_status(session_id).lower(), "model": model}


def _kimi_select_effort(session_id: str, effort: str, *, max_moves: int = 6) -> dict:  # TRAIN-MODULE: kimi Thinking effort select
    """SECOND ``/model`` session for the Thinking effort: STEP ``←→`` (re-read each press), Enter.
    Effort is PER-MODEL — bails with ESC (a clean setup_failure, not a crash) if the requested level
    is not offered for the current model (e.g. asking ``low`` while on K2.7, which only has on/off).
    Every write CHECKED, like :func:`_kimi_select_model`."""
    opened = _kimi_open_model(session_id)
    if not opened.get("ok"):
        return {**opened, "ok": False}                   # stage "open": the picker never opened
    left = "kimi's model picker is left open"
    for _ in range(max_moves + 4):
        p = _kimi_read_picker(session_id)
        if not p["eff_opts"]:
            time.sleep(0.4)
            continue
        if effort not in p["eff_opts"]:
            return _bail({"ok": False, "stage": "effort",
                          "error": f"{effort!r} not offered for this model (has {p['eff_opts']})"},
                         _kimi_close_picker(session_id, stage="effort"))
        if p["eff_cur"] == effort:
            break
        cur = p["eff_cur"] or p["eff_opts"][0]
        key = "right" if p["eff_opts"].index(effort) > p["eff_opts"].index(cur) else "left"
        stall = _step_key(session_id, key, what=f"the {key} key on kimi's Thinking row",
                          stage="effort", left=left)
        if stall:
            return stall
        time.sleep(0.4)
    stall = _step_key(session_id, "enter", what=f"the Enter on kimi's Thinking {effort!r}",
                      stage="effort", left=left)
    if stall:
        return stall
    time.sleep(2.0)
    return {"ok": f"thinking: {effort}" in _kimi_status(session_id).lower(), "effort": effort}


def kimi_picker_plan(loadout_entry: Mapping) -> Optional[dict]:  # TRAIN-MODULE: kimi picker plan
    """Kimi's model/effort to apply, or ``None`` when BOTH are auto (keep the CLI's own defaults).
    A ``None`` field means 'keep the default for that axis'. Used by the departure AND the board
    preview so they never disagree — the same contract codex uses."""
    model = (loadout_entry or {}).get("model") or _AUTO
    effort = (loadout_entry or {}).get("effort") or _AUTO
    if model == _AUTO and effort == _AUTO:
        return None
    return {"model": None if model == _AUTO else model,
            "effort": None if effort == _AUTO else effort}


def _kimi_apply(session_id: str, model: Optional[str], effort: Optional[str]) -> dict:
    """Apply kimi's model then effort through the two picker sessions (model first: the effort
    options offered depend on the selected model)."""
    result = {"ok": True}
    if model:
        r = _kimi_select_model(session_id, model)
        result["model_ok"] = r.get("ok")
        if not r.get("ok"):
            return {"ok": False, "stage": "model", **r}
    if effort:
        r = _kimi_select_effort(session_id, effort)
        result["effort_ok"] = r.get("ok")
        if not r.get("ok"):
            result.update({"ok": False, "stage": "effort", "error": r.get("error")})
            if r.get("accepted") is False:
                result["accepted"] = False         # its /model never opened: not taken
            if r.get("stalled"):                   # the step began and could not finish
                result.update(stalled=True, popup=r.get("popup"),
                              unverified=bool(r.get("unverified")))
    return result


def _kimi_preview_steps(loadout_entry: Mapping) -> list:
    """Board-preview setup step(s) for a kimi role — the two /model picker sessions, honestly."""
    plan = kimi_picker_plan(loadout_entry)
    if plan is None:
        return []
    steps = []
    if plan["model"]:
        steps.append(f"/model ↑↓ {plan['model']}")
    if plan["effort"]:
        steps.append(f"/model ←→ {plan['effort']}")
    return steps


# --------------------------------------------------------------------------- transports
class DryRunTransport:
    """Records the EXACT would-be departure actions; makes ZERO ptyd calls.

    Every ``spawn``/``send``/``close`` appends a structured record to :attr:`records`, so a
    full multi-role departure can be asserted offline and rendered (:meth:`launch_sequence`)
    as the board's launch-sequence preview."""

    def __init__(self) -> None:
        self.records: list = []

    def spawn(self, *, role: str, runtime: str, cwd: str,
              extra_args: Optional[list] = None) -> PaneHandle:  # TRAIN-MODULE: dry-run spawn record — see /train + docs/archive/CREW_TRAIN_PLAN.md
        # The DECLARED effective argv (no bin resolution — a dry run execs nothing):
        # `spawn_argv` is the operator override (Settings → Agent spawn commands) or the
        # CREW_RUNTIMES default, so the recorded launch preview matches what a LIVE departure
        # would run — the crew and the train never drift (one shared autonomous entry).
        argv = [*(config.spawn_argv("autonomous", runtime) or [runtime]), *(extra_args or [])]
        self.records.append({"kind": "spawn", "role": role, "runtime": runtime,
                             "argv": argv, "cwd": cwd})
        return PaneHandle(role=role, runtime=runtime, session_id=f"dry:{role}", cwd=cwd)

    def wait_ready(self, handle: PaneHandle) -> bool:  # TRAIN-MODULE: dry-run boot-gate record — see /train + docs/archive/CREW_TRAIN_PLAN.md
        self.records.append({"kind": "wait_ready", "role": handle.role})
        return True

    def send(self, handle: PaneHandle, text: str, *, kind: str = "brief",
             effort: Optional[str] = None) -> dict:  # TRAIN-MODULE: dry-run send record — see /train + docs/archive/CREW_TRAIN_PLAN.md
        rec = {"kind": "send", "role": handle.role, "send_kind": kind, "text": text}
        if effort is not None:
            rec["effort"] = effort
        self.records.append(rec)
        return {"ok": True, "sent": True, "dry_run": True}

    def send_key(self, handle: PaneHandle, key: str) -> dict:  # TRAIN-MODULE: dry-run keystroke record — see /train + docs/archive/CREW_TRAIN_PLAN.md
        self.records.append({"kind": "send_key", "role": handle.role, "key": key})
        return {"ok": True, "sent": True, "dry_run": True}

    def read_tail(self, handle: PaneHandle, lines: int = 40) -> str:  # TRAIN-MODULE: dry-run tail read — see /train + docs/archive/CREW_TRAIN_PLAN.md
        return ""

    def close(self, handle: PaneHandle) -> dict:  # TRAIN-MODULE: dry-run close record — see /train + docs/archive/CREW_TRAIN_PLAN.md
        self.records.append({"kind": "close", "role": handle.role})
        return {"ok": True, "closed": True, "dry_run": True}

    def launch_sequence(self) -> list:
        """Render the recorded departure as per-role preview lines (board-preview shape).

        For each spawned role: ``<role> · <runtime>`` + each ``setup`` send + terminal
        ``brief`` — the exact ``static/train.js`` launch-sequence string."""
        by_role: dict = {}
        order: list = []
        for rec in self.records:
            role = rec["role"]
            if rec["kind"] == "spawn":
                by_role[role] = {"runtime": rec["runtime"], "setup": []}
                order.append(role)
            elif rec["kind"] == "send" and rec.get("send_kind") == "setup":
                by_role.setdefault(role, {"runtime": "?", "setup": []})["setup"].append(rec["text"])
        out = []
        for role in order:
            r = by_role[role]
            out.append(" → ".join([f"{role} · {r['runtime']}", *r["setup"], "brief"]))
        return out


class LiveTransport:
    """Drives REAL ptyd panes via the SAME surface crews use (no crew import).

    ``spawn`` uses ``actions.spawn_crew_agent`` (the autonomous auto-accept argv + env
    bootstrap) for a card runtime, or a direct ``ptyd_client.spawn(['/bin/bash','-l'])`` for
    the ``bash`` TEST session; ``send`` uses the copied Ink-safe recipe; ``read_tail`` renders
    via ``holo_terminal.capture``; ``close`` force-DELETEs the session."""

    def __init__(self) -> None:
        #: session id -> the pop-up the boot gate refused to touch (see :meth:`wait_ready`)
        self.blocked: dict = {}
        #: session id -> the whole screen it was refused on
        self.blocked_screen: dict = {}
        #: session id -> ``{"answered": [ids], "screen": str}`` for pop-ups answered during boot/setup/brief
        self._boot_answered: dict = {}
        #: session id -> ``{"answered": [ids], "screen": str}`` for pop-ups answered in the last clear_popups
        self._send_answered: dict = {}
        #: session id -> the screen the send gate last read (a delivery's echo must be NEW on it)
        self._gate_screen: dict = {}

    def _record_answered(self, session_id: str, res, *, bucket: Optional[dict] = None) -> None:
        ids = list(getattr(res, "answered", None) or ())
        if not ids:
            return
        store = self._boot_answered if bucket is None else bucket
        cur = store.get(session_id) or {"answered": [], "screen": "", "pre_screen": ""}
        cur["answered"].extend(ids)
        cur["screen"] = str(getattr(res, "screen", "") or "")
        pre = str(getattr(res, "pre_screen", "") or "")
        if popups.weekly_limit_notice(pre) or (pre and not cur.get("pre_screen")):
            cur["pre_screen"] = pre
        store[session_id] = cur

    def pop_answered(self, session_id: str) -> Optional[dict]:
        """Pop and return pop-ups answered during boot/setup/brief on ``session_id`` (or ``None``)."""
        return self._boot_answered.pop(session_id, None)

    def spawn(self, *, role: str, runtime: str, cwd: str,
              extra_args: Optional[list] = None) -> Optional[PaneHandle]:  # TRAIN-MODULE: live ptyd spawn — see /train + docs/archive/CREW_TRAIN_PLAN.md
        """Spawn one pane. ``extra_args`` appends PANE-LOCAL CLI flags (the pre-flight's
        ``-c check_for_update_on_startup=true``); role panes never pass any."""
        rt = str(runtime or "").strip().lower()
        if rt in _SHELL_RUNTIMES:
            # The bash TEST session — a plain shell, never an LLM (used by the ptyd round-trip test).
            try:
                info = ptyd_client.spawn(["/bin/bash", "-l", *(str(a) for a in extra_args or [])],
                                         str(cwd), label="bash",
                                         cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS)
            except ptyd_client.PtydUnavailable as exc:
                return None
            sid = info.get("id", "")
        else:
            # the exact surface crews spawn through — with the machine-driven panes' input-state
            # switch (claude: no prompt suggestions in its box; see config.AUTOMATED_PANE_ENV)
            res = actions.spawn_crew_agent(rt, str(cwd), extra_args=extra_args,
                                           extra_env=config.automated_pane_env(rt) or None)
            if not res.get("ok"):
                return None
            sid = res.get("pane_id", "")
        if not sid:
            return None
        return PaneHandle(role=role, runtime=rt, session_id=sid, cwd=str(cwd))

    def wait_ready(self, handle: PaneHandle, *, timeout: float = _BOOT_READY_MAX_S) -> bool:  # TRAIN-MODULE: live boot gate — see /train + docs/archive/CREW_TRAIN_PLAN.md
        """Block until the freshly-spawned CLI has SETTLED at its input prompt (T4a.3).

        Live lesson (run 2026-07-06_0003): the FIRST setup line (`/model opus`) typed into a
        still-booting claude pane vanished — the SU silently ran the account default model.
        A pane is ready when PaneState reports IDLE held ≥ ``_BOOT_READY_SETTLE_S``. Bounded:
        on timeout we proceed (echo-verified sends catch residual swallows) — UNLESS A POP-UP IS
        SHOWING (below).

        THE POP-UP HOLE, CLOSED (run 2026-11-12_0001). A screen that shows a pop-up is NOT ready,
        whatever PaneState says: claude 2.1.322's "Try the new fullscreen renderer?" upsell reads
        ASKING (its ``❯ 1.`` row), so IDLE never came, the 45 s ran out, the caller proceeded
        anyway and typed ``/model opus`` + Enter into the modal. Now every settled read is checked
        against the pop-up catalogue: a known pop-up is answered (by text, cursor verified) and the
        wait goes on; an UNKNOWN one gets no key, is recorded on :attr:`blocked` with its screen,
        and this returns False — :func:`spawn_and_brief_role` then refuses to type anything."""
        sid = handle.session_id
        self.blocked.pop(sid, None)
        # CLIs boot into a trust-this-folder menu that reads as IDLE — confirm it FIRST for EVERY
        # runtime, else the setup/brief get typed into the menu (antigravity: runs 2026-07-07_0004/5;
        # codex: run 2026-07-11_0002 — its NUMBERED menu ate the bootstrap's digits and QUIT).
        # Since 2026-11-12 the same call answers EVERY catalogued pop-up (trust, upsells, …).
        _LAST_TRUST_ANSWERED.pop(sid, None)
        _confirm_trust(sid, runtime=handle.runtime)
        self._record_answered(sid, _LAST_TRUST_ANSWERED.pop(sid, None))
        ps = holo_terminal.PaneState()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                state = ps.update(sid, time.time())
            except Exception:  # noqa: BLE001 — a capture hiccup must not kill the departure
                state = "PROCESSING"
            look = state == "ASKING"            # a static modal reads ASKING: look at it now
            if state == "IDLE":
                since = ps.state_since(sid)
                look = since is not None and (time.time() - since) >= _BOOT_READY_SETTLE_S
            if look:
                view = _gate_view(sid, self.read_tail(handle, lines=_POPUP_READ_LINES),
                                  handle.runtime, by="the boot gate")
                if not view.showing and state == "IDLE":
                    return True
                if view.showing:
                    res = _answer_popups(sid, runtime=handle.runtime, ready=lambda _s: True)
                    self._record_answered(sid, res)
                    if res.blocked is not None:
                        self.blocked[sid] = res.blocked
                        self.blocked_screen[sid] = res.screen
                        return False          # NOT ready: a pop-up we may not touch holds the pane
                    continue
            time.sleep(0.5)
        last = self.read_tail(handle, lines=_POPUP_READ_LINES)
        view = _gate_view(sid, last, handle.runtime, by="the boot gate")
        if view.showing:
            self.blocked[sid] = view          # the timeout is NOT "proceed anyway" over a pop-up
            self.blocked_screen[sid] = last
        return False

    def popup_blocked(self, handle: PaneHandle) -> Optional["popups.View"]:  # TRAIN-MODULE: boot-gate pop-up verdict
        """The pop-up :meth:`wait_ready` refused to touch on this pane (``None`` = none)."""
        return self.blocked.get(handle.session_id)

    def clear_popups(self, handle: PaneHandle) -> Optional["popups.View"]:  # TRAIN-MODULE: send-gate pop-up check
        """THE SEND GATE: read the pane; answer any catalogued pop-up on it (by text, cursor
        verified); return the pop-up that BLOCKS a send (unknown, or a kind not answered on a role
        pane — the codex update menu, an open picker), else ``None``. Nothing is typed into a
        blocking pop-up — not here, and not by the send that asked."""
        self._send_answered.pop(handle.session_id, None)
        screen = self.read_tail(handle, lines=_POPUP_READ_LINES)
        self._gate_screen[handle.session_id] = screen     # the "before" a delivery is judged by
        if not _gate_view(handle.session_id, screen, handle.runtime).showing:
            return None                       # the common case: one read, no wait
        res = _answer_popups(handle.session_id, runtime=handle.runtime, ready=lambda _s: True,
                             first_screen=screen)
        self._gate_screen[handle.session_id] = res.screen or screen
        self._record_answered(handle.session_id, res, bucket=self._send_answered)
        if res.blocked is not None:
            return res.blocked
        if not res.ok:                        # still not clear after every try — never guess
            view = _gate_view(handle.session_id, res.screen, handle.runtime)
            return view if view.showing else None
        return None

    def send(self, handle: PaneHandle, text: str, *, kind: str = "brief",
             effort: Optional[str] = None) -> dict:  # TRAIN-MODULE: live pane send — see /train + docs/archive/CREW_TRAIN_PLAN.md
        # THE POP-UP GUARD (2026-11-12): before ANY line goes in — setup, briefing, turn prompt,
        # nudge, stop line — read the screen. A catalogued pop-up is answered first; any other
        # pop-up REFUSES the send, quoting the screen. No text and no Enter reach a pop-up.
        blocking = self.clear_popups(handle)
        answered = self._send_answered.pop(handle.session_id, None)
        if answered and kind in ("setup", "brief"):
            cur = self._boot_answered.get(handle.session_id) or {
                "answered": [], "screen": "", "pre_screen": "",
            }
            cur["answered"].extend(answered["answered"])
            cur["screen"] = answered.get("screen") or ""
            pre = answered.get("pre_screen") or ""
            if popups.weekly_limit_notice(pre) or (pre and not cur.get("pre_screen")):
                cur["pre_screen"] = pre
            self._boot_answered[handle.session_id] = cur

        def _with_answered(res: dict) -> dict:
            if answered and answered.get("answered") and isinstance(res, dict):
                return {**res, "popups_answered": list(answered["answered"]),
                        "popup_screen": answered.get("screen") or "",
                        "popup_pre_screen": answered.get("pre_screen") or ""}
            return res

        if blocking is not None:
            return _with_answered(popup_refusal(blocking, handle, kind,
                                                self._gate_screen.pop(handle.session_id, "")))
        # Antigravity's `/model`: set by the model's ID from agy's own suggestion rows, with the
        # card's effort in the same step (owner, 2026-11-29) — never by walking its menu.
        if (kind == "setup" and handle.runtime == "antigravity"
                and text.strip().lower().startswith("/model")):
            model = text.strip()[len("/model"):].strip()
            res = _agy_select_model(handle.session_id, model, effort)
            return _with_answered(self._picker_delivered(handle, text, {"ok": bool(res.get("ok")), "sent": bool(res.get("ok")), **res}))
        # Antigravity's `/effort <level>` echoes as a bare `> /effort`: check it by agy's own answer.
        if (kind == "setup" and handle.runtime == "antigravity"
                and text.strip().lower().startswith("/effort")):
            res = _agy_set_effort(handle.session_id, text.strip()[len("/effort"):].strip())
            return _with_answered(self._picker_delivered(handle, text, {"sent": bool(res.get("ok")), **res}))
        # Codex's `/model` is a COMBINED model+effort picker (no inline arg, no `/effort` command);
        # route it through the two-stage navigator, carrying the sealed effort alongside the model.
        if (kind == "setup" and handle.runtime == "codex"
                and text.strip().lower().startswith("/model")):
            model = text.strip()[len("/model"):].strip()
            res = _codex_select_model(handle.session_id, model, effort)
            return _with_answered(self._picker_delivered(handle, text, {"ok": bool(res.get("ok")), "sent": bool(res.get("ok")), **res}))
        # Kimi Code's model + Thinking effort are TWO arrow-key /model picker sessions (model ↑↓,
        # then effort ←→) — no inline arg, no /effort command. Route through the kimi navigator,
        # carrying the sealed effort alongside the model.
        if (kind == "setup" and handle.runtime == "kimi"
                and text.strip().lower().startswith("/model")):
            model = text.strip()[len("/model"):].strip()
            res = _kimi_apply(handle.session_id, model or None, effort)
            return _with_answered(self._picker_delivered(handle, text, {"ok": bool(res.get("ok")), "sent": bool(res.get("ok")), **res}))
        before = self._gate_screen.pop(handle.session_id, None)
        r = _send_line(handle.session_id, text, runtime=handle.runtime)
        # WAS IT DELIVERED? (card 2026-11-28) — checked FIRST, before anything else is done about
        # the line: a line not shown to be taken is reported NOT DELIVERED and stops the step. No
        # second Enter, no retype (audit rework #1). A line whose Enter the GATE refused carries
        # `finish` in its delivery: the hold finishes it by itself (card send-gate-finish-the-
        # train-s-own-send), one Enter through the shared actions.finish_own_send.
        r = self._delivered(handle, text, kind, r, before)
        if kind != "setup" or not r.get("ok") or undelivered(r) is not None:
            return _with_answered(r)
        # T4a.3: a SETUP line, delivered, is let SETTLE (a slash command makes the CLI busy) and
        # its echo is read once more for the record (``verified``). The old resend on a missing echo
        # is gone: the delivery check above already proved the CLI took the line, and a resend
        # typed it twice (the double /model of 2026-07-07). The echo test reads the WHOLE screen
        # (_ECHO_SCREEN_LINES): claude's fullscreen echo sits at the top of the grid (2026-11-03).
        self.wait_ready(handle)
        return _with_answered({**r, "verified": self._echo_landed(handle, text)})

    def _delivered(self, handle: PaneHandle, text: str, kind: str, r: dict,
                   before: Optional[str] = None) -> dict:  # TRAIN-MODULE: was it delivered? (card 2026-11-28)
        """``r`` with the delivery verdict of the line it SENT (``r["sent"]`` — what the real send
        recipe answers once its Enter went through the funnel). A send that sent nothing, or a
        result that does not say it sent, is left as it is."""
        if isinstance(r, dict) and r.get("typed") and not r.get("ok"):
            # the text reached the box and its Enter (or a later chunk) did not go in: a delivery
            # failure, REPORTED as one (audit rework #2) — the refusal itself still holds the run
            why = str(r.get("error") or "the Enter did not go in").split(" — the pane shows:")[0]
            if r.get("partial"):
                # PART of the line is in the box (audit rework #8): its own state and words
                state, said = "partial", (
                    f"part of the line was typed, then the rest was "
                    f"{'refused' if r.get('popup') else 'not written'} ({why})")
            elif r.get("stalled"):
                state, said = "still", f"text still in the box — its Enter was refused ({why})"
            else:
                state, said = "unknown", f"its Enter did not go in ({why})"
            try:
                rep_ = actions.report_delivery(
                    handle.session_id, text, state=state, why=said,
                    kind=_DELIVERY_KIND.get(kind, kind), runtime=handle.runtime,
                    screen=str(r.get("screen_text") or "") or None)
            except Exception:  # noqa: BLE001 — a report is never worth the refusal it describes
                return r
            fin = finishable(r) if state == "still" else None
            if fin is not None and not _is_picker_step(handle.runtime, text, kind):
                # the gate could not finish the train's OWN send: the hold finishes it by itself
                # (one Enter, on a box holding only this text, no pop-up — card send-gate-finish-
                # the-train-s-own-send). A picker step is never finished this way: its Enter opens
                # a picker the navigator must drive.
                rep_ = {**rep_, "finish": {**fin, "text": " ".join(str(text).split()),
                                           "kind": _DELIVERY_KIND.get(kind, kind),
                                           "runtime": handle.runtime}}
            return {**r, "delivery": rep_}
        if not (isinstance(r, dict) and r.get("ok") and r.get("sent")):
            return r
        rep = _delivery(handle.session_id, text, handle.runtime, kind, before, r.get("landed"))
        if (not rep.get("delivered") and rep.get("state") == "still"
                and popups.live_input_box(str(rep.get("screen") or ""), handle.runtime)
                is not None):
            # "message from engine and enter" (owner, 2026-11-28): the train's OWN line is shown
            # still in THE live (framed) box after the gate's reads — ONE more Enter, through the
            # funnel (the pop-up guard still decides it), then the same gate once more. Still
            # there: NOT DELIVERED, the hold. Never a retype, never a third Enter. A screen with
            # no FRAMED box (opencode, qwen, kimi) cannot prove the text is the train's: no Enter.
            again = actions.send_to_pane_by_id(handle.session_id, key="enter")
            if isinstance(again, dict) and again.get("ok"):
                time.sleep(_POST_ENTER_SETTLE)
                rep = {**_delivery(handle.session_id, text, handle.runtime, kind, before, True),
                       "enter_again": True}
        return {**r, "delivery": rep}

    def _picker_delivered(self, handle: PaneHandle, text: str, res: dict) -> dict:  # TRAIN-MODULE: a picker setup step's delivery report
        """A picker setup step (agy / codex / kimi navigators) says its outcome in the delivery
        vocabulary too (audit rework #1). Its own checks decide: confirmed on screen → DELIVERED;
        its command left in the box or its picker left open (a STALL, which holds the run as
        before) → NOT DELIVERED; its command left the box but the effect was not confirmed →
        DELIVERED, said with that reason (the setup failure itself is reported as before);
        refused before anything was typed → no line (the funnel logged the refusal)."""
        if not isinstance(res, dict) or (not res.get("ok") and not res.get("sent")
                                         and not res.get("stalled")):
            return res
        err = str(res.get("error") or "")
        if res.get("ok"):
            state, why = "delivered", "the setup step was confirmed on screen"
        elif res.get("partial"):
            # only PART of the command went in (audit rework #9): clear it, never Enter it
            state, why = "partial", (
                f"part of the line was typed, then the rest was "
                f"{'refused' if res.get('refused') else 'not written'} "
                f"({res.get('why') or err or 'the write failed'})")
        elif res.get("clear_only"):
            # its own line is typed, but the CLI lit something else under it (agy /model): the
            # box must be CLEARED — an Enter would run the CLI's own pick (audit 2026-11-29)
            state, why = "clear", err or "the line must be cleared, never entered"
        elif "still in the pane's input box" in err or "is in the input box" in err:
            state, why = "still", "text still in the box"        # its own command, never taken
        elif res.get("accepted") is False and res.get("unverified"):
            state, why = "unread", f"screen read failed: {err or 'right after the command'}"
        elif res.get("accepted") is False:
            # typed and entered, but what it opens (or does) never showed: bytes written is not
            # acceptance (audit rework #3)
            state, why = "unknown", (f"no sign the command was taken — "
                                     f"{err or 'nothing it opens ever showed'}")
        else:
            # the command was TAKEN (its picker opened, or it left the box) — what stalled or
            # failed after that is the step's own report (a stall still holds the run)
            state, why = "delivered", (f"the command was taken; the step then reported: "
                                       f"{err or 'nothing confirmed'}")
        # the WHOLE screen of the pane it is about, by its own id (audit rework #9: a setup pane is
        # not yet any seat's) — saved, redacted, beside the NOT DELIVERED and its hold
        screen = None if state == "delivered" else _screen(handle.session_id)
        try:
            rep = actions.report_delivery(handle.session_id, text, state=state, why=why,
                                          kind="setup", runtime=handle.runtime, screen=screen)
        except Exception:  # noqa: BLE001 — a report is never worth a failed setup step
            return res
        return {**res, "delivery": rep}

    def screen_of(self, session_id: str) -> str:  # TRAIN-MODULE: a pane's screen by its id
        """The whole visible screen of the pane ``session_id`` (``""`` when unreadable) — for a
        hold about a pane that is no seat's yet (a setup pane, audit rework #9)."""
        return _screen(session_id) or ""

    def send_key(self, handle: PaneHandle, key: str) -> dict:  # TRAIN-MODULE: live pane keystroke — see /train + docs/archive/CREW_TRAIN_PLAN.md
        """Send one control keystroke (e.g. ``escape``) into a pane by session id.

        Used by ⏹ STOP to ESC-interrupt whatever the pane is generating before typing the
        halt line. ``actions.send_to_pane_by_id`` refuses any key outside its fixed allowlist —
        and, since 2026-11-12, any key its pop-up guard says could wrongly answer a pop-up. A
        single digit is a bracket menu's answer (:mod:`common.popups`) and goes as text."""
        try:
            if len(key) == 1 and key.isdigit():
                return actions.send_to_pane_by_id(handle.session_id, text=key)
            return actions.send_to_pane_by_id(handle.session_id, key=key)
        except Exception as exc:  # noqa: BLE001 — a keystroke hiccup must not abort the STOP
            return {"ok": False, "error": str(exc)}

    def _echo_landed(self, handle: PaneHandle, text: str, *, tries: int = 4) -> bool:  # TRAIN-MODULE: setup echo check — see /train + docs/archive/CREW_TRAIN_PLAN.md
        """True iff ``text`` (whitespace-flattened) appears in the pane's rendered tail.

        ⚠ KNOWN DEFECT — THIS PROVES THE TEXT IS ON SCREEN, NOT THAT IT RAN. Recorded here rather than
        fixed, deliberately and with a scope ruling (crew 2026-07-11_0002, lead); a known defect
        written down is a debt, one that lives only in a crew log is a trap.

        THE EVIDENCE (tester, live 2026-07-11). Qwen's ``/model`` setup line can sit UNEXECUTED in the
        input box: typing ``/model`` opens qwen's slash-command AUTOCOMPLETE popup, and the popup EATS
        the submitting Enter — so the line is typed, rendered in the input box, and never run. This
        check then finds the text in the rendered tail (a line parked in the input box IS on screen),
        reports ``verified: True``, and the departure declares success. A second Enter executes it, and
        qwen then prints ``Model: <id>`` and carries it in the status bar — i.e. an EXECUTED line looks
        different from a QUEUED one, and we are not looking at the difference.

        SO: A MODEL A CARD SELECTS CAN BE SILENTLY DROPPED WHILE THE DEPARTURE REPORTS SUCCESS. It is
        not qwen-specific in principle — any CLI with an autocomplete popup on ``/`` can do this — and
        it PRE-DATES the calibration work (both this check and the templated setup line are older).

        THE FIX DIRECTION, when someone takes the bite: verify a setup line by its EFFECT, not by its
        ECHO — the CLI's own confirmation that the switch happened (qwen's ``Model: <id>`` line and
        status bar; claude/codex already have confirmations the picker navigators read). That is a
        per-agent contract, across every agent, which is why it is its own bite and not a patch here.
        """
        want = "".join(text.split())
        if not want:
            return True
        for _ in range(tries):
            got = "".join(self.read_tail(handle, lines=_ECHO_SCREEN_LINES).split())
            if want in got:
                return True
            time.sleep(0.5)
        return False

    def read_tail(self, handle: PaneHandle, lines: Optional[int] = 40) -> str:  # TRAIN-MODULE: live pane tail read — see /train + docs/archive/CREW_TRAIN_PLAN.md
        """The pane's rendered screen, its last ``lines`` rows — ``None`` for the whole screen."""
        try:
            return holo_terminal.capture(handle.session_id, lines=lines)
        except Exception:  # noqa: BLE001
            return ""

    def close(self, handle: PaneHandle) -> dict:  # TRAIN-MODULE: live pane force-DELETE — see /train + docs/archive/CREW_TRAIN_PLAN.md
        try:
            r = ptyd_client.kill(handle.session_id, force=True)   # DELETE /sessions/<id>?force=1
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        if r.get("ok"):
            actions.note_owner_closed_pane(handle.session_id)   # or it reads as CRASHED on /closed
        return r


# ------------------------------------------------------------------------ the departure
def _run_get(run, key: str, default: str = "") -> str:
    """Read a field from the run context (a run.json mapping OR an object)."""
    if isinstance(run, Mapping):
        return run.get(key, default)
    return getattr(run, key, default)


def _stub_briefing(role: str, card: Mapping, run_id: str, workspace: str, branch: str) -> str:
    """A placeholder role briefing — the SEAM ships here; real content is T2c's.

    Carries the three things every crew briefing carries (WHO you are · WHAT job · WHERE) so
    the departure transcript is shaped right; T2c replaces this with the SU-verbatim template
    + per-role briefings."""
    job = (card.get("title") or card.get("slug") or "the card").strip()
    where = f"worktree {workspace}" + (f" (branch {branch})" if branch else "")
    return (f"You are the {ROLE_TITLE.get(role, role)} ({ROLE_TOKEN.get(role, role.lower())}) "
            f"on coding session {run_id}. Job: {job}. Work in the {where}. "
            f"[T2c: full briefing content pending — this is the transport-seam stub.]")


def spawn_and_brief_role(role: str, card: Mapping, run, transport, *, cfg: Optional[dict] = None,
                         briefing_for=None, handle: Optional[PaneHandle] = None,
                         after_setup: Optional[Callable] = None,
                         resume_after: Optional[int] = None) -> Optional[PaneHandle]:  # TRAIN-MODULE: spawn → boot gate → setup → brief — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Spawn a single role pane, run setup lines, and send the briefing.

    THE POP-UP GUARD (2026-11-12): raises :class:`PopupRefused` — and types nothing more — when the
    pane shows a pop-up the catalogue does not let it answer: at the boot gate (``wait_ready``
    recorded one), on a setup line, or on the briefing (both refused by the transport's send gate).
    ``handle``: an ALREADY-SPAWNED pane of this role (a run resuming after the operator answered a
    pop-up on it by hand) — it is re-gated and briefed, never spawned twice. ``after_setup(handle)``
    runs between the setup lines and the briefing (the settings-drift check).

    WAS IT DELIVERED? (card 2026-11-28) A setup step or the briefing the CLI did not take raises
    :class:`SetupNotDelivered` / :class:`NotDelivered` (the delivery HOLD) — checked before the
    plain stall or refusal, since its text DID reach the pane. ``resume_after``: the index of a
    setup step a ruling resolved — the steps up to and including it are not run again (nothing is
    retyped); the rest, and the briefing, are. Every refusal raised after the boot gate carries
    ``setup_done`` — the index of the last setup step the CLI TOOK — so the caller's checkpoint
    moves with the progress and a later stop on this pane (a pop-up at the briefing) never types an
    accepted step again (audit rework #4)."""
    cfg = cfg if isinstance(cfg, dict) else train_store.read_agent_config()
    loadout = card.get("loadout") or {}
    run_id = _run_get(run, "run_id", "")
    workspace = _run_get(run, "workspace", "")
    branch = _run_get(run, "branch", "")
    
    entry = loadout.get(role) or {}
    runtime = entry.get("agent") or ""
    if handle is None:
        handle = transport.spawn(role=role, runtime=runtime, cwd=workspace)
        if handle is None:
            return None
    bind_pane(handle, role, run_id, system="boot")     # the pop-up log: the boot gate's events
    transport.wait_ready(handle)             # T4a.3: never type into a booting pane
    blocked_by = getattr(transport, "popup_blocked", None)
    view = blocked_by(handle) if blocked_by is not None else None
    if view is not None:                     # a timeout is NOT "proceed anyway" over a pop-up
        shot = str((getattr(transport, "blocked_screen", None) or {}).get(handle.session_id) or "")
        raise PopupRefused(role, handle, view, "the boot gate", screen=shot)
    bind_pane(handle, role, run_id, system="train")

    def _refused(res, stage):
        lost = undelivered(res)              # WAS IT DELIVERED? typed, not taken: the HOLD
        if lost is not None:
            raise NotDelivered(role, handle, stage, kind="brief", delivery=lost)
        if isinstance(res, Mapping) and res.get("popup"):
            raise PopupRefused(role, handle, res.get("popup_view") or _view_of(res), stage,
                               screen=str(res.get("screen_text") or ""),
                               reason=str(res.get("error") or ""))
        if isinstance(res, Mapping) and not res.get("ok", True):
            # an ordinary I/O failure is never "briefed" (audit rework #8); one that typed part
            # of the line carried a delivery verdict above — this one typed nothing
            raise SendFailed(role, handle, stage, error=str(res.get("error") or ""))

    def _setup_sent(res, line: str, effort: Optional[str] = None, *, index: int = 0) -> None:
        step = line + (f" · {effort}" if effort else "")
        # A setup step whose text reached the pane and was NOT DELIVERED: the delivery hold, and
        # resumable after it (audit rework #2).
        lost = undelivered(res)
        if lost is not None:
            raise SetupNotDelivered(role, handle, f"setup ({step})", step=step, step_index=index,
                                    delivery=lost, view=res.get("popup_view") if isinstance(
                                        res.get("popup_view"), popups.View) else None)
        # A setup step that BEGAN and could not finish (its own picker left open) is a STALL —
        # named as one, never as a pop-up "nothing was typed into" (card
        # "codex-model-step-blocked-by-pop-up-guard"). Then the plain pop-up refusal.
        if isinstance(res, Mapping) and res.get("stalled"):
            step = line + (f" · {effort}" if effort else "")
            raise SetupStalled(role, handle, res.get("popup_view") or _view_of(res),
                               f"setup ({step})", step=step,
                               reason=str(res.get("error") or "the step could not finish"),
                               unverified=bool(res.get("unverified")),
                               screen=str(res.get("screen_text") or ""))
        if isinstance(res, Mapping) and res.get("popup"):
            raise PopupRefused(role, handle, res.get("popup_view") or _view_of(res),
                               f"setup ({line})", screen=str(res.get("screen_text") or ""),
                               reason=str(res.get("error") or ""))

    progress = {"done": resume_after}

    def _taken(index: int) -> None:
        progress["done"] = index

    def _record_setup_failure(res, *, is_model, line=""):
        # a setup step that never landed — antigravity/codex /model picker finding NO row matching
        # the sealed model, or codex's effort stage lacking the requested level. Surface it on the
        # Crew Train page (the departure calibration slot). A codex effort-stage miss is not a model
        # miss, so it is a plain setup_failed (the model was reached; the effort was not).
        # A confirm-stage miss (picked, but the pane never showed the change) is no calibration
        # problem at all — a recalibration cannot fix it — so it never opens the "needs
        # calibration" window: it is said in the run's log, where the gates read it.
        # A picker that never OPENED (stage "open": the command was refused or did not take) is no
        # calibration problem either — said in the run's log, with the reason, never as "no match".
        if res.get("stage") in ("confirm", "open"):
            said = (f"{role} setup: {runtime} {line} was picked, but the pane never confirmed the "
                    f"change — check the {role} pane's status line" if res.get("stage") == "confirm"
                    else f"{role} setup: {runtime} {line} did not run — "
                         f"{res.get('error') or 'its picker never opened'} — the {role} pane keeps "
                         f"its CLI's own model and effort")
            try:
                _runs.append_log(run_id, "conveyor", "system", said)
            except Exception:  # noqa: BLE001 — a log line is never worth a failed departure
                pass
            return
        model_miss = is_model and res.get("stage") != "effort"
        panel_error.record(
            kind="model_no_match" if model_miss else "setup_failed",
            detail=(res.get("error") or f"setup step failed: {line}")
            + (" — no match, needs calibration" if model_miss else ""),
            role=role, runtime=runtime,
            model=(entry.get("model") or ""), run_id=run_id, lane=_run_get(run, "lane", 1))

    try:
        if runtime == "codex":
            # Codex's model+effort are ONE combined picker (no `/effort` command, no working inline
            # `/model <slug>`), so it can't ride the line-per-step ``resolve_setup_lines`` path — a
            # 'default model but chosen effort' loadout has NO `/model` line yet still needs the picker.
            # Drive it from the plan instead, which stays honest for auto/current model + a real effort.
            plan = codex_picker_plan(entry)
            if plan is not None and resume_after is None:
                line = "/model" + (f" {plan['model']}" if plan["model"] else "")
                res = transport.send(handle, line, kind="setup", effort=plan["effort"])
                _setup_sent(res, line, plan["effort"])
                if not res.get("ok"):
                    _record_setup_failure(res, is_model=True, line=line)
                _taken(0)
        elif runtime == "kimi":
            # Kimi's model + Thinking effort ride TWO /model picker sessions (arrow-driven, no inline
            # arg); the transport's kimi navigator runs both from this one setup send + the effort param.
            plan = kimi_picker_plan(entry)
            if plan is not None and resume_after is None:
                line = "/model" + (f" {plan['model']}" if plan["model"] else "")
                res = transport.send(handle, line, kind="setup", effort=plan["effort"])
                _setup_sent(res, line, plan["effort"])
                if not res.get("ok"):
                    _record_setup_failure(res, is_model=res.get("stage") != "effort", line=line)
                _taken(0)
        else:
            for i, line in enumerate(resolve_setup_lines(entry, cfg)):
                if resume_after is not None and i <= resume_after:
                    continue                     # resolved by the operator's ruling: never retyped
                # antigravity's `/model` row names the card's effort too (owner, 2026-11-29:
                # `/model <model> (<Effort>)` + Enter, then `/effort` on its own)
                eff = (entry or {}).get("effort") if (
                    runtime == "antigravity" and line.strip().lower().startswith("/model")) else None
                res = (transport.send(handle, line, kind="setup", effort=eff)
                       if eff not in (None, "", _AUTO) else transport.send(handle, line, kind="setup"))
                _setup_sent(res, line, index=i)
                if not res.get("ok"):
                    _record_setup_failure(res, is_model=line.strip().lower().startswith("/model"),
                                          line=line)
                _taken(i)
        if after_setup is not None:
            after_setup(handle)
        brief = (briefing_for(role, card, run) if briefing_for
                 else _stub_briefing(role, card, run_id, workspace, branch))
        _refused(transport.send(handle, brief, kind="brief"), "the briefing")
        return handle
    except PopupRefused as exc:
        if getattr(exc, "setup_done", None) is None:
            exc.setup_done = progress["done"]        # the checkpoint the caller keeps
        raise


def bind_pane(handle: Optional[PaneHandle], seat: str, run_id: str, *,
              system: str = "train") -> None:
    """Tell the pop-up log who drives ``handle``'s pane: the train (or its boot gate), this run,
    this seat — with the run's own ``popups.jsonl`` and one short line in the run's log."""
    if handle is None or not getattr(handle, "session_id", ""):
        return
    try:
        rd = _runs.run_dir(run_id) if run_id else None
    except Exception:  # noqa: BLE001 — no run folder: the daily file still gets the line
        rd = None
    rt = str(getattr(handle, "runtime", "") or "")
    popup_log.bind(handle.session_id, system=system, run_id=run_id, role=seat,
                   cli=rt, cli_version=_cli_version(rt),
                   run_dir=rd if rd is not None and rd.is_dir() else None,
                   run_log=(lambda text: _runs.append_log(run_id, "conveyor", "system", text))
                   if run_id and rd is not None and rd.is_dir() else None)


def _cli_version(runtime: str) -> str:
    """The CLI's version as the calibration last recorded it (``""`` when unknown) — read only."""
    try:
        cfg = train_store.read_agent_config()
        rec = ((cfg or {}).get("agents") or {}).get(runtime) or {}
        return str(rec.get("version") or rec.get("cli_version") or "")
    except Exception:  # noqa: BLE001
        return ""


def _view_of(res: Mapping):
    """A :class:`common.popups.View` rebuilt from a refusal's ``popup`` record (a transport that
    returns plain data only)."""
    rec = res.get("popup") or {}
    return popups.View(state=rec.get("state") or "unknown", entry=popups.entry(rec.get("id") or ""),
                       rows=list(rec.get("rows") or []), cursor=rec.get("cursor"),
                       target=rec.get("target"), excerpt=rec.get("screen") or "",
                       draft=rec.get("draft") or "", own_text=rec.get("own_text") or "")


def depart_panes(card: Mapping, run, transport, *, cfg: Optional[dict] = None,
                 briefing_for=None, roles: Optional[list] = None) -> list:  # TRAIN-MODULE: 3-role departure orchestration — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Depart targeted role panes through ``transport``.
    
    If ``roles`` is omitted, defaults to all roles (SU -> CO -> AU order is preserved).
    """
    roles = roles if roles is not None else ROLE_KEYS
    handles: list = []
    panel_error.clear(_run_get(run, "lane", 1))  # fresh departure on this lane — re-evaluate
                                                 # its calibration (other lanes' slots untouched)
    for role in ROLE_KEYS:                       # SU, CO, AU — always this order
        if role not in roles:
            continue
        handle = spawn_and_brief_role(role, card, run, transport, cfg=cfg, briefing_for=briefing_for)
        handles.append(handle)
    return handles


# --------------------------------------------------------------- T4-STOP: operator halt
#: The line ⏹ STOP types into every pane of a halted run (after an ESC interrupt).
STOP_MESSAGE = "⏹ STOP — the operator halted this run. Stop working now and hold."
#: The line a CODER SWITCH types into coder 1's pane (after the same ESC): coder 2 has the run.
CODER_SWITCH_MESSAGE = ("⏹ CODER SWITCH — coder 2 takes over this run. Stop working now and "
                        "hold; do not log anything more.")


def seat_model_label(card: Optional[Mapping], role: str) -> str:
    """The loadout model (and non-auto effort) configured for ``role``, for run-log lines."""
    c = card or {}
    loadout = c.get("loadout") or c.get("roles") or {}
    spec = loadout.get(role) if isinstance(loadout, Mapping) else None
    if not isinstance(spec, Mapping):
        spec = {}
    model = str(spec.get("model") or "").strip() or "auto"
    effort = str(spec.get("effort") or "").strip()
    if effort and effort.lower() != "auto":
        return f"{model} {effort}"
    return model


def rate_limit_popup_log_line(role: str, card: Optional[Mapping], answered, screen: str = "",
                              fallback_screen: str = "",
                              pre_screen: str = "") -> str:
    """The run-log line when ``codex-rate-limit-model-switch`` was answered on ``role``'s pane
    (empty string if that entry was not in ``answered``). Quotes codex's weekly-limit notice
    (read only): prefers a fresh post-answer notice on ``screen`` (or ``fallback_screen``),
    falling back to a verified pre-answer capture ``pre_screen`` if the redraw cleared it."""
    if "codex-rate-limit-model-switch" not in (answered or ()):
        return ""
    notice = (popups.weekly_limit_notice(screen)
              or popups.weekly_limit_notice(fallback_screen)
              or popups.weekly_limit_notice(pre_screen))
    model = seat_model_label(card, role)
    tail = f" — {notice}" if notice else ""
    return (f"codex warned of approaching rate limits on the {role} pane; "
            f"kept the current model ({model}){tail}")


def stop_run_panes(panes_map: Mapping[str, str], transport, *,
                   message: str = STOP_MESSAGE,
                   audit: Optional[Callable[[str], None]] = None,
                   roles: Optional[tuple] = None,
                   card: Optional[Mapping] = None) -> list:  # TRAIN-MODULE: operator STOP pane halt (ESC + halt line) — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """ESC-interrupt then type the operator STOP line into each of a run's panes.

    ``panes_map`` is the run.json ``{role: session_id}`` record (:func:`runs.get_panes`).
    For each live pane, in role order: send an **ESC** keystroke to interrupt whatever the
    agent is generating, settle, then send the halt ``message`` through the SAME Ink-safe
    send the departure uses (clear → chunk → separate-Enter, the two-write settle
    discipline). Panes are LEFT ALIVE on purpose — they are the evidence the human inspects
    and closes. Every touch (or skip) gets one ``audit`` line. Returns the roles touched.
    ``roles`` narrows the walk (default: every seat) — a coder switch stops coder 1 alone and must
    not log a "skipped" line for every other seat. ``card`` supplies the seat loadout so any
    rate-limit pop-up answered by the send gate is logged with the seat's model and notice."""
    log = audit if audit is not None else (lambda _text: None)
    touched: list = []
    loadout = (card or {}).get("loadout") or (card or {}).get("roles") or {}
    for role in (roles or SEAT_KEYS):             # SU, CO, AU (+ CO2) — fixed order
        sid = (panes_map or {}).get(role)
        if not sid:
            log(f"stop: no pane recorded for {ROLE_TOKEN.get(role, role)} — skipped")
            continue
        spec = loadout.get(role) if isinstance(loadout, Mapping) else None
        rt = str(spec.get("agent") or "") if isinstance(spec, Mapping) else ""
        handle = PaneHandle(role=role, runtime=rt, session_id=str(sid), cwd="")
        transport.send_key(handle, "escape")      # interrupt the generating pane
        time.sleep(_PRE_ENTER_SETTLE)             # let the ESC land before typing
        r = transport.send(handle, message, kind="stop")
        if isinstance(r, Mapping) and r.get("popups_answered"):
            rl_line = rate_limit_popup_log_line(
                role, card, r.get("popups_answered"),
                str(r.get("popup_screen") or ""),
                pre_screen=str(r.get("popup_pre_screen") or ""),
            )
            if rl_line:
                log(rl_line)
        if r.get("ok"):
            touched.append(role)
            log(f"stop: ESC + halt line sent to {ROLE_TOKEN.get(role, role)} ({sid})")
        else:
            log(f"stop: could not reach {ROLE_TOKEN.get(role, role)} ({sid}) — {r.get('error', '')}")
    return touched


def close_run_panes(run_id: str) -> int:  # TRAIN-MODULE: ⏹ Stop & CLEAR — close a run's panes now
    """CLOSE every pane ``run_id`` recorded and has not recorded closed; return how many closed.

    The ⏹ Stop & clear path (the ⛔ card's button): unlike :func:`stop_run_panes` (ESC + halt
    line, panes left up as evidence) nothing of the run is left open — the pane recorder keeps
    their transcripts. A pane the daemon no longer knows counts as closed; any other failure is
    left unrecorded (never marked closed on a guess). Never raises."""
    try:
        data = _runs.read_run(run_id) or {}
    except Exception:  # noqa: BLE001
        return 0
    done = data.get("panes_closed") or {}
    n = 0
    for role, sid in (data.get("panes") or {}).items():
        if role in done or not sid:
            continue
        try:
            r = ptyd_client.kill(str(sid), force=True)
        except Exception:  # noqa: BLE001 — one stubborn pane must not fail the rest
            continue
        if r.get("ok"):
            actions.note_owner_closed_pane(sid)
        if r.get("ok") or "no such session" in str(r.get("error") or ""):
            _runs.mark_pane_closed(run_id, role)
            n += 1
    return n


# --------------------------------------------------------------- T4b: pane AUTO-CLOSE (DELAYED)
#: How many failed close calls a pane gets before the sweep leaves it alone for good. A close
#: usually only fails because the pane is ALREADY gone (a human closed it, ptyd restarted) —
#: without a cap the sweep would retry, and log, every single tick, forever.
_MAX_CLOSE_ATTEMPTS = 3


def pending_close_roles(data: Mapping) -> list:  # TRAIN-MODULE: which panes the delayed close still owes — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """The roles of a run whose recorded pane still awaits its close, in SU→CO→AU order.

    A role qualifies iff ``run.json`` RECORDS a session id for it (the ownership rule: a pane
    the run never recorded is not ours to close) and the sweep has neither closed it nor burnt
    its :data:`_MAX_CLOSE_ATTEMPTS` retry budget on it. A busy pane is NOT excluded here — it
    stays pending and is retried on the next tick. A second coder's pane (``CO2``) is a seat
    like any other: it closes with the rest."""
    recorded = data.get("panes") if isinstance(data.get("panes"), dict) else {}
    closed = data.get("panes_closed") if isinstance(data.get("panes_closed"), dict) else {}
    failed = (data.get("panes_close_failed")
              if isinstance(data.get("panes_close_failed"), dict) else {})
    pending: list = []
    for role in SEAT_KEYS:                        # SU, CO, AU (+ CO2) — fixed order
        if not recorded.get(role) or role in closed:
            continue
        rec = failed.get(role) if isinstance(failed.get(role), dict) else {}
        if int(rec.get("attempts", 0) or 0) >= _MAX_CLOSE_ATTEMPTS:
            continue                              # gave up on this one — never touch it again
        pending.append(role)
    return pending


def autoclose_shipped_panes(run_id: str, transport, sensor, *, now: Optional[float] = None,
                            audit: Optional[Callable[[str], None]] = None) -> list:  # TRAIN-MODULE: shipped-run pane auto-close (CHECK-BEFORE-CLOSE) — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Close ONE ✅ SHIPPED run's still-open panes, gated by ``crew_train.autoclose_panes``.

    The DELAY decision is the caller's (:func:`sweep_shipped_panes`); this is the close itself,
    and it never closes a pane it has not CHECKED-BEFORE-CLOSE:

    * **ownership** — the ONLY session ids touched are the ones THIS run's ``run.json`` records
      (:func:`conveyor_engine.runs.get_panes`), minus the ones already closed
      (:func:`pending_close_roles`). A run.json with no recorded ids (an old run, a departure
      that never spawned) closes nothing — there is nothing owned to close.
    * **idle** — ``sensor.is_done_with_turn(session_id, now)`` must report settled; a busy pane
      is LEFT ALONE and left pending, so the next sweep tick retries it (never skipped forever).

    A targeted ``transport.close(handle)`` per surviving pane — never a blind sweep of ptyd.
    Each outcome is recorded on run.json (closed ✓ / failed-with-attempt-count) so a later tick
    neither re-closes a dead pane nor retries a hopeless one past its budget. Every close/skip
    gets exactly one ``audit`` line (a no-op if omitted). Returns the roles actually closed."""
    log = audit if audit is not None else (lambda _text: None)
    if not _settings.autoclose_panes_enabled():
        log("autoclose OFF (crew_train.autoclose_panes) — panes left open")
        return []
    data = _runs.read_run(run_id) or {}
    recorded = data.get("panes") if isinstance(data.get("panes"), dict) else {}
    when = time.time() if now is None else now
    closed: list = []
    for role in pending_close_roles(data):
        tok = ROLE_TOKEN.get(role, role)
        sid = str(recorded.get(role) or "")
        done, _state = sensor.is_done_with_turn(sid, when)
        if not done:
            log(f"autoclose skip {tok}: pane busy — not settled idle (retried next tick)")
            continue
        handle = PaneHandle(role=role, runtime="", session_id=sid,
                            cwd=str(data.get("workspace") or ""))
        r = transport.close(handle)
        if r.get("ok"):
            closed.append(role)
            _runs.mark_pane_closed(run_id, role)
            log(f"autoclose {tok}: pane {sid} closed")
        else:
            err = r.get("error", "")
            attempts = _runs.mark_pane_close_failed(run_id, role, err)
            if attempts >= _MAX_CLOSE_ATTEMPTS:
                log(f"autoclose {tok}: close failed — {err} "
                    f"(gave up after {attempts} attempts; close the pane by hand)")
            else:
                log(f"autoclose {tok}: close failed — {err} "
                    f"(attempt {attempts}/{_MAX_CLOSE_ATTEMPTS}, retrying next tick)")
    return closed


def sweep_shipped_panes(transport, sensor, *, now: Optional[float] = None,
                        audit: Optional[Callable[[str], None]] = None) -> dict:  # TRAIN-MODULE: DELAYED shipped-pane close sweep (obs-side tick) — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """The DELAYED close: close the panes of every run that shipped ≥ the delay ago.

    WHY this is not in the loop: the conveyor loop TERMINATES the moment a run ships, so it
    cannot wait 15 minutes to close anything — and an instant close at ship RACES the
    supervisor's own terminal step (with merge_on_pass/push_on_merge ON the SU pane is still
    running ``git merge`` / ``git push`` right then; killing it mid-push loses the landing).
    Ownership therefore belongs to a component that OUTLIVES the run: this sweep, called every
    tick by :func:`conveyor_engine.autofeed.tick_once`.

    Per tick, over every run dir (settings are re-read each tick, so a Settings change applies
    to runs that have ALREADY shipped — no restart):

    1. ``crew_train.autoclose_panes`` OFF ⇒ nothing, silently (this runs every few seconds).
    2. a run counts only if it is ``shipped``, RECORDS panes, and carries a ``shipped_at``
       stamp — a pre-delay run.json with no stamp is never closed on a guess.
    3. ``now - shipped_at >= crew_train.autoclose_delay_minutes`` ⇒ hand it to
       :func:`autoclose_shipped_panes` (which applies the ownership + settled-idle checks).

    ``sensor`` must be the SAME object across ticks: settled-idle is a "held IDLE for N
    seconds" judgement, so a sensor built fresh per tick has no history and would report every
    pane busy forever. Returns ``{run_id: [roles closed]}`` for the runs it actually closed."""
    log = audit if audit is not None else (lambda _text: None)
    if not _settings.autoclose_panes_enabled():
        return {}
    delay_s = _settings.autoclose_delay_minutes() * 60.0
    when = time.time() if now is None else now
    out: dict = {}
    for run_id in _runs.list_run_ids():
        try:
            data = _runs.read_run(run_id) or {}
            if data.get("status") != "shipped" or not pending_close_roles(data):
                continue
            shipped_ts = _runs.parse_iso(data.get("shipped_at") or "")
            if shipped_ts is None:
                continue                          # no/unreadable stamp ⇒ never close on a guess
            # THE SU RELEASES ITS PANE EARLY (landing gate): the delay exists ONLY to protect the
            # supervisor's own terminal step — it is mid-`git push` / mid-deploy-verify at the
            # instant of the ship. Once the SU signs that checklist off (`bin/supervisor landed`,
            # the .landed marker) there is nothing left to protect, so the whole grace window is
            # spent: the panes close on THIS tick and the next train departs after an actual
            # landing (~2-3 min) instead of the ceiling. The delay stays as the fallback ceiling
            # for a landing that never signs off.
            if not _runs.landed(run_id) and when - shipped_ts < delay_s:
                continue                          # still inside the grace window — leave it open

            def _run_log(text: str, _rid: str = run_id) -> None:
                try:
                    _runs.append_log(_rid, "conveyor", "system", text)
                except OSError:                   # the run dir is gone — the process log still gets it
                    pass
                log(f"{_rid}: {text}")

            roles = autoclose_shipped_panes(run_id, transport, sensor, now=when, audit=_run_log)
            if roles:
                out[run_id] = roles
        except Exception:  # noqa: BLE001 — one unreadable run must never stop the sweep
            log(f"autoclose sweep: {run_id} failed (skipped this tick)")
    return out
