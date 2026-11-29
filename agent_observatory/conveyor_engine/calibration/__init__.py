"""calibration/ — TRAIN-MODULE: per-CLI /model + /effort SWITCH-SURFACE calibration.

``train/agent_config.json``'s ``models``/``efforts`` lists go stale every time a CLI ships
new models (we just hand-updated codex). The board already RECORDS the staleness (the
departure ``calibration_error`` on ``/api/train/state``); this package ships the FIX: a
per-agent CALIBRATE action that reads each CLI's REAL current ``/model`` + ``/effort``
switch surface and stores it back into ``agent_config.json``.

THE SPLIT (2026-07-18, was one 1,701-line ``calibration.py``) — one purpose-named category each,
along the seam that already existed in the file's own section banners:

* :mod:`.parsers` — the PURE per-CLI parsers. A captured screen in, a switch surface out, or
  ``ValueError``. Everything a FIXTURE can prove (``tests/fixtures/calibration/``).
* :mod:`.probes` — the PANE PROBES + their redraw/patience constants. The conversations with a live
  TUI — type, settle, capture, walk a cursor, ESC — which only a picker SIMULATOR can prove
  (``tests/calibration_sims.py``). This is where the expensive bugs live.
* :mod:`.result` — :class:`CalibrationResult` and its deny-by-default secret scrubber.
* :mod:`.orchestrator` — :func:`calibrate`: scratch-pane lifecycle + the write decision.

THIS MODULE IS A FACADE: every name the old flat module exposed — public parsers, private probes,
the constants ``conveyor_engine.preflight`` reaches for — is re-exported below, so
``from conveyor_engine import calibration`` and every ``calibration.<name>`` keep working unchanged.

Each CLI is DIFFERENT, so each gets its OWN probe + its own fixture parser test
(``tests/test_train_switch_calibration.py``). THE PICKERS ARE DELIBERATELY NOT GENERICIZED: the
protocols genuinely differ (codex's two-stage picker, qwen's scrolling 10-of-25 window that wraps,
hermes's two-level provider walk), and one "shared" picker would be a per-CLI switch statement in a
shared coat. The baseline move for a pane-probed CLI is the SAME (established 2026-07-10): open the
CLI, type its model command, capture WHAT IT SHOWS, esc — never go deeper than the first screen.

A PANE IS THE FIRST RESORT, not the last (2026-07-11, reversing the day before). The rule used to be
"a CLI that publishes its own catalog is read THERE" — codex's ``debug models`` JSON, qwen's
``settings.json``. It reads as the more rigorous choice, and it is the wrong one twice over:

* a catalog command is a SECOND SOURCE OF TRUTH. What the departure drives is the ``/model`` PICKER;
  a JSON dump that disagrees with it is a bug we would have no way to see.
* neither source EXISTS off Linux. A bare ``codex`` cannot be spawned on Windows (the CLI is a
  ``.cmd`` shim and ``CreateProcess`` never consults PATHEXT — it just raises FileNotFoundError), and
  ``~/.qwen/settings.json`` is a path only POSIX hands us. Both were Linux-only assumptions wearing
  the clothes of rigour.

The PANE has neither problem: we spawn the CLI and read the surface IT renders, so it resolves its own
config wherever the OS keeps it and we hardcode nothing. claude, codex, qwen, antigravity, hermes,
grok, opencode and kimi are all pane-probed. Grok's completion names are real switch arguments
(``/model Grok Build`` was live-proved to change the status bar), and opencode's full ``/models``
dialog is pty-readable. Neither CLI needs a parallel catalog command or cache path.

HARD RULE (the stale-list guard): a parse FAILURE stores NOTHING. The old lists survive; the
result carries the ``error`` + the raw capture as ``evidence``. We NEVER overwrite a good list
with junk — an unprobeable surface is an honest no-op, never a fabricated list.

⚖ SEPARATION CONTRACT (mirrors :mod:`conveyor_engine.panes`): pane touches go through a
TRANSPORT (``panes.LiveTransport`` live, a fake in tests) so the whole orchestrator is testable
without spawning an LLM. The scratch pane's cwd is a TMP dir, NEVER a repo. The pane is closed
with a targeted force-DELETE — only the pane this calibrator spawned. Allowed shared surfaces:
``train_store``, ``train/agent_config.json``, ``observatory.*`` core, and the sibling
``conveyor_engine`` transport/runlock. Every pane-touching def carries a ``# TRAIN-MODULE`` marker.
"""
from __future__ import annotations

