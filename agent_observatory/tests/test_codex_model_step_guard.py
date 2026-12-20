"""Codex's `/model` setup step vs the pop-up guard (card "codex-model-step-blocked-by-pop-up-guard",
2026-11-15, follow-up to MAC-040 — ledger MAC-041).

What happened (run 2026-11-14_0001, codex 0.169.0): the train typed `/model` into the auditor's
codex pane; codex drew its slash-command suggestion row ABOVE the input box; the guard's rework #9
read that row as a new input context, so the suite's own `/model` was no longer "owned" and the
Enter that submits it was refused. The step said nothing, and the HOLD that followed blamed "text
the suite did not type". Seen live on 0.167.2 too: the row is not new — the guard never met it.

Proven here, both directions:

* the suite's OWN `/model`, under codex's own suggestion row for `/model`, is submitted; the picker
  that opens (0.167.2 / 0.169.0 footers, captured live) is the catalogued picker, navigated by name
  and confirmed by its effect, for every calibrated model and effort, the no-op pick included;
* the guard is not weakened: a draft the suite did not type under the same row, a row for another
  command, a bare echo, a second row, a title above the row, and unknown menus — even one that
  borrows the picker's new footer — are refused exactly as before; and a codex pane on GPT-6.1
  Terra (a status line whose model has a space) no longer hides its input box from the guard;
* a setup step that still cannot finish says so — `SetupStalled` names the step, does not say
  "nothing was typed", and does not tell the operator that clearing the box will resume it — for
  codex, antigravity, kimi and a qwen-shaped line.

Fixtures: ``tests/fixtures/popups/codex_<version>_*.txt`` are raw 300-row screens captured live
2026-11-15 (scratch pane, scratch path replaced by ``~/scratch/codex_scratch``).
"""
from __future__ import annotations

import json
import pathlib
import re

import pytest

from common import popups
from test_popup_guard import env_loop  # noqa: F401 — the loop-level HOLD test's environment

#: Written for the guard's STRICT mode (every unknown screen refuses and holds); the default
#: owner rule of 2026-12-15 is tested in test_popup_guard_owner_rule.py.
pytestmark = pytest.mark.usefixtures("strict_unknown")

_FIX = pathlib.Path(__file__).parent / "fixtures" / "popups"
_CONFIG = pathlib.Path(__file__).parent.parent / "train" / "agent_config.json"


