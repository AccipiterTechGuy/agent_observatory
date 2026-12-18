"""Picker SIMULATORS for the codex/qwen pane probes — shared by the calibration test files.

A fixture screen proves a PARSER. It cannot prove a WALK: codex's probe opens a second stage per
model and Escapes back, and qwen's probe steps a cursor around a 10-row window over a 25-row list
until the picker wraps. Those are conversations with a live TUI, and the bugs live in them — a
mis-navigation that files one model's efforts under another's name, a walk that stops early and
stores 10 of 25 models under a success stamp.

So these simulators implement the picker STATE MACHINES the tester captured live (2026-07-11), and
the probes drive them exactly as they drive a real pane. They are deliberately mechanical — they
render from a model table rather than replaying a recording — so a test can ask "what if the picker
does NOT scroll?" or "what if this model's reasoning screen never opens?", which is precisely where
the quiet-lie failures hide. The real screens are still pinned, as fixtures, by the parser tests.
"""
from __future__ import annotations

from conveyor_engine import calibration as calib
from conveyor_engine import panes

#: The live codex catalog (fixtures/calibration/codex_model.txt + codex_effort.txt): the reasoning
#: levels DIFFER per model — only sol/terra offer `ultra` — which is why the probe walks all six.
CODEX_EBM = {
    "gpt-5.6-sol":   ["low", "medium", "high", "xhigh", "max", "ultra"],
    "gpt-5.6-terra": ["low", "medium", "high", "xhigh", "max", "ultra"],
    "gpt-5.6-luna":  ["low", "medium", "high", "xhigh", "max"],
    "gpt-5.5":       ["low", "medium", "high", "xhigh"],
    "gpt-5.4":       ["low", "medium", "high", "xhigh"],
    "gpt-5.4-mini":  ["low", "medium", "high", "xhigh"],
}
_CODEX_EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High",
                        "xhigh": "Extra high", "max": "Max", "ultra": "Ultra"}

#: qwen's live picker: 25 rows, and the SAME id appears under more than one provider (MiniMax-M2.5
#: via minimax AND via the token plan) — `/model <id>` takes the first, so the switch list dedupes.
QWEN_25 = ([f"model-{i}" for i in range(1, 20)]
           + ["model-1", "model-2", "model-3", "model-4", "model-5", "model-6"])


def no_settle(monkeypatch):
    """Drop the probes' redraw sleeps — a simulator redraws instantly.

    Every settle the probes wait on, including the RETRY settles: those exist to give a lagging TUI
    real time, and a simulator has no lag. Leaving them in would make the retry paths — the ones the
    round-3/4 regressions exercise hardest — the slowest tests in the suite, for no signal at all.

    Patched on ``calib.probes`` — the module that OWNS them and reads them — never on the
    ``calibration`` facade, whose re-exported copy the probes never look at (B7 split, 2026-07-18).
    """
    for name in ("_PICKER_SETTLE_S", "_QWEN_SCROLL_SETTLE_S", "_CODEX_MOVE_SETTLE_S",
                 "_QWEN_STALL_RETRY_SETTLE_S", "_QWEN_REREAD_SETTLE_S",
                 "_OPENCODE_SETTLE_PAUSE_S", "_AGY_MOVE_SETTLE_S"):
        monkeypatch.setattr(calib.probes, name, 0)


class _SimTransport:
    """Common pane bookkeeping — what was spawned, what was closed (the pane-leak assertion)."""

    def __init__(self):
        self.spawned: list = []
        self.closed: list = []
        self.keys: list = []

    def spawn(self, *, role, runtime, cwd):
        self.spawned.append((runtime, cwd))
        return panes.PaneHandle(role=role, runtime=runtime, session_id=f"sim:{runtime}", cwd=cwd)

    def wait_ready(self, handle, **_kw):
        return True

    def close(self, handle):
        self.closed.append(handle.session_id)
        return {"ok": True}