from .. import panes  # noqa: F401 — facade: tests patch `calibration.panes._agy_parse_picker`
from . import orchestrator, parsers, probes, result  # noqa: F401 — submodules stay reachable
from .orchestrator import _calibrate_via_pane, _scratch_dir, calibrate, scratch_path
from .parsers import (
    _CLAUDE_MODEL_SKIP,
    _CODEX_FOOTER_RE,
    _EFFORT_LABEL_TO_SLUG,
    _EFFORT_ORDER,
    _ESC_RE,
    _QWEN_DASH_SPLIT_RE,
    _QWEN_ROW_RE,
    _codex_model_rows,
    _dedupe,
    _known_efforts,
    _label_to_effort,
    _model_label_to_slug,
    _numbered_option,
    _picker_rows,
    _qwen_box_rows,
    _sort_efforts,
    _strip_ansi,
    parse_antigravity_efforts,
    parse_antigravity_picker,
    parse_claude_effort_picker,
    parse_claude_model_picker,
    parse_codex_model_picker,
    parse_codex_reasoning_picker,
    parse_grok_effort_picker,
    parse_grok_model_picker,
    parse_hermes_model_picker,
    parse_hermes_provider_picker,
    parse_kimi_model_surface,
    parse_opencode_model_dialog,
    parse_qwen_effort_picker,
    parse_qwen_model_picker,
    qwen_cursor_row,
    qwen_live_block,
)
from .probes import (
    _CODEX_MAX_PICKER_MOVES,
    _CODEX_MOVE_SETTLE_S,
    _CODEX_STAGE1_RE,
    _CODEX_STAGE2_RE,
    _ENDED_BOUND,
    _ENDED_CURSOR_LOST,
    _ENDED_CURSOR_STALLED,
    _ENDED_FRAME_ANOMALY,
    _ENDED_PICKER_GONE,
    _ENDED_UNANSWERED,
    _ENDED_WRAPPED,
    _ENDINGS_THAT_PROVE_THE_END,
    _PANE_PROBES,
    _PICKER_SETTLE_S,
    _QWEN_BAD_FRAME_REREADS,
    _QWEN_MAX_FRAME_ANOMALIES,
    _QWEN_MAX_SCROLL_STEPS,
    _QWEN_REREAD_SETTLE_S,
    _QWEN_SCROLL_SETTLE_S,
    _QWEN_STALL_RETRIES,
    _QWEN_STALL_RETRY_SETTLE_S,
    _TRUST_DECLINE_MARKERS,
    _TRUST_PROMPT_MARKERS,
    _capture_after,
    _capture_picker_after,
    _codex_ensure_stage1,
    _codex_focus,
    _codex_stage1_rows,
    _dismiss_trust_prompt,
    _esc,
    _probe_antigravity,
    _probe_claude,
    _probe_codex,
    _probe_grok,
    _probe_hermes,
    _probe_kimi,
    _probe_opencode,
    _probe_qwen,
    _qwen_challenge_wrap,
    _qwen_settled_frame,
    _qwen_walk,
)
from .result import (
    _BEARER_RE,
    _CATALOG_FIELDS,
    _EVIDENCE_MAX_CHARS,
    _PLAIN_FIELDS,
    _REDACTED,
    _SECRET_ASSIGN_RE,
    _SECRET_TOKEN_RE,
    _clip_evidence,
    _now_iso,
    _redact_secrets,
    _scrub_secrets,
    CalibrationResult,
)

__all__ = [
    "CalibrationResult",
    "calibrate",
    "parse_antigravity_efforts",
    "parse_antigravity_picker",
    "parse_claude_effort_picker",
    "parse_claude_model_picker",
    "parse_codex_model_picker",
    "parse_codex_reasoning_picker",
    "parse_grok_effort_picker",
    "parse_grok_model_picker",
    "parse_hermes_model_picker",
    "parse_hermes_provider_picker",
    "parse_kimi_model_surface",
    "parse_opencode_model_dialog",
    "parse_qwen_effort_picker",
    "parse_qwen_model_picker",
    "qwen_cursor_row",
    "qwen_live_block",
]