def _fx(name: str) -> str:
    return (_FIX / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_machine_typing():
    """The funnel's ownership record is process-wide: every test starts and ends clean."""
    from observatory import actions
    forget = getattr(actions, "forget_machine_typing", lambda *_a: None)
    forget()
    yield
    forget()


# ------------------------------------------------------------------------ the card's screen
#: The auditor's pane of run 2026-11-14_0001, VERBATIM from the card (codex 0.169.0).
CARD_SCREEN = "\n".join([
    "  >_ OpenAI Codex (v0.169.0)",
    "     ~/Projects/agent_observatory_clone/.train-worktrees/2026-11-14_0001",
    "  permissions: YOLO mode",
    "› /model  choose what model and reasoning effort to use",
    "› /model",
    "  GPT-6.1-Sol xhigh · ~/Projects/agent_observatory_clone/.train-worktrees/2026-11-14_0001",
])
#: The same pane READY, as the funnel read it before the suite typed: its placeholder in the box,
#: codex's hints line under the status line (the live 0.169.0 ready capture's shape).
CARD_READY = "\n".join(CARD_SCREEN.splitlines()[:3] + [
    "› Ask Codex to do anything",
    CARD_SCREEN.splitlines()[5],
    "  ← for agents · ? for shortcuts",
])
_ROW = "› /model  choose what model and reasoning effort to use"


def _typed(screen: str, *, row: str = _ROW, box: str = "› /model", above_row: tuple = ()) -> str:
    """``screen`` (the card's) with the line above the box and the box line replaced."""
    lines = screen.splitlines()
    return "\n".join(lines[:3] + list(above_row) + ([row] if row else []) + [box] + lines[5:])


def _record_machine_typing(pid: str, text: str, ready: str) -> None:
    """The funnel's record of the machine typing ``text`` into ``pid``'s READY box."""
    from observatory import actions
    actions._note_machine_write(pid, text.encode(), text.encode(), screen=ready)


# ============================================================ the guard: the one new allowance
class TestTheSuitesOwnSlashCommandUnderItsSuggestionRow:
    def test_the_cards_screen_is_the_suites_own_draft(self):
        from observatory import actions
        v = popups.detect(CARD_SCREEN, "codex")
        assert (v.state, v.draft) == ("unknown", "/model"), v
        _record_machine_typing("au", "/model", CARD_READY)
        assert actions.owns_draft("au", v, CARD_SCREEN)

    @pytest.mark.parametrize("version", ["0.169.0", "0.167.2"])
    def test_the_live_captures_are_the_suites_own_draft(self, version):
        """Both versions draw the same row above the box: the row is NOT new in 0.169.0."""
        from observatory import actions
        ready, typed = _fx(f"codex_{version}_ready.txt"), _fx(f"codex_{version}_model_typed.txt")
        assert _ROW in typed and popups.detect(ready, "codex").state == "none"
        v = popups.detect(typed, "codex")
        assert (v.state, v.draft) == ("unknown", "/model")
        _record_machine_typing("au", "/model", ready)
        assert actions.owns_draft("au", v, typed)

    def test_the_row_is_the_box_not_its_context(self):
        started, now = popups.input_context(CARD_READY), popups.input_context(CARD_SCREEN)
        assert popups.same_input_context(started, now)

    @pytest.mark.parametrize("line, text, ok", [
        (_ROW, ["/model"], True),
        ("  /model  choose what model and reasoning effort to use", ["/model"], True),  # no glyph
        (_ROW, ["/model gpt-6.1-sol"], True),                  # the same command, an argument
        ("› /review  review any changes and find issues", ["/model"], False),   # another command
        ("› /model", ["/model"], False),                       # a bare echo, no description
        ("› /models  list every model", ["/model"], False),    # a longer command
        (_ROW, ["/mode"], False),                              # the draft is another command
        (_ROW, ["model"], False),                              # not a slash command
        (_ROW, ["/model", "more"], False),                     # a box of two lines
        ("Run /model  now?", ["/model"], False),               # prose that mentions it
    ])
    def test_what_counts_as_the_suggestion_row(self, line, text, ok):
        assert popups.suggestion_row_of(text, line) is ok


class TestTheGuardIsNotWeakened:
    """Everything that was refused before is refused now — and nothing reaches the pane."""

    def test_a_draft_nobody_recorded_under_the_same_row_is_refused(self):
        from observatory import actions
        v = popups.detect(CARD_SCREEN, "codex")
        assert not actions.owns_draft("au", v, CARD_SCREEN)
        assert popups.automated_send_refusal(v, keys=("Enter",))

    def test_the_machine_typed_something_else(self):
        from observatory import actions
        _record_machine_typing("au", "/review", CARD_READY)
        assert not actions.owns_draft("au", popups.detect(CARD_SCREEN, "codex"), CARD_SCREEN)

    @pytest.mark.parametrize("kind, screen", [
        ("a row for another command", _typed(CARD_SCREEN,
                                             row="› /review  review any changes and find issues")),
        ("a bare echo above the box", _typed(CARD_SCREEN, row="› /model")),
        ("a second row between the row and the box",
         _typed(CARD_SCREEN, row=_ROW + "\n  /models  list every model")),
        ("a title above the row", _typed(CARD_SCREEN, above_row=("Send this command to the cloud?",))),
        ("a question between the row and the box",
         _typed(CARD_SCREEN, row=_ROW + "\nReally switch the model?")),
        ("the row over a longer draft a person extended",
         _typed(CARD_SCREEN, box="› /model and delete the branch")),
    ])
    def test_the_machines_own_typing_is_not_owned_in_any_other_shape(self, kind, screen):
        from observatory import actions
        _record_machine_typing("au", "/model", CARD_READY)
        v = popups.detect(screen, "codex")
        assert v.showing, kind
        assert not actions.owns_draft("au", v, screen), kind
        assert popups.automated_send_refusal(v, keys=("Enter",)), kind

    def test_an_unknown_menu_is_still_refused(self):
        from observatory import actions
        _record_machine_typing("au", "/model", CARD_READY)
        menu = "\n".join(CARD_SCREEN.splitlines()[:3] + [
            "  Enable experimental memory sync?", "› 1. Yes, sync", "  2. Not this time",
            "  enter select · esc back"])
        v = popups.detect(menu, "codex")
        assert v.state == "unknown" and not v.draft
        assert not actions.owns_draft("au", v, menu)
        assert popups.automated_send_refusal(v, keys=("Enter",))

    def test_an_unknown_menu_borrowing_the_pickers_new_footer_under_its_header_is_refused(self):
        """A stale "Select Model and Effort" header above ANOTHER menu that ends in the footer the
        catalogue now accepts is not the picker (rework #4's rule still holds)."""
        menu = "\n".join(CARD_SCREEN.splitlines()[:3] + [
            "  Select Model and Effort", "  Delete every saved session?", "› 1. Yes, delete them",
            "  2. No", "  enter select · esc back"])
        v = popups.detect(menu, "codex")
        assert v.state == "unknown", v
        assert popups.automated_send_refusal(v, keys=("Enter",))


# ======================================================== the catalogue: codex's live pickers
class TestTheLivePickersAreTheCataloguedPickers:
    @pytest.mark.parametrize("version", ["0.169.0", "0.167.2"])
    @pytest.mark.parametrize("state, pid", [
        ("model_picker", "codex-model-picker"),
        ("reasoning_picker", "codex-reasoning-picker"),
        ("reasoning_picker_switch", "codex-reasoning-picker")])
    def test_known_and_navigable_by_menu_keys_only(self, version, state, pid):
        v = popups.detect(_fx(f"codex_{version}_{state}.txt"), "codex")
        assert (v.state, v.id) == ("known", pid), v
        for key in ("Up", "Down", "Enter", "Escape"):
            assert popups.automated_send_refusal(v, keys=(key,)) == "", key
        assert popups.automated_send_refusal(v, text="1")
        assert popups.automated_send_refusal(v, text="s")       # 'session' is never typed
        assert popups.automated_send_refusal(v, keys=("C-u",))

    def test_the_parsers_read_the_live_rows(self, monkeypatch):
        from conveyor_engine import panes
        screen = _fx("codex_0.169.0_model_picker.txt")
        monkeypatch.setattr(panes.holo_terminal, "capture", lambda _sid, lines=None: screen)
        rows = panes._codex_parse_picker("s", header="Select Model and Effort",
                                         row_of=panes._codex_row_slug)
        # Against the capture's OWN rows, not the current calibration: the capture is a fixed
        # screen, the calibration moves every time codex lists a new model.
        assert [v for v, _c in rows] == [_slug(d) for d, _ in _live_model_rows()]
        assert [v for v, c in rows if c] == ["gpt-6.1-sol"]
        screen = _fx("codex_0.169.0_reasoning_picker.txt")
        rows = panes._codex_parse_picker("s", header="Select Reasoning Level",
                                         row_of=panes._codex_row_effort)
        assert [v for v, _c in rows][:4] == ["low", "medium", "high", "extra high"]
        assert [v for v, c in rows if c] == ["extra high"]


# ===================================================== codex's status line with a spaced name
_TERRA = "  GPT-6.1 Terra high · ~/scratch/codex_scratch"


def _on_terra(screen: str) -> str:
    return re.sub(r"(?m)^  GPT-6\.1-Sol xhigh · .*$", _TERRA, screen)


class TestATerraPaneShowsItsInputBox:
    """Live 2026-11-15: on GPT-6.1 Terra codex's status line is ``GPT-6.1 Terra high · …``; the
    old one-word pattern missed it, the input box went unseen, and a draft in it read as NO
    pop-up — the guard was blind there (it failed open)."""

    def test_the_status_line_closes_the_box(self):
        typed = _on_terra(_fx("codex_0.169.0_model_typed.txt"))
        assert _TERRA in typed
        v = popups.detect(typed, "codex")
        assert (v.state, v.draft) == ("unknown", "/model")

    def test_a_persons_draft_on_a_terra_pane_is_refused(self):
        """The live shape: a toast right above the box (the old reading: NO pop-up at all)."""
        lines = [ln for ln in _on_terra(_fx("codex_0.169.0_ready.txt")).splitlines()
                 if "? for shortcuts" not in ln]                  # codex hides it while typing
        at = next(i for i, ln in enumerate(lines) if ln.startswith("› Ask Codex"))
        lines[at:at + 1] = ["• Model changed to gpt-6.1-terra high",
                            "› please delete the release branch"]
        v = popups.detect("\n".join(lines), "codex")
        assert v.state == "unknown" and v.draft == "please delete the release branch", v
        assert popups.automated_send_refusal(v, keys=("Enter",))

    def test_the_suites_own_typing_on_a_terra_pane_is_owned(self):
        from observatory import actions
        ready, typed = (_on_terra(_fx("codex_0.169.0_ready.txt")),
                        _on_terra(_fx("codex_0.169.0_model_typed.txt")))
        _record_machine_typing("au", "/model", ready)
        assert actions.owns_draft("au", popups.detect(typed, "codex"), typed)


# ======================================================================== a codex 0.169.0 pane
def _calibrated() -> tuple:
    """(models, efforts_by_model) — codex's calibrated switch surface, from the live config."""
    codex = json.loads(_CONFIG.read_text(encoding="utf-8"))["agents"]["codex"]
    return list(codex["models"]), dict(codex["efforts_by_model"])


def _live_model_rows() -> list:
    """(display name, description) of every row of the LIVE 0.169.0 model picker capture."""
    out = []
    for ln in _fx("codex_0.169.0_model_picker.txt").splitlines():
        m = re.match(r"^[›\s]\s*\d+\.\s+(.*?)\s{2,}(\S.*)$", ln)
        if m:
            out.append((m.group(1).replace(" (current)", "").strip(), m.group(2).strip()))
    return out


def _display_for(slug: str) -> str:
    """How codex's picker names a model it lists by ``slug`` (``gpt-6.2-astra`` → ``GPT-6.2-Astra``,
    the captured rows' shape)."""
    head, *rest = slug.split("-")
    return "-".join([head.upper()] + [p.capitalize() for p in rest])


def _picker_rows() -> list:
    """The rows the simulated picker draws: the captured 0.169.0 rows, then a row in the same shape
    for every model the CURRENT calibration lists that the capture predates. The capture is old
    by design, the calibration is not: a newly listed model must not fail the step test just
    because it came out after the screen was captured (the 2026-11-18 recalibration added
    gpt-6.2-sol and gpt-6.2-astra)."""
    rows = _live_model_rows()
    have = {_slug(d) for d, _ in rows}
    models, _ = _calibrated()
    return rows + [(_display_for(m), "A model listed after the 0.169.0 capture.")
                   for m in models if m not in have]


_EFFORT_ROWS = [("Low", "low", "Fast responses with lighter reasoning"),
                ("Medium", "medium", "Balances speed and reasoning depth for everyday tasks"),
                ("High", "high", "Greater reasoning depth for complex problems"),
                ("Extra high", "xhigh", "Extra high reasoning depth for complex problems"),
                ("More reasoning…", "", "Max and Ultra consume usage limits faster")]
_HEAD = ["  >_ OpenAI Codex (v0.169.0)", "     ~/scratch/codex_scratch", "  permissions: YOLO mode",
         "  To get started, describe a task or try one of these commands:",
         "  /init - create an AGENTS.md file with instructions for Codex",
         "  /status - show current session configuration",
         "  /permissions - choose what Codex is allowed to do",
         "  /model - choose what model and reasoning effort to use",
         "  /review - review any changes and find issues"]
_COMMANDS = {"/model": "choose what model and reasoning effort to use",
             "/review": "review any changes and find issues"}


def _slug(display: str) -> str:
    return "-".join(display.lower().split())


class Codex169:
    """A codex 0.169.0 pane drawn the way the live captures show it: the suggestion row ABOVE the
    input row while a slash command is typed; Enter on `/model` opens the two-stage picker
    (``enter select · esc back`` / ``enter default · s session · esc back``); Esc goes back one
    stage; a pick prints ``• Model changed to <slug> <effort>`` and the status line follows.
    ``row_for``: draw the suggestion row of THAT command instead (a screen the guard refuses).
    ``toast_on_noop``: whether re-picking the current rows prints the toast (0.169.0 does).
    ``final_enter``: what the reasoning stage's Enter does — ``apply`` (codex), ``discard`` (the
    picker closes, nothing changes, no toast) or ``ignore`` (it takes the key and stays open) —
    the audit's rework #1 reproductions. ``toasts``: toasts already on screen before the step.
    ``reads_after_final``: once the reasoning stage's Enter is received, every screen read
    ``raise``-s or comes back ``empty`` (the audit's rework #2 reproduction: a failed read)."""

    def __init__(self, model: str = "gpt-6.1-sol", effort: str = "xhigh", *, row_for: str = "",
                 toast_on_noop: bool = True, final_enter: str = "apply", toasts: tuple = (),
                 reads_after_final: str = ""):
        self.rows = _picker_rows()
        self.model, self.effort, self.row_for, self.toast_on_noop = model, effort, row_for, toast_on_noop
        self.final_enter, self.reads_after_final, self.final_seen = final_enter, reads_after_final, False
        self.box, self.stage, self.cur, self.picked = "", None, 0, ""
        self.toasts: list = list(toasts)
        self.bytes: list = []
        self.submitted: list = []

    def _display(self, slug: str) -> str:
        return next(d for d, _ in self.rows if _slug(d) == slug)

    def _default_effort(self, slug: str) -> str:
        return "low" if slug == "gpt-6.1-sol" else "medium"

    @property
    def screen(self) -> str:
        if self.final_seen and self.reads_after_final == "raise":
            raise RuntimeError("capture failed (ptyd unreachable)")
        if self.final_seen and self.reads_after_final == "empty":
            return ""
        lines = list(_HEAD) + [f"• Model changed to {t}" for t in self.toasts]
        if self.stage == "model":
            lines += ["  Select Model and Effort"]
            for i, (d, desc) in enumerate(self.rows):
                tag = " (current)" if _slug(d) == self.model else ""
                lines.append(f"{'›' if i == self.cur else ' '} {i + 1}. {d}{tag}  {desc}")
            return "\n".join(lines + ["  enter select · esc back"])
        if self.stage == "effort":
            lines += [f"  Select Reasoning Level for {self._display(self.picked)}"]
            for i, (label, slug, desc) in enumerate(_EFFORT_ROWS):
                tag = (" (default)" if slug == self._default_effort(self.picked) else
                       " (current)" if self.picked == self.model and slug == self.effort else "")
                lines.append(f"{'›' if i == self.cur else ' '} {i + 1}. {label}{tag}  {desc}")
            return "\n".join(lines + ["  enter default · s session · esc back"])
        if self.box.startswith("/"):
            cmd = self.row_for or next((c for c in _COMMANDS if c.startswith(self.box)), "")
            if cmd:
                lines.append(f"› {cmd}  {_COMMANDS.get(cmd, 'a command')}")
        lines.append(f"› {self.box}" if self.box else "› Ask Codex to do anything")
        lines.append(f"  {self._display(self.model)} {self.effort} · ~/scratch/codex_scratch")
        if not self.box:
            lines.append("  ← for agents · ? for shortcuts")
        return "\n".join(lines)

    def _effort_row(self) -> int:
        want = self.effort if self.picked == self.model else self._default_effort(self.picked)
        return next(i for i, (_l, s, _d) in enumerate(_EFFORT_ROWS) if s == want)

    def write(self, data: bytes) -> None:
        self.bytes.append(data)
        if data == b"\x15":
            if self.stage is None:
                self.box = ""
        elif data == b"\r":
            if self.stage is None and self.box == "/model":
                self.submitted.append(self.box)
                self.box, self.stage = "", "model"
                self.cur = next(i for i, (d, _) in enumerate(self.rows) if _slug(d) == self.model)
            elif self.stage is None and self.box:
                self.submitted.append(self.box)
                self.box = ""
            elif self.stage == "model":
                self.picked, self.stage = _slug(self.rows[self.cur][0]), "effort"
                self.cur = self._effort_row()
            elif self.stage == "effort":
                self.final_seen = True
                slug = _EFFORT_ROWS[self.cur][1]
                if not slug or self.final_enter == "ignore":
                    return                                 # a sub-menu, or a CLI that ignores it
                if self.final_enter == "discard":
                    self.stage = None                      # closed, the pick thrown away
                    return
                noop = (self.picked, slug) == (self.model, self.effort)
                self.model, self.effort, self.stage = self.picked, slug, None
                if self.toast_on_noop or not noop:
                    self.toasts.append(f"{self.model} {self.effort}")
        elif data == b"\x1b":
            if self.stage == "effort":
                self.stage = "model"
                self.cur = next(i for i, (d, _) in enumerate(self.rows) if _slug(d) == self.picked)
            elif self.stage == "model":
                self.stage = None
        elif data in (b"\x1b[A", b"\x1b[B"):
            n = len(self.rows) if self.stage == "model" else len(_EFFORT_ROWS)
            if self.stage:
                self.cur = max(0, min(n - 1, self.cur + (1 if data == b"\x1b[B" else -1)))
        elif not data.startswith(b"\x1b") and self.stage is None:
            self.box += data.decode("utf-8")


_SID = "cx-au"


@pytest.fixture
def codex_pane(monkeypatch):
    """The REAL send funnel, pop-up guard and train navigator over a :class:`Codex169` pane."""
    from conveyor_engine import panes
    from observatory import actions, holo_terminal

    def _install(pane, *, command: str = "codex"):
        def cap(_sid, lines=None, scrollback=None):
            return "\n".join(pane.screen.splitlines()[-lines:]) if lines else pane.screen
        monkeypatch.setattr(holo_terminal, "capture", cap)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _sid, lines=None: cap(_sid, lines))
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": _SID, "command": command, "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)

        class _PS:
            def update(self, _sid, _t):
                return "IDLE"

            def state_since(self, _sid):
                return 0.0
        monkeypatch.setattr(holo_terminal, "PaneState", _PS)
        return pane
    return _install