class GrokPickerSim(_SimTransport):
    """Legacy two stages, or 1.0.46 model -> window -> effort completion.

    Screens are actual captures; applying an effort is tracked as a probe bug.
    """

    def __init__(self, model_screen, effort_screen, window_screen=None):
        super().__init__()
        self.screens = [model_screen, *([window_screen] if window_screen else []), effort_screen]
        self.stage = -1
        self.committed = False

    def send(self, handle, text, **kwargs):
        self.stage = 0 if text.strip() == "/model" else -1
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        if key == "escape":
            self.stage = -1
        elif key == "enter" and self.stage >= 0:
            if self.stage == len(self.screens) - 1:
                self.committed = True
            else:
                self.stage += 1
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        return self.screens[self.stage] if self.stage >= 0 else "prompt"


class CodexPickerSim(_SimTransport):
    """Codex's COMBINED two-stage picker (live 2026-07-11).

    ``/model`` opens stage 1 ("Select Model and Effort"); Enter on a row opens stage 2 ("Select
    Reasoning Level for <slug>") for THAT model; Esc goes back a stage. Nothing is committed until
    Enter on stage 2 — which the probe must never press, and this sim would notice if it did
    (``committed``).
    """

    def __init__(self, ebm=None, *, cursor=0, no_stage2_for=(), esc_closes_all=False):
        super().__init__()
        self.ebm = dict(ebm or CODEX_EBM)
        self.slugs = list(self.ebm)
        self.cursor = cursor
        self.no_stage2_for = set(no_stage2_for)     # a model whose reasoning screen never opens
        # A codex whose Esc closes the WHOLE picker instead of stepping back one stage. The live
        # footer says 'esc to go back', but the walk Escapes once per model, and a probe that dies
        # on a keystroke semantic is a brittle probe — the recovery path must be exercised.
        self.esc_closes_all = esc_closes_all
        self.stage = 0                              # 0 = prompt · 1 = models · 2 = reasoning
        self.committed = None                       # set iff Enter is pressed on stage 2
        self.opens = 0                              # how many times /model opened the picker

    def send(self, handle, text, *, kind="brief", effort=None):
        if text.strip() == "/model":
            self.stage = 1
            self.opens += 1
        else:
            self.stage = 0
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        if key == "escape":
            self.stage = 0 if self.esc_closes_all else max(self.stage - 1, 0)
        elif key == "enter":
            if self.stage == 1:
                self.stage = 2
            elif self.stage == 2:
                self.committed = self.slugs[self.cursor]     # a real model switch — a probe BUG
        elif self.stage == 1 and key in ("down", "up"):
            step = 1 if key == "down" else -1
            self.cursor = max(0, min(len(self.slugs) - 1, self.cursor + step))
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        if self.stage == 1:
            rows = "\n".join(
                f"{'›' if i == self.cursor else ' '} {i + 1}. {slug}"
                f"{' (current)' if i == self.cursor else ''}  A model description."
                for i, slug in enumerate(self.slugs))
            return ("  Select Model and Effort\n"
                    "  Access legacy models by running codex -m <model_name> or in your config.toml\n\n"
                    + rows + "\n\n  Press enter to confirm or esc to go back")
        if self.stage == 2:
            slug = self.slugs[self.cursor]
            if slug in self.no_stage2_for:
                return "> back at the prompt, no picker here"
            rows = "\n".join(f"  {i + 1}. {_CODEX_EFFORT_LABELS[e]}   {e} reasoning depth."
                             for i, e in enumerate(self.ebm[slug]))
            return (f"  Select Reasoning Level for {slug}\n\n{rows}\n\n"
                    "  Press enter to confirm or esc to go back")
        return "> ready"


