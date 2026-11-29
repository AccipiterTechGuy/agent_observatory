"""Phase D dispatch: map an agent kind -> its (tool-call, code-change) screen extractors.

The 3-Way History Split (chat / code / tool_calls) is fed by per-CLI pure parsers that consume
ONLY the rendered terminal screen (a ``List[str]`` of capture lines). This module is the single
import point the live archive sweep + the raw-records reader use — adding a new CLI here wires
it into both the sweep and any future API consumers, with no other edit.

Hard rules (inherited from the package):
  * No I/O. The extractors themselves never read or write files, never touch any agent's private
    storage, never depend on where any CLI is installed. Independence is the whole point.
  * This module is also part of the read-only observatory/ package, so the app.py startup AST
    self-check scans it — it must remain pure imports, no forbidden mutations.

THE ONE NARROW EXCEPTION to "consumes ONLY the screen" (operator adjudication 2026-07-30,
option (a)): an extractor module may declare ``WANTS_PANE_KEY = True`` — the same opt-in
arming idiom as ``grok_store.STALE_REPRESENTATION_GATE`` — and the sweep
(``runtime.loops._sync_code_and_tools``) then calls it with ``pane_key=``, the pane's identity
string derived from the pane dict the sweep already holds. That is an in-memory identity
token, not I/O: grok's code extractor uses it to key its render-churn settle per pane, because
two live panes writing the same path with near-identical content otherwise share one
held-best slot and the losing pane's own capture is silently replaced by the other pane's.
Only grok_code_history arms it today; every other extractor keeps its exact ``(lines)``
signature and is called with the screen lines alone.
"""
from __future__ import annotations

from observatory import (claude_tool_call_history, claude_code_history,
                         codex_tool_call_history, codex_code_history,
                         opencode_tool_call_history, opencode_code_history,
                         hermes_tool_call_history, hermes_code_history,
                         wavefront_tool_call_history, wavefront_code_history,
                         antigravity_tool_call_history, antigravity_code_history,
                         kimi_tool_call_history, kimi_code_history,
                         qwen_tool_call_history, qwen_code_history,
                         grok_tool_call_history, grok_code_history)

# kind -> (tool_extractor_fn, code_extractor_fn). The extractors are PURE (no I/O, screen
# lines in — records out); the writers (tool_calls.store.sync_tool_calls,
# code_history.store.sync_code_changes) do all dedup. One declared exception: a module arming
# ``WANTS_PANE_KEY = True`` (grok_code_history only) also receives the pane identity string —
# see the module docstring.
_REGISTRY = {
    "claude":    (claude_tool_call_history.extract_tool_calls,    claude_code_history.extract_code_changes),
    "codex":     (codex_tool_call_history.extract_tool_calls,     codex_code_history.extract_code_changes),
    "opencode":  (opencode_tool_call_history.extract_tool_calls,  opencode_code_history.extract_code_changes),
    "hermes":    (hermes_tool_call_history.extract_tool_calls,    hermes_code_history.extract_code_changes),
    "wavefront": (wavefront_tool_call_history.extract_tool_calls, wavefront_code_history.extract_code_changes),
    "antigravity": (antigravity_tool_call_history.extract_tool_calls, antigravity_code_history.extract_code_changes),
    "kimi":      (kimi_tool_call_history.extract_tool_calls,       kimi_code_history.extract_code_changes),
    "qwen":      (qwen_tool_call_history.extract_tool_calls,       qwen_code_history.extract_code_changes),
    "grok":      (grok_tool_call_history.extract_tool_calls,       grok_code_history.extract_code_changes),
}


def extractors_for(kind: str):
    """Return ``(tool_fn, code_fn)`` for a supported kind, else ``None``.

    Case-insensitive. Unknown / empty kinds return ``None`` so the caller can no-op safely.
    """
    return _REGISTRY.get((kind or "").lower())