def _setup(model: str, effort: str, *, runtime: str = "codex") -> dict:
    """The engine's own setup send: LiveTransport.send(kind="setup") — send gate, then the
    navigator."""
    from conveyor_engine import panes
    h = panes.PaneHandle(role="AU", runtime=runtime, session_id=_SID, cwd="/w")
    return panes.LiveTransport().send(h, f"/model {model}".strip(), kind="setup", effort=effort)


def _matrix() -> list:
    """Every captured row at every tier the captured reasoning stage offers — so the step is proved
    even if the calibration is empty or stale — plus every (model, effort) the CURRENT calibration
    lists. A calibrated tier the sim does not draw (max/ultra sit behind "More reasoning…") fails
    here on purpose: that is a new path the navigator has not been proved on, not a stale test."""
    tiers = [s for _l, s, _d in _EFFORT_ROWS if s]
    pairs = [(_slug(d), e) for d, _ in _live_model_rows() for e in tiers]
    models, by_model = _calibrated()
    pairs += [(m, e) for m in models for e in by_model.get(m, [])]
    return list(dict.fromkeys(pairs))


class TestTheSetupStepGoesThrough:
    @pytest.mark.parametrize("model, effort", _matrix())
    def test_every_calibrated_model_and_effort_from_another_pick(self, model, effort, codex_pane):
        start = ("gpt-5.6-luna", "low") if (model, effort) == ("gpt-6.1-sol", "xhigh") else (
            "gpt-6.1-sol", "xhigh")
        pane = codex_pane(Codex169(*start))
        r = _setup(model, effort)
        assert r.get("ok") is True, r
        assert (pane.model, pane.effort, pane.stage) == (model, effort, None)
        assert pane.submitted == ["/model"]                   # the suite's own /model went in
        assert r.get("confirmed_by") in ("toast", "status")
        assert pane.toasts[-1] == f"{model} {effort}"

    @pytest.mark.parametrize("model, effort", _matrix())
    def test_the_no_op_pick_of_what_is_already_current(self, model, effort, codex_pane):
        pane = codex_pane(Codex169(model, effort))
        r = _setup(model, effort)
        assert r.get("ok") is True, r
        assert (pane.model, pane.effort, pane.stage) == (model, effort, None)

    def test_a_no_op_without_a_toast_is_confirmed_by_the_status_line(self, codex_pane):
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", toast_on_noop=False))
        r = _setup("gpt-6.1-sol", "xhigh")
        assert r.get("ok") is True and r.get("confirmed_by") == "status", r
        assert pane.toasts == []

    def test_a_no_op_on_a_terra_pane(self, codex_pane):
        pane = codex_pane(Codex169("gpt-6.1-terra", "high", toast_on_noop=False))
        assert "GPT-6.1 Terra high · " in pane.screen
        r = _setup("gpt-6.1-terra", "high")
        assert r.get("ok") is True and r.get("confirmed_by") == "status", r

    def test_auto_model_with_an_effort_keeps_the_model(self, codex_pane):
        pane = codex_pane(Codex169("gpt-6-luna", "low"))
        r = _setup("", "high")
        assert r.get("ok") is True, r
        assert (pane.model, pane.effort) == ("gpt-6-luna", "high")

    def test_a_model_with_an_auto_effort_takes_codexs_own_row(self, codex_pane):
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh"))
        r = _setup("gpt-6-luna", "")
        assert r.get("ok") is True, r
        assert (pane.model, pane.effort) == ("gpt-6-luna", "medium")   # its (default) row

    def test_an_effort_the_picker_does_not_offer_closes_the_whole_picker(self, codex_pane):
        """Since 0.167 Esc on the reasoning stage goes BACK; one Esc left the model stage open and
        the briefing after it was refused by the send gate."""
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh"))
        r = _setup("gpt-6-luna", "max")
        assert r.get("ok") is False and r.get("stage") == "effort" and not r.get("stalled"), r
        assert pane.stage is None, "the picker was left open"
        assert (pane.model, pane.effort) == ("gpt-6.1-sol", "xhigh")
        from conveyor_engine import panes
        h = panes.PaneHandle(role="AU", runtime="codex", session_id=_SID, cwd="/w")
        assert panes.LiveTransport().clear_popups(h) is None       # the briefing may go