class QwenPickerSim(_SimTransport):
    """Qwen's SCROLLING ``/model`` picker + its ``/effort`` picker (live 2026-07-11).

    The picker renders a ``window`` of rows over ``models`` and the cursor WRAPS. The knobs are the
    failure modes worth testing: ``wrap=False`` (a picker that stops at the last row instead) and
    ``scroll=False`` (a picker that renders the first window forever — the cursor walks off it, and
    the rows collected look like a complete short list when they are a PREFIX of a long one).
    """

    def __init__(self, models=None, *, window=10, cursor=4, wrap=True, scroll=True,
                 drop_at=None, drop_presses=0,
                 bad_frames=0, no_cursor_frames=0, lie_at=None, lie_shows=None, lie_frames=0,
                 replay_opening_at=None, replay_frames=1, remnant_above=False,
                 efforts=("low", "medium", "high", "xhigh", "max")):
        super().__init__()
        self.models = list(models or QWEN_25)
        self.window = window
        self.cursor = cursor                        # 1-based row number
        self.wrap = wrap
        self.scroll = scroll
        # A LAGGING TUI: while the cursor sits on `drop_at`, the next `drop_presses` Down keys are
        # SWALLOWED (the redraw is mid-scroll and never processes them). This is not a hypothetical —
        # it is the live-reproduced failure: drop_at=window edge is the press that forces the scroll +
        # repaint, i.e. the single most lag-prone keystroke in the whole walk.
        self.drop_at = drop_at
        self.drop_presses = drop_presses
        # A LOADED BOX. Under CPU load the pane's render lags and read_tail catches a frame that is
        # not finished: unparseable (`bad_frames`), painted before the cursor glyph lands
        # (`no_cursor_frames`), or one redraw BEHIND — reporting the cursor on a row it has already
        # left (`lie_at`/`lie_shows`). These are not hypotheticals: the walk was 10/10 idle and 0/4
        # with eight CPU spinners, and the reversed-redraw frame is what let a partial catalog pass as
        # a wrap. Each is consumed by the READ, so it models a transient the way a real one behaves.
        self.bad_frames = bad_frames
        self.no_cursor_frames = no_cursor_frames
        self.lie_at = lie_at                 # when the REAL cursor is on this row…
        self.lie_shows = lie_shows           # …the frame paints the cursor HERE instead
        self.lie_frames = lie_frames
        # THE FOURTH COSTUME (auditor + tester, independently). A lagging pty REPLAYS the OPENING
        # render — the frame in which the cursor sat, by definition, on the row the walk STARTED on.
        # Served once after the cursor has moved past the first window, it hands the walk the exact
        # cursor value that is its only proof of a closed ring, and every completeness check passes:
        # at that instant every row RENDERED has also been STOOD ON. `replay_opening_at` fires it when
        # the real cursor reaches that row. `remnant_above` is the MECHANISM in its purest form: the
        # capture carries the tail of an earlier render ABOVE the live box, so a top-down cursor scan
        # answers with the OLD cursor.
        self.replay_opening_at = replay_opening_at
        self.replay_frames = replay_frames
        self.remnant_above = remnant_above
        self._opening = ""                   # the first model frame we ever rendered
        self.efforts = list(efforts)
        self.screen = "prompt"

    def send(self, handle, text, *, kind="brief", effort=None):
        self.screen = {"/model": "model", "/effort": "effort"}.get(text.strip(), "prompt")
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        if key == "escape":
            self.screen = "prompt"
        elif self.screen == "model" and key in ("down", "up"):
            if key == "down" and self.cursor == self.drop_at and self.drop_presses > 0:
                self.drop_presses -= 1        # swallowed: the cursor does not move, nothing redraws
                return {"ok": True}
            n = len(self.models)
            nxt = self.cursor + (1 if key == "down" else -1)
            if 1 <= nxt <= n:
                self.cursor = nxt
            elif self.wrap:
                self.cursor = 1 if key == "down" else n
            # else: the cursor STOPS at the edge
        return {"ok": True}

    def _model_screen(self) -> str:
        # --- a render that has not finished (the loaded box) ---------------------------------
        if self.bad_frames > 0:
            self.bad_frames -= 1
            return "  ╭─────────────╮\n  │             │\n  ╰─────────────╯"   # half-drawn: no picker
        # --- the pty REPLAYS the opening render (the forged closed ring) ---------------------
        if (self.replay_opening_at is not None and self.cursor == self.replay_opening_at
                and self.replay_frames > 0 and self._opening):
            self.replay_frames -= 1
            return self._opening
        drawn = self.cursor                          # which row the frame PAINTS the cursor on
        if self.no_cursor_frames > 0:
            self.no_cursor_frames -= 1
            drawn = None                             # painted before the cursor glyph landed
        elif self.lie_frames > 0 and self.cursor == self.lie_at:
            self.lie_frames -= 1
            drawn = self.lie_shows                   # one redraw BEHIND: the cursor is not there any more

        n = len(self.models)
        if not self.scroll:
            top = 1                                  # the window never follows the cursor
        elif self.cursor < self.window:
            top = 1
        else:
            top = min(self.cursor - self.window + 1, max(n - self.window + 1, 1))
        rows = "\n".join(
            f"  │ {'›' if i == drawn else ' '} {i:>2}. [openai] [Vendor] "
            f"{self.models[i - 1]} ({self.models[i - 1]})   │"
            for i in range(top, min(top + self.window, n + 1)))
        frame = ("  ╭───────────────────────────────╮\n"
                 "  │ Select Model                  │\n  │                               │\n"
                 + rows
                 + "\n  │                               │\n"
                   "  │ ───────────────────────────── │\n"
                   "  │ Base URL:  https://example/v1 │\n"
                   "  │ API Key:   VENDOR_API_KEY     │\n"
                   "  │ Enter to select, ↑↓ to navigate, Esc to close │\n"
                   "  ╰───────────────────────────────╯")
        if not self._opening:
            self._opening = frame            # the render the cursor started on — the forgeable one
        if self.remnant_above and self._opening is not frame:
            # a pty capture is a SCREEN: the tail of an earlier render can still be sitting above the
            # live box, and a top-down cursor scan would answer with ITS cursor, not the live one.
            return self._opening + "\n" + frame
        return frame

    def _effort_screen(self) -> str:
        rows = "\n".join(f"  │ {'›' if i == 0 else ' '} {i + 1}. {e} — a description of {e}. │"
                         for i, e in enumerate(self.efforts))
        return ("  ╭───────────────────────────────╮\n"
                "  │ > Reasoning Effort (applied across all providers; clamped per model) │\n"
                "  │                               │\n" + rows
                + "\n  │ No effort configured — using the model/provider default. │\n"
                  "  │ (Use Enter to select, Esc to cancel) │\n"
                  "  ╰───────────────────────────────╯")

    def read_tail(self, handle, lines=40):
        if self.screen == "model":
            return self._model_screen()
        if self.screen == "effort":
            return self._effort_screen()
        return "> ready"


