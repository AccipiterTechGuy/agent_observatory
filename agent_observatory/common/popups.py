"""popups.py — THE ONE CATALOGUE of CLI pop-ups, and the one function that answers them.

WHY (train run 2026-11-12_0001, claude 2.1.322, macOS). The boot gate answered claude's trust menu,
then claude drew a NEW modal — "Try the new fullscreen renderer?" (❯ 1. Yes, try it / 2. Not now).
Nothing knew it. ``wait_ready`` timed out and "proceeded anyway", the first setup line
(``/model opus`` + Enter) was typed INTO the modal, its Enter picked "Yes, try it", and claude wrote
``"tui": "fullscreen"`` into the operator's global ``~/.claude/settings.json``. Every claude session
on the machine changed, and the run log said nothing. It was the fourth incident of one class: the
codex update menu (run 2026-07-14_0004), the inverted second trust menu (claude 2.1.222), the
antigravity unnumbered menu (run 2026-08-04_0001), the claude 2.1.306 redraw onto "No, exit".

The class, fixed once:

* **No blind keys.** :func:`detect` reads a screen and says one of three things — no pop-up
  (``none``), a pop-up this catalogue knows (``known``, with its rows, cursor and target row), or a
  pop-up nobody has catalogued (``unknown``). An automated sender types nothing into ``unknown``.
* **One catalogue.** :data:`CATALOGUE` below is plain data: every pop-up the suite answers or
  navigates, with the row it answers BY TEXT (never by number or cursor position).
* **One answering function.** :func:`answer` — wait for the menu to hold still, move the cursor onto
  the target row by text, VERIFY the cursor is there, only then Enter, then look again (another
  pop-up may follow). It never presses a key on a screen it has not matched.
* **Adding a pop-up is data.** A new CLI pop-up is one :class:`Popup` entry below plus one fixture
  test (``tests/test_popup_guard.py``). ``docs/reference/POPUP_GUARD.md`` says how, and how the
  operator drives a run the guard stopped (an ENGINE ERROR, never a HOLD) to its end.

Home: ``common/`` because three layers that must not import each other all consult it — the train
(``conveyor_engine``), the observatory's send funnel (``observatory.actions``) and the loop engine
(``loop_engine.sender``). This module is pure: no I/O of its own; :func:`answer` reads and presses
through the callables it is handed.
"""
from __future__ import annotations

import contextvars
import re
import time
import dataclasses
from dataclasses import dataclass, field
from typing import Callable, Optional

from common.redact import REDACTED, redact

# --------------------------------------------------------------------------- the kinds
#: The pop-up kinds. ``trust`` / ``decline-upsell`` / ``safe-choice`` are ANSWERED by the boot gate
#: and the send gate; ``update-preflight-only`` is answered ONLY by the departure pre-flight (a role
#: pane meeting it stops and asks); ``picker`` is a menu the suite opens ON PURPOSE and navigates to
#: a row the caller names (a model / effort list) — it has no fixed answer. ``dismiss`` is a menu
#: whose every row starts something the suite must not start, so its safe answer is no row at all:
#: Esc, which closes it and picks nothing (the codex content filter's "choose a rewrite" menu —
#: each row starts a NEW chat).
TRUST = "trust"
DECLINE_UPSELL = "decline-upsell"
SAFE_CHOICE = "safe-choice"
UPDATE_PREFLIGHT_ONLY = "update-preflight-only"
PICKER = "picker"
DISMISS = "dismiss"
KINDS = (TRUST, DECLINE_UPSELL, SAFE_CHOICE, UPDATE_PREFLIGHT_ONLY, PICKER, DISMISS)
#: The kinds the boot gate and the send gate answer on their own.
ANSWERABLE = (TRUST, DECLINE_UPSELL, SAFE_CHOICE, DISMISS)
#: The one key that answers a ``dismiss`` pop-up (the funnel's key label).
DISMISS_KEY = "Escape"
#: Owner rule (2026-12-15): ONLY A RECOGNISED POP-UP changes what an automated sender does. A
#: screen the guard does not recognise (``unknown``: an odd box, a half-redrawn screen, text in
#: the box the suite did not type) is no error and no hold: the engine sends its message and
#: presses Enter as normal, and the delivery gate (AND, then OR) judges whether it went. The
#: sighting is still written to the pop-up log. Run 2026-12-15_0001 was held 40 min because
#: antigravity's redraw painted a reply fragment (``> sed; CHECKL``) into its input-box row.
#: Set True to go back to refusing every unknown screen.
UNKNOWN_BLOCKS = False


@dataclass(frozen=True)
class Popup:
    """One catalogue entry. Plain data — a new pop-up needs no new code.

    ``match``: phrases that must ALL be on screen (compared whitespace-stripped and lower-cased, the
    way :func:`flat` does — so a live pyte render and an ANSI-stripped log match alike).
    ``options``: the menu's row labels as the CLI draws them (any order). ``answer``: the label of the
    row to select — matched BY TEXT; ``""`` for a picker (the caller names the row) and for a
    ``dismiss`` entry, which is answered by :data:`DISMISS_KEY` and never by a row: its
    ``options`` hold only the rows the CLI always draws (its other rows change every time), and
    the LAST of them anchors the block — it is found, never selected.
    ``runtimes``: the CLIs that draw it (``()`` = any).
    ``changes_settings``: whether answering it (with ANY row) can write the CLI's user settings.
    ``first_seen`` / ``evidence``: the CLI version and the run id or fixture that proves the shape.
    ``over_composer``: the CLI draws this pop-up ABOVE a composer that stays on screen (hermes,
    grok, opencode pickers) — so a composer below it does not mean "transcript".
    ``bottom``: (pickers) how the picker's block ENDS — a line starting with one of these (its own
    footer, its last row). (dismiss entries) the footer that must be the first line under the
    rows; and ``match[0]`` is the entry's question, at most two lines above its first row
    (:func:`_dismiss_block_is_live`). A picker counts only when its block is the ACTIVE one: its header is
    there, its bottom line is there, and no other menu is drawn after it (audit rework #3: a stale
    "Select model" header above a different, unknown menu must not authorise a key into it).
    ``layout``: (pickers) how its rows are drawn — ``numbered`` (``❯ 1. …``), ``cursor`` (a cursor
    on one worded row, its siblings in the same column) or ``plain`` (no textual cursor at all: a
    slider, or a list highlighted only by colour). A block whose rows are drawn otherwise is not
    this picker.
    ``lead``: (pickers) the ONLY lines that may stand between the picker's header and its first row
    besides blank/border lines — regexes on the line's lower-cased text, taken from the real
    screens (audit rework #4: a stale header, then ANOTHER menu's question and rows, then a footer
    that menu shares with the picker, must not read as the picker).
    ``lead_rule``: (pickers) the lead may also hold a BARE rule — ``─`` cells and spaces only, no
    box corner or edge — directly UNDER one of the declared ``lead`` lines (antigravity 1.5.11
    underlines its ``Search:`` box). A corner (``╭──╮``) still opens a nested box, and a rule
    anywhere else still splits the block (audit 2026-11-18 #4).
    """
    id: str
    runtimes: tuple
    match: tuple
    options: tuple
    answer: str
    kind: str
    changes_settings: bool
    first_seen: str
    evidence: str
    note: str = ""
    over_composer: bool = False
    bottom: tuple = ()
    layout: str = ""
    lead: tuple = ()
    lead_rule: bool = False
    #: (pickers) unnumbered lines the picker draws among or under its rows -- regexes on the
    #: line's lower-cased text (:func:`_line_label`). Neither a row nor a second menu: claude
    #: 2.1.326 draws ``▸   More models`` under its numbered model rows, and the ``▸`` read as a
    #: cursor, so the whole picker was unknown and even its Esc was refused (2026-11-19).
    extra_rows: tuple = ()
    #: When True, ``answer`` may match a row with a single-space inline suffix (``codex-update-menu``'s
    #: ``Update now (runs …)``). Default False: a row's label before a 2+-space column gap must match
    #: the option text exactly (or a ``<slot>`` template), so a prefix like ``Keep current model`` can
    #: never select a longer option like ``Keep current model (never show again)``.
    answer_prefix: bool = False
    #: When True, the answer row must match ``answer`` IN FULL (never discarding text after 2+ spaces
    #: or wrapped continuation lines under it), must be uniquely matched among the rows, every row in
    #: the menu must match ``options``, and the active block must be anchored directly under its
    #: identity lines and above ``bottom`` with a cursor and no busy line below.
    exact_answer: bool = False
    #: (row-answered entries) OPT-IN: the CLI draws this pop-up IN PLACE OF its input box and keeps
    #: only its own hint footer below it (antigravity's ``? for shortcuts``, 2026-12-16) — a hint
    #: :func:`_composer_below` otherwise reads as a ready composer, making the pop-up "transcript".
    #: With hints given, require a single bracket row with the complete heading and choice row
    #: from ``match`` immediately together (ignoring blank lines), then ONE line that starts with
    #: one of these hints and is not a menu, a busy sign or an input box (:func:`_only_footer_below`).
    #: The rest of that line (model, effort, extra status fields) is never matched by name.
    #: Empty (the default): the composer check is exactly as before.
    footer_below: tuple = ()