# ====================================================== a step that still cannot finish: SAID
_STALL_CARD = {"slug": "stall", "title": "stall",
               "loadout": {"AU": {"agent": "codex", "model": "gpt-6.1-sol", "effort": "xhigh"}}}


class TestAStalledSetupStepIsSaidAsOne:

    @pytest.fixture(autouse=True)
    def _second_look(self, monkeypatch):
        """The second look at the screen, as it still works once a line's own-typing window has
        passed (``actions._OWN_TYPING_WINDOW_S``). Inside the window the rest of the machine's
        line and its Enter go without it (TestLookOnceThenFinish)."""
        from observatory import actions
        monkeypatch.setattr(actions, "_OWN_TYPING_WINDOW_S", -1.0)
    def test_the_navigator_reports_the_stall_and_presses_nothing_more(self, codex_pane):
        pane = codex_pane(Codex169(row_for="/review"))       # a screen the guard still refuses
        r = _setup("gpt-6.1-sol", "xhigh")
        assert r.get("ok") is False and r.get("stalled") is True and r.get("stage") == "open", r
        assert "the Enter that submits the suite's own /model" in r["error"]
        assert "still in the pane's input box" in r["error"]
        assert pane.bytes == [b"\x15", b"/model"], "no Enter and no blind Esc after the refusal"

    def test_spawn_and_brief_raises_SetupStalled_and_sends_no_briefing(self, codex_pane):
        from conveyor_engine import panes
        pane = codex_pane(Codex169(row_for="/review"))
        h = panes.PaneHandle(role="AU", runtime="codex", session_id=_SID, cwd="/w")
        with pytest.raises(panes.SetupStalled) as exc:
            panes.spawn_and_brief_role("AU", _STALL_CARD, {"run_id": "r", "workspace": "/w"},
                                       panes.LiveTransport(), cfg={"agents": {}}, handle=h,
                                       briefing_for=lambda *_a: "BRIEFING")
        # Card 2026-11-28 (audit rework #2): its own /model still in the box after its refused
        # Enter is a NOT DELIVERED setup step — still a SetupStalled to every caller, said and
        # held as the delivery it is, and resumed AFTER it on a ruling (never retyped).
        assert isinstance(exc.value, panes.SetupNotDelivered)
        line = exc.value.line()
        assert line.startswith("the train's setup step `/model gpt-6.1-sol · xhigh` is still in "
                               "the AU box — the codex pane (cx-au) did not take its Enter"), line
        assert "nothing was typed" not in line and "did not type" not in line
        remedy = exc.value.remedy("stall", "auditor")
        assert "its text is still in the pane's input box" in remedy
        assert "this setup line is NOT typed again" in remedy and "trainctl rule stall" in remedy
        assert b"BRIEFING" not in b"".join(pane.bytes) and pane.submitted == []

    def test_a_plain_popup_refusal_keeps_its_own_words(self):
        from conveyor_engine import panes
        h = panes.PaneHandle(role="AU", runtime="codex", session_id="x", cwd="/w")
        exc = panes.PopupRefused("AU", h, popups.detect(CARD_SCREEN, "codex"), "the boot gate")
        assert "nothing was typed into it" in exc.line()
        assert "drive it by hand" in exc.remedy("stall", "auditor")
        assert "docs/reference/POPUP_GUARD.md" in exc.remedy("stall", "auditor")

    def test_the_HOLD_names_the_stalled_step_and_not_answer_the_popup(self, env_loop, monkeypatch):
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card

        _write_card(ts, "popstall")
        rid = "2026-11-15_0902"
        _depart(env_loop, "popstall", rid)
        drv = HoldDriver(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                               "SU": [("verdict", "PASS", "branch-ready")]})
        au_pane = panes.PaneHandle(role="AU", runtime="codex", session_id="au-1", cwd="/w")
        booting: list = []

        def fake_spawn(role, card, ctx, transport, briefing_for=None, **kw):
            if role == "AU" and kw.get("handle") is None:
                raise panes.SetupStalled(
                    "AU", au_pane, popups.detect(CARD_SCREEN, "codex"),
                    "setup (/model gpt-6.1-sol · xhigh)", step="/model gpt-6.1-sol · xhigh",
                    reason="the pop-up guard refused the Enter that submits the suite's own "
                           "/model (…) — so its picker never opened")
            booting.append(role)
            return kw.get("handle") or panes.PaneHandle(role=role, runtime="claude",
                                                        session_id=f"{role}-1", cwd="/w")
        monkeypatch.setattr(panes, "spawn_and_brief_role", fake_spawn)
        held: list = []
        operator = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: fixed"),
                              probe=lambda: held.append(runs.get_hold(rid)))

        def sleep(*a):
            operator(*a)
            while booting:
                drv._respond(booting.pop(0))

        eng = _engine(env_loop, "popstall", rid, drv, sleep=sleep)
        eng.transport = object()
        assert eng.run() == loop.SHIPPED, runs.log_path(rid).read_text(encoding="utf-8")
        q = held[0]["question"]
        assert held[0]["to"] == "AU" and q.startswith("setup stalled: the auditor pane"), q
        assert "`/model gpt-6.1-sol · xhigh`" in q and "will NOT finish it" in q
        assert "answer the pop-up in that pane by hand" not in q
        assert "text the suite did not type" not in q


