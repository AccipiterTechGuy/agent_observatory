"""Pane → agent process resolution from live process sensing (read-only). NO agent-folder reads.

STRICTLY READ-ONLY and INSTALL-INDEPENDENT. This module only reads ``/proc/<pid>/{comm,cmdline,
stat,cwd,environ}`` to answer two questions about a pane:
  * ``_agent_process(pane_pid)`` → ``(pid, kind)`` — which AI CLI (claude/codex/opencode/qwen/
    antigravity/hermes/wavefront) is running under a pane, by inspecting the live process tree;
  * ``cwd_for(pane_pid)`` → the agent's working directory (for the read-only git "what changed" feed);
plus a pure screen check, ``is_startup_screen(capture_text)`` — True while a pane still shows its
welcome banner (so the Conversation view doesn't render boilerplate as a transcript).

It does NOT read any CLI's private storage. Historically this module also resolved + parsed each
agent's on-disk JSONL/rollout/SQLite transcript; the 3-way history split (HISTORY_SPLIT_PLAN.md)
removed that — chat / code / tool history are now derived entirely from the rendered terminal
screen (the per-CLI ``*_transcript.py`` / ``opencode_screen.py`` parsers + the ``code_history`` /
``tool_calls`` stores). This module is what survived: process discovery + the startup-screen guard.
It never writes a file, never runs a subprocess, and never touches a terminal daemon.
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from .platform import make_process_sensor


# --- process sensing (read-only) --------------------------------------------
#
# The /proc readers themselves moved to the Linux platform folder (train card W4,
# 2026-07-19) — ``observatory/platform/linux/proc_sense.py`` — reached through the ONE
# dispatch point. This module keeps the agent-identification POLICY below, which is
# OS-neutral: it consumes whatever the sensor can see.
#
# The module-level ``_proc_*`` names are KEPT as thin delegations on purpose. They are
# the seam the rest of the codebase already binds to: ``conveyor_engine/sensing.py``
# calls ``transcript._proc_cpu_seconds``/``._descendants``, ``transcript_merge.py`` calls
# ``._proc_start_time``, and a dozen tests monkeypatch ``_proc_comm``/``_descendants``.
# Keeping them means this is a MOVE, not a rewrite of every caller.
#
# Off Linux the dispatch returns the psutil sensor; whatever it cannot see comes back as
# exactly what these functions already returned when a /proc read failed ("" / None / {}
# / []) — so every caller's not-found path already handles it and the module imports
# everywhere. ``_read_proc`` (raw /proc bytes) has no psutil equivalent and is None off
# Linux, so OS-neutral callers use the parsed readers (``_proc_environ``,
# ``_proc_cpu_seconds``, ``_proc_open_paths``) instead.

_SENSOR = make_process_sensor()


def _read_proc(pid, name) -> Optional[bytes]:
    return _SENSOR.read(pid, name)


def _proc_comm(pid) -> str:
    return _SENSOR.comm(pid)


def _proc_cmdline(pid) -> str:
    return _SENSOR.cmdline(pid)


def _proc_ppid(pid) -> Optional[int]:
    return _SENSOR.ppid(pid)


def _boot_epoch() -> Optional[int]:
    return getattr(_SENSOR, "boot_epoch", lambda: None)()


def _proc_start_time(pid) -> Optional[float]:
    return _SENSOR.start_time(pid)


def _proc_cwd(pid) -> Optional[str]:
    return _SENSOR.cwd(pid)


def _proc_environ(pid) -> dict:
    return _SENSOR.environ(pid)


def _descendants(root_pid) -> list:
    return _SENSOR.descendants(root_pid)


def _proc_cpu_seconds(pid) -> Optional[float]:
    return _SENSOR.cpu_seconds(pid)


def _proc_open_paths(pid) -> Optional[list]:
    return _SENSOR.open_paths(pid)


def _agent_process(pane_pid):
    """(pid, kind) of the agent under pane_pid, or (None, None).

    Prefer an explicit agent comm. Qwen 0.18.3 reports the generic Linux
    comm ``MainThread``, so identify it from the fixed qwen/cli.js command line before the Node
    fallback. Fall back to `node` (codex ships as a node binary).
    Wavefront (the local-LLM harness) runs as `wavefront` (Python entry-point with shebang) or as
    `python3` — confirmed by the presence of WAVEFRONT_MODEL in /proc/<pid>/environ.
    opencode is shipped as a NATIVE binary (comm == "opencode" verified live on 1.16.2); no
    node/python fallback is needed.
    """
    if pane_pid is None:
        return (None, None)
    node_pid = None
    wavefront_pid = None
    for pid in [pane_pid] + _descendants(pane_pid):
        comm = _proc_comm(pid).lower()
        # Matched on `/`-separated pieces on every OS: Windows' psutil reports
        # `C:\Users\x\AppData\Roaming\npm\node_modules\@qwen-code\…` (identity on POSIX).
        cmdline = _proc_cmdline(pid).lower().replace(os.sep, "/")
        if ("/bin/qwen" in cmdline
                or "@qwen-code/qwen-code/cli.js" in cmdline
                or "@qwen-code/qwen-code/cli-entry.js" in cmdline):
            return (pid, "qwen")
        # Kimi Code CLI is a uv-tool python script (comm == "python3"/"MainThread"), so identify it
        # from its distinctive cmdline (the kimi-cli tool dir / the ~/.local/bin/kimi launcher) BEFORE
        # the generic python3/wavefront comm checks below — else it falls through to (None) and the
        # Conversation mistags "pty" (the wavefront agent_kind-detection trap).
        if "kimi-cli" in cmdline or "/bin/kimi" in cmdline or "/kimi --" in cmdline:
            return (pid, "kimi")
        if comm == "agy":
            return (pid, "antigravity")
        if comm == "claude":
            return (pid, "claude")
        if comm == "codex":
            return (pid, "codex")
        if comm == "opencode":
            return (pid, "opencode")
        if comm == "hermes":
            return (pid, "hermes")
        if comm == "node" and node_pid is None:
            node_pid = pid
        if comm in ("wavefront", "python3", "python") and wavefront_pid is None:
            if "WAVEFRONT_MODEL" in _proc_environ(pid):
                wavefront_pid = pid
    if node_pid is not None:
        return (node_pid, "codex")
    if wavefront_pid is not None:
        return (wavefront_pid, "wavefront")
    return (None, None)


def cwd_for(pane_pid) -> Optional[str]:
    """The working directory of the agent process under a pane (for git-changes), or None."""
    pid, _ = _agent_process(pane_pid)
    if pid is None:
        return None
    return _proc_cwd(pid)


# --- addr-keyed memo wrapper (PERF card 2026-07-27_0002) ----------------------
#
# Every hot endpoint used to re-run the FULL /proc descendant walk per pane per
# poll to answer "which CLI is in this pane" (measured ~12.6ms/pane), and four
# endpoints pay it simultaneously on page open. An agent's kind is stable for a
# pane's life (only shell→agent / agent-exit transitions, and every caller polls
# and self-heals next tick), so a ≤1s memo lets callers within the same second
# share ONE walk. The RAW ``_agent_process`` above is UNTOUCHED — this is a
# WRAPPER keyed on the ptyd addr (never the OS pid, which CAN be reused; ptyd
# pane ids never are — see observatory/pane_cache.py), so the pid-keyed unit
# tests keep hitting the uncached function.
#
# Thread-safety: a plain module dict with immutable tuple values; callers run in
# ``asyncio.to_thread`` workers and dict get/set are GIL-atomic — no lock (the
# same cap-and-clear pattern as ``pane_cache.SigCache``). The archiver never
# uses this (it uses ``holo_terminal._agent_kind_of``), so a stale memo can never
# corrupt stored data.

_AGENT_PROCESS_MEMO_TTL_S = 1.0
_AGENT_PROCESS_MEMO_CAP = 1024
_agent_process_memo: dict = {}

# The memo caches the work of the RAW resolver only. Tests substitute
# ``_agent_process`` itself (monkeypatch) to feed a pane kind without a process
# tree — a memo would then serve the PREVIOUS stub's answer to a re-patched call
# within the same test. When the resolver has been swapped, bypass the memo.
_RAW_AGENT_PROCESS = _agent_process


def agent_process_for(addr, pane_pid):
    """Memoized ``_agent_process(pane_pid)`` → ``(pid, kind)``, keyed on ``str(addr)``.

    On a miss/expiry (> ``_AGENT_PROCESS_MEMO_TTL_S``) it calls the raw
    ``_agent_process(pane_pid)`` and stores ``(monotonic_ts, (pid, kind))``.
    Bounded: clears wholesale at ``_AGENT_PROCESS_MEMO_CAP`` entries, so pane
    churn can never grow it unbounded. ``addr=None`` bypasses the memo (no key),
    as does a swapped-out ``_agent_process`` (see ``_RAW_AGENT_PROCESS`` above).
    """
    if addr is None or _agent_process is not _RAW_AGENT_PROCESS:
        return _agent_process(pane_pid)
    key = str(addr)
    now = time.monotonic()
    hit = _agent_process_memo.get(key)
    if hit is not None and now - hit[0] < _AGENT_PROCESS_MEMO_TTL_S:
        return hit[1]
    result = _agent_process(pane_pid)
    if len(_agent_process_memo) >= _AGENT_PROCESS_MEMO_CAP:
        _agent_process_memo.clear()
    _agent_process_memo[key] = (now, result)
    return result


def clear_agent_process_memo() -> None:
    """Empty the addr-keyed memo (test isolation; the conftest autouse fixture calls this)."""
    _agent_process_memo.clear()


def cwd_for_addr(addr, pane_pid) -> Optional[str]:
    """``cwd_for`` with ONLY the ``(pid, kind)`` resolution memoized (per addr, ~1s).

    The cwd read itself — ``_proc_cwd(pid)`` — stays a FRESH /proc read on every
    call: an agent's ``cd`` must show up in the git "what changed" feed with no
    added lag. Never cache cwd here.
    """
    pid, _ = agent_process_for(addr, pane_pid)
    if pid is None:
        return None
    return _proc_cwd(pid)


# --- startup-screen guard (pure screen check, no I/O) -----------------------

_STARTUP_RE = re.compile(
    r"Welcome back|Tips for getting started|release-notes"
    r"|to enable our fastest inference|/model to change|Welcome to Codex|YOLO mode"
    r"|▀▀▀▀ ▀▀▀▀ ▀▀▀▀ ▀▀▀▄"          # opencode's ASCII-art banner (rendered ▀, captured from the TUI)
    # NOTE: do NOT match opencode's "Ask anything…" here — it is the PERSISTENT empty-input-box
    # placeholder, shown on EVERY opencode screen (not just startup). Matching it made every active
    # opencode pane read as "startup", so the Conversation view dumped the raw screen (code preview +
    # Build/Thought chrome) instead of the clean stored chat_history. opencode's true startup is the
    # ASCII-art banner above; once a turn scrolls it off, the pane is correctly NOT startup.
    r"|Available Skills|autonomous-ai-agents|more toolsets"  # Hermes' startup tool/skill banner
    r"|Feature of the week",
    re.IGNORECASE,
)


def is_startup_screen(capture_text) -> bool:
    """True when a pane's VISIBLE screen is still the agent's startup/welcome banner
    (claude's "Welcome back" / release-notes, the codex welcome box, opencode's "Ask anything…")
    — i.e. no real turn has scrolled it away yet. Checks only the visible tail (last ~40 lines), so
    a banner lingering in deep scrollback after a session is underway does NOT count. Used by the
    session-log feed: don't dump boilerplate into the conversation view as if it were the transcript.
    """
    visible_tail = "\n".join((capture_text or "").splitlines()[-40:])
    return bool(_STARTUP_RE.search(visible_tail))