#: A small provider-grouped catalog in opencode's own shape: (provider, model, price).
OPENCODE_CATALOG = (
    ("OpenCode Zen", "MiMo V2.5 Free", "Free"),
    ("OpenCode Zen", "Big Pickle", "Free"),
    ("OpenCode Zen", "Hy3 Free", "Free"),
    ("MiniMax (minimax.io)", "MiniMax-M3", ""),
    ("MiniMax (minimax.io)", "MiniMax-M2.7", ""),
    ("Nvidia", "Step 3.7 Flash", ""),
    ("Nvidia", "Nemotron 3 Ultra 550B A55B", ""),
    ("Nvidia", "Whisper Large v3", ""),
)


class OpencodeDialogSim(_SimTransport):
    """opencode's ``/models`` modal: provider-grouped rows, a ``●`` cursor, ↓ walks and WRAPS.

    A fixture proves the parser; only a sim can prove the WALK, and the walk is the whole point here.
    Two live failures are reproduced by the knobs:

      * ``window`` — the modal is a VIEWPORT. The first frame shows only part of the catalog, so a
        probe that reads one frame stores a PREFIX under a success stamp (live: 5 of 97, then 39
        of ~97). The walk has to collect the rows the opening frame never rendered.
      * ``wrap=False`` — a list that STOPS at the last row instead of coming back round. The cursor
        not moving is indistinguishable from a dropped keypress, so the probe must refuse rather than
        call it the end (the qwen lesson).
      * ``bad_frames`` — captures taken while the modal is still painting over the boot logo. These
        parse "successfully" into garbage, which is exactly how a good catalog got overwritten.
    """

    def __init__(self, catalog=None, *, window=None, cursor=0, wrap=True, bad_frames=0):
        super().__init__()
        self.catalog = list(catalog or OPENCODE_CATALOG)
        self.window = window or len(self.catalog)
        self.cursor = cursor                  # 0-based index into catalog
        self.wrap = wrap
        self.bad_frames = bad_frames
        self.screen = "prompt"

    def send(self, handle, text, *, kind="brief", effort=None):
        self.screen = "models" if text.strip() in ("/models", "/model") else "prompt"
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        if key == "escape":
            self.screen = "prompt"
        elif self.screen == "models" and key in ("down", "up"):
            n = len(self.catalog)
            nxt = self.cursor + (1 if key == "down" else -1)
            if 0 <= nxt < n:
                self.cursor = nxt
            elif self.wrap:
                self.cursor = 0 if key == "down" else n - 1
            # else: the cursor STOPS at the edge
        return {"ok": True}

    def _dialog(self) -> str:
        if self.bad_frames > 0:              # still painting over the boot logo
            self.bad_frames -= 1
            return ("Select model                                      esc\n"
                    "  ▀▀▀▀▀▀▀▀   ▄▀▀▄\n\n"
                    "Connect provider ctrl+a")
        half = self.window // 2
        start = max(0, min(self.cursor - half, len(self.catalog) - self.window))
        visible = self.catalog[start:start + self.window]
        out = ["Select model                                      esc", "Search", ""]
        provider = None
        for i, (prov, model, price) in enumerate(visible, start=start):
            if prov != provider:
                out += ["", prov]
                provider = prov
            mark = "●" if i == self.cursor else " "
            out.append(f"{mark} {model:<40}{price}")
        out += ["", "Connect provider ctrl+a"]
        return "\n".join(out)

    def read_tail(self, handle, lines=40):
        return self._dialog() if self.screen == "models" else "> ready"