class TestTheSameShapeInTheOtherNavigators:
    """Requirement 4: antigravity and kimi open their pickers with the same typed `/model` + a
    separate Enter, and the qwen-shaped setup line types its text then Enters. Each now checks
    every write: an Enter refused after the step's own text landed is a STALL, and no key follows."""

    @pytest.fixture(autouse=True)
    def _second_look(self, monkeypatch):
        """The second look at the screen, as it still works once a line's own-typing window has
        passed (``actions._OWN_TYPING_WINDOW_S``). Inside the window the rest of the machine's
        line and its Enter go without it (TestLookOnceThenFinish)."""
        from observatory import actions
        monkeypatch.setattr(actions, "_OWN_TYPING_WINDOW_S", -1.0)

    @staticmethod
    def _funnel(monkeypatch, *, refuse_after: int):
        """A scripted funnel: the first ``refuse_after`` writes go in, the next is refused by the
        guard (an unknown pop-up), and every write is recorded."""
        from conveyor_engine import panes
        sent: list = []

        def _send(_sid, **kw):
            sent.append(kw)
            if len(sent) > refuse_after:
                return {"ok": False, "sent": False, "popup_guard": "refused",
                        "error": "refused: the pane is showing a pop-up the suite does not "
                                 "recognise — the pane shows: › /model",
                        "popup": {"state": "unknown", "id": "", "screen": "› /model"}}
            return {"ok": True, "sent": True}
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
        monkeypatch.setattr(panes.holo_terminal, "capture", lambda _sid, lines=None: "› /model")
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        return sent

    def test_antigravity(self, monkeypatch):
        from conveyor_engine import panes
        # C-u and `/model …` go in; agy shows no row for it, so the step clears its own line —
        # and that C-u is refused: a STALL, with nothing typed after it and never an Enter
        sent = self._funnel(monkeypatch, refuse_after=2)
        r = panes._agy_select_model("s", "Gemini 3.5 Flash (High)")
        assert r.get("stalled") is True and r.get("stage") == "open", r
        assert r.get("clear_only") is True and "never Enter" in r["error"], r
        assert len(sent) == 3, f"nothing after the refused C-u: {sent}"
        assert "enter" not in [k.get("key") for k in sent]

    def test_kimi(self, monkeypatch):
        from conveyor_engine import panes
        sent = self._funnel(monkeypatch, refuse_after=2)
        r = panes._kimi_apply("s", "K3", "high")
        assert r.get("ok") is False and r.get("stalled") is True, r
        assert "the Enter that submits the suite's own /model" in r["error"]
        assert len(sent) == 3, f"nothing after the refused Enter: {sent}"

    def test_a_qwen_shaped_setup_line(self, codex_pane):
        """qwen/claude/grok setup lines go through `_send_line` (text, then Enter): its Enter
        refused after the text landed is a stall now, not "nothing was typed into it"."""
        from conveyor_engine import panes
        pane = codex_pane(Codex169(row_for="/review"), command="qwen")
        r = panes._send_line(_SID, "/model", runtime="qwen")
        assert r.get("ok") is False and r.get("stalled") is True and r.get("popup"), r
        card = {"slug": "q", "loadout": {"AU": {"agent": "qwen", "model": "qwen3.7-plus",
                                                "effort": "auto"}}}
        cfg = {"agents": {"qwen": {"setup_template": ["/model {model}"]}}}
        pane.box = ""
        h = panes.PaneHandle(role="AU", runtime="qwen", session_id=_SID, cwd="/w")
        with pytest.raises(panes.SetupStalled) as exc:
            panes.spawn_and_brief_role("AU", card, {"run_id": "r", "workspace": "/w"},
                                       panes.LiveTransport(), cfg=cfg, handle=h,
                                       briefing_for=lambda *_a: "BRIEFING")
        assert "`/model qwen3.7-plus`" in exc.value.line()
        assert b"BRIEFING" not in b"".join(pane.bytes)