# ============================================================================ THE CATALOGUE
#: Every pop-up the suite knows. ORDER MATTERS only where two entries match the same screen (a
#: runtime-specific entry is listed before a looser one). Add an entry + a fixture test; nothing else.
CATALOGUE: tuple = (
    # ------------------------------------------------------------------ trust / consent menus
    Popup(id="claude-trust-folder", runtimes=("claude",),
          match=("yes, i trust this folder", "no, exit"),
          options=("Yes, I trust this folder", "No, exit"),
          answer="Yes, I trust this folder", kind=TRUST, changes_settings=True,
          first_seen="claude 2.1.222 (numbered, affirmative first); 2.1.306 and 2.1.322 unnumbered, "
                     "'No, exit' first and under the cursor",
          evidence="run 2026-10-30_0004; tests/fixtures/popups/claude_2.1.322_trust_then_upsell.ansi",
          note="claude records the folder as trusted in ~/.claude.json (projects) — its own bookkeeping"),
    Popup(id="claude-trust-repository", runtimes=("claude",),
          match=("yes, i trust this repository", "no, exit"),
          options=("Yes, I trust this repository", "No, exit"),
          answer="Yes, I trust this repository", kind=TRUST, changes_settings=True,
          first_seen="claude 2.1.354: the trust menu says 'repository' when the pane opens in a git "
                     "WORKTREE or a subfolder (every train role pane), 'folder' at the repo root; "
                     "'No, exit' first and under the cursor",
          evidence="run 2026-12-23_0003; tests/fixtures/popups/claude_2.1.358_trust_repository.ansi",
          note="claude records the repository's main folder as trusted, so its later worktrees do "
               "not ask again"),
    Popup(id="claude-bypass-consent", runtimes=("claude",),
          match=("yes, i accept", "no, exit"),
          options=("No, exit", "Yes, I accept"),
          answer="Yes, I accept", kind=TRUST, changes_settings=True,
          first_seen="claude 2.1.222 — the INVERTED second menu: 'No, exit' is row 1 and selected",
          evidence="tests/test_boot_trust_confirm.py TRUST_2",
          note="the bypass-permissions consent; accepting is recorded by claude in its own config"),
    Popup(id="codex-trust-directory", runtimes=("codex",),
          match=("do you trust the contents of this directory", "yes, continue"),
          options=("Yes, continue", "No, quit", "No, exit"),
          answer="Yes, continue", kind=TRUST, changes_settings=True,
          first_seen="codex 0.144 (numbered; a stray '2' selects the decline and QUITS)",
          evidence="run 2026-07-11_0002; tests/fixtures/calibration/codex_trust_prompt.txt",
          note="codex appends [projects.\"<cwd>\"] trust_level = \"trusted\" to ~/.codex/config.toml"),
    Popup(id="codex-folder-access", runtimes=("codex",),
          match=("trust this folder?", "1. trust and continue", "2. back to agent command center"),
          options=("Trust and continue", "Back to Agent Command Center"),
          answer="Trust and continue", kind=TRUST, changes_settings=True,
          first_seen="codex 0.169.0 ('Folder access', numbered, cursor on 1; drawn ~6 s after "
                     "boot, AFTER the input box — the old wording above is gone)",
          evidence="tests/fixtures/popups/codex_0.169.0_trust_prompt.txt (live 2026-11-18)",
          note="codex saves the trust for the folder's git ROOT in ~/.codex/config.toml (it says so "
               "on screen for a subfolder)"),
    Popup(id="antigravity-trust-folder", runtimes=("antigravity",),
          match=("yes, i trust this folder", "no, exit"),
          options=("Yes, I trust this folder", "No, exit"),
          answer="Yes, I trust this folder", kind=TRUST, changes_settings=True,
          first_seen="antigravity (2026-08-09): UNNUMBERED rows, no footer",
          evidence="run 2026-08-04_0001; tests/test_boot_trust_confirm.py AGY_TRUST"),
    # ------------------------------------------------------------- update (pre-flight only)
    # Matched VAGUELY (operator, 2026-11-18): a codex menu with an "Update now" ROW is this menu,
    # whatever its title and its other rows say — codex rewords it between releases (0.144.3
    # "Update available!", 0.169.0 "Update available · 0.169.0 → 0.170.0", the row now carrying the
    # install command). The row itself is still matched BY TEXT before anything is pressed, and only
    # the pre-flight may press anything (kind).
    Popup(id="codex-update-menu", runtimes=("codex",),
          match=("update now",),
          options=("Update now", "Skip", "Skip until next version"),
          answer="Update now", kind=UPDATE_PREFLIGHT_ONLY, changes_settings=False,
          first_seen="codex 0.144.3; reworded in 0.169.0 (live 2026-11-18)",
          evidence="run 2026-07-14_0004; tests/fixtures/preflight/codex_update_menu_screen.txt; "
                   "tests/fixtures/popups/codex_0.169.0_update_menu.txt",
          note="accepting runs `npm install -g @openai/codex` and codex EXITS — only the departure "
               "pre-flight's scratch pane may accept it; a role pane meeting it stops and asks",
          answer_prefix=True),
    # ------------------------------------------------------------------ upsells / promos
    Popup(id="codex-rate-limit-model-switch", runtimes=("codex",),
          match=("approaching rate limits", "for lower credit usage", "keep current model"),
          options=("Switch to <model>", "Keep current model",
                   "Keep current model (never show again)"),
          answer="Keep current model", kind=DECLINE_UPSELL, changes_settings=True,
          bottom=("enter select · esc back",),
          exact_answer=True,
          first_seen="codex 0.171.0 (run 2026-11-26_0001) and 0.172.0 (run 2026-11-27_0001)",
          evidence="tests/fixtures/popups/codex_0.171.0_rate_limit_model_switch.txt "
                   "(pyte render of the raw ptyd snapshot from run 2026-11-26_0001, trimmed to "
                   "the end of the reply + pop-up + footer and scrubbed); also seen verbatim on "
                   "codex 0.172.0 in run 2026-11-27_0001 (01:30:14)",
          note="drawn when a codex turn ends as quota runs low. Row 1 ('Switch to <model>') "
               "switches the seat away from its loadout model and can write settings; row 2 "
               "('Keep current model') keeps the current model and writes nothing; row 3 "
               "('Keep current model (never show again)') writes codex settings and hides future "
               "reminders the owner wants to keep seeing — never select row 1 or row 3"),
    Popup(id="claude-fullscreen-renderer-upsell", runtimes=("claude",),
          match=("try the new fullscreen renderer", "yes, try it", "not now"),
          options=("Yes, try it", "Not now"),
          answer="Not now", kind=DECLINE_UPSELL, changes_settings=True,
          first_seen="claude 2.1.322 (shown after the trust menu on boot)",
          evidence="run 2026-11-12_0001; tests/fixtures/popups/claude_2.1.322_trust_then_upsell.ansi",
          note="'Yes, try it' writes \"tui\": \"fullscreen\" to ~/.claude/settings.json"),
    Popup(id="claude-limit-panel", runtimes=("claude",),
          match=("What do you want to do?", "Stop and wait for limit to reset"),
          options=("Stop and wait for limit to reset", "Stop and wait for the limit to reset",
                   "Upgrade your plan"),
          answer="Stop and wait for limit to reset", kind=DECLINE_UPSELL, changes_settings=False,
          first_seen="claude (live pane f8d1900c1937, 2026-07-31)",
          evidence="loop_engine/cli_quirks.py; loop_engine/tests/test_claude_limit_panel.py",
          note="the session-limit panel; 'Upgrade your plan' is the upsell"),
    Popup(id="kimi-cache-expired-panel", runtimes=("kimi",),
          match=("Cache expired", "Compact and continue"),
          options=("Compact and continue", "Start a new session", "Continue as-is",
                   "Don't ask me again"),
          answer="Compact and continue", kind=SAFE_CHOICE, changes_settings=True,
          first_seen="kimi (live pane 8e5884960547, 2026-08-10)",
          evidence="loop_engine/cli_quirks.py; loop_engine/tests/test_kimi_cache_panel.py",
          note="'Don't ask me again' is a durable setting; 'Compact and continue' is not"),
    # ---------------------------------------------------- dismiss (Esc closes it, no row picked)
    Popup(id="codex-content-filter-rewrite-menu", runtimes=("codex",),
          # Identified by the lines next to its rows: the notice above them ("This content can’t
          # be shown", then a reason that differs by topic) can scroll off a short pane.
          match=("you can choose a rewrite to start a new chat with your earlier context",
                 "give feedback"),
          options=("Give feedback",),
          answer="", kind=DISMISS, changes_settings=False,
          bottom=("enter select · esc back",),
          first_seen="codex 0.171.0 (train runs 2026-11-21_0002 and 2026-11-22_0002, three times "
                     "in two auditor panes; 'ⓘ This content can’t be shown', three rewrite rows "
                     "worded new each time, then '4. Give feedback', footer "
                     "'enter select · esc back')",
          evidence="tests/fixtures/popups/codex_0.171.0_content_filter_menu.txt, "
                   "tests/fixtures/popups/codex_0.171.0_content_filter_menu_b.txt",
          note="drawn when codex's content filter stops a reply, which ends the turn. Every "
               "rewrite row starts a NEW chat (the role would lose its briefing) and 'Give "
               "feedback' opens a report to the vendor; Esc closes it and keeps the same chat. The train then "
               "tells the role to carry on (conveyor_engine.loop, at most twice per turn)"),
    Popup(id="antigravity-cli-survey", runtimes=("antigravity",),
          match=("how's the cli experience so far", "[0] skip"),
          options=("Good", "Fine", "Bad", "Skip"),
          answer="Skip", kind=DECLINE_UPSELL, changes_settings=False,
          first_seen="antigravity (run 2026-07-29_0001)",
          evidence="loop_engine/cli_quirks.py (the survey-over-banner quirk)",
          note="a one-line BRACKET menu: '[1] Good  [2] Fine  [3] Bad  [0] Skip'"),
    Popup(id="antigravity-cli-survey-over-footer", runtimes=("antigravity",),
          match=("How's the CLI experience so far? Help us improve:",
                 "[1] Good  [2] Fine  [3] Bad  [0] Skip"),
          options=("Good", "Fine", "Bad", "Skip"),
          answer="Skip", kind=DECLINE_UPSELL, changes_settings=False,
          first_seen="antigravity (train run 2026-12-16_0001, after its quota banner)",
          evidence="tests/fixtures/popups/antigravity_2026-12-17_survey_over_footer.txt",
          note="the same survey drawn IN PLACE of the input box, only the '? for shortcuts' hint "
               "under it — read as a ready composer, so 'antigravity-cli-survey' did not match and a "
               "QUOTA WAIT never answered it (8 h). Pressing '0' closed it and brought the empty box "
               "back, the '0' not typed into it (operator, 2026-12-17).",
          # The idle hint the footer line starts with. What follows it (the right-aligned
          # "auto · <model> · <effort> · …" status) is NEVER matched by name: any model, effort or
          # extra field reads — only a menu, a busy sign or an input box below refuses
          # (:func:`_only_footer_below`).
          footer_below=("? for shortcuts",)),
    # ------------------------------------------------------------- pickers (opened on purpose)
    Popup(id="claude-model-picker", runtimes=("claude",),
          match=("select model", "switch between claude models"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="claude 2.1.x",
          evidence="tests/fixtures/calibration/claude_model.txt",
          note="'/model' — the pick becomes the default for new sessions; 2.1.326 adds an "
               "unnumbered '▸ More models' row under the numbered ones",
          bottom=("Enter to set as default",),
          layout="numbered", lead=(), extra_rows=(r"^(?:▸\s*)?more models$",)),
    Popup(id="claude-effort-picker", runtimes=("claude",),
          match=("effort", "faster", "smarter", "←/→ to adjust"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="claude 2.1.x",
          evidence="tests/fixtures/calibration/claude_effort.txt",
          bottom=("←/→ to adjust",),
          layout="plain", lead=()),
    Popup(id="codex-model-picker", runtimes=("codex",),
          match=("select model and effort",), options=(), answer="",
          kind=PICKER, changes_settings=True,
          first_seen="codex 0.144.1; footer 'enter select · esc back' in 0.167.2 and 0.169.0",
          evidence="tests/fixtures/calibration/codex_model.txt, "
                   "tests/fixtures/popups/codex_0.169.0_model_picker.txt",
          note="the 0.167.2 / 0.169.0 footer, seen live 2026-11-15 (card "
               "codex-model-step-blocked-by-pop-up-guard): without it the picker the suite "
               "opens read as an unknown pop-up and every navigation key was refused",
          bottom=("Press enter to confirm or esc to go back", "enter select · esc back"),
          layout="numbered", lead=(r"^access legacy models",)),
    Popup(id="codex-reasoning-picker", runtimes=("codex",),
          match=("select reasoning level",), options=(), answer="",
          kind=PICKER, changes_settings=True,
          first_seen="codex 0.144.1; footer 'enter default · s session · esc back' in 0.167.2 "
                     "and 0.169.0",
          evidence="tests/fixtures/calibration/codex_effort.txt, "
                   "tests/fixtures/popups/codex_0.169.0_reasoning_picker.txt",
          note="Enter saves the pick as codex's global default ('s' = this session only — a "
               "text key the guard never types)",
          bottom=("Press enter to confirm or esc to go back",
                  "enter default · s session · esc back"),
          layout="numbered", lead=()),
    Popup(id="antigravity-model-picker", runtimes=("antigravity",),
          match=("switch model", "keyboard:"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="antigravity (2026-07-07)",
          evidence="tests/fixtures/calibration/antigravity_model.txt, "
                   "tests/fixtures/calibration/antigravity_1.5.11_model.txt",
          note="1.5.11 (live 2026-11-18) draws a 'Search:' box and its underline between the "
               "header and the rows, and a short pane a '[1–6 of 8 items]' counter: without these "
               "leads the picker the suite opens read as an unknown pop-up",
          bottom=("Keyboard:",),
          layout="cursor",
          lead=(r"^search:", r"^\[\s*\d+\s*[–-]\s*\d+ of \d+(?: items?)?\s*\]$"),
          lead_rule=True),
    Popup(id="kimi-model-picker", runtimes=("kimi",),
          match=("select a model", "enter select"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="kimi 0.28.1",
          evidence="tests/fixtures/calibration/kimi_model.txt",
          bottom=("Thinking",),
          layout="cursor", lead=(r"^all\b",)),
    Popup(id="qwen-model-picker", runtimes=("qwen",),
          match=("select model", "modality:", "context window:", "enter to select"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="qwen (2026-07)",
          evidence="tests/fixtures/calibration/qwen_model.txt",
          note="identified by its model-detail panel, never by its footer alone (a qwen upsell "
               "can share 'Enter to select · Esc to close')",
          bottom=("Enter to select",),
          layout="numbered", lead=()),
    Popup(id="hermes-provider-picker", runtimes=("hermes",),
          match=("model picker", "select provider"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="hermes (2026-10-08)",
          evidence="tests/fixtures/calibration/hermes_provider_20261008.txt, hermes_model.txt",
          over_composer=True,
          bottom=("Cancel",),
          layout="cursor", lead=(r"^current:",)),
    Popup(id="hermes-model-picker", runtimes=("hermes",),
          match=("model picker", "select a model"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="hermes (2026-10-08)",
          evidence="tests/fixtures/calibration/hermes_models_*.txt", over_composer=True,
          bottom=("Cancel",),
          layout="cursor", lead=(r"^current:",)),
    Popup(id="grok-model-picker", runtimes=("grok",),
          match=("/model <model>", "(current)"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="grok (2026-10-08)",
          evidence="tests/fixtures/calibration/grok_model_20261008.txt, grok_model_picker.txt",
          note="the list is drawn above the composer, whose argument hint names it",
          over_composer=True,
          bottom=("/model",),
          layout="cursor", lead=()),
    Popup(id="grok-window-picker", runtimes=("grok",),
          match=("(active)", "tokens", "/model grok"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="grok (2026-10-08)",
          evidence="tests/fixtures/calibration/grok_window_20261008.txt", over_composer=True,
          bottom=("/model",),
          layout="cursor", lead=()),
    Popup(id="grok-effort-picker", runtimes=("grok",),
          match=("(active)", "medium", "low", "/model grok"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="grok (2026-10-08)",
          evidence="tests/fixtures/calibration/grok_effort_20261008.txt, grok_effort_picker.txt",
          over_composer=True,
          bottom=("/model",),
          layout="cursor", lead=()),
    Popup(id="opencode-model-dialog", runtimes=("opencode",),
          match=("select model", "connect provider"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="opencode (2026-07)",
          evidence="tests/fixtures/calibration/opencode_model_dialog.txt", over_composer=True,
          bottom=("Connect provider",),
          layout="plain", lead=()),
    Popup(id="qwen-effort-picker", runtimes=("qwen",),
          match=("reasoning effort", "applied across all providers"), options=(), answer="",
          kind=PICKER, changes_settings=True, first_seen="qwen (2026-10-08)",
          evidence="tests/fixtures/calibration/qwen_effort.txt",
          bottom=("(Use Enter to select",),
          layout="numbered", lead=()),
)


def entry(popup_id: str) -> Optional[Popup]:
    """The catalogue entry called ``popup_id`` (``None`` if there is none)."""
    return next((p for p in CATALOGUE if p.id == popup_id), None)


# ===================================================================== shared wordings
# The TRUST/CONSENT family's wordings, DERIVED from the entries above — the only copy. The boot
# gate (``conveyor_engine.panes``), calibration's scratch panes and the pre-flight all read these;
# none of them keeps a list of its own any more.
def _trust_entries() -> tuple:
    return tuple(p for p in CATALOGUE if p.kind == TRUST)


#: Phrases that say "a trust/consent menu is up" (any one of them). The affirmative labels plus the
#: two question lines the CLIs draw.
TRUST_MARKERS: tuple = tuple(dict.fromkeys(
    ["trust the contents", "trust this folder"]
    + [p.answer.lower() for p in _trust_entries()]))
#: Words that mark a row as the DECLINE of a trust menu (a bare Enter there QUITS the CLI).
TRUST_DECLINE: tuple = ("no, exit", "no, quit", "don't trust", "do not trust")
#: A line worded like a trust-menu OPTION (anchored) — the unnumbered-row fallback's test.
TRUST_OPTION_RE = re.compile(r"^(yes|no|don'?t|do not|trust|accept|exit|quit)\b")


# ============================================================================ the screen
#: How long a menu must hold still before a key goes in (claude 2.1.306 redraws its trust menu
#: while it boots; the redraw puts the cursor back on its default row — run 2026-10-30_0004).
SETTLE_S = 1.5
#: How much of the screen is read for a pop-up: ALL of its visible non-blank lines, bounded (ptyd's
#: tallest grid). Every rule below is anchored to the ACTIVE block — the last menu on the screen —
#: so a transcript far above never decides anything; but a long menu's first rows do. (Audit
#: rework #4: a 30-option menu cut to its last 24 lines lost its row 1 and its cursor, read as no
#: pop-up, and took an Enter.)
MAX_SCREEN_LINES = 400
#: A footer / y-n / bracket tell only counts in the last N non-blank lines.
TAIL_LINES = 8

CURSOR_GLYPHS = "❯›>▸▶➤"
_GUTTER = r"[\s│┃|]*"
#: A numbered option row: ``❯ 1. Yes, try it`` / ``  2. Not now`` / ``│ › 3. High``.
NUMBERED_ROW_RE = re.compile(
    rf"^{_GUTTER}(?P<cur>[{CURSOR_GLYPHS}]\s*)?(?P<num>\d{{1,2}})[.)]\s+(?P<label>\S.*?)\s*[│┃|]?\s*$")
#: Any line, split into an optional cursor and its text (the unnumbered-row parse).
BARE_ROW_RE = re.compile(rf"^{_GUTTER}(?P<cur>[{CURSOR_GLYPHS}]\s*)?(?P<label>\S.*?)\s*[│┃|]?\s*$")
#: One item of a bracket menu: ``[1] Good  [2] Fine  [0] Skip``.
#: An item's ``[`` never directly follows a letter, digit, ``_``, ``]``, ``)``, ``.``, ``[`` or ``,``
#: — the shapes of an INDEX in code. Run 2026-11-22_0002 (06:54): a codex auditor's ``ps`` output
#: showed a test helper's ``pathlib.Path(sys.argv[1]) … sys.argv[2] … sys.argv[3]``; the old
#: pattern read those three indexes as a bracket menu near the bottom of the screen, and the train
#: stopped a working run as an ENGINE ERROR (fixture ``codex_0.171.0_midturn_argv_indexes.txt``).
#: Menus drawn with a space, ``:`` or ``/`` before an item still match (``Rate it:[1] Good``,
#: ``[1] Yes/[2] No``). Known limit: ``[1]Good[2]Fine``, with a letter right before ``[2]``, is
#: drawn exactly like indexing and is not read as a menu.
BRACKET_ITEM_RE = re.compile(
    r"(?<![\w\])\.\[,])\[(\d)\]\s*([^\[\]]*?)\s*(?=(?<![\w\])\.\[,])\[\d\]|$)")
#: A chooser FOOTER line — the CLI-agnostic tell that a screen waits for a key. Line-anchored (the
#: line STARTS with a key name) so prose that merely mentions "press enter" mid-sentence never
#: counts: ``Enter to confirm · Esc to cancel`` (claude), ``Press enter to continue`` /
#: ``Press enter to confirm or esc to go back`` (codex), ``↑↓ navigate · Enter select · Esc cancel``
#: and ``Tab toggle provider · …`` (kimi), ``Keyboard: ↑/↓ Navigate  enter Select  esc Go Back``
#: (antigravity), ``Enter to select, ↑↓ to navigate, Esc to close`` (qwen),
#: ``←/→ to adjust · Enter to confirm`` (claude /effort). "esc to interrupt" is a BUSY line, not a
#: chooser, and is not matched (its action word is not in the list).
FOOTER_RE = re.compile(
    rf"^{_GUTTER}(?:keyboard:\s*)?(?:press\s+)?"
    r"(?:(?:enter|return|esc|escape|tab|space|arrow keys|ctrl\+\w)\b|↑↓|↑/↓|↓↑|←/→|←→)"
    r".{0,120}?\b(?:confirm|continue|select|cancel|go back|navigate|choose|submit|close|adjust|"
    r"exit)\b",
    re.IGNORECASE)
#: The pre-flight's whole-screen chooser footers, :func:`flat`-form (``preflight.awaiting_choice``):
#: codex's "Press enter to continue/confirm", "esc to go back", claude's "Enter to confirm" (no
#: "Press" — the 2.1.322 upsell's footer) and kimi's "Enter select".
CHOOSER_FOOTERS_FLAT = ("pressentertocontinue", "pressentertoconfirm", "esctogoback",
                        "entertoconfirm", "enterselect")
#: A yes/no prompt at the end of a line: ``Continue? (y/n)`` / ``[Y/n]``.
YES_NO_RE = re.compile(r"(?:\(\s*y(?:es)?\s*/\s*n(?:o)?\s*\)|\[\s*y\s*/\s*n\s*\])\s*:?\s*$",
                       re.IGNORECASE)
#: A horizontal rule (claude / kimi / hermes composer borders, box tops and bottoms).
_RULE_RE = re.compile(r"^[\s│┃|╭╰├]*[─━═▔▁]{20,}")
#: A PLAIN full-width rule — no box corner, no gutter: what claude and hermes draw above and below
#: their composer. A box's top edge (``╭────╮``) is NOT one, so a boxed menu's first row is never
#: mistaken for a composer.
_PLAIN_RULE_RE = re.compile(r"^\s*[─━═▔▁]{20,}")
#: A composer's prompt line: the glyph in COLUMN 0 (with or without a draft after it). Claude and
#: hermes draw their input box this way; every menu indents its cursor row (grok 2–4 columns, kimi
#: 3, claude's own menus 1–2, hermes boxes it) — grok even frames its picker rows with the same
#: plain rules a composer has, so the column is what tells them apart.
_PROMPT_RE = re.compile(rf"^[{CURSOR_GLYPHS}](?:\s|$)")
#: A line that ASKS something — a menu's title. Inside a picker's block it is another menu's.
_QUESTION_RE = re.compile(r"\?\s*[│┃|]?\s*$")


def flat(text: str) -> str:
    """Whitespace-STRIPPED, lower-cased — the form :data:`Popup.match` phrases are compared in.

    The same codex menu reaches the suite as a pyte-rendered screen (rows on their own lines) and as
    an ANSI-stripped log (words collapsed together); flattening makes one phrase match both. (The
    pre-flight's ``_flat`` is this function.)"""
    return "".join(str(text or "").split()).lower()


def runtime_of(command: str) -> str:
    """The runtime name for a pane's command (``agy`` → ``antigravity``, ``kimi-cli`` → ``kimi``)."""
    c = str(command or "").strip().lower()
    return {"agy": "antigravity", "kimi-cli": "kimi"}.get(c, c)


def _nonblank(screen: str) -> list:
    return [ln for ln in str(screen or "").splitlines() if ln.strip()]


def _screen_lines(screen: str, limit: int) -> tuple:
    """The screen's last ``limit`` non-blank lines, and the set of their indices that had a BLANK
    line right above them (a picker's rows are drawn contiguously; a gap ends a row list)."""
    lines, gaps, _idx = _screen_rows(str(screen or "").splitlines(), limit)
    return lines, gaps


def _screen_rows(rows: list, limit: int) -> tuple:
    """:func:`_screen_lines` over the screen's rows (``str.splitlines``), plus, for each line it
    keeps, its index in ``rows`` — where the same line sits in the WHOLE received screen."""
    lines, idx, gaps, blank = [], [], set(), False
    for k, ln in enumerate(rows):
        if not ln.strip():
            blank = True
            continue
        if blank and lines:
            gaps.add(len(lines))
        lines.append(ln)
        idx.append(k)
        blank = False
    cut = max(0, len(lines) - limit)
    return lines[cut:], {g - cut for g in gaps if g >= cut}, idx[cut:]


def _norm_label(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


#: A 2+-space column gap separating a menu row's label from its right-hand description.
_COL_GAP_RE = re.compile(r"\s{2,}")
#: An option carrying a variable trailing slot, e.g. ``Switch to <model>``.
_OPT_SLOT_RE = re.compile(r"^(.+?)\s+<[^>]+>$")


def _label_is(row_label: str, option: str, *, prefix: bool = False) -> bool:
    """True iff a row's label IS ``option``: exact before any 2+-space column description
    (``Yes, I trust this folder`` / ``Compact and continue   one-time compact cost …`` /
    ``Stop and wait for limit to reset  ·  …``), or a ``<slot>`` template (``Switch to <model>``).
    A single-space continuation such as ``Keep current model (never show again)`` is PART OF THE
    ROW'S LABEL and never matches ``Keep current model`` unless ``prefix=True``
    (``codex-update-menu``'s inline ``Update now (runs …)``)."""
    raw = str(row_label or "").strip()
    o = _norm_label(option)
    if not raw or not o:
        return False
    head = _norm_label(_COL_GAP_RE.split(raw, maxsplit=1)[0])
    if head == o:
        return True
    slot = _OPT_SLOT_RE.match(o)
    if slot:
        lead = slot.group(1) + " "
        return head.startswith(lead) and len(head) > len(lead)
    if prefix:
        r = _norm_label(raw)
        return r == o or (r.startswith(o) and not r[len(o)].isalnum())
    return False


#: Codex's weekly-limit notice line (e.g. ``⚠ weekly limit: only 1% left · resets at 13:32 on 27 Nov``
#: or ``⚠ weekly limit: 18% left · /status``). Read only — quoted in the run log when present.
_WEEKLY_LIMIT_NOTICE_RE = re.compile(
    r"weekly limit:\s*(?:only\s+)?\d+\s*%\s*left(?:\s*·\s*[^\n]+)?",
    re.IGNORECASE,
)


def weekly_limit_notice(screen: str) -> str:
    """The last codex weekly-limit notice on ``screen`` (read only), else ``""``."""
    for line in reversed(str(screen or "").splitlines()):
        m = _WEEKLY_LIMIT_NOTICE_RE.search(line)
        if m:
            return " ".join(m.group(0).split()).strip(" │┃|")[:120]
    return ""


@dataclass
class View:
    """What :func:`detect` saw. ``state``: ``none`` | ``known`` | ``unknown``."""
    state: str = "none"
    entry: Optional[Popup] = None
    rows: list = field(default_factory=list)       # row labels, top to bottom (lower-cased)
    cursor: Optional[int] = None                   # index into rows of the cursor's row
    target: Optional[int] = None                   # index into rows of the catalogue's answer
    keys: list = field(default_factory=list)       # bracket menus: each row's digit
    excerpt: str = ""                              # the pop-up's text, one line, bounded
    end: int = -1                                  # (known) the screen line its block ends on
    #: (unknown) set when the ONLY reason is an input box holding text that is not a ready input
    #: — a draft, or an unknown menu drawn exactly like one (:func:`_ambiguous_input`): its lines,
    #: ``\n``-joined.
    #: An automated sender that typed exactly this text itself OWNS it (:func:`owns_draft`).
    draft: str = ""
    #: (unknown, with a ``draft``) set when the box holds the automated sender's OWN typed text
    #: but its ownership record no longer counts it as its own — WHY, in plain words (``forgotten
    #: at 00:06:31 because a ready input box was seen at screen row 43 ('>') by the send funnel``).
    #: Still refused (the safety rule): it only changes what the refusal, the hold and the pop-up
    #: log SAY, never "a pop-up the suite does not recognise" (card 2026-11-28, run 2026-11-27_0007).
    own_text: str = ""
    #: what LEAVES the guard as the option rows / the draft (``as_dict``): derived from the screen
    #: redacted WITH its context (:func:`detect`) — a row a wrapped or quoted value reached is
    #: ``[redacted]`` whole. ``None``: not derived (then each row is redacted on its own).
    public_rows: Optional[list] = None
    public_draft: Optional[str] = None

    @property
    def id(self) -> str:
        return self.entry.id if self.entry is not None else ""

    @property
    def showing(self) -> bool:
        return self.state != "none"

    @property
    def blocks(self) -> bool:
        """True when this view must change what an automated sender does: a RECOGNISED pop-up
        (``known``), the sender's own text it no longer counts as its own (``own_text``), or a
        screen that could not be read. An ``unknown`` view is NOT a blocker (owner rule
        2026-12-15, :data:`UNKNOWN_BLOCKS`): the engine sends its message and presses Enter as
        normal, and the delivery gate judges whether it went."""
        if self.state == "unknown" and not self.own_text:
            return UNKNOWN_BLOCKS
        return self.showing

    def describe(self) -> str:
        """``claude-fullscreen-renderer-upsell`` / ``an UNKNOWN pop-up`` — for log lines."""
        if self.state == "known":
            return f"the known pop-up '{self.id}'"
        if self.state == "unknown" and self.draft and self.own_text:
            return (f"an input box holding the suite's own typed text, which the guard no longer "
                    f"counts as its own ({self.own_text})")
        if self.state == "unknown" and self.draft:
            return ("an input box holding text the suite did not type (a draft, or an unknown "
                    "menu drawn like an input box)")
        if self.state == "unknown":
            return "a pop-up the suite does not recognise"
        if self.state == "unreadable":
            return "a screen that could not be read"
        return "no pop-up"

    @property
    def what(self) -> str:
        """The pop-up log's WHAT for this view: the catalogue id, ``own-text-not-recognised``,
        ``unknown``, ``read-failed`` or ``""`` (no pop-up)."""
        if self.state == "known":
            return self.id
        if self.state == "unknown" and self.draft and self.own_text:
            return "own-text-not-recognised"
        if self.state == "unknown":
            return "unknown"
        if self.state == "unreadable":
            return "read-failed"
        return ""

    def as_dict(self) -> dict:
        # what leaves the guard as data (a result, an incident row) is REDACTED: the excerpt is
        # made redacted; the option rows and the box's draft are redacted here (rework #6) —
        # the View itself keeps them raw, as the guard's own logic reads them
        rows = (list(self.public_rows) if self.public_rows is not None
                else [redact(r) for r in self.rows])
        out = {"state": self.state, "id": self.id, "kind": self.entry.kind if self.entry else "",
               "rows": rows, "cursor": self.cursor,
               "target": self.target, "screen": self.excerpt}
        if self.draft:
            out["draft"] = (self.public_draft if self.public_draft is not None
                            else redact(self.draft))
        if self.own_text:
            out["own_text"] = self.own_text
        return out


_BARE_RULE_RE = re.compile(r"^\s*[─━]{3,}\s*$")
_LONG_RULE_RE = re.compile(r"([─━═▔▁])\1{3,}")


def excerpt(lines, *, limit: int = 600, head: int = 0) -> str:
    """The pop-up's text squeezed onto one line (``⏎`` between rows), bounded — never a transcript.

    Spaces and box rules are collapsed, and an over-long excerpt keeps its END: the menu that is
    waiting is at the bottom, and that is the part the operator must read. ``head``: also keep this
    many characters of its START (a long menu's question is above its 30 rows).

    REDACTED as a block, with its rows still rows, before it is folded (card 2026-11-28, audit
    reworks #4, #5): an excerpt is
    quoted into refusals, holds, the run log, the card and the departure-error panel — every one
    persisted — so a credential-shaped value on the screen never reaches them
    (:func:`common.redact.redact`)."""
    # redacted as a BLOCK first (audit rework #5): a wrapped value's continuation row is
    # recognised only with the row above it, so the rows are redacted together, then folded
    rows = redact("\n".join(str(ln) for ln in lines)).split("\n")
    text = " ⏎ ".join(_LONG_RULE_RE.sub(r"\1\1", " ".join(ln.split()))
                      for ln in rows if ln.strip())
    if len(text) <= limit:
        return text
    if head:
        return text[:head] + " … " + text[-(limit - head):]
    return "…" + text[-limit:]


#: A cursor-glyph line with a worded label (``❯ Yes, sync it``) that is not a numbered row.
def _is_cursor_line(line: str) -> bool:
    m = BARE_ROW_RE.match(line)
    return bool(m and m.group("cur")) and not NUMBERED_ROW_RE.match(line)


#: A NAMED input prompt: the CLI's name, then its prompt glyph (``kimi >``). A menu's cursor row
#: never has a word before its glyph, so this cannot mistake an unnumbered menu for a composer.
_NAMED_PROMPT_RE = re.compile(rf"^{_GUTTER}[A-Za-z][\w.-]*\s*[{CURSOR_GLYPHS}](?:\s.*)?$")
#: Codex's status line, which closes its input row: ``gpt-5.6-sol high · /tmp/…`` (codex 0.147) /
#: ``gpt-5.4-mini medium · ~/…`` — the model, its effort, `` · `` and the working directory. The
#: model is its DISPLAY name, which may hold spaces: ``GPT-6.1 Terra high · ~/…`` (codex 0.169.0,
#: seen live 2026-11-15). A one-word-model pattern missed that line, so on a Terra pane codex's
#: input box was not seen at all and a draft in it read as no pop-up (the guard was blind to it).
_CODEX_STATUS_RE = re.compile(r"^\s*[\w.\-]+(?:\s+[\w.\-]+){0,3}\s+·\s+[~/]")
#: How far below codex's input row its status line may sit (a long draft wraps onto many lines).
_CODEX_ROW_MAX_LINES = 60


def _menu_mark(line: str) -> bool:
    """A line that belongs to SOME menu on its own: a numbered row, a footer, a y/n prompt, a
    bracket menu."""
    return bool(NUMBERED_ROW_RE.match(line) or FOOTER_RE.match(line) or YES_NO_RE.search(line)
                or len(BRACKET_ITEM_RE.findall(line)) >= 2)


def _input_box(win: list, i: int) -> Optional[tuple]:
    """``(text_lines, close)`` when line ``i`` opens an INPUT BOX, else ``None``. The prompt glyph
    in column 0, FRAMED the way the CLI frames its input — every real capture has exactly one such
    region, the live input box (a transcript's echoed prompt is never framed):

    * claude / hermes / antigravity: right under a plain full-width rule, running down to the next
      plain rule (index ``close``) or the screen's end;
    * codex: running down to codex's own status line (``model effort · directory``), with no other
      prompt, rule or box edge in between — a ``Tip:`` line above it is NOT part of it.

    ANY length. ``text_lines``: the box's non-blank text, the prompt line's after its glyph. Empty
    or one catalogued placeholder, it is a ready input (:func:`_quiet_composer`); anything else may
    be a menu drawn like one (:func:`_ambiguous_input`). A boxed menu's first row sits under a cornered edge (``╭──╮``)
    and an unboxed menu indents its cursor, so neither opens a box (audit rework #4)."""
    if not (0 <= i < len(win) and _PROMPT_RE.match(win[i])):
        return None
    if i > 0 and _PLAIN_RULE_RE.match(win[i - 1]):
        close = i + 1
        while close < len(win) and not _PLAIN_RULE_RE.match(win[close]):
            close += 1
    else:
        close = next((j for j in range(i + 1, min(len(win), i + 1 + _CODEX_ROW_MAX_LINES))
                      if _CODEX_STATUS_RE.match(win[j])), None)
        if close is None or any(_PROMPT_RE.match(win[k]) or _RULE_RE.match(win[k])
                                or _BOX_EDGE_RE.match(win[k]) for k in range(i + 1, close)):
            return None
    text = [win[i][1:].strip()] + [win[k].strip() for k in range(i + 1, close)]
    return [t for t in text if t], close


#: PLACEHOLDERS (audit rework #6): the text a CLI draws in its EMPTY input box — DATA, read from
#: the CLIs themselves, never guessed. A one-line input box is a ready, empty input only when it
#: shows nothing, one of these, or the machine's own typing (:func:`owns_draft`); any other line
#: — a one-option menu drawn like an input box, a person's draft, a placeholder nobody recorded —
#: fails closed. By runtime:
#:
#: * claude 2.1.322 — its placeholder hook, read from the installed binary: ``Try "<example>"`` on
#:   a fresh session (the examples are fixed templates around one of the repository's files, or
#:   ``<filepath>``), the queued-message hints, and ``Message @<agent>…``. Seen live on this card's
#:   real pre-flight: ``Try "how do I log an error?"``. The panes the machine drives boot with
#:   claude's prompt suggestions OFF (``config.automated_pane_env``), so their idle box is empty
#:   and never holds a model-written suggestion — which no data could recognise.
#: * codex — ``Ask Codex to do anything`` (0.167.2, seen live on the same real pre-flight) and a
#:   ROTATING example prompt: ``Explain this codebase`` is in the committed 0.144.4 capture
#:   (``fixtures/preflight/codex_clean_prompt_screen.txt``); the other examples are the rest of
#:   that list as recalled from codex's open-source TUI — its installed binary does not store
#:   its UI strings as plain text, so they could not be read from it. An entry that is wrong only
#:   excuses a box whose single line is that exact example prompt; one that is missing fails
#:   closed (the pane refuses until it is added here).
#: * hermes — ``Explain this error and how to fix it`` (the committed hermes_update capture) and,
#:   from 0.22.2 a ROTATING set of 11 example prompts, read from its ``locales/en.yaml``.
PLACEHOLDERS = {
    "claude": (
        r'^Try "(?:fix lint errors|fix typecheck errors|how does .+ work\?|refactor .+|'
        r'how do I log an error\?|edit .+ to\.\.\.|write a test for .+|'
        r'create a util logging\.py that\.\.\.)"$',
        r"^Press up to edit queued messages(?:, Enter to send them immediately)?$",
        r"^Press up to select a queued message(?:, then Enter to edit it|"
        r" to edit, or Enter to send them now)$",
        r"^Press Enter to edit the selected message, or up again for (?:history|an older one)$",
        r"^Message @.+\u2026$",
    ),
    "codex": (r"^Ask Codex to do anything$",
              r"^(?:Explain this codebase|Summarize recent commits|Implement \{feature\}|"
              r"Find and fix a bug in @filename|Write tests for @filename|"
              r"Improve documentation in @filename|Run /review on my current changes|"
              r"Use /skills to list available skills)$"),
    # hermes 0.22.2 ROTATES its empty-box text through 11 example prompts -- read from its own
    # locale file (``locales/en.yaml``, ``placeholder: p01..p11``) on 2026-11-19, after the
    # calibration boot gate refused "Ask anything, or type / for commands…" and then "Turn these
    # notes into a to-do list". Each must be the box's WHOLE line.
    "hermes": (r"^(?:Ask anything, or type / for commands(?:\u2026|\.\.\.)|"
               r"Summarize what's in this folder|"
               r"Draft a reply to the last email in my inbox|"
               r"Plan a feature, then build it step by step|"
               r"Find and fix a failing test|"
               r"Research this topic and write me a brief|"
               r"What changed in this repo recently\?|"
               r"Turn these notes into a to-do list|"
               r"Explain this error and how to fix it|"
               r"Set a reminder or schedule a recurring task|"
               r"Type / to browse commands, or Ctrl\+P for the palette)$",),
    # antigravity 1.5.11 (live 2026-11-18) draws its AGENT MODE hint in the empty box, one per
    # shift+tab mode: ``Auto mode: edits & safe commands auto-approved (shift+tab to cycle)``,
    # ``Plan mode: research & plan only (…)``, ``Accept-edits mode: file edits auto-approved (…)``
    # (the fourth, default mode leaves the box empty). 1.5.11 made Auto the default, and with no
    # entry here every agy boot read as a held draft — calibration and departures refused. Matched
    # by SHAPE (``<Name> mode: <anything> (shift+tab to cycle)``), not wording, so a renamed or
    # added mode keeps working; the fixed suffix is what a person's draft never ends in.
    "antigravity": (r"^[A-Z][\w-]*(?: [\w-]+)? mode: .+ \(shift\+tab to cycle\)$",),
    # opencode ROTATES a quoted example prompt in its floating composer: ``Ask anything... "Fix a
    # TODO in the codebase"`` / ``Ask anything... "What is the tech stack of this project?"``
    # (tests/fixtures/screens/composer/opencode_composer_300rows_idle.txt and the v2 capture, both
    # read on the production spawn path). Matched by SHAPE, honoured for opencode only.
    "opencode": (r'^Ask anything\.\.\. "[^"]+"$',),
}
_PLACEHOLDER_RES = tuple(re.compile(rx) for rxs in PLACEHOLDERS.values() for rx in rxs)
_PLACEHOLDER_RES_BY_RT = {rt: tuple(re.compile(rx) for rx in rxs) for rt, rxs in PLACEHOLDERS.items()}
#: Placeholders matched by SHAPE rather than by exact text: honoured only for their own runtime
#: whenever the runtime is known (audit 2026-11-18 #5 — a claude or codex box holding
#: ``Cleanup mode: rm -rf … (shift+tab to cycle)`` must stay a draft).
_SHAPE_PLACEHOLDER_RUNTIMES = frozenset({"antigravity", "opencode"})


def is_placeholder(text: str, runtime: str = "") -> bool:
    """True iff ``text`` (one input-box line, glyph removed) is a catalogued placeholder
    (:data:`PLACEHOLDERS`). With no ``runtime``, any runtime's: the runtime is not known at every
    read (the pre-flight's ``awaiting_choice`` reads with none), and a placeholder is only ever
    drawn by its own CLI. With a ``runtime``, a shape-matched entry
    (:data:`_SHAPE_PLACEHOLDER_RUNTIMES`) counts only for that runtime."""
    t = " ".join(str(text or "").split())
    rt = runtime_of(runtime) if runtime else ""
    if not rt:
        return any(rx.match(t) for rx in _PLACEHOLDER_RES)
    return any(rx.match(t) for name, rxs in _PLACEHOLDER_RES_BY_RT.items()
               if name == rt or name not in _SHAPE_PLACEHOLDER_RUNTIMES for rx in rxs)


def _box_is_ready(text: list, runtime: str = "") -> bool:
    """An input box's text (:func:`_input_box`) is a READY, empty input: nothing, or exactly one
    catalogued placeholder (for ``runtime`` when it is known — :func:`is_placeholder`)."""
    return not text or (len(text) == 1 and is_placeholder(text[0], runtime))


def _quiet_composer(win: list, i: int) -> bool:
    """Line ``i`` opens an input box (:func:`_input_box`) that is POSITIVELY ready: empty, or one
    catalogued placeholder (:data:`PLACEHOLDERS`). Anything else in it — several lines, or one
    line nobody here can account for — is ambiguous, because an unknown menu (even a one-option
    one) drawn in column 0 between two plain rules looks exactly like it (audit reworks #5, #6):
    see :func:`_ambiguous_input`."""
    box = _input_box(win, i)
    return box is not None and _box_is_ready(box[0])


# ======================================================================= THE live input box
# ONE LIVE INPUT BOX, EVERYWHERE (card 2026-11-28, run 2026-11-27_0007 at 00:06). A screen may
# show more than one framed box: antigravity leaves the frame of an old, EMPTY box on screen above
# its reply (a leftover of its "Generating..." state), and only the LAST framed box is the one the
# CLI reads from. The guard used to pick "the box" in two ways: `input_context`, `_ambiguous_input`
# and `detect` took the last one, while `has_composer` answered True when ANY box on the screen was
# empty. A reader 1.5 s after the train typed its turn line therefore saw the stale empty frame as
# "the box is ready", ended the train's own-typing record, and the Enter was refused as "a pop-up
# the suite does not recognise" over a box holding only the train's own text. Every reader now asks
# :func:`live_input_box` — the box the CLI types into — and nothing else.
@dataclass(frozen=True)
class InputBox:
    """THE live input box of a screen (:func:`live_input_box`)."""
    #: the screen row (0-based, blank rows counted) of its prompt line
    row: int
    #: its non-blank text lines (the prompt line's after its glyph) — :func:`_input_box`'s
    text: tuple
    #: its prompt line as drawn (``>`` / ``❯ fix the bug``)
    prompt: str
    #: positively ready: empty, or one catalogued placeholder (:func:`_box_is_ready`)
    ready: bool
    #: its rows AS DRAWN, prompt row first (glyph and indentation kept, blank rows left out) — what
    #: :func:`box_holds_exactly` proves the CLI's wrapping on
    raw: tuple = ()

    def where(self) -> str:
        """``screen row 43 ('>')`` — for log lines (1-based, as an editor counts)."""
        return f"screen row {self.row + 1} ({self.prompt.strip()[:80]!r})"


def _live_box(win: list) -> Optional[tuple]:
    """``(i, text, close)`` of the LIVE input box of window ``win``: its LAST framed box
    (:func:`_input_box`), or ``None``. ``win`` is a window the caller has already freed of the
    box's own completion menu (:func:`_without_own_completion` — antigravity draws that menu's
    first row under the box in exactly the shape of a box)."""
    for i in range(len(win) - 1, -1, -1):
        box = _input_box(win, i)
        if box is not None:
            return i, box[0], box[1]
    return None


def live_input_box(screen: str, runtime: str = "") -> Optional[InputBox]:
    """THE live input box of ``screen`` — the box the CLI types into — or ``None`` when none is
    drawn. The same box :func:`input_context` binds a draft to and :func:`detect` reads a draft
    from: the LAST framed box, once the box's own completion menu is set aside. A stale frame
    higher up the screen is transcript and decides nothing. ``runtime``: whose placeholders count
    for :attr:`InputBox.ready` (any runtime's when empty)."""
    rows = [(k, ln) for k, ln in enumerate(str(screen or "").splitlines()) if ln.strip()]
    win = _without_own_completion([ln for _k, ln in rows])
    found = _live_box(win)
    if found is None:
        return None
    i, text, close = found
    return InputBox(row=rows[i][0], text=tuple(text), prompt=win[i],
                    ready=_box_is_ready(text, runtime),
                    raw=tuple(ln for ln in win[i:close] if ln.strip()))


def _ambiguous_input(win: list, runtime: str = "") -> Optional[View]:
    """An input box that is not positively ready (:func:`_quiet_composer`) → an UNKNOWN View
    carrying its text as its ``draft``; else ``None``. A draft (the train's own, or a person's) or
    an unknown menu drawn like an input box cannot be told apart from the screen, so it FAILS
    CLOSED: no automated key, the departure refuses, a run HOLDs. The one way through is ownership
    — the automated sender itself typed exactly that text (:func:`owns_draft`). A person's input
    is never checked."""
    boxes = [(i, _input_box(win, i)) for i in range(len(win))]
    held = [(i, box) for i, box in boxes if box is not None and not _box_is_ready(box[0], runtime)]
    rt = runtime_of(runtime) if runtime else ""
    if rt and rt not in OVER_COMPOSER_RUNTIMES:
        # A held "box" with a READY box drawn below it is TRANSCRIPT, not a live draft: a live
        # pop-up replaces the composer, it is never drawn above one (:func:`_composer_below`).
        # antigravity 1.5.11 leaves the old box's top rule above each echoed message, so the echo
        # plus the tool output under it read as a held box — and held RF4's agy coder mid-turn
        # while it worked (run 2026-11-18_0033). Runtimes that draw menus OVER a persistent
        # composer, and a read whose runtime is unknown, keep the strict reading.
        # ANY box below makes it transcript — a held one too (live 2026-11-18, runs 0046 and 0048):
        # once the train types the next turn into agy's real box, that box is held as well, and
        # with two held boxes no draft was read at all, so the train's own typing was never owned
        # and every agy turn after the first HELD the run. Only the LOWEST box can be live; its
        # text still fails closed unless the sender owns it (:func:`owns_draft`).
        box_at = [i for i, box in boxes if box is not None]
        held = [(i, box) for i, box in held if not any(r >= box[1] for r in box_at)]
    if not held:
        return None
    i, (text, close) = held[-1]
    return View(state="unknown", draft="\n".join(text) if len(held) == 1 else "",
                excerpt=excerpt(_rows(win, max(0, i - 3), min(len(win), close + 1)), head=200))


def owns_draft(view: View, writes: list) -> bool:
    """True iff ``view`` is unknown ONLY because an input box holds text that is not a ready
    input (:attr:`View.draft`) and that text is the automated sender's OWN typing: ``writes`` is
    what it typed into this pane since it last cleared the line, one entry per write that ptyd
    actually took, in order.

    Whitespace-flattened (wrapping and indents vanish), the box must hold the writes from the START
    of one of them, reaching into the LAST one (the screen may lag the newest write by part of it).
    A box that scrolls a long draft shows only its tail: a box text of at least
    :data:`_OWNED_TAIL_MIN` characters may start anywhere in the writes, still reaching into the
    last one — no menu's rows are that long a verbatim copy of what the machine just typed. A box
    with a height cap shows only its HEAD: a box text that long may also be exactly how the
    writes begin, without reaching the last one. A
    person's text before, after or instead of the machine's, and any menu, fail both."""
    if view.state != "unknown" or not view.draft:
        return False
    d = flat(view.draft)
    parts = [flat(w) for w in writes if flat(w)]
    if not d or not parts:
        return False
    whole = "".join(parts)
    last_start = len(whole) - len(parts[-1])
    pos = 0
    for part in parts:
        if whole.startswith(d, pos) and pos + len(d) >= last_start:
            return True
        pos += len(part)
    if len(d) >= _OWNED_TAIL_MIN and whole.startswith(d):
        # A box with a HEIGHT CAP that keeps its first lines and hides the rest (antigravity
        # 1.5.11, live 2026-11-19: a 1,638-char resume turn showed only its first ~1,200 chars):
        # a long verbatim HEAD of exactly what the machine typed since it cleared the line.
        return True
    at = whole.rfind(d)
    return len(d) >= _OWNED_TAIL_MIN and at >= 0 and at + len(d) >= last_start


#: The shortest box text (flattened) that may be owned as the scrolled TAIL of the machine's
#: typing, or as the HEAD a height-capped box keeps.
_OWNED_TAIL_MIN = 200

_DIGITS_RE = re.compile(r"\d+")
#: A braille SPINNER glyph (antigravity's ``⣽ Running command...``, ``⣷ Signing in...``): one
#: frame of an animation, normalised like a ticking timer's digits.
_SPINNER_RE = re.compile(r"[\u2800-\u28ff]")
#: The only lines that may APPEAR below an input box while the machine types into it — narrow,
#: recognised controls the CLI redraws on its own (audit rework #10). Each must be the WHOLE line.
_VOLATILE_BELOW = (
    re.compile(r"^\s*⏵⏵ .*\(shift\+tab to cycle\)(?:\s*·.*)?$"),        # claude's mode line
    # claude / codex hints. codex 0.169.0 (live 2026-11-18) also right-aligns its warnings counter on
    # this line (``⚠ 2 warnings · f2 to view``), and swaps the hints for ``tab to queue message``
    # while a draft sits in the box during its start-up — both its own redraws, neither asks.
    re.compile(r"^\s*(?:\? for shortcuts|← for agents|tab to queue message)"
               r"(?:\s*·\s*(?:\? for shortcuts|← for agents|tab to queue message))*"
               r"(?:\s{2,}⚠ \d+ warnings? · f\d+ to view)?\s*$"),
    re.compile(r"^\s*[\w.\-]+(?:\s+[\w.\-]+){0,3}\s+·\s+[~/]\S*\s*$"),   # codex's status line
    re.compile(r"^\s*/[\w:.\-]+\s{2,}\S.*$"),                              # a /command completion
    # antigravity 1.5.11's status line, which stays when typing hides ``? for shortcuts``: drawn
    # RIGHT-ALIGNED, ``[mode · ]model · effort`` (live 2026-11-18 — without it every agy briefing
    # chunk after the first was refused). Checked further by :func:`_volatile_below`.
    re.compile(r"^\s{20,}[^?\s][^?]*\s·\s[^?]*\S\s*$"),
)


def _context_line(line: str) -> str:
    return _SPINNER_RE.sub("*", _DIGITS_RE.sub("#", flat(line)))


#: A SLASH-COMMAND DRAFT: an input box's one line is a command (``/model``), arguments optional.
_SLASH_DRAFT_RE = re.compile(r"^(/[\w:.\-]+)(?:\s+\S.*)?$")


def suggestion_row_of(text: list, line: str) -> bool:
    """True iff ``line`` is the CLI's own SUGGESTION ROW for the slash command in an input box
    holding ``text`` (:func:`_input_box`'s lines) — the one allowance ABOVE a box (card
    "codex-model-step-blocked-by-pop-up-guard", 2026-11-15).

    Codex (0.167.2 and 0.169.0, both seen live) completes the command typed in its box with ONE
    row drawn directly ABOVE the input row — the selected suggestion, cursor glyph in column 0:

        › /model  choose what model and reasoning effort to use
        › /model
          GPT-6.1-Sol xhigh · ~/project

    That row is the CLI echoing the box, not a new context. It counts only when the box holds
    exactly ONE line that is a slash command, and ``line`` is that SAME command's row: an optional
    cursor glyph, the command, two or more spaces, a description. A row for another command, a
    bare echo with no description, or a box holding anything else is no suggestion row. Ownership
    is decided elsewhere (:func:`owns_draft`): a draft the machine did not type is never owned,
    under this row or any other."""
    if len(text) != 1:
        return False
    m = _SLASH_DRAFT_RE.match(" ".join(str(text[0]).split()))
    if not m:
        return False
    row = re.compile(rf"^\s*(?:[{CURSOR_GLYPHS}]\s*)?{re.escape(m.group(1))}\s{{2,}}\S")
    return bool(row.match(str(line)))


#: A DISMISSABLE BANNER line: a bar gutter, then text (antigravity 1.5.11 — ``┃ Introducing …``).
_BANNER_LINE_RE = re.compile(r"^\s*┃\s+\S")
_BANNER_DISMISS_RE = re.compile(r"^\s*┃\s+esc to dismiss\s*$", re.I)


def _banner_above(win: list, rule: int) -> int:
    """How many lines directly above window line ``rule`` (an input box's top frame) form a
    dismissable banner: a run of ``┃``-gutter lines whose LAST says ``esc to dismiss`` and nothing
    else (antigravity 1.5.11: ``Introducing Gemini 4 Hydrogen`` / ``Auto is now the default agent
    mode``, each shown once, then gone for good). Matched by SHAPE — the next announcement has new
    words. ``0`` when there is none."""
    if rule < 1 or not _BANNER_DISMISS_RE.match(win[rule - 1]):
        return 0
    k = rule - 1
    while k - 1 >= 0 and _BANNER_LINE_RE.match(win[k - 1]) and not _BANNER_DISMISS_RE.match(win[k - 1]):
        k -= 1
    # An announcement asks nothing (audit 2026-11-18 #3): a '?', a menu mark or a key hint other
    # than its own 'esc to dismiss' makes it a confirmation drawn like a banner — context.
    if any("?" in win[j] or _menu_mark(win[j]) for j in range(k, rule - 1)):
        return 0
    return rule - k


#: A CLI NOTICE: a statement a CLI prints into its transcript ABOVE the input box on its own, at
#: any moment — about the account's usage limits, or about an available update. codex 0.169.0,
#: live 2026-11-18: ~5 s after boot whenever the weekly limit is under 25% (the second line
#: right-aligned), and — once its update menu is skipped — a framed release banner:
#:
#:     ⚠ Heads up, you have less than 25% of your weekly limit left. Run /status for a breakdown.
#:                                                         ⚠ weekly limit: 18% left · /status
#:     ╭──────────────────────────────────────────╮
#:     │ ✨ Update available! 0.169.0 -> 0.170.0   │
#:     │ Run sh -c '…' to update.                  │
#:     │ See full release notes: https://…         │
#:     ╰──────────────────────────────────────────╯
#:
#: It asks nothing and answers nothing, so it is not context a draft is bound to
#: (:func:`input_context`). Arriving between two writes of the machine's own typing, the limit
#: notice made that typing "not the machine's": the crew probe's own C-u was refused, its sentinel
#: stayed in the box, and every later send to the pane read an unknown pop-up (crew
#: 2026-11-18_0001 — the Codex researcher never got its brief).
#:
#: MATCHED BY WORDS, NOT BY SENTENCE (operator, 2026-11-18): a CLI rewords these between releases,
#: and an exact sentence would put the crew back in the same hole on the next one. A notice is a
#: line that names a usage limit WITH an amount (``limit``/``quota``/``usage``/``credits`` and a
#: ``%``, ``left``, ``remaining``, ``reset`` …), or an update (``update available``/``update now``/
#: ``new version``/``to update``/``release notes``). It never ASKS: a ``?``, a y/n, a key or choice
#: word, a numbered row or any other menu mark keeps a line context — the update MENU itself
#: (``1. Update now``) is never excused, only the statements around it.
_NOTICE_USAGE_RE = re.compile(r"\b(?:limits?|quotas?|usage|credits?)\b", re.I)
_NOTICE_AMOUNT_RE = re.compile(
    r"\d\s*%|\b(?:left|remaining|resets?|reached|exceeded|used up|runs? out)\b", re.I)
#: A USED-UP limit, said without an amount (card send-gate-finish-the-train-s-own-send, run
#: 2026-11-27_0004 at 16:3x, codex 0.171.0): ``■ You’ve hit your usage limit. Upgrade to Pro (…),
#: visit … to purchase more credits or try again at 7:35 PM.`` — "hit … limit", "limit reached",
#: "try again at <time>", purchase / upgrade wording. Matched by WORDS, never by that one sentence;
#: it still needs a usage word (:data:`_NOTICE_USAGE_RE`) on the same line.
_NOTICE_HARD_RE = re.compile(
    r"\bhit\b[^.!?]{0,40}\b(?:limits?|quotas?)\b|\b(?:limits?|quotas?) (?:reached|hit)\b"
    r"|\btry again (?:at|in|later)\b|\b(?:purchase|buy)\b[^.!?]{0,30}\bcredits?\b"
    r"|\bupgrade to\b", re.I)
_NOTICE_UPDATE_RE = re.compile(
    r"\bupdate (?:available|now)\b|\bnew version\b|\bto update\b|\brelease notes\b", re.I)
_NOTICE_ASKS_RE = re.compile(
    r"\?|\(\s*y(?:es)?\s*/\s*n(?:o)?\s*\)|\[\s*y\s*/\s*n\s*\]"
    r"|\b(?:press|type|choose|select|confirm|continue|proceed|enter|esc|tab)\b", re.I)
#: A notice box's frame: ``╭──╮`` / ``╰──╯`` rows and ``│ … │`` sides.
_NOTICE_FRAME_CHARS = "╭╮╰╯│─┃━ "


def _notice_text_asks(text: str) -> bool:
    return bool(_NOTICE_ASKS_RE.search(text)) or _menu_mark(text.strip())


def notice_line(line: str) -> bool:
    """``line`` is ONE line of a CLI notice (see :data:`_NOTICE_USAGE_RE` and the block above):
    a usage limit with an amount, a usage limit that is USED UP (:data:`_NOTICE_HARD_RE`), or an
    update — and it asks nothing."""
    t = " ".join(str(line or "").split())
    if not t or _notice_text_asks(t):
        return False
    return bool((_NOTICE_USAGE_RE.search(t)
                 and (_NOTICE_AMOUNT_RE.search(t) or _NOTICE_HARD_RE.search(t)))
                or _NOTICE_UPDATE_RE.search(t))


#: A row that STARTS a new item, never a wrapped tail: a bullet, a box edge, a prompt or status
#: glyph in its first column.
_NEW_ITEM_RE = re.compile(r"^\s*[•●⏺■□▪◦·∙⚠✓✔✗✖×!*>›❯$#│┃|╭╰├─━+\-]")


def _wrapped_tail(prev: str, line: str, width: int) -> bool:
    """``line`` is the terminal's WRAP of ``prev`` (nobody pressed Enter): its first word would not
    have fitted on ``prev``'s row of a ``width``-column screen, ``prev`` fills most of the row,
    and ``line`` starts no new item and asks nothing."""
    p, t = prev.rstrip(), line.strip()
    if not t or width < 40 or _NEW_ITEM_RE.match(line) or _notice_text_asks(t):
        return False
    first = t.split()[0]
    return len(p) >= int(width * 0.6) and len(p) + 1 + len(first) > width


def _notice_lines(lines: list, width: Optional[int] = None) -> set:
    """Indices of ``lines`` that are CLI notices: single notice lines (:func:`notice_line`), the
    rows a notice line WRAPPED onto (``to purchase more credits or try again at 7:35 PM.`` under
    a narrow pane's ``■ You’ve hit your usage limit. Upgrade to Pro (…), visit …`` —
    :func:`_wrapped_tail`, on a ``width``-column screen: the widest line given when not said), and
    every row of a FRAMED notice box (``╭…╮`` / ``│ … │`` / ``╰…╯``) whose text is a notice and
    none of whose rows asks anything. A box whose top scrolled off the window counts from its
    first ``│`` row."""
    out = {k for k, ln in enumerate(lines) if notice_line(ln)}
    width = width or max((len(ln.rstrip()) for ln in lines), default=0)
    for k in sorted(out):
        j = k + 1
        while j < len(lines) and j not in out and _wrapped_tail(lines[j - 1], lines[j], width):
            out.add(j)
            j += 1
    k = 0
    while k < len(lines):
        if not lines[k].strip().startswith("╰"):
            k += 1
            continue
        end, top = k, k - 1
        while top >= 0 and lines[top].strip().startswith("│"):
            top -= 1
        start = top if top >= 0 and lines[top].strip().startswith("╭") else top + 1
        inner = [ln.strip().strip(_NOTICE_FRAME_CHARS) for ln in lines[start:end + 1]]
        text = " ".join(t for t in inner if t)
        if text and not any(_notice_text_asks(t) for t in inner if t) and notice_line(text):
            out.update(range(start, end + 1))
        k = end + 1
    return out


def input_context(screen: str) -> Optional[tuple]:
    """The CONTEXT of the screen's input box — everything on the screen OUTSIDE it — or ``None``
    when no input box is drawn: ``(above, below)``, ``above`` every line above the box's text
    (its top frame included) and ``below`` every line from its bottom frame down, each as
    ``(normalised, raw)``. Whitespace-flattened, digits normalised (hermes draws a ticking timer
    right above its box).

    It is what a pending draft is bound to (audit reworks #9, #10): typing changes only what is IN
    the box. A CLI that turns the box into a confirmation changes what is around it — a title next
    to it or far above it, an instruction under it, with or without a question mark — and
    :func:`same_input_context` sees that.

    The ONE line above the box that is not context: the CLI's own suggestion row for the slash
    command in the box, drawn directly above it (:func:`suggestion_row_of` — codex). It belongs to
    the box the way a ``/command`` completion row under claude's box does (:data:`_VOLATILE_BELOW`).
    Any other line there, and that row over any other box, is context as before. A completion
    menu drawn UNDER the box for exactly its command (:func:`_without_own_completion` —
    antigravity) belongs to the box too, and is left out the same way. So does a DISMISSABLE
    BANNER sitting right on the box's top frame (:func:`_banner_above`): a CLI announcement that
    comes and goes on its own is not a confirmation built around the box. Nor is a CLI NOTICE
    anywhere above it (:func:`notice_line` — codex's weekly-limit warning, its framed "Update
    available!" banner): a statement about the account or the CLI, printed whenever it learns it."""
    # THE SAME FOR EVERY READER (card send-gate-finish-the-train-s-own-send): only the screen's last
    # CONTEXT_ROWS rows of text are context, so the send gate's bounded read and a whole-screen
    # read bind a draft to the same lines (a title far above that window is transcript)
    win = _without_own_completion(_nonblank(screen))[-CONTEXT_ROWS:]
    live = _live_box(win)                 # THE live box — the one every reader means
    if live is None:
        return None
    i, text, close = live
    top = i - 1 if i > 0 and suggestion_row_of(text, win[i - 1]) else i
    banner = _banner_above(win, top - 1) if top > 0 and _PLAIN_RULE_RE.match(win[top - 1]) else 0
    lines_above = (win[:top - 1 - banner] + win[top - 1:top]) if banner else win[:top]
    notices = _notice_lines(lines_above, max((len(ln.rstrip()) for ln in win), default=0))
    above = tuple(_context_line(ln) for k, ln in enumerate(lines_above) if k not in notices)
    below = tuple((_context_line(ln), ln) for ln in win[close:])
    return above, below


def _only_lines_gone(small: tuple, big: tuple) -> bool:
    """``small`` is ``big`` with lines only DISAPPEARED — from either end or from the middle —
    in the same order, none new and none changed. A vanished line cannot ask anything: a toast,
    a finished spinner row or a sign-in notice that goes away while the machine types is not a
    confirmation built around the box (live 2026-11-18, run 2026-11-18_0048: the RF7 coder's
    rework turn was refused at its Enter although the box held only the train's text)."""
    it = iter(big)
    return all(any(line == other for other in it) for line in small)


def same_input_context(started: Optional[tuple], now: Optional[tuple]) -> bool:
    """``now`` is still the context a pending draft was started in (:func:`input_context`):

    * ABOVE the box nothing is new or changed — lines may only have gone (a growing draft
      scrolls them off the top, covers the bottom of a top-anchored transcript, or a transient
      row in between goes away); a spinner glyph's frame is not a change; the CLI's own
      suggestion row for the box's slash command is not context (:func:`input_context`);
    * BELOW the box every line was there already, or is one of the narrow controls a CLI redraws
      by itself while typing (:data:`_VOLATILE_BELOW`: claude's mode line, the ``? for shortcuts``
      / ``← for agents`` hints, codex's status line, a ``/command`` completion row).

    Anything else — a title anywhere above, an instruction anywhere below — is a new context."""
    if started is None or now is None:
        return False
    if not _only_lines_gone(now[0], started[0]):
        return False
    known = {norm for norm, _raw in started[1]}
    return all(norm in known or _volatile_below(raw) for norm, raw in now[1])


def _volatile_below(raw: str) -> bool:
    """A line under the box that a CLI redraws by itself while typing (:data:`_VOLATILE_BELOW`) —
    and never one that asks, offers a key or lists a menu, whatever its shape."""
    return (any(rx.match(raw) for rx in _VOLATILE_BELOW)
            and not (FOOTER_RE.match(raw.strip()) or _menu_mark(raw.strip())))


def _composer_below(win: list, at: int) -> bool:
    """True iff an IDLE COMPOSER is drawn below window line ``at`` — so what sits at ``at`` is
    transcript scrolling above a ready prompt, not a live pop-up. A live modal replaces the
    composer; it is never drawn above one (except on :data:`OVER_COMPOSER_RUNTIMES`, see
    :func:`_overlay`). Signatures: a ``? for shortcuts`` hint (claude / codex); an input box
    (:func:`_input_box` — one that is not a ready input is itself ambiguous and reads unknown, see
    :func:`_ambiguous_input`); a named input prompt (``kimi >``).

    "An input box below" is asked of THE live box (:func:`_live_box`): any box below ``at`` means
    the last one is below it too, so this is the same answer, read the one way every reader reads
    the box (card 2026-11-28)."""
    live = _live_box(win)
    if live is not None and live[0] > at:
        return True
    for i in range(at + 1, len(win)):
        ln = win[i]
        if "? for shortcuts" in ln or _NAMED_PROMPT_RE.match(ln):
            return True
    return False


def _only_footer_below(win: list, at: int, p: Popup) -> bool:
    """Verify the complete adjacent heading, bracket row and footer of an opted-in entry.

    Matching entire lines prevents an old heading from authorising the Skip key of another menu.
    Blank lines and differences in heading/row spacing are allowed. Below the row: exactly one
    line, starting with one of the entry's hints, then nothing or a right-aligned status. The
    status is checked by what it must NOT be — a menu (``[n]`` items, numbered rows, y/n, a chooser
    footer), a busy sign (``esc to …``, a spinner, a busy status row) — never by model or effort
    names, so new models, efforts or extra fields keep reading.
    """
    live = _live_box(win)
    if live is not None and live[0] > at:
        return False

    above = [" ".join(ln.lower().split()) for ln in win[:at + 1] if ln.strip()]
    expected = [" ".join(ln.lower().split()) for ln in p.match]
    if above[-len(expected):] != expected:
        return False

    below = [ln.strip() for ln in win[at + 1:] if ln.strip()]
    if len(below) != 1:
        return False
    line = below[0]
    hint = next((h for h in p.footer_below if line.lower().startswith(h.lower())), None)
    if hint is None:
        return False
    rest = line[len(hint):]
    if rest and not re.match(r"[ \t]{2,}\S", rest):
        return False                      # the hint's own words go on: not the hint
    # The checks read the STATUS after the hint: menu rows, chooser footers, cursor rows and busy
    # rows are matched at the START of a line, so on the whole line (it starts with the hint) they
    # could never fire.
    status = rest.strip()
    if not status:
        return True                       # the bare hint
    return not ("?" in status or _menu_mark(status) or _is_cursor_line(status)
                or activity_row(status) or re.match(rf"[{_SPIN_GLYPHS}]\s", status)
                or _SPINNER_RE.search(status) or re.search(r"\[\d\]", status)
                or re.search(r"(?i)\besc to\b", status))


def _numbered_rows(win: list):
    """The LAST run of consecutively numbered option rows in ``win``: [(win_index, label, cursor)]."""
    found = []
    for i, ln in enumerate(win):
        m = NUMBERED_ROW_RE.match(ln)
        if m:
            found.append((i, int(m.group("num")), m.group("label"), bool(m.group("cur"))))
    run: list = []
    for item in reversed(found):
        if not run or (item[1] == run[-1][1] - 1):
            run.append(item)
        else:
            break
    return [(i, label, cur) for i, _n, label, cur in reversed(run)]


def _option_rows(win: list, options: tuple, *, prefix_option: str = ""):
    """The LAST contiguous group of unnumbered rows whose label IS one of ``options`` (anchored):
    [(win_index, label, cursor)]. An earlier copy of the same menu (a redraw left above) is not
    part of the menu that is waiting; a question line (``Switch to …?``) is a title, not a row."""
    out = []
    for i, ln in enumerate(win):
        if _QUESTION_RE.search(ln):
            continue
        m = BARE_ROW_RE.match(ln)
        if m and any(_label_is(m.group("label"), o, prefix=bool(prefix_option and o == prefix_option))
                     for o in options):
            out.append((i, m.group("label"), bool(m.group("cur"))))
    group: list = []
    for item in reversed(out):
        if group and item[0] != group[-1][0] - 1:
            break
        group.append(item)
    return list(reversed(group))


def _bracket_rows(win: list):
    """A one-line bracket menu: [(win_index, label, digit)] for the LAST line holding ≥2 items."""
    for i in range(len(win) - 1, -1, -1):
        items = BRACKET_ITEM_RE.findall(win[i])
        if len(items) >= 2:
            return [(i, label.strip(), digit) for digit, label in items]
    return []


#: The runtimes that draw menus ABOVE a composer that stays on screen — derived from the catalogue's
#: own ``over_composer`` entries (hermes, grok, opencode). On them a composer below a chooser does
#: not prove the chooser is transcript.
OVER_COMPOSER_RUNTIMES = frozenset(r for p in CATALOGUE if p.over_composer for r in p.runtimes)
_BOX_EDGE_RE = re.compile(r"^\s*[│┃].*[│┃]\s*$")


def _line_label(line: str) -> str:
    """A line's text without box gutters / corners / the cursor glyph, lower-cased."""
    t = re.sub(rf"^[\s│┃|╭╰├─]*[{CURSOR_GLYPHS}]?\s*", "", str(line))
    return " ".join(t.strip(" │┃|╮╯─").split()).lower()


def _is_border(line: str) -> bool:
    """A rule, a box edge or an empty box row — drawing, not content."""
    return bool(_RULE_RE.match(line)) or not _line_label(line).strip(" ╭╮╰╯├┤┬┴┼")


def _chooser_line(win: list, i: int) -> bool:
    """Line ``i`` is part of SOME menu: a numbered row, a chooser footer, a bracket menu, a y/n
    prompt, or a cursor row that is not a QUIET composer (:func:`_quiet_composer` — an input box
    holding anything but a ready input is no excuse: it may be a menu)."""
    return _menu_mark(win[i]) or (_is_cursor_line(win[i]) and not _quiet_composer(win, i))


def _overlay(win: list, i: int, runtime: str, strong: bool) -> bool:
    """The chooser at line ``i`` is an ACTIVE OVERLAY even if a composer is drawn below it: it is
    boxed (``│ … │``), or the runtime draws menus over a persistent composer and the tell is a
    strong one (a footer, a cursor on a row) — a quoted transcript list is neither."""
    return bool(_BOX_EDGE_RE.match(win[i])) or (strong and runtime_of(runtime)
                                                in OVER_COMPOSER_RUNTIMES)


def _contested(win: list, top: int) -> View:
    """A catalogue entry's identity is on screen but its block holds something else too — another
    menu's rows, cursor or question. Ambiguous is UNKNOWN: no automated key goes in."""
    return View(state="unknown", excerpt=excerpt(_rows(win, max(0, top)), head=200))


def _answer_row_matches(lbl: str, p: Popup) -> bool:
    """True iff row label ``lbl`` matches ``p.answer`` (or ``p.options[-1]`` for ``DISMISS``).
    When ``p.exact_answer`` is True, the row's ENTIRE normalized label must equal ``p.answer`` —
    never discarding trailing text after 2+ spaces (e.g. ``Keep current model  (never show again)``)."""
    anchor = p.answer or (p.options[-1] if p.kind == DISMISS and p.options else "")
    if not anchor:
        return False
    if p.exact_answer and p.answer:
        return _norm_label(lbl) == _norm_label(p.answer)
    return _label_is(lbl, anchor, prefix=p.answer_prefix)


def _exact_block_is_live(win: list, p: Popup, rows: list, top: int, bottom: int) -> Optional[int]:
    """Active-block verification for ``exact_answer`` entries (e.g. ``codex-rate-limit-model-switch``).
    Returns the verified block end line index (the footer line when ``p.bottom`` is set, else
    ``bottom``), or ``None`` if the block is ambiguous, incomplete, reordered, or detached:

    * EXACTLY ONE row must show the cursor (zero cursors = quoted transcript; two cursors =
      ambiguous stale marker — never guess which row is live);
    * EVERY line in ``win[top:bottom + 1]`` must be one of the parsed option rows (rejects both
      wrapped continuations under a row and unfamiliar bare options inserted between numbered rows);
    * if any row is numbered, all rows must be numbered ``1..len(p.options)`` in sequence;
    * ALL expected options in ``p.options`` must appear in exact order (rejects reordered rows and
      partial/incomplete menus), with the answer row at its expected position matching ``p.answer``
      in full (never discarding trailing suffixes);
    * every identity phrase (``p.match`` not in ``p.options``) sits directly above ``top`` with no
      unrelated lines between them and ``top``;
    * ``p.bottom`` footer sits directly at ``bottom + 1``, with no busy line anywhere below."""
    if sum(1 for _i, _l, c in rows if c) != 1:
        return None
    own = {i for i, _l, _c in rows}
    if len(own) != len(rows) or any(j not in own for j in range(top, bottom + 1)):
        return None
    nums = [NUMBERED_ROW_RE.match(win[i]) for i, _l, _c in rows]
    if any(nums) and (not all(nums) or [int(m.group("num")) for m in nums] != list(range(1, len(rows) + 1))):
        return None
    if not p.options or len(rows) != len(p.options):
        return None
    answer_idx = [k for k, opt in enumerate(p.options) if _norm_label(opt) == _norm_label(p.answer)]
    if len(answer_idx) != 1:
        return None
    want_target = answer_idx[0]
    for k, ((_i, lbl, _c), opt) in enumerate(zip(rows, p.options)):
        if k == want_target:
            if not _answer_row_matches(lbl, p):
                return None
        elif not _label_is(lbl, opt) or _answer_row_matches(lbl, p):
            return None
    target_line = rows[want_target][0]
    if p.bottom:
        footer_at = bottom + 1
        if footer_at >= len(win) or not any(
                flat(_line_label(win[footer_at])).startswith(flat(b)) for b in p.bottom):
            return None
        if any(b in flat(ln) for ln in win[footer_at + 1:] for b in _BUSY_LINE_FLAT):
            return None
        block_end = footer_at
    else:
        if target_line == bottom and bottom + 1 < len(win) and not FOOTER_RE.match(win[bottom + 1]):
            return None
        block_end = bottom + 1 if (bottom + 1 < len(win) and FOOTER_RE.match(win[bottom + 1])) else bottom
    labels = {flat(o) for o in p.options}
    ident = [m for m in p.match if flat(m) not in labels]
    if ident:
        covered: set = set()
        for phrase in ident:
            at = _phrase_at(win, phrase, top - 1) if top > 0 else None
            if at is None:
                return None
            covered.update(at)
        lo = min(covered)
        # Every line between the menu's earliest identity line and its first row must belong to the
        # identity block (or be a bare box border) — an unrelated title or old rows in between fail.
        if any(j not in covered and not _is_border(win[j]) for j in range(lo, top)):
            return None
    return block_end


def _match_rows_entry(win: list, p: Popup) -> Optional[View]:
    """``win`` shows the row-answered entry ``p`` → a known View; its identity on screen but its
    block contested → an UNKNOWN View; else ``None``."""
    fwin = flat("\n".join(win))
    if not all(flat(m) in fwin for m in p.match):
        return None
    # The row that FINDS the block: the answer row — or, for a dismiss entry (answered by a key,
    # never a row), the last row the CLI always draws. It is matched by text exactly like an answer.
    anchor = p.answer or (p.options[-1] if p.kind == DISMISS and p.options else "")
    if not anchor:
        return None
    # The opted-in layout is a bracket menu. Older numbered or bare Skip rows in the transcript
    # cannot take precedence over the live bracket row at the bottom of the screen.
    rows = [] if p.footer_below else _numbered_rows(win)
    if not p.footer_below and not any(_answer_row_matches(lbl, p) for _i, lbl, _c in rows):
        rows = _option_rows(win, p.options, prefix_option=p.answer if p.answer_prefix else "")
    keys: list = []
    if not any(_answer_row_matches(lbl, p) for _i, lbl, _c in rows):
        brackets = _bracket_rows(win)
        if any(_answer_row_matches(lbl, p) for _i, lbl, _d in brackets):
            rows = [(i, lbl, False) for i, lbl, _d in brackets]
            keys = [d for _i, _l, d in brackets]
    if not any(_answer_row_matches(lbl, p) for _i, lbl, _c in rows):
        return None                       # the words are there, the menu is not — text, not a pop-up
    top, bottom = min(i for i, _l, _c in rows), max(i for i, _l, _c in rows)
    if p.footer_below:
        if not keys or top != bottom or not _only_footer_below(win, bottom, p):
            return None                   # the complete bracket-menu block must be live
    elif not p.over_composer and _composer_below(win, bottom):
        return None                       # transcript above a ready prompt
    block_end = len(win) - 1
    if p.kind == DISMISS:
        if sum(1 for _i, _l, c in rows if c) != 1 or not _dismiss_block_is_live(win, p, top, bottom):
            return None                   # the words and a list are there, the live menu is not
        block_end = bottom + 1
    if p.exact_answer:
        verified_end = _exact_block_is_live(win, p, rows, top, bottom)
        if verified_end is None:
            return None                   # incomplete, ambiguous cursor, extra row, or detached block
        block_end = verified_end
    # THE ACTIVE BLOCK (audit rework #3): after the entry's own rows only its own verified footer
    # may follow. A numbered row, a cursor row, a bracket menu, a y/n, or a LATER footer past
    # ``block_end`` belongs to ANOTHER menu — the one actually waiting — so this (stale) match
    # authorises nothing.
    own = {i for i, _l, _c in rows}
    if any(j not in own and _chooser_line(win, j)
           and not (j <= block_end and FOOTER_RE.match(win[j]))
           for j in range(top, len(win))):
        return _contested(win, top - 6)
    # ITS OWN QUESTION (audit rework #4): between the entry's question line and its rows, a line
    # that asks something else is a different menu's title — the rows below are that menu's.
    labels = {flat(o) for o in p.options}
    ident = [flat(m) for m in p.match if flat(m) not in labels]
    asks = [i for i in range(top) if any(m in flat(win[i]) for m in ident)]
    if asks and any(_QUESTION_RE.search(win[j]) for j in range(asks[-1] + 1, top)):
        return _contested(win, asks[-1])
    labels_seen = [_norm_label(lbl) for _i, lbl, _c in rows]
    cursors = [k for k, (_i, _l, c) in enumerate(rows) if c]
    if len(cursors) > 1:
        return _contested(win, top - 6)
    cursor = cursors[0] if cursors else None
    # A dismiss entry has NO target row: nothing on it is ever selected (Enter is refused).
    target = None if p.kind == DISMISS else \
        next(k for k, (_i, lbl, _c) in enumerate(rows) if _answer_row_matches(lbl, p))
    return View(state="known", entry=p, rows=labels_seen, cursor=cursor, target=target, keys=keys,
                excerpt=excerpt(_rows(win, max(0, top - 6), block_end + 1)), end=block_end)


#: How many non-blank lines may stand between a dismiss entry's question and its first row.
_DISMISS_LEAD_LINES = 2
#: A CLI's busy line: drawn under a menu, it says the screen is a working turn, not a waiting menu.
_BUSY_LINE_FLAT = ("esctointerrupt",)


def _dismiss_block_is_live(win: list, p: Popup, top: int, bottom: int) -> bool:
    """A ``dismiss`` entry is answered by Esc, which on a working CLI also stops the turn, so its
    block must be the menu that waits right now, drawn whole (audit of 774f615): its question
    (``match[0]``) at most :data:`_DISMISS_LEAD_LINES` lines above its first row, its footer
    (``bottom``) the first line under its last row, and no busy line anywhere below it. The
    question above a reply's own numbered list, or a menu with a working turn drawn under it, is
    not the live menu."""
    lead = _phrase_at(win, p.match[0], top - 1) if top > 0 else None
    if lead is None or top - lead[-1] - 1 > _DISMISS_LEAD_LINES:
        return False
    if not p.bottom or bottom + 1 >= len(win) \
            or not any(flat(_line_label(win[bottom + 1])).startswith(flat(b)) for b in p.bottom):
        return False
    return not any(b in flat(ln) for ln in win[bottom + 1:] for b in _BUSY_LINE_FLAT)


def _phrase_at(win: list, phrase: str, last: int) -> Optional[list]:
    """The line(s) of the occurrence of ``phrase`` nearest ABOVE (or on) line ``last`` — one line,
    or two when the CLI wrapped the phrase over a line break; ``None`` if it is not there."""
    f = flat(phrase)
    for k in range(last, -1, -1):
        if f in flat(win[k]):
            return [k]
        if k + 1 <= last and f in flat(win[k] + win[k + 1]):
            return [k, k + 1]
    return None


def _column_run(win: list, i: int, gaps: set) -> list:
    """The rows of the unnumbered list whose cursor row is ``i``: the contiguous lines in the same
    text column (no blank line, rule, numbered row or footer between them)."""
    col = BARE_ROW_RE.match(win[i]).start("label")

    def sib(j: int) -> bool:
        if not 0 <= j < len(win) or _RULE_RE.match(win[j]) or _menu_mark(win[j]):
            return False
        m = BARE_ROW_RE.match(win[j])
        return bool(m and not m.group("cur") and abs(m.start("label") - col) <= 1)
    lo = hi = i
    while lo not in gaps and sib(lo - 1):
        lo -= 1
    while hi + 1 not in gaps and sib(hi + 1):
        hi += 1
    return list(range(lo, hi + 1))


def _numbered_run_up(win: list, i: int) -> list:
    """The numbered rows ending at row ``i``, going up while the numbers count down (a row's
    wrapped description line may sit between two rows; a menu mark of any other kind ends it)."""
    num = int(NUMBERED_ROW_RE.match(win[i]).group("num"))
    run, j, skipped = [i], i - 1, 0
    while j >= 0 and num > 1 and skipped <= 2:
        m = NUMBERED_ROW_RE.match(win[j])
        if m and int(m.group("num")) == num - 1:
            run.insert(0, j)
            num, skipped = num - 1, 0
        elif m or _chooser_line(win, j) or _is_border(win[j]) or _QUESTION_RE.search(win[j]):
            break
        else:
            skipped += 1
        j -= 1
    return run


def _picker_rows(win: list, e: int, p: Popup, gaps: set) -> tuple:
    """The picker's rows: the lowest row structure at or above its bottom line ``e`` —
    ``("numbered", [indices])``, ``("cursor", [indices])`` or ``("", [])``. A lone cursor line ON
    the bottom line of an over-composer picker is its composer holding the command (grok's
    ``❯ /model …``), not a row."""
    for i in range(e, -1, -1):
        if _extra_row(win[i], p):
            continue
        if NUMBERED_ROW_RE.match(win[i]):
            return "numbered", _numbered_run_up(win, i)
        if _is_cursor_line(win[i]) and not _quiet_composer(win, i):
            run = _column_run(win, i, gaps)
            if i == e and len(run) == 1 and p.over_composer:
                continue
            return "cursor", run
    return "", []


def _extra_row(line: str, p: Popup) -> bool:
    """``line`` is one of the picker's declared unnumbered extra rows (:attr:`Popup.extra_rows`)."""
    return bool(p.extra_rows) and any(re.search(rx, _line_label(line)) for rx in p.extra_rows)


def _match_picker(win: list, p: Popup, gaps: set) -> Optional[View]:
    """``win`` shows the picker ``p`` as its ACTIVE block → a known View; its identity on screen
    but the block contested → an UNKNOWN View; else ``None``.

    The block runs from the picker's header (the nearest line holding each identity phrase) to its
    own bottom line, and must hold ONE menu, drawn the picker's way (``layout``):

    * nothing that waits for a key comes after the bottom line — only a VERIFIED composer;
    * inside the block: one row run (one numbered run, or one cursor and its column), no second
      cursor, no second run, no y/n or bracket menu, no line asking a question;
    * between the header and the first row: only identity lines, borders and the entry's declared
      ``lead`` lines — a stale header above a different menu's question and rows is NOT the picker,
      even when that menu ends in the same standard footer (audit rework #4)."""
    ends = [i for i, ln in enumerate(win)
            if any(_line_label(ln).startswith(b.lower()) for b in p.bottom)]
    if not ends:
        return None
    e = ends[-1]
    ident: set = set()
    for m in p.match:
        at = _phrase_at(win, m, e)
        if at is None:
            return None
        ident.update(at)
    top = min(ident)
    if not p.over_composer and _composer_below(win, e):
        return None                       # a picker quoted in the transcript above an idle prompt
    if any(_chooser_line(win, j) for j in range(e + 1, len(win))):
        return _contested(win, top)       # another menu is drawn after this picker
    style, rows = _picker_rows(win, e, p, gaps)
    if rows and rows[-1] >= top:
        top = min(top, rows[0])
    else:
        style, rows = "", []
    if style != ("" if p.layout == "plain" else p.layout):
        return _contested(win, top)       # rows drawn another way — or none where rows belong
    own = set(rows)
    for j in range(top, e + 1):
        ln = win[j]
        if j in own or (rows and j > rows[0] and _extra_row(ln, p)):
            continue
        if j == e and p.over_composer and _is_cursor_line(ln):
            continue                      # the composer holding the picker's command (grok)
        if NUMBERED_ROW_RE.match(ln) or YES_NO_RE.search(ln) or len(BRACKET_ITEM_RE.findall(ln)) >= 2 \
                or (_is_cursor_line(ln) and j not in ident and not _quiet_composer(win, j)):
            return _contested(win, top)   # a second menu inside the picker's block
        if j in ident:
            continue
        if rows and j < rows[0]:
            # THE LEAD: only an empty box row or a declared line of this picker. No real picker
            # draws a rule or a box edge between its header and its rows — a nested box there is
            # another menu.
            empty_box_row = not _RULE_RE.match(ln) and _is_border(ln)
            if not (empty_box_row or any(re.search(rx, _line_label(ln)) for rx in p.lead)
                    or (p.lead_rule and _BARE_RULE_RE.match(ln) and j > top
                        and any(re.search(rx, _line_label(win[j - 1])) for rx in p.lead))):
                return _contested(win, top)   # an unexplained line between the header and the rows
            continue
        if not _is_border(ln) and _QUESTION_RE.search(ln):
            return _contested(win, top)   # another menu's question
    return View(state="known", entry=p, excerpt=excerpt(_rows(win, top, e + 1)[-14:]), end=e)


#: A numbered list with NO cursor and NO footer is still a pop-up when it is the bottom of the screen
#: (only this many non-blank lines may follow its last row) and no composer is drawn below it —
#: "New storage preference? / 1. Enable cloud sync / 2. Keep local" (the audit's reproduction).
_BOTTOM_LIST_SLACK = 2


def _bare_selector(win: list, runtime: str = "") -> Optional[tuple]:
    """``(first_row, last_row)`` of an UNNUMBERED selector reaching the bottom of the screen, or
    ``None``: a cursor on a worded row (``❯ Yes, sync it``) with at least one sibling row in the
    same text column (``  Not this time``) — antigravity's trust menu SHAPE, with any words, no
    footer needed (audit rework #2), and any length: the cursor may be on row 1 of a 30-row list
    (audit rework #4). A lone cursor line is an input prompt, not a menu; a VERIFIED composer is
    claude's / hermes' input box; nothing counts above an idle composer."""
    n = len(win)
    for i in range(n - 1, -1, -1):
        m = BARE_ROW_RE.match(win[i])
        if not (m and m.group("cur")) or NUMBERED_ROW_RE.match(win[i]):
            continue
        if not m.group("label").strip() or _input_box(win, i) is not None:
            continue
        col = m.start("label")

        def sib(j: int) -> bool:
            if not 0 <= j < n or _RULE_RE.match(win[j]) or NUMBERED_ROW_RE.match(win[j]):
                return False
            mm = BARE_ROW_RE.match(win[j])
            # A " · "-separated line is a STATUS line (codex's "gpt-5.6-sol high · /tmp/…" under
            # its input row, claude's footers), never a menu row.
            return bool(mm and not mm.group("cur") and abs(mm.start("label") - col) <= 1
                        and len(mm.group("label")) <= 80 and " · " not in mm.group("label"))
        lo = hi = i
        while sib(lo - 1):
            lo -= 1
        while sib(hi + 1):
            hi += 1
        if hi == lo:
            continue
        if _composer_below(win, lo - 1) and not _overlay(win, i, runtime, strong=True):
            continue                          # quoted transcript above a ready prompt
        if hi < n - 1 - _BOTTOM_LIST_SLACK and not _overlay(win, i, runtime, strong=True):
            continue
        return lo, hi
    return None


#: OpenCode's DIALOG FRAME (audit rework #5). Every dialog it draws — model, provider, agent,
#: session and command lists, confirmations — puts its title at the left of its first row and the
#: close key ``esc`` alone at the right, whatever the title says; its rows are plain text and the
#: selected one is marked by COLOUR only (no glyph, no number), so no row heuristic sees them. Its
#: ordinary screen never ends a line on a lone ``esc``: the busy line reads ``esc interrupt`` (one
#: space, then a word), prose says ``q/esc``. A renamed or brand-new dialog is still this frame.
_DIALOG_HEAD_RE = re.compile(r"\S\s{2,}esc(?:\s{2,}|\s*$)", re.IGNORECASE)
#: The runtimes that draw that frame — and an unnamed runtime, whose pane is read strictly.
DIALOG_FRAME_RUNTIMES = frozenset({"opencode", ""})
#: How much of a dialog below its head line the unknown View quotes.
_DIALOG_EXCERPT_LINES = 16


def _generic(win: list, runtime: str = "") -> Optional[tuple]:
    """``(block_start, tell_line, excerpt_stop)`` of a CLI-agnostic "waiting for a key" tell, or
    ``None``:

    * a numbered list (starting at 1, or with a cursor on one of its rows — a scrolled long list)
      that IS the bottom of the screen or is boxed, of ANY length;
    * an unnumbered selector reaching the bottom (:func:`_bare_selector`), of any length;
    * in the bottom :data:`TAIL_LINES`: a chooser footer, a cursor on a numbered row with a
      sibling row, a bracket menu, or a y/n prompt;
    * on :data:`DIALOG_FRAME_RUNTIMES`: a dialog head (``Title … esc``) ANYWHERE on the screen —
      OpenCode centres its dialogs far above the bottom and over its composer.

    Never true of a line above an idle composer (unless the runtime draws overlays over one)."""
    n = len(win)
    run = _numbered_rows(win)
    numbered = {i for i, _l, _c in run}
    if len(run) >= 2 and (NUMBERED_ROW_RE.match(win[run[0][0]]).group("num") == "1"
                          or any(c for _i, _l, c in run)):
        boxed = _overlay(win, run[-1][0], runtime, strong=False)
        if (run[-1][0] >= n - 1 - _BOTTOM_LIST_SLACK or boxed) \
                and (boxed or not _composer_below(win, run[-1][0])):
            return run[0][0], run[-1][0], run[-1][0] + 4
    bare = _bare_selector(win, runtime)
    if bare is not None:
        return bare[0], bare[1], bare[1] + 4
    for i in range(n - 1, max(-1, n - 1 - TAIL_LINES), -1):
        ln = win[i]
        tell = (FOOTER_RE.match(ln) or YES_NO_RE.search(ln)
                or len(BRACKET_ITEM_RE.findall(ln)) >= 2
                or (i in numbered and NUMBERED_ROW_RE.match(ln).group("cur") and len(numbered) >= 2))
        if tell and _turn_interrupt_hint(win, i, runtime):
            continue
        if tell and (not _composer_below(win, i) or _overlay(win, i, runtime, strong=True)):
            start = run[0][0] if (i in numbered or (run and run[-1][0] < i)) else i
            return min(start, i), i, i + 4
    if runtime_of(runtime) in DIALOG_FRAME_RUNTIMES:
        for i in range(n - 1, -1, -1):
            if _DIALOG_HEAD_RE.search(win[i]):
                return i, i, i + _DIALOG_EXCERPT_LINES
    return None


_ESC_HINT_RE = re.compile(r"^(?:esc|escape)\s+(?:to\s+)?(?:cancel|interrupt|stop)$", re.I)


def _turn_interrupt_hint(win: list, i: int, runtime: str) -> bool:
    """Line ``i`` is a busy CLI's "press Esc to stop this turn" hint, not a menu's footer
    (antigravity 1.5.11, mid-turn: ``esc to cancel   auto · Gemini 4 Hydrogen · medium · 1
    task(s) · /tasks``, live 2026-11-18). It holds ONE hint, Esc to cancel/interrupt/stop, and
    at most a status line after a wide gap; a READY composer is drawn above it; and nothing
    between the two is part of any menu (no row, cursor, footer, question). A known runtime that
    does not draw menus over its composer only — elsewhere the line stays a tell."""
    rt = runtime_of(runtime) if runtime else ""
    if not rt or rt in OVER_COMPOSER_RUNTIMES:
        return False
    parts = re.split(r"\s{3,}", win[i].strip(), maxsplit=1)
    if not _ESC_HINT_RE.match(parts[0].strip()):
        return False
    status = parts[1] if len(parts) > 1 else ""
    if "?" in status or _menu_mark(status) or YES_NO_RE.search(status):
        return False
    # THE live box (card 2026-11-28): a busy hint belongs to the box the CLI types into. A hint
    # under a stale frame higher up is transcript — and with the live box below it, a tell there
    # is excused by :func:`_composer_below` anyway, so this reads the same screens the same way.
    live = _live_box(win)
    if live is None or live[0] >= i:
        return False
    _j, text, close = live
    return (_box_is_ready(text, runtime) and close < i
            and not any(_chooser_line(win, k) or "?" in win[k] for k in range(close + 1, i)))


def generic_tell(win: list, runtime: str = "") -> Optional[int]:
    """The window index of a CLI-agnostic "waiting for a key" tell (see :func:`_generic`)."""
    g = _generic(win, runtime)
    return None if g is None else g[1]


#: One row of a slash-command COMPLETION menu: an optional cursor glyph, the command, two or more
#: spaces, its description (antigravity 1.5.11: ``> /model  Set a model, or run a single prompt…``).
_COMPLETION_ROW_RE = re.compile(
    rf"^\s*(?P<cur>[{CURSOR_GLYPHS}]\s*)?(?P<cmd>/[\w:.\-]+)\s{{2,}}\S.*$")


#: One row of a slash command's ARGUMENT completion (antigravity 1.5.20, live 2026-11-29: a typed
#: ``/model Gemini 3.8 Flash (Low)`` is answered with ``> Gemini 3.8 Flash (Low)      gemini-3.8-
#: flash-low``): an optional cursor glyph, a label, two or more spaces, ONE value word.
_ARG_COMPLETION_ROW_RE = re.compile(
    rf"^\s*(?P<cur>[{CURSOR_GLYPHS}]\s*)?(?P<label>\S.*?)\s{{2,}}(?P<val>[\w:.\-/]+)\s*$")
#: ``   ↓ 22 more`` — an argument completion list longer than its window.
_MORE_ROWS_RE = re.compile(r"^\s*[↑↓]\s*\d+\s+more\s*$")


_HINT_RE = re.compile(r"^(?:↑/↓|↑↓|↓↑|enter|return|tab|esc|escape)\s+(?:to\s+)?"
                      r"(?:navigate|select|complete|cancel|close)$", re.I)


def _completion_footer(line: str) -> bool:
    """A completion menu's footer line: ONLY key hints for moving, picking, completing or
    cancelling (``↑/↓ Navigate · enter Select · tab Complete`` / ``esc to cancel``), optionally
    followed, after a wide gap, by a status line with no question and no hint of its own
    (``auto · Gemini 4 Argon · high``). A footer that confirms, approves or asks — ``Enter to
    confirm: reset ALL settings? · Esc to cancel`` — is not one (audit 2026-11-18 #2)."""
    parts = re.split(r"\s{3,}", str(line).strip(), maxsplit=1)
    hints = [h.strip() for h in parts[0].split("·") if h.strip()]
    if not hints or not all(_HINT_RE.match(h) for h in hints):
        return False
    status = parts[1] if len(parts) > 1 else ""
    return not ("?" in status or _menu_mark(status) or YES_NO_RE.search(status))


#: Words a row of BUTTONS carries (``Allow once · Allow always · Deny``) and a status line never does.
_BUTTON_WORD_RE = re.compile(
    r"(?i)\b(?:allow|deny|approve|reject|decline|confirm|cancel|continue|yes|no|ok|"
    r"always|never|once|delete|overwrite|reset|retry|skip|quit|exit)\b")


def _status_only(line: str) -> bool:
    """A CLI's right-aligned STATUS line on a row of its own (agy 1.5.20 draws ``auto · Gemini 3.8
    Flash · low`` under its completion footer): far indented, ``·``-separated, with no question, no
    menu mark, no yes/no and no button word — never a row of buttons (audit 2026-11-29)."""
    raw = str(line)
    st = raw.strip()
    return (len(raw) - len(raw.lstrip()) >= 20 and "·" in st and "?" not in st
            and not _menu_mark(st) and not YES_NO_RE.search(st)
            and not _BUTTON_WORD_RE.search(st))


def _arg_completion_row(line: str):
    """A ``label  value`` argument-completion row (:data:`_ARG_COMPLETION_ROW_RE`) that is no
    question, no menu mark and no yes/no (audit 2026-11-29: ``Delete all sessions?   yes``,
    ``1. Delete everything   now`` are not completion rows)."""
    m = _ARG_COMPLETION_ROW_RE.match(line)
    if m is None:
        return None
    body = f"{m.group('label')} {m.group('val')}"
    if ("?" in body or _menu_mark(m.group("label")) or YES_NO_RE.search(body)
            or _BUTTON_WORD_RE.search(body)):
        return None
    return m


def _without_own_completion(win: list) -> list:
    """``win`` minus a slash-command COMPLETION menu drawn under the input box that holds the
    command it completes — that menu is the box's own echo, not a pop-up (live 2026-11-18).

    antigravity 1.5.11 answers a typed ``/model`` with a menu UNDER its box::

        ────────────
        > /model
        ────────────
        > /model  Set a model, or run a single prompt on another model
          ↑/↓ Navigate · enter Select · tab Complete
        esc to cancel                                   auto · Gemini 4 Argon · high

    Read as a menu, it hid the box: every ``/model`` the suite typed was refused its Enter, so
    calibration and every agy departure's model step stalled. It is dropped ONLY when it is, line
    for line, a completion menu — completion rows and footers, nothing else — whose ONE cursor row
    is EXACTLY the command in the box, and the box holds nothing but that command. What is left is
    the box itself, which reads as the draft it is (:func:`_ambiguous_input`): the suite's own
    typing is owned (:func:`owns_draft`) and its Enter runs the command it typed; a person's
    ``/model`` is never owned and still refuses. Any other shape is left whole, and judged as
    before. CLI-agnostic: no CLI's wording is matched, only the shape.

    The ARGUMENT completion is the same rule one word further (agy 1.5.20, owner 2026-11-29: the
    train sets a model with ``/model <name>`` / ``/model <id>``)::

        > /model Gemini 3.8 Flash (Low)
        ────────────
        > Gemini 3.8 Flash (Low)      gemini-3.8-flash-low
          ↑/↓ Navigate · enter Select · tab Complete
                                                   auto · Gemini 4 Neon · low

    — dropped only when the box holds ONE ``/command <argument>`` line, every row under it is a
    two-column ``label  value`` row (or ``↓ N more``, a footer, a last status-only line), exactly
    ONE row is lit, and its label or value IS the typed argument: Enter there runs exactly what was
    typed. A row that asks, is numbered or says yes/no is no completion row; a last right-aligned
    status-only line (:func:`_status_only`) is allowed in this shape only."""
    for i in range(len(win) - 1, -1, -1):
        box = _input_box(win, i)
        if box is None:
            continue
        text, close = box
        if close >= len(win) - 1 or not _PLAIN_RULE_RE.match(win[close]) or len(text) != 1:
            continue
        cmd = " ".join(str(text[0]).split())
        bare = re.fullmatch(r"/[\w:.\-]+", cmd) is not None
        arg = None if bare else re.fullmatch(r"/[\w:.\-]+ (\S.*)", cmd)
        if not bare and arg is None:
            continue
        cursors: list = []
        rows = 0
        tail = win[close + 1:]
        for j, ln in enumerate(tail):
            m = _COMPLETION_ROW_RE.match(ln) if bare else _arg_completion_row(ln)
            if m:
                rows += 1
                if m.group("cur"):
                    cursors.append(m.group("cmd") if bare else (m.group("label"), m.group("val")))
            elif _completion_footer(ln) or (not bare and _MORE_ROWS_RE.match(ln)):
                continue
            elif not bare and j == len(tail) - 1 and _status_only(ln):
                continue
            else:
                break
        else:
            if bare and rows and cursors == [cmd]:
                return win[:close + 1]
            if arg is not None and rows and len(cursors) == 1:
                want = " ".join(arg.group(1).split()).lower()
                label, val = cursors[0]
                if want in (" ".join(label.split()).lower(), val.lower()):
                    return win[:close + 1]
    return win


#: THE EVIDENCE IS REDACTED WITH THE WHOLE SCREEN AS CONTEXT (audit reworks #6, #7): a value the
#: terminal wrapped is recognised only with the row above it, and an excerpt slice — or the
#: detector's own row limit (:data:`MAX_SCREEN_LINES`) — can fall between the two. While
#: :func:`detect` runs, its window sits here with the WHOLE received screen and where each window
#: row came from in it; on first use the whole screen is redacted (rows kept — ``redact`` never
#: changes a text's row count) and the window's rows are taken from that copy, and every excerpt
#: is cut from them at the same positions. Detection itself reads the RAW rows — nothing here
#: changes what a screen is taken for.
_SAFE_WIN: contextvars.ContextVar = contextvars.ContextVar("popups_safe_win", default=None)


def _rows(win: list, a: int, b: Optional[int] = None) -> list:
    """``win[a:b]`` — from the redacted copy of ``win`` when it is the window :func:`detect` is
    reading (the evidence any excerpt is made of), else as it is (``excerpt`` redacts it)."""
    ctx = _SAFE_WIN.get()
    if ctx is None or ctx[0] is not win:
        return win[a:b]
    if ctx[1] is None:
        whole, where = ctx[2], ctx[3]
        safe = redact("\n".join(whole)).split("\n")
        if len(safe) != len(whole):                 # never misaligned: row by row instead
            safe = [redact(r) for r in whole]
        ctx[1] = [safe[k] for k in where[:len(win)]]
    return ctx[1][a:b]


def detect(screen: str, runtime: str = "", *, window: Optional[int] = None) -> View:
    """Read ``screen`` for a pop-up: ``none``, ``known`` (a catalogue entry for ``runtime`` — any
    runtime when ``runtime`` is empty) or ``unknown`` (something waits for a key that no entry
    describes, or a catalogue entry's identity is there but its block is contested). Pure; never
    raises on odd input.

    The WHOLE visible screen is read (bounded by ``window``, default :data:`MAX_SCREEN_LINES`). A
    known entry wins only when its block is the active one: when a generic tell lies BELOW its
    block, the screen is unknown. When nothing else waits, an input box that is not positively
    ready (empty or a catalogued placeholder) is unknown too, with :attr:`View.draft` set
    (:func:`_ambiguous_input`)."""
    whole = str(screen or "").splitlines()
    win, gaps, where = _screen_rows(whole, window or MAX_SCREEN_LINES)
    if not win:
        return View()
    win = _without_own_completion(win)          # drops rows at the END only: positions hold
    token = _SAFE_WIN.set([win, None, whole, where])
    try:
        v = _detect(win, gaps, runtime)
        if v.rows or v.draft:
            v = _with_public_text(v, win)
        return v
    finally:
        _SAFE_WIN.reset(token)


def _with_public_text(v: View, win: list) -> View:
    """``v`` with its OUTWARD option rows and draft (:attr:`View.public_rows` / ``public_draft``)
    taken from the window redacted WITH ITS CONTEXT (the whole received screen — audit rework #3 of
    card send-gate-finish-the-train-s-own-send): a row whose redacted copy differs from what was
    drawn — a quoted or wrapped value that reached it — goes out as ``[redacted]`` whole, never
    re-redacted on its own (which cannot see the value's start)."""
    safe = _rows(win, 0, len(win))
    hit = [_norm_label(w) for w in win]
    changed = {k for k in range(min(len(win), len(safe))) if safe[k] != win[k]}

    def _public(label: str) -> str:
        norm = _norm_label(label)
        rows = [k for k, h in enumerate(hit) if norm and norm in h]
        if not rows or any(k in changed for k in rows):
            return REDACTED
        return label

    rows = [_public(r) for r in v.rows]
    draft = "\n".join(_public(ln) for ln in v.draft.splitlines()) if v.draft else None
    return dataclasses.replace(v, public_rows=rows, public_draft=draft)


def _detect(win: list, gaps, runtime: str) -> View:
    """:func:`detect`'s reading of its window (``win``, the raw rows)."""
    rt = runtime_of(runtime)
    g = _generic(win, runtime)
    contested: Optional[View] = None
    for p in CATALOGUE:
        if rt and p.runtimes and rt not in p.runtimes:
            continue
        v = _match_picker(win, p, gaps) if p.kind == PICKER else _match_rows_entry(win, p)
        if v is None:
            continue
        if v.state == "known" and (g is None or g[1] <= v.end):
            return v
        contested = contested or (v if v.state == "unknown" else None)
    if g is not None:
        start, at, stop = g
        rows = [(i, l, c) for i, l, c in _numbered_rows(win) if start <= i <= at]
        return View(state="unknown", rows=[_norm_label(l) for _i, l, _c in rows],
                    cursor=next((k for k, (_i, _l, c) in enumerate(rows) if c), None),
                    excerpt=excerpt(_rows(win, max(0, start - 4), min(len(win), stop)), head=240))
    if contested is not None:
        return contested
    # Nothing else waits for a key — but an input box holding anything but a ready input may be a
    # menu drawn exactly like one, even a one-option one (audit reworks #5, #6): ambiguous, so
    # unknown, unless its sender owns the text.
    amb = _ambiguous_input(win, runtime)
    return amb if amb is not None else View()


#: Text a CLI shows IN its box in place of a long paste (``[Pasted text #1 +12 lines]``) — the box
#: still holds the message.
_PASTE_PLACEHOLDER_FLAT = ("pastedtext", "pastedcontent")
#: A turn has started: the CLI's own busy line (the funnel's ``_ACTIVITY_MARKERS``' wording).
_TURN_STARTED_FLAT = ("esctointerrupt", "ctrl+c:cancel", "[stop]")
#: How much of the end of a sent line must sit in the box for it to count as still there.
_DELIVERY_TAIL = 28


def box_holds_text(box: Optional[InputBox], text: str) -> bool:
    """True iff the live input ``box`` still holds (part of) ``text``: its whole start, its END
    (a scrolled box shows the tail; the same 28-character tail the train's landed-check reads),
    or a paste placeholder standing in for it."""
    if box is None or not box.text:
        return False
    held = flat("\n".join(box.text))
    want = flat(text)
    if not want or not held:
        return False
    if any(m in held for m in _PASTE_PLACEHOLDER_FLAT):
        return True
    if owns_draft(View(state="unknown", draft="\n".join(box.text)), [text]):
        return True
    return want[-_DELIVERY_TAIL:] in held


def _outside_box(screen: str, box: Optional[InputBox]) -> str:
    """The screen's text ABOVE the live input box (all of it when there is none) — where a CLI
    echoes a message it took. The box itself never counts: a message still in it is no echo."""
    lines = str(screen or "").splitlines()
    return "\n".join(lines[:box.row] if box is not None else lines)


#: What a CLI draws at the start / end of each row of an echoed message: its prompt glyph, a gutter,
#: a frame side — on EVERY wrapped row in some CLIs, so it is dropped before the rows are joined.
_ECHO_LEAD_RE = re.compile(rf"^[\s{CURSOR_GLYPHS}│┃|●•]+")
_ECHO_TRAIL_RE = re.compile(r"[\s│┃|]+$")


def _echo_flat(region: str) -> str:
    """``region`` flattened the way an echo is compared: each row without its leading glyph /
    gutter and trailing frame side, then whitespace-stripped and lower-cased (:func:`flat`)."""
    # backticks dropped on BOTH sides (owner, 2026-11-28): claude draws a message's `code` spans
    # without their backticks, so the train's own turn line never matched its echo
    return flat("".join(_ECHO_TRAIL_RE.sub("", _ECHO_LEAD_RE.sub("", ln))
                        for ln in str(region or "").splitlines())).replace("`", "")


def _echo_glyphs(runtime: str = "") -> str:
    """The glyphs a CLI starts a USER-ECHO row with: its prompt glyph (``❯`` ``›`` ``>``) — and
    hermes' ``●``, opencode's ``┃`` gutter, for those runtimes only (elsewhere they mark the
    assistant's rows or a tool box)."""
    rt = runtime_of(runtime) if runtime else ""
    return CURSOR_GLYPHS + ("●" if rt == "hermes" else "") + ("┃" if rt == "opencode" else "")


def _user_echo_count(region: Optional[str], text: str, runtime: str = "") -> int:
    """How many USER-ECHO rows in ``region`` hold EXACTLY ``text`` — STRUCTURE, never a substring
    (audit rework #3: an assistant sentence holding "continue", or another prompt with the same
    ending, is no echo of this message). A user-echo row starts with the CLI's user glyph
    (:func:`_echo_glyphs`); its wrapped continuation rows follow it (indented, or carrying the same
    glyph); together, flattened, they must be the WHOLE message — its start and its end."""
    want = _echo_flat(text)
    if not region or not want:
        return 0
    rows = str(region).splitlines()
    start_re = re.compile(rf"^\s*[{re.escape(_echo_glyphs(runtime))}]\s*(\S.*)$")
    n = 0
    for i, ln in enumerate(rows):
        m = start_re.match(ln)
        if not m:
            continue
        got = _echo_flat(m.group(1))
        if not got or not want.startswith(got):
            continue
        j = i + 1
        while got != want and j < len(rows) and j <= i + 40:
            piece = _echo_flat(rows[j])
            if not piece or not want.startswith(got + piece):
                break
            got += piece
            j += 1
        if got == want:
            n += 1
    return n


def _echo_count(screen: Optional[str], text: str, runtime: str = "") -> int:
    """User-echo rows of exactly ``text`` ABOVE the live box (the whole screen when none)."""
    if not screen:
        return 0
    return _user_echo_count(_outside_box(screen, live_input_box(screen, runtime)), text, runtime)


#: A CLI's own "a turn is running" marker (the funnel's ``_ACTIVITY_MARKERS`` wording).
def _status_area(screen: str) -> str:
    """Where a CLI draws its BUSY line: the few lines right above its live input box and the lines
    under it (its status / footer) — the last :data:`TAIL_LINES` when no box is drawn. A marker
    anywhere else is transcript (audit rework #3: a historical "esc to interrupt" far up the
    screen is no current activity)."""
    win = _without_own_completion(_nonblank(screen))
    live = _live_box(win)
    if live is None:
        return "\n".join(win[-TAIL_LINES:])
    i, _text, close = live
    return "\n".join(win[max(0, i - 4):i] + win[close:])


#: A CLI's BUSY STATUS ROW, by its GRAMMAR (audit reworks #4, #5 — a substring accepted an assistant
#: line "Press Esc to interrupt the test …", and "any glyph + any parenthetical" accepted the bullet
#: "● To stop the recording safely (press Esc to interrupt)"):
#: * a SPINNER / status glyph (braille, claude's ``✻ ✽ ✶ ✳ ✢``, codex's ``•`` — never an assistant
#:   bullet ``●`` / ``⏺``), a few words, then a parenthetical made ONLY of status fields, separated by
#:   `` · `` / `` • `` / ``,``: an elapsed time (``12s``, ``1m 3s``), a token counter
#:   (``↓ 2.3k tokens``) and the hint ``esc to interrupt|cancel`` — with a time among them:
#:   ``✻ Thinking… (12s · esc to interrupt)``, ``• Working (5s • esc to interrupt)``,
#:   ``⠼ Just a moment… (25s · ↓ 2.3k tokens · esc to cancel)``;
#: * opencode's footer: ``⬝⬝⬝■■■  esc interrupt``;
#: * antigravity's status line under its box: ``esc to cancel   auto · Gemini … · high``;
#: * claude's MODE footer while a turn runs: ``⏵⏵ bypass permissions on (shift+tab to cycle) · esc
#:   to interrupt · …`` — ``esc to interrupt`` a whole `` · ``-separated field of the ``⏵⏵`` row.
_SPIN_GLYPHS = "\u2800-\u28ff✻✽✶✳✢✺✹✸*•◐◓◑◒"
_STATUS_TIME = r"\d+(?:\.\d+)?\s?(?:ms|s|m|h)(?:\s+\d+\s?s)?"
_STATUS_FIELD = (rf"(?:{_STATUS_TIME}|[↑↓]\s*[\d.,]+\s*k?\s+tokens|esc to (?:interrupt|cancel)"
                 r"|ctrl\+c:\s*cancel)")
_ACTIVITY_ROW_RES = (
    re.compile(rf"(?i)^\s*[{_SPIN_GLYPHS}]\s+\w[^()]*"
               rf"\((?=[^()]*\besc to (?:interrupt|cancel)\b)(?=[^()]*\d)"
               rf"\s*{_STATUS_FIELD}(?:\s*[·•,]\s*{_STATUS_FIELD})*\s*\)\s*$"),
    re.compile(r"(?i)^\s*[⬝■▪▫▬]+\s+esc interrupt\b"),
    re.compile(r"(?i)^\s*esc to (?:interrupt|cancel)\s{3,}\S[^()?]*\s·\s\S[^()?]*$"),
    # a right-hand note after two or more spaces ("   1% until auto-compact") is still the footer
    # (owner, 2026-11-28: run 2026-11-28_0002 held on a turn the coder had taken)
    re.compile(r"(?i)^\s*⏵⏵\s.*\s·\s+esc to interrupt(?:\s*·\s.*|\s{2,}\S.*)?\s*$"),
)


def activity_row(line: str) -> bool:
    """``line`` is a CLI's busy status row (:data:`_ACTIVITY_ROW_RES`) — never a substring."""
    t = str(line or "").rstrip()
    return any(rx.match(t) for rx in _ACTIVITY_ROW_RES)


def _turn_started(screen: str) -> bool:
    """A CLI busy STATUS ROW (:func:`activity_row`) in the status area (:func:`_status_area`)."""
    return any(activity_row(ln) for ln in _status_area(screen).splitlines())


def delivery_verdict(screen: Optional[str], text: str, runtime: str = "", *,
                     before: Optional[str] = None, held: Optional[bool] = None,
                     transcript: Optional[str] = None) -> tuple:
    """``(state, why)`` for ONE read of a pane right after an engine SUBMITTED ``text`` — pure,
    read-only, never a key (card 2026-11-28: "check whether the message got sent").

    DELIVERED needs POSITIVE ACCEPTANCE of THIS message, from THIS send (audit reworks #1–#3),
    judged against ``before`` (the screen read right before the send):

    * ``("unread", "screen read failed")`` — ``screen`` is ``None``;
    * ``("still", "text still in the box")`` — THE live box still holds it;
    * ``("popup", "pop-up: <what>")`` — a pop-up (not a draft) is showing: checked FIRST;
    * ``("delivered", "a turn started")`` — a CLI busy line in the CLI's own status area (right
      above / under the live box), which was not there before;
    * ``("delivered", "the message echoed above the box")`` — one more USER-ECHO row of EXACTLY
      this message (:func:`_user_echo_count`: the CLI's user glyph, the whole message) than before;
    * ``("unknown", …)`` — nothing of that: ``no screen from before the send …`` (with no
      ``before`` nothing is new), ``no input box found``, ``the input box emptied, but nothing
      shows the message was taken …``, ``the input box holds other text …``.

    ``held`` / ``transcript``: for a pane whose box the guard does not frame (opencode's floating
    composer), the caller's own composer region says whether the text is still in it and what
    lies above it. With neither a framed box nor a region, an echo cannot be told from the box
    itself, so only a started turn counts."""
    if screen is None:
        return "unread", "screen read failed"
    box = live_input_box(screen, runtime)
    if (box is not None and box_holds_text(box, text)) or (box is None and held is True):
        return "still", "text still in the box"
    # a pop-up FIRST (audit rework #3): the CLI is waiting on it, whatever else the screen shows
    view = detect(screen, runtime)
    if view.blocks and not view.draft:      # only a RECOGNISED pop-up (owner rule 2026-12-15)
        return "popup", f"pop-up: {view.describe()}"
    if before is None:
        return "unknown", ("no screen from before the send to compare with, so nothing shows "
                           "the message was taken")
    # a CURRENT busy line: in the CLI's own status area, and not there before the send
    if _turn_started(screen) and not _turn_started(before):
        return "delivered", "a turn started"
    # a USER-ECHO row of exactly this message, one more than before the send
    if box is not None:
        seen = _echo_count(screen, text, runtime)
    elif transcript is not None:
        seen = _user_echo_count(transcript, text, runtime)
    else:
        seen = 0                     # no box, no region: an echo is not told from the box itself
    if seen > _echo_count(before, text, runtime):
        return "delivered", "the message echoed above the box"
    if box is None:
        return "unknown", "no input box found"
    if box.ready:
        return "unknown", ("the input box emptied, but nothing shows the message was taken (no "
                           "echo, no turn started)")
    return "unknown", ("the input box holds other text, and nothing shows the message was taken")


def delivery_or_verdict(screen: Optional[str], text: str, runtime: str = "", *,
                        held: Optional[bool] = None,
                        transcript: Optional[str] = None,
                        landed: Optional[bool] = None,
                        region_empty: Optional[bool] = None,
                        before: Optional[str] = None) -> tuple:
    """The OR half of the delivery gate (owner, 2026-11-28: "simple gate to check with AND and
    after few second of check it turns in to OR gate"). :func:`delivery_verdict` is the AND half:
    for the first few seconds a send counts only on positive proof against the screen from before
    it. When that found none, ONE sign is enough, read on the last screen alone:

    * a recognised pop-up keeps its own answer — ``("popup", …)`` — and the text still in THE
      live box stays ``("still", …)``: nothing here excuses either;
    * a CLI busy line in its status area, or an echo of the message above the box →
      ``("delivered", …)`` — NEW against ``before`` (the screen read before the send) unless the
      sender SAW the message in the box (``landed``): the train sends the same turn line every
      turn, so an older echo or busy row is no sign of THIS send (audit 2026-11-28);
    * the live box EMPTY (or its placeholder) after the message was SEEN in it before the Enter
      (``landed``, the sender's own look; with no framed box, the caller's composer region
      ``region_empty``) → ``("delivered", …)``. An empty box proves nothing about
      a message that never showed in it: that is ``("lost", …)`` — the body was swallowed;
    * other text in the box, no box, or no look before the Enter → ``("unknown", …)``; no screen
      → ``unread``.

    Pure and read-only, like the AND half."""
    if screen is None:
        return "unread", "screen read failed"
    box = live_input_box(screen, runtime)
    if (box is not None and box_holds_text(box, text)) or (box is None and held is True):
        return "still", "text still in the box"
    view = detect(screen, runtime)
    if view.blocks and not view.draft:      # only a RECOGNISED pop-up (owner rule 2026-12-15)
        return "popup", f"pop-up: {view.describe()}"
    seen = landed is True
    if _turn_started(screen) and (seen or (before is not None and not _turn_started(before))):
        return "delivered", "a turn is running (OR gate)"
    echoes = (_echo_count(screen, text, runtime) if box is not None
              else _user_echo_count(transcript, text, runtime) if transcript is not None else 0)
    if echoes > 0 and (seen or (before is not None
                                and echoes > _echo_count(before, text, runtime))):
        return "delivered", "the message shows above the box (OR gate)"
    # no framed box (opencode's floating composer): the caller's own composer region says whether
    # it is EMPTY (``region_empty``) — "the message is not in it" (``held`` False) is not "empty"
    empty = box.ready if box is not None else region_empty is True
    if empty and landed is True:
        return "delivered", "the input box emptied after it held the message (OR gate)"
    if empty and landed is False:
        return "lost", ("the message never showed in the input box, and nothing shows it was "
                        "taken")
    if box is None and region_empty is None:
        return "unknown", "no input box found"
    if not empty:
        return "unknown", "the input box holds other text, and nothing shows the message was taken"
    return "unknown", ("the input box emptied, but nothing shows the message was taken (no echo, "
                       "no turn started)")


def shows_popup(screen: str, runtime: str = "") -> bool:
    """True iff ``screen`` shows any pop-up (known or not) — "is it waiting for a choice?"."""
    return detect(screen, runtime).showing


def has_composer(screen: str, runtime: str = "") -> bool:
    """True iff THE LIVE input box of ``screen`` (:func:`live_input_box`) is a QUIET composer:
    positively ready — empty, or one catalogued placeholder. Never a menu's cursor row, and never a
    box whose text could be a menu drawn like one, one option or several (audit reworks #5, #6).

    The live box ONLY, never "any box on the screen" (card 2026-11-28): antigravity's stale empty
    frame above its reply, with the train's own turn line in the real box at the bottom, read as a
    ready box and ended the train's own-typing record (run 2026-11-27_0007, 00:06)."""
    box = live_input_box(screen, runtime)
    return box is not None and box.ready


# ================================================= the send gate's window and "only this text"
#: THE SEND GATE'S WINDOW (card send-gate-finish-the-train-s-own-send). The guard checks the live
#: input box and the pop-up rows near it, and a CLI that pins its composer to the bottom draws
#: both in the screen's last rows: the gate DECIDES on the last :data:`GATE_LINES` rows that hold
#: text (blank rows do not count — a full-screen layout that floats a dialog over a run of blank
#: rows keeps it inside, audit rework #2's tall pane) and READS only those plus
#: :data:`GATE_MARGIN` more (a bounded ptyd read, ``holo_terminal.read_rows``). The margin is for
#: the REDACTION: the detector redacts the whole RECEIVED screen before it looks at its window
#: (:func:`gate_detect` passes ``window`` — it never crops first), so a value that wrapped from
#: just above the window into it is still recognised with the row it started on. A runtime that
#: may draw a menu or its composer anywhere in the grid (opencode centres both ~150 rows up a
#: 300-row pane) — and a pane whose runtime is unknown — is read and decided whole. ptyd still
#: RENDERS the whole grid (one pyte render per read); the bounded read saves the transfer and the
#: parsing of rows the guard does not need, and the retry absorbs a slow render.
GATE_LINES = 80
#: Rows of text read above the gate's window, for the redaction's context (never decided on).
GATE_MARGIN = 20
#: The rows of text a draft's CONTEXT is read from (:func:`input_context`) — the gate's window,
#: so a bounded read and a whole-screen read bind a draft to the same lines.
CONTEXT_ROWS = GATE_LINES
#: The runtimes whose composer and pop-ups sit at the bottom of the grid — the same set the
#: train's composer reads keep a fixed tail for (``conveyor_engine.panes._composer_view``).
BOTTOM_ANCHORED_RUNTIMES = frozenset({"claude", "codex", "qwen", "antigravity", "hermes", "grok",
                                      "kimi"})


def gate_lines(runtime: str = "") -> Optional[int]:
    """How many of the screen's last rows OF TEXT the send gate decides on (``None`` = all)."""
    return GATE_LINES if runtime_of(runtime) in BOTTOM_ANCHORED_RUNTIMES else None


def gate_read_rows(runtime: str = "") -> Optional[int]:
    """How many of the screen's last rows of text the send gate READS (its window and the
    redaction margin above it; ``None`` = the whole screen)."""
    n = gate_lines(runtime)
    return None if n is None else n + GATE_MARGIN


def gate_detect(screen: str, runtime: str = "") -> View:
    """:func:`detect` as the send gate decides: on the window of :func:`gate_lines`, with the
    WHOLE received screen handed to the detector (its redaction reads every row it received)."""
    return detect(screen, runtime, window=gate_lines(runtime))


def text_tail(screen: Optional[str], rows: Optional[int]) -> Optional[str]:
    """``screen`` from the row holding its ``rows``-th last line of text down to the end — the
    whole screen when it holds fewer (or ``rows`` is ``None``). Blank rows inside are kept."""
    if screen is None or not rows:
        return screen
    lines = str(screen).splitlines()
    seen = 0
    for k in range(len(lines) - 1, -1, -1):
        if lines[k].strip():
            seen += 1
            if seen == rows:
                return "\n".join(lines[k:])
    return screen


def context_tail(screen: Optional[str]) -> str:
    """The part of ``screen`` a draft's context and a submit's screen are compared on."""
    return text_tail(str(screen or ""), CONTEXT_ROWS) or ""


_ROW_GLYPH_RE = re.compile(rf"^\s*[{CURSOR_GLYPHS}]\s?")


def box_holds_exactly(rows, text: str) -> bool:
    """True iff an input box's rows hold EXACTLY ``text`` — nothing before, after or inside it, not
    one character more, less or different — and the only breaks between its rows are the CLI's
    own wrapping, PROVEN by the rows' lengths:

    * a row that ends where ``text`` has a space is a WORD WRAP: the next row's first word must
      not have fitted (the row, a space and that word are wider than the widest row of the box);
    * a row that ends inside a word is a HARD WRAP: the row must be full (as wide as the widest
      row of the box, give or take one column).

    ``rows``: an :class:`InputBox` (its rows as drawn — the prompt glyph and indentation count for
    the width and are not text), or the box's rows as a list / newline-joined string (a floating
    composer's lines, a draft). Inside a row nothing is normalised: an extra or a missing space
    is a difference. A paste placeholder, a box that shows only part of a long text, a deleted or
    added character: no."""
    glyph = isinstance(rows, InputBox)
    if glyph:
        drawn = list(rows.raw) or [rows.prompt] + list(rows.text[1:])
    elif isinstance(rows, str):
        drawn = rows.splitlines()
    else:
        drawn = [str(r) for r in rows or ()]
    drawn = [r.rstrip() for r in drawn if str(r).strip()]
    want = str(text or "")
    if not drawn or not want or want != " ".join(want.split()):
        return False                       # the engine types single-spaced, flattened lines
    width = max(len(r) for r in drawn)
    # ONLY STRUCTURE IS REMOVED (audit rework #2): the prompt glyph and exactly ONE space after
    # it, and on a continuation row the CLI's indentation up to the prompt's width. Any other
    # space — before the text, inside it — is the box's content and must match.
    if glyph:
        # the separator after the glyph is the CLI's own: an ASCII space, or claude's NO-BREAK
        # SPACE (U+00A0, its real 300-row composer capture) — exactly one, either way
        m = re.match(rf"^([ \t]*[{CURSOR_GLYPHS}])[ \u00a0]?", drawn[0])
        lead = len(m.group(0)) if m else 0
        bodies = [drawn[0][lead:]]
        for r in drawn[1:]:
            pad = len(r) - len(r.lstrip(" \u00a0"))
            bodies.append(r[min(pad, lead):])
    else:
        bodies = list(drawn)
    pos = 0
    for k, (row, body) in enumerate(zip(drawn, bodies)):
        if not body or not want.startswith(body, pos):
            return False
        pos += len(body)
        if k == len(drawn) - 1:
            break
        if want[pos:pos + 1] == " ":
            first = bodies[k + 1].split(" ", 1)[0]
            if len(row) + 1 + len(first) <= width:
                return False               # that word would have fitted: not the CLI's wrap
            pos += 1
        elif body.endswith("-"):
            # a HYPHEN split (codex's textwrap breaks words after a hyphen, as Python's does): a
            # wrapper moves a piece of a word on only when that piece does not fit, and a piece is
            # never longer than its word — so the rest of the word must not have fitted on this row
            rest = bodies[k + 1].split(" ", 1)[0]
            if len(row) + len(rest) <= width and len(row) < width - 1:
                return False
        elif len(row) < width - 1:
            return False                   # a break inside a word on a row that is not full
    return pos == len(want)


# ======================================================================= the ONE answerer
@dataclass
class Answered:
    """What :func:`answer` did. ``ok``: the pane ended with NO pop-up showing (every catalogued one
    answered, or none came). ``blocked``: the pop-up it refused to touch (unknown, or a kind not
    answerable here) — the caller stops and asks. ``answered``: catalogue ids answered, in order.
    ``pre_screen``: verified pre-answer capture preserved as a fallback if the redraw clears a
    notice (e.g. codex's weekly-limit notice)."""
    ok: bool = False
    answered: list = field(default_factory=list)
    blocked: Optional[View] = None
    screen: str = ""
    reason: str = ""
    pre_screen: str = ""


def answer(read: Callable[[], str], press: Callable[[str, View], object], *,
           runtime: str = "", tries: int = 20, kinds: tuple = ANSWERABLE,
           ready: Optional[Callable[[str], bool]] = None,
           sleep: Optional[Callable[[float], None]] = None,
           settle_s: Optional[float] = None, move_pause: float = 0.4, enter_pause: float = 3.0,
           poll: float = 1.0, first_screen: Optional[str] = None,
           owned: Optional[Callable[[View, str], bool]] = None,
           only_id: str = "") -> Answered:
    """Answer every catalogued pop-up on a pane, one after another, and REFUSE any other.

    The recipe (the boot gate's, proven live, generalised from the trust menu to the catalogue):

    1. read the screen; :func:`detect` it;
    2. a known pop-up of an answerable ``kind`` → NO KEY UNTIL IT HOLDS STILL: act only on a menu
       seen twice unchanged (``settle_s`` apart);
    3. cursor not on the target row → arrow toward it (``|target - cursor|`` presses), then LOOK
       AGAIN — a redraw that undid the move is caught on the next read;
    4. cursor ON the target row (verified on screen) → Enter (a bracket menu: the target's digit);
       a ``dismiss`` pop-up has no target row → Esc instead, at step 3, with no arrow first;
    5. look again: another pop-up may follow (claude 2.1.322: trust, then the upsell).

    An unknown pop-up, or a known one of a kind not in ``kinds``, gets NO key: once it has held
    still it comes back as ``blocked``. No pop-up showing → ``ok`` once something was answered or
    ``ready(screen)`` says the CLI reached its prompt (default: ``? for shortcuts`` on screen).

    ``press(key, view)`` sends one key (``up`` / ``down`` / ``enter`` / ``escape`` / a digit) — the caller's
    transport. ``first_screen``: a screen the caller has just read (counts as the first look).
    ``owned(view, screen)``: True when an input box holding text (``view.draft``) is the caller's
    OWN typing (the funnel's record, ``observatory.actions.owns_draft``) — then it is no pop-up.
    ``sleep``/``settle_s`` resolve at call time so tests can stub them."""
    nap = sleep if sleep is not None else (lambda s: time.sleep(s))
    settle = SETTLE_S if settle_s is None else settle_s
    is_ready = ready if ready is not None else (lambda s: "shortcuts" in str(s or "").lower())
    done: list = []
    held = None
    screen = ""
    pre_screen = ""
    held_pre_screen = ""
    pending = first_screen
    for _ in range(tries):
        screen, pending = (pending if pending is not None else read()), None
        v = detect(screen, runtime)
        if v.draft and owned is not None and owned(v, screen):
            v = View()                    # the box holds the caller's own typing, not a menu
        if v.state == "known" and v.entry.kind in kinds and (not only_id or v.id == only_id):
            state = (v.id, tuple(v.rows), v.cursor)
            if state != held:
                if held is None or held[0] != state[0]:
                    held_pre_screen = ""
                if weekly_limit_notice(screen) or not held_pre_screen:
                    held_pre_screen = screen
                held = state
                nap(settle)
                continue                  # act only on a menu seen twice unchanged
            if weekly_limit_notice(screen) or not held_pre_screen:
                held_pre_screen = screen
            if v.entry.kind == DISMISS:   # no row is safe: Esc closes it and picks nothing
                r = press("escape", v)
                if not (isinstance(r, dict) and r.get("ok") is False):
                    done.append(v.id)
                    if weekly_limit_notice(held_pre_screen) or not pre_screen:
                        pre_screen = held_pre_screen
                    held_pre_screen = ""
                held = None
                nap(enter_pause)
                continue                  # look again: it must be gone
            if v.keys:                    # a bracket menu: the target's own digit IS the answer
                r = press(v.keys[v.target], v)
                if not (isinstance(r, dict) and r.get("ok") is False):
                    done.append(v.id)
                    if weekly_limit_notice(held_pre_screen) or not pre_screen:
                        pre_screen = held_pre_screen
                    held_pre_screen = ""
                held = None
                nap(enter_pause)
                continue
            if v.cursor is None:
                nap(poll)                 # mid-redraw: no cursor on any row yet — never guess
                continue
            if v.cursor != v.target:
                key = "down" if v.target > v.cursor else "up"
                for _step in range(abs(v.target - v.cursor)):
                    r = press(key, v)
                    if isinstance(r, dict) and r.get("ok") is False:
                        break
                    nap(move_pause)
                continue                  # …and VERIFY on the next read before any Enter
            r = press("enter", v)
            if not (isinstance(r, dict) and r.get("ok") is False):
                done.append(v.id)
                if weekly_limit_notice(held_pre_screen) or not pre_screen:
                    pre_screen = held_pre_screen
                held_pre_screen = ""
            held = None
            nap(enter_pause)
            continue                      # look again: another pop-up may follow
        if v.showing and not v.blocks:    # not a recognised pop-up: nothing to answer, no hold
            v = View()
        if v.showing:                     # known but not ours to answer here (or own text)
            held_pre_screen = ""
            if only_id and v.id != only_id:
                return Answered(ok=False, answered=done, blocked=v, screen=screen,
                                pre_screen=pre_screen,
                                reason=f"expected '{only_id}' but {v.describe()} is showing — "
                                       f"no key was sent to it")
            state = ("blocked", flat(v.excerpt))
            if state != held:
                held = state
                nap(settle)
                continue                  # a half-drawn known menu gets one more look
            return Answered(ok=False, answered=done, blocked=v, screen=screen,
                            pre_screen=pre_screen,
                            reason=f"{v.describe()} is showing — no key was sent to it")
        if done or is_ready(screen):
            return Answered(ok=True, answered=done, screen=screen, pre_screen=pre_screen)
        held = None
        held_pre_screen = ""
        nap(poll)
    return Answered(ok=False, answered=done, screen=screen, pre_screen=pre_screen,
                    reason="timeout")


# ================================================================ the send funnel's policy
#: The keys a picker navigation may press (the caller chose its row by name and verified it).
_PICKER_KEYS = {"Up", "Down", "Left", "Right", "Tab", "Space", "Enter", "Escape"}


def automated_send_refusal(view: View, *, text: Optional[str] = None, keys: tuple = (),
                           answering: str = "") -> str:
    """Why an AUTOMATED send must not reach a pane showing ``view`` (``""`` = allowed).

    The funnel (``observatory.actions``) asks this BEFORE EVERY WRITE, against a screen read
    just then — so ``view.cursor`` is where the cursor really is, never a prediction. Its rule, for
    senders that are not a person:

    * no pop-up → allowed;
    * an UNKNOWN screen → allowed like no pop-up (owner rule 2026-12-15, :data:`UNKNOWN_BLOCKS`);
      the box holding the machine's OWN text it no longer counts (``own_text``) is still refused;
    * a known pop-up → never text (a typed line's digits and Enter would pick rows); arrows only
      move the cursor; Enter only when the cursor — after this call's own arrows — sits on the
      catalogue's answer row (a picker: any row, the navigator chose it by name); Esc only on a
      picker or a ``dismiss`` pop-up, where it is the ONLY key (no arrow, no Enter: every row of
      it starts something); a bracket menu's digit only when it is the answer's. An
      ``update-preflight-only`` pop-up is touched only by a caller that declared ``answering``
      its id (the pre-flight).

    ``keys`` are the funnel's key labels (``Enter``/``Up``/``Down``/``Escape``/``C-u``…), in order.
    """
    declared = entry(answering) if answering else None
    if declared is not None and view.id != declared.id:
        # A key DECLARED to answer a specific pop-up goes in ONLY while that very pop-up is still
        # the live screen — never onto a screen that moved on between the caller's read and this
        # one (re-audit of 2d65471: Esc on a resumed turn stops it; run 2026-11-27_0001: a
        # vanished rate-limit menu must get zero keys).
        return (f"refused: the pop-up '{declared.id}' this key answers is no longer on screen"
                + (f" — the pane shows: {view.excerpt}" if view.excerpt else ""))
    if not view.showing:
        return ""
    where = f" — the pane shows: {view.excerpt}" if view.excerpt else ""
    if view.state == "unknown" and view.draft and view.own_text:
        # The box holds the machine's OWN line, but its ownership record no longer counts it
        # (card 2026-11-28): still refused — only said as what it is.
        return (f"refused: the input box holds the suite's own typed text, but the guard no "
                f"longer counts it as its own: {view.own_text}{where}")
    if view.state == "unknown":
        if not view.blocks:
            return ""                     # owner rule 2026-12-15: only a recognised pop-up stops it
        return f"refused: the pane is showing {view.describe()}{where}"
    p = view.entry
    if p.kind == UPDATE_PREFLIGHT_ONLY and answering != p.id:
        return (f"refused: the pane is showing '{p.id}', which only the departure pre-flight may "
                f"answer{where}")
    if text:
        if view.keys and view.target is not None and text == view.keys[view.target] \
                and answering == p.id and not keys:
            return ""
        return f"refused: no text is typed into the pop-up '{p.id}'{where}"
    cursor = view.cursor
    for k in keys:
        if p.kind == DISMISS:
            if k != DISMISS_KEY:
                return (f"refused: only Esc closes the pop-up '{p.id}' — '{k}' would pick or "
                        f"move to one of its rows{where}")
            continue
        if p.kind == PICKER:
            if k not in _PICKER_KEYS:
                return f"refused: '{k}' is not a menu key (picker '{p.id}' is open){where}"
            continue
        if k in ("Up", "Down"):
            if cursor is not None and view.rows:
                cursor = max(0, min(len(view.rows) - 1, cursor + (1 if k == "Down" else -1)))
            continue
        if k == "Enter":
            if cursor is None or cursor != view.target:
                return (f"refused: Enter would not select '{p.answer}' on the pop-up '{p.id}' "
                        f"(the cursor is not on it){where}")
            continue
        return f"refused: '{k}' is never pressed on the pop-up '{p.id}'{where}"
    return ""