#: antigravity 1.5.11's live picker (2026-11-18, the operator's screenshots and a private walk):
#: the effort slider belongs to the HIGHLIGHTED row and differs per model — Hydrogen alone has
#: xhigh, Orchestrator and GPT-OSS draw no slider — and Gemini 4 Carbon cannot be selected.
AGY_ROWS = {
    "Gemini 4 Argon":        ["low", "medium", "high"],
    "Gemini 4 Hydrogen":     ["low", "medium", "high", "xhigh"],
    "Orchestrator (Argon)":  [],
    "Gemini 3.8 Flash":      ["low", "medium", "high"],
    "Claude Opus 5.5":       ["low", "medium", "high"],
    "Claude Sonnet 5.5":     ["low", "medium", "high"],
    "GPT-OSS 120B (Medium)": [],
    "Gemini 4 Carbon":       [],
}
AGY_UNSELECTABLE = ("Gemini 4 Carbon",)

#: antigravity 1.5.12 (live 2026-11-19): Gemini 4 Neon is new and first; Orchestrator lost its
#: "(Argon)" and gained a planner chooser drawn under the list when it is highlighted.
AGY_ROWS_1_5_12 = {
    "Gemini 4 Neon":         ["low", "medium", "high"],
    "Gemini 4 Argon":        ["low", "medium", "high"],
    "Gemini 4 Hydrogen":     ["low", "medium", "high", "xhigh"],
    "Orchestrator":          [],
    "Gemini 3.8 Flash":      ["low", "medium", "high"],
    "Claude Opus 5.5":       ["low", "medium", "high"],
    "Claude Sonnet 5.5":     ["low", "medium", "high"],
    "GPT-OSS 120B (Medium)": [],
    "Gemini 4 Carbon":       [],
}
AGY_PLANNERS_1_5_12 = {"Orchestrator": "Planner   [Neon]    Argon"}