# ================================================================ audit rework #1 regressions
def _hold_question(env_loop, monkeypatch, exc, slug: str, rid: str) -> dict:
    """Run a scripted loop whose AU spawn raises ``exc`` once (the real exception a real setup
    produced), let the operator rule, and return the HOLD record the loop wrote."""
    import train_store as ts
    from conveyor_engine import loop, panes, runs
    from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
    from test_conveyor_loop import _depart, _write_card

    _write_card(ts, slug)
    _depart(env_loop, slug, rid)
    drv = HoldDriver(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "branch-ready")]})
    booting: list = []

    def fake_spawn(role, card, ctx, transport, briefing_for=None, **kw):
        if role == "AU" and kw.get("handle") is None:
            raise exc
        booting.append(role)
        return kw.get("handle") or panes.PaneHandle(role=role, runtime="claude",
                                                    session_id=f"{role}-1", cwd="/w")
    monkeypatch.setattr(panes, "spawn_and_brief_role", fake_spawn)
    held: list = []
    operator = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: fixed"),
                          probe=lambda: held.append(runs.get_hold(rid)))

    def sleep(*a):
        operator(*a)
        while booting:
            drv._respond(booting.pop(0))

    eng = _engine(env_loop, slug, rid, drv, sleep=sleep)
    eng.transport = object()
    assert eng.run() == loop.SHIPPED, runs.log_path(rid).read_text(encoding="utf-8")
    return held[0]


class TestAuditRework1StaleToastIsNotThisStepsEffect:
    """[P1] A pick the CLI threw away was confirmed by an OLD matching toast while the status line
    still showed the previous model: the step reported success on the wrong model."""

    def test_the_effect_reader_rejects_a_stale_toast_under_a_contradicting_status_line(self):
        from conveyor_engine import panes
        screen = "\n".join(["• Model changed to gpt-6.1-terra high", "› Ask Codex to do anything",
                            "  GPT-6.1-Sol xhigh · ~/scratch/codex_scratch"])
        assert panes._codex_effect(screen, "gpt-6.1-terra", "high", before=[]) == ""
        no_status = "\n".join(screen.splitlines()[:2])
        assert panes._codex_effect(no_status, "gpt-6.1-terra", "high",
                                   before=["gpt-6.1-terra high"]) == ""       # not new: stale
        assert panes._codex_effect(no_status, "gpt-6.1-terra", "high", before=[]) == "toast"
        fresh = screen.replace("GPT-6.1-Sol xhigh", "GPT-6.1 Terra high")
        assert panes._codex_effect(fresh, "gpt-6.1-terra", "high",
                                   before=["gpt-6.1-terra high"]) == "status"

    def test_a_discarded_pick_under_a_stale_matching_toast_is_not_confirmed(self, codex_pane):
        """The auditor's reproduction: start sol/xhigh, an old "gpt-6.1-terra high" toast on
        screen, the final Enter closes the picker without applying the pick. (With no status line
        the same stale toast is rejected as not new — the effect-reader test above; a codex pane
        draws its status line under its input row, which is how the guard sees its box at all.)"""
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", toasts=("gpt-6.1-terra high",),
                                   final_enter="discard"))
        r = _setup("gpt-6.1-terra", "high")
        assert r.get("ok") is False and r.get("stage") == "confirm", r
        assert not r.get("stalled"), "the picker closed: a confirm miss, logged to the run"
        assert (pane.model, pane.effort, pane.stage) == ("gpt-6.1-sol", "xhigh", None)
        assert "status line shows gpt-6.1-sol xhigh" in r["error"]

    def test_a_real_pick_under_an_old_identical_toast_is_still_confirmed(self, codex_pane):
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", toasts=("gpt-6.1-terra high",)))
        r = _setup("gpt-6.1-terra", "high")
        assert r.get("ok") is True and r.get("confirmed_by") == "toast", r
        assert pane.toasts == ["gpt-6.1-terra high", "gpt-6.1-terra high"]


class TestAuditRework1APickerLeftOpenIsAStall:
    """[P2] The no-op fallback reported success while the reasoning picker was still open (the
    final Enter taken, nothing done); the briefing after it was refused as a plain pop-up."""

    @pytest.mark.parametrize("want", [("gpt-6.1-sol", "xhigh"), ("gpt-6.1-terra", "high")],
                             ids=["no-op", "a-change"])
    def test_the_step_stalls_and_presses_nothing_more(self, want, codex_pane):
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", final_enter="ignore"))
        r = _setup(*want)
        assert r.get("ok") is False and r.get("stalled") is True, r
        assert r.get("stage") == "confirm" and "the picker is still open" in r["error"], r
        assert pane.stage == "effort"
        assert popups.detect(pane.screen, "codex").id == "codex-reasoning-picker"
        assert pane.bytes[-1] == b"\r", "no key after the final Enter the CLI ignored"

    def _stalled(self, codex_pane):
        from conveyor_engine import panes
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", final_enter="ignore"))
        h = panes.PaneHandle(role="AU", runtime="codex", session_id=_SID, cwd="/w")
        with pytest.raises(panes.SetupStalled) as exc:
            panes.spawn_and_brief_role("AU", _STALL_CARD, {"run_id": "r", "workspace": "/w"},
                                       panes.LiveTransport(), cfg={"agents": {}}, handle=h,
                                       briefing_for=lambda *_a: "BRIEFING")
        return pane, exc.value

    def test_spawn_and_brief_raises_SetupStalled_not_a_plain_popup(self, codex_pane):
        pane, exc = self._stalled(codex_pane)
        line = exc.line()
        assert line.startswith("setup stalled: the auditor pane (codex, cx-au)"), line
        assert "`/model gpt-6.1-sol · xhigh`" in line and "the picker is still open" in line
        assert "Select Reasoning Level" in line                      # the screen is quoted
        assert "nothing was typed" not in line
        assert b"BRIEFING" not in b"".join(pane.bytes)

    def test_its_HOLD_names_the_stalled_step(self, codex_pane, env_loop, monkeypatch):
        _pane, exc = self._stalled(codex_pane)
        hold = _hold_question(env_loop, monkeypatch, exc, "popopen", "2026-11-15_0903")
        q = hold["question"]
        assert hold["to"] == "AU" and q.startswith("setup stalled: the auditor pane"), q
        assert "the picker is still open" in q and "will NOT finish it" in q
        assert "answer the pop-up in that pane by hand" not in q