#: antigravity 1.5.32 (live 2026-12-18): six rows; Orchestrator draws a Planner chooser AND an
#: Executor row, each with its own effort bar, under the list.
AGY_ROWS_1_5_32 = {
    "Gemini 4 Neon":     ["low", "medium", "high", "xhigh"],
    "Gemini 4 Carbon":   ["low", "medium", "high"],
    "Gemini 4 Hydrogen": ["low", "medium", "high", "xhigh"],
    "Orchestrator":      [],
    "Claude Opus 5.5":   ["low", "medium", "high"],
    "Claude Sonnet 5.5": ["low", "medium", "high"],
}
AGY_PLANNERS_1_5_32 = {"Orchestrator": [
    "▸ Planner   ◂ [Gemini 4 Neon] ▸      1 of 3    Effort    ●━━━━━━━●━━━━━━━◉───────○    high",
    "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━━━━━●━━━━━━━◉───────○    high",
]}
AGY_PLANNER_HINT_1_5_32 = "←/→ Planner  tab Next Field"


class AgyPickerSim(_SimTransport):
    """antigravity's ``Switch Model`` picker: a ``window`` of rows over the list (``[a–b of n
    items]`` when it scrolls), a cursor that WRAPS, the highlighted row's own effort slider, and a
    footer without ``enter Select`` on a row that cannot be picked. Enter commits (a probe BUG)."""

    def __init__(self, rows=None, *, cursor=0, window=None, unselectable=AGY_UNSELECTABLE,
                 stale_reads=0, refuse_down_at=None, wrap=True, counter_above=False,
                 page_jump=False, torn_reads=0, transcript="", planners=None,
                 planner_hint="←/→/tab Planner"):
        super().__init__()
        # failure modes (audit 2026-11-18): after each key, the next ``stale_reads`` reads show the
        # OLD frame; ``torn_reads`` reads show the new cursor under the OLD row's slider; a Down on
        # row ``refuse_down_at`` is refused by the guard; ``wrap=False`` clamps at the ends;
        # ``page_jump`` scrolls a whole window at a time; ``counter_above`` draws the
        # ``[a–b of n items]`` counter between the Search box and the rows; ``transcript`` is text
        # drawn above the picker.
        self.stale_reads, self.torn_reads = stale_reads, torn_reads
        self.refuse_down_at, self.wrap = refuse_down_at, wrap
        self.counter_above, self.page_jump, self.transcript = counter_above, page_jump, transcript
        # antigravity 1.5.12: a row with a PLANNER chooser (Orchestrator) draws
        # ``Planner   [Neon]    Argon`` under the list and ``←/→/tab Planner`` in the hint
        self.planners = dict(planners or {})
        # antigravity 1.5.32: a planner value may be a LIST of control lines (``▸ Planner ◂ […] ▸``,
        # ``Executor …``), drawn after a blank line, with ``←/→ Planner  tab Next Field`` in the hint
        self.planner_hint = planner_hint
        self._stale = self._torn = 0
        self._last_frame = None
        self._prev_cursor = cursor
        self.rows = dict(rows or AGY_ROWS)
        self.names = list(self.rows)
        self.current = cursor
        self.cursor = cursor
        self.window = window or len(self.names)
        self.top = max(0, min(cursor, len(self.names) - self.window))
        self.unselectable = set(unselectable)
        self.open = False
        self.committed = None

    def send(self, handle, text, **kwargs):
        self.open = text.strip() == "/model"
        if self.open:
            self.cursor = self.current
            self.top = max(0, min(self.cursor, len(self.names) - self.window))
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        if not self.open:
            return {"ok": True}
        n = len(self.names)
        if key == "escape":
            self.open = False
        elif key == "enter":
            self.committed = self.names[self.cursor]
        elif key in ("down", "up"):
            if key == "down" and self.refuse_down_at is not None \
                    and self.names[self.cursor] == self.names[self.refuse_down_at]:
                return {"ok": False, "error": "refused: pop-up guard"}
            self._last_frame = self._render(self._prev_cursor_frame())
            self._prev_cursor = self.cursor
            nxt = self.cursor + (1 if key == "down" else -1)
            self.cursor = nxt % n if self.wrap else max(0, min(n - 1, nxt))
            if self.page_jump and not (self.top <= self.cursor < self.top + self.window):
                self.top = (self.cursor // self.window) * self.window
                self.top = min(self.top, max(0, n - self.window))
            elif self.cursor < self.top:
                self.top = self.cursor
            elif self.cursor >= self.top + self.window:
                self.top = self.cursor - self.window + 1
            self._stale, self._torn = self.stale_reads, self.torn_reads
        return {"ok": True}

    def _prev_cursor_frame(self):
        return {"cursor": self.cursor, "slider_of": self.cursor, "top": self.top}

    def read_tail(self, handle, lines=40):
        if not self.open:
            return ("─" * 60 + "\n> Auto mode: edits & safe commands auto-approved (shift+tab to "
                    "cycle)\n" + "─" * 60 + "\n? for shortcuts")
        if self._stale and self._last_frame is not None:
            self._stale -= 1
            return self._last_frame
        frame = {"cursor": self.cursor, "slider_of": self.cursor, "top": self.top}
        if self._torn:
            self._torn -= 1
            frame["slider_of"] = self._prev_cursor
        return self._render(frame)

    def _render(self, frame):
        prompt = ("─" * 60 + "\n> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
                  + "─" * 60)
        cursor, top = frame["cursor"], frame["top"]
        out = ([self.transcript] if self.transcript else []) + [
            prompt, "Switch Model", "  Search:", "          " + "─" * 20]
        counter = (f"  [{top + 1}–{min(len(self.names), top + self.window)} of "
                   f"{len(self.names)} items]") if self.window < len(self.names) else None
        if counter and self.counter_above:
            out.append(counter)
        for i in range(top, min(len(self.names), top + self.window)):
            name = self.names[i]
            mark = "> " if i == cursor else "  "
            out.append(f"{mark}{name}{'        (current)' if i == self.current else ''}")
        if counter and not self.counter_above:
            out.append(counter)
        name = self.names[cursor]
        efforts = self.rows[self.names[frame["slider_of"]]]
        if efforts:
            out.append("  Effort  ◂      ●━━━━━━━━━━◉──────────○      ▸")
            out.append("                " + "      ".join(efforts))
            out.append("            Balanced speed and reasoning quality for most tasks")
        elif name in self.planners:
            ctl = self.planners[name]
            if isinstance(ctl, (list, tuple)):
                out.extend(["", *ctl, ""])
            else:
                out.append(f"  {ctl}")
        elif name in self.unselectable:
            out.append(f"  Unavailable · {name} is currently available to Ultra plan subscribers.")
        keys = "Keyboard: ↑/↓ Navigate"
        if efforts:
            keys += "  ←/→ Effort"
        elif name in self.planners:
            keys += "  " + self.planner_hint
        if name not in self.unselectable:
            keys += "  enter Select"
        out.append(keys + "  esc Go Back")
        return "\n".join(out)