# ================================================================ audit rework #2 regressions
_FAILED_READS = [("ignore", "raise"), ("ignore", "empty"), ("apply", "raise")]


class TestAuditRework2AnUnreadScreenIsEvidenceOfNothing:
    """A screen that could not be read (the capture raised, or came back blank — which is what
    ``holo_terminal.capture`` returns on any failure) is not a closed picker and not a missing
    status line: an already-current pick read that way was confirmed with its picker still open."""

    @pytest.mark.parametrize("final, reads", _FAILED_READS)
    @pytest.mark.parametrize("want", [("gpt-6.1-sol", "xhigh"), ("gpt-6.1-terra", "high")],
                             ids=["no-op", "a-change"])
    def test_the_step_is_an_unverified_stall_and_presses_nothing_more(self, want, final, reads,
                                                                      codex_pane):
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", final_enter=final,
                                   reads_after_final=reads))
        r = _setup(*want)
        assert r.get("ok") is False and r.get("stalled") is True and r.get("unverified") is True, r
        assert r.get("stage") == "confirm" and "could not be read" in r["error"], r
        assert "closed" not in r["error"].split("—")[0], "never claims the picker closed"
        assert pane.bytes[-1] == b"\r", "no key after the final Enter"

    def _stalled(self, codex_pane):
        from conveyor_engine import panes
        pane = codex_pane(Codex169("gpt-6.1-sol", "xhigh", final_enter="ignore",
                                   reads_after_final="raise"))
        h = panes.PaneHandle(role="AU", runtime="codex", session_id=_SID, cwd="/w")
        with pytest.raises(panes.SetupStalled) as exc:
            panes.spawn_and_brief_role("AU", _STALL_CARD, {"run_id": "r", "workspace": "/w"},
                                       panes.LiveTransport(), cfg={"agents": {}}, handle=h,
                                       briefing_for=lambda *_a: "BRIEFING")
        return pane, exc.value

    def test_spawn_and_brief_raises_SetupStalled_saying_it_could_not_verify(self, codex_pane):
        pane, exc = self._stalled(codex_pane)
        line = exc.line()
        assert line.startswith("setup stalled: the auditor pane (codex, cx-au) could not verify "
                               "its setup step `/model gpt-6.1-sol · xhigh`"), line
        assert "could not be read" in line and "(nothing readable)" in line
        assert "nothing was typed" not in line and "drive it by hand" not in exc.remedy("s", "a")
        assert b"BRIEFING" not in b"".join(pane.bytes)

    def test_its_HOLD_names_the_step_and_not_answer_the_popup(self, codex_pane, env_loop,
                                                              monkeypatch):
        _pane, exc = self._stalled(codex_pane)
        hold = _hold_question(env_loop, monkeypatch, exc, "popunread", "2026-11-15_0904")
        q = hold["question"]
        assert hold["to"] == "AU" and q.startswith("setup stalled: the auditor pane"), q
        assert "could not verify" in q and "could not be read" in q and "will NOT finish it" in q
        assert "answer the pop-up in that pane by hand" not in q

    @pytest.mark.parametrize("closer", ["codex", "antigravity", "kimi"])
    @pytest.mark.parametrize("reads", ["raise", "empty"])
    def test_a_picker_closer_never_reads_an_unread_screen_as_closed(self, closer, reads,
                                                                    monkeypatch):
        from conveyor_engine import panes
        keys: list = []

        def cap(_sid, lines=None):
            if reads == "raise":
                raise RuntimeError("capture failed")
            return ""
        monkeypatch.setattr(panes.holo_terminal, "capture", cap)
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id",
                            lambda _sid, **kw: keys.append(kw) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        stall = {"codex": lambda: panes._codex_close_picker("s", stage="effort"),
                 "antigravity": lambda: panes._agy_close_picker("s"),
                 "kimi": lambda: panes._kimi_close_picker("s", stage="model")}[closer]()
        assert stall and stall["stalled"] and stall["unverified"], stall
        assert "could not be read" in stall["error"]
        assert keys == [], "no Esc pressed on a screen nobody read"

    def test_the_opener_says_it_could_not_see_the_picker_open(self, monkeypatch):
        from conveyor_engine import panes
        sent: list = []

        def _send(_sid, **kw):
            sent.append(kw)
            return {"ok": True, "sent": True}

        def cap(_sid, lines=None):
            if any(kw.get("key") == "enter" for kw in sent):
                raise RuntimeError("capture failed")
            return "› /model"
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
        monkeypatch.setattr(panes.holo_terminal, "capture", cap)
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        r = panes._codex_select_model("s", "gpt-6.1-sol", "xhigh")
        assert r.get("stalled") is True and r.get("unverified") is True and r["stage"] == "open", r
        assert "could not be read" in r["error"]
        assert [kw.get("key") or kw.get("text") for kw in sent] == ["ctrl-u", "/model", "enter"]

    def test_no_readable_baseline_means_no_toast_evidence(self):
        from conveyor_engine import panes
        toast_only = "• Model changed to gpt-6.1-terra high\n› Ask Codex to do anything"
        assert panes._codex_effect(toast_only, "gpt-6.1-terra", "high", before=None) == ""
        assert panes._codex_effect(toast_only, "gpt-6.1-terra", "high", before=[]) == "toast"
        status = toast_only + "\n  GPT-6.1 Terra high · ~/scratch/codex_scratch"
        assert panes._codex_effect(status, "gpt-6.1-terra", "high", before=None) == "status"
