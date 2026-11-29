"""Static configuration for agent_observatory — roots, port, poll cadences, tunables.

Everything here is read-only data. No I/O at import time. Paths are absolute so the
service can run from any cwd (systemd, launcher, or a shell).

The one non-data member is :func:`resolve_agent_bin` (+ :func:`crew_runtime_argv`), the
cross-platform binary resolver. It touches the filesystem — but only when CALLED, at the
spawn/probe seam, never at import, so the no-I/O-at-import rule above still holds.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path

log = logging.getLogger("agent_observatory.config")

# --- Data roots (READ-ONLY targets) ------------------------------------------
# Resolve the suite root from THIS file's location (…/agent_observatory_v1/
# agent_observatory/observatory/config.py) so paths follow the repo wherever it
# lives — no hardcoded /home/<user> connection point.
SUITE_ROOT = Path(__file__).resolve().parents[2]


def _suite_install_root(checkout_root: Path) -> Path:
    """Return the installation that owns gitignored runtime assets.

    Normal checkouts are their own installation. Train/crew worktrees live
    below the real installation's ``.train-worktrees``/``.crew-worktrees``
    directory, so their source tree must use the parent installation's venvs.
    This is a lexical derivation from ``SUITE_ROOT`` (no import-time I/O) and
    remains relocatable; an unusual external worktree can use the explicit
    ``OBSERVATORY_WAVEFRONT_BIN`` override.
    """
    checkout_root = Path(checkout_root)
    if checkout_root.parent.name in {".train-worktrees", ".crew-worktrees"}:
        return checkout_root.parent.parent
    return checkout_root


SUITE_INSTALL_ROOT = _suite_install_root(SUITE_ROOT)

# Closed-session / audit transcripts (one folder per session: session.md, log.md,
# audit_*.md). Defaults INSIDE the repo so a fresh clone is self-contained; override
# with OBSERVATORY_SESSIONS_DIR / OBSERVATORY_AUDIT_ROOT to read from elsewhere.
AUDIT_ROOT = Path(os.environ.get("OBSERVATORY_AUDIT_ROOT", str(SUITE_ROOT / "audit")))
SESSIONS_DIR = Path(
    os.environ.get("OBSERVATORY_SESSIONS_DIR", str(AUDIT_ROOT / "sessions"))
)

# (Retired) The legacy workflow board read Claude Code's journals under ~/.claude/projects. The
# observatory is now fully terminal-data-driven (HISTORY_SPLIT_PLAN.md) and reads NO agent storage,
# so that default + its PROJECTS_ROOT constant were removed. An operator who explicitly wants the
# journal board back can pass a root directly to observatory.normalize.discover_workflows().

# --- Bind (loopback ONLY — the dashboard surfaces raw transcript text) --------
# Env-driven. Defaults are the V2 port namespace (8131/8132/…) so this checkout never
# collides with live V1 (8031/8032) when a V2 variable is absent. HOST stays loopback.
HOST = os.environ.get("OBSERVATORY_HOST", "127.0.0.1")
PORT = int(os.environ.get("OBSERVATORY_PORT", "8131"))

# --- ptyd backend (PTY daemon that owns the agent PTYs) ---------
# The observatory talks to ptyd over loopback HTTP/WS (see observatory/ptyd_client.py).
PTYD_BASE = os.environ.get("PTYD_BASE", "http://127.0.0.1:8132")
# WS base for the live terminal relay (/ws/{id} -> ptyd /attach/{id}).
PTYD_WS_BASE = os.environ.get(
    "PTYD_WS_BASE", PTYD_BASE.replace("http://", "ws://").replace("https://", "wss://")
)

# --- what a spawned PANE must NOT inherit -------------------------------------
# Every var above is read from THIS process's env, and the suite launcher exports the live
# ones into it (PTYD_PORT, PTYD_BASE, OBSERVATORY_PORT, VTT_PORT, STT_PORT).
# `actions._agent_env()` hands the spawner's os.environ to ptyd, so those production
# ports rode into every pane — and a throwaway ptyd started INSIDE a pane read
# the inherited PTYD_PORT, bound production's port, and its teardown killed the real daemon
# (2026-07-13, run 0014). A pane is a WORKSPACE, not a suite service: it gets no
# service endpoints. ptyd enforces the same rule for ALL callers at the spawn endpoint
# (pty_terminal/ptyd/daemon.py: scrub_service_env) — keep the two lists in step.
#
# Costs the in-pane tooling nothing: crewctl (crew/cli.py), train_cli (bin/<role>) and
# ptyd_client all fall back to this checkout's V2 defaults (127.0.0.1:8131 / :8132) when
# the var is absent — the defaults above ARE the suite. The CLIs' own ANTHROPIC_*/OPENAI_*
# and PATH/HOME/TERM stay.
#
# The whole OBSERVATORY_* family goes, data paths included (AUDIT_ROOT, SESSIONS_DIR,
# CREW_BRIEFINGS_DIR — exported by the .suite.local.env that start_suite.sh sources):
# they name the LIVE audit + briefing stores, and a throwaway tool in a worktree pane
# must not silently read or write production's data any more than it may bind
# production's port. restart_observatory.sh sources .suite.local.env itself now, so no
# operator restart depends on inheriting them.
# CHATTERBOX_ joined 2026-10-30: an inherited CHATTERBOX_PORT outranks suite.local.toml, so a
# suitectl run inside a pane (an isolated install trial) started its Chatterbox on production's
# port. Same class as the 2026-07-13 PTYD_PORT incident above.
PANE_SCRUB_ENV_PREFIXES = ("PTYD_", "OBSERVATORY_", "VTT_", "STT_", "CHATTERBOX_")
PANE_SCRUB_ENV_KEYS = frozenset({
    "TTS_SIDECAR_URL",
    "WEB_PORT", "WEB_HOST", "WEB_URL",
})


def is_pane_scrubbed_env_key(key: str) -> bool:
    """True if `key` names a SUITE service endpoint that a pane must not inherit."""
    return key in PANE_SCRUB_ENV_KEYS or key.startswith(PANE_SCRUB_ENV_PREFIXES)


# Default cwd for agents/shells spawned via the UI. A throwaway sandbox by default
# (safe for testing claude/codex); override with AGENT_SPAWN_CWD for a real workspace.
AGENT_SPAWN_CWD = os.environ.get(
    "AGENT_SPAWN_CWD", str(SUITE_ROOT / "sandbox")
)
# argv for each spawnable kind (the UI sends only the kind NAME, never argv — this is
# a fixed allowlist, not an arbitrary-command surface).
#
# Every AI CLI here is named by COMMAND, never by an install path: `spawn_agent_pane` resolves
# argv[0] through `agent_argv()` → `resolve_agent_bin()`, which finds the binary on any OS (PATHEXT
# on Windows, an absolute path on Mac/Linux) and still hands the spawn an ABSOLUTE path, so the
# PATH-independence the old `~/.local/bin/<cli>` declarations were reaching for is preserved — while
# the POSIX-install assumption they baked in is gone.
#
# The shell/utility kinds (bash, python, top, vim) are the one genuinely per-OS entry: `/bin/bash`
# does not exist on Windows. Train card W4 (2026-07-19) makes that per-OS DATA rather than
# behaviour — `_SHELL_ARGV_BY_OS` below is a TABLE keyed by platform, picked once with a one-line
# data probe. Per the card's data/probe rule this legitimately stays in shared code: nothing here
# is executed, imported or sensed per-OS; it is a dict lookup. Anything that DOES OS work
# (process control, PTY, sensing, desktop integration) lives in `observatory/platform/`.
_SHELL_ARGV_BY_OS = {
    "posix": {
        "bash": ["/bin/bash", "-l"],
        "python": ["python3", "-i"],
        "top": ["top", "-d", "1"],
        "vim": ["vim"],
    },
    "windows": {
        # Named by COMMAND so `resolve_agent_bin` finds them via PATHEXT, exactly as the
        # AI CLIs above are resolved. Behaviour on Windows is card W5's to prove.
        "bash": ["powershell.exe", "-NoLogo"],
        "python": ["python", "-i"],
        "top": ["powershell.exe", "-NoLogo", "-Command", "Get-Process"],
        "vim": ["vim"],
    },
}
_SHELL_ARGV = _SHELL_ARGV_BY_OS["windows" if os.name == "nt" else "posix"]

AGENT_ARGV = {
    "claude": ["claude"],
    "codex": ["codex"],
    "opencode": ["opencode"],
    # Qwen Code manual terminal. The operator explicitly wants the button to launch in
    # YOLO mode, so every Qwen tool action is auto-approved inside AGENT_SPAWN_CWD.
    "qwen": ["qwen", "--yolo"],
    # Antigravity CLI manual terminal. This is the CLI's explicit auto-approval mode.
    "antigravity": ["agy", "--dangerously-skip-permissions"],
    **_SHELL_ARGV,
    # Hermes Agent (Nous) interactive TUI. The launcher wrapper execs its own venv (it unsets
    # PYTHONPATH/HOME), so WHICH file we exec matters — `resolve_agent_bin` hands the spawn the
    # absolute path it finds, which is the same wrapper the old ~/.local/bin declaration named.
    "hermes": ["hermes"],
    # xAI Grok Build CLI interactive TUI. No flag on purpose: the operator's ~/.grok/config.toml
    # already sets permission_mode="always-approve", so the + Grok pane auto-approves tools
    # (operator-confirmed) without an explicit launch flag.
    "grok": ["grok"],
    # Kimi Code CLI (Moonshot K2.7) interactive TUI. Launched --auto, kimi's Never Ask mode —
    # per `kimi --help` (0.40.1):
    #     -y, --yolo   Start in Ask When Needed mode: routine edits and commands run
    #                  automatically; risky actions, questions, and plans still ask.
    #     --auto       Start in Never Ask mode: never interrupts you; everything runs
    #                  and is decided automatically.
    # We spawned kimi with --yolo believing it was full auto-approve; it is not — live train runs
    # stalled 20+ minutes on kimi's "Run this command? · Dangerous …" menu until a human pressed
    # Enter in the pane. Under --auto no menu ever appears: kimi REFUSES the dangerous command,
    # says so in its reply, and carries on — the only acceptable behaviour for an unattended pane.
    # (An earlier build accepted --no-thinking to suppress streamed reasoning; current kimi rejects
    # it as an unknown option and exits before the TUI ever renders — the pane just shows
    # "exec failed" — so that flag stays gone. --auto is the only launch flag kimi takes here.)
    "kimi": ["kimi", "--auto"],
}

# --- Crew orchestration (multi-role "Crew Deck") ----------------------------
# Coordination artifacts (crew.md / log.md / inbox / briefings / crew_env.sh / bin/crew)
# live here, one folder per crew. NOT under SESSIONS_DIR (build_snapshot would mis-iterate
# it) and NOT under observatory/ (the read-only package). The crew/ engine package is the
# only writer; it is a sibling of observatory/ so the AST self-check never scans it.
CREW_RUNS_DIR = Path(
    os.environ.get("OBSERVATORY_CREW_RUNS_DIR", str(SUITE_ROOT / "crew_runs"))
)
# Per-crew git worktree lives at <target_repo>/<CREW_WORKTREE_SUBDIR>/<crew_id> (gitignored).
CREW_WORKTREE_SUBDIR = os.environ.get("OBSERVATORY_CREW_WORKTREE_SUBDIR", ".crew-worktrees")
CREW_RETAIN_DAYS = int(os.environ.get("OBSERVATORY_CREW_RETAIN_DAYS", "7"))
# Operator briefing library: *.md files the /crew page can attach as a role's custom brief.
# Path-contained reads only (the create handler refuses anything outside this root).
CREW_BRIEFINGS_DIR = Path(
    os.environ.get("OBSERVATORY_CREW_BRIEFINGS_DIR",
                   str(SUITE_ROOT / "crew_briefings"))
)
CREW_MAX_AGENTS = int(os.environ.get("OBSERVATORY_CREW_MAX_AGENTS", "8"))
# Turn sensing / loop tunables (seconds).
CREW_TURN_SETTLE_S = 6.0       # pane must stay IDLE this long before a turn counts as done
# Per-turn timeout is IDLE-based, not a fixed wall-clock cap: the clock RESETS whenever the
# pane is actively working (not settled-idle), so a long-but-productive turn never gets killed
# mid-progress. CREW_TURN_IDLE_TIMEOUT_S is the real limit (no progress for this long -> blocked);
# CREW_TURN_TIMEOUT_S is the hard backstop against a true runaway.
#
# BOTH are OPERATOR-OWNED (Settings -> crew.turn_timeout_seconds, applied via
# operator_settings.apply_to_config). These literals are only the floor for a process that never
# applies settings (e.g. `python -m conveyor_engine` standalone), so they must not be tighter than
# the operator's cap or the CLI path would kill turns the UI promises to allow.
#
# Why 24h and not the old 5min/60min: the idle sensor only sees the pane's OWN screen and process
# tree. Work happening outside that tree is invisible to it — a coder waiting on a nested
# validation crew (whose panes hang off ptyd, not off the coder's shell) reads as "no progress"
# and gets killed while its crew runs on. Train run 2026-07-14_0012 died exactly that way, at 5
# minutes of waiting, and the hard cap would have taken it at 60 anyway. Until liveness can see
# out-of-tree progress, the cap is generous. The cost is honest: a genuinely hung pane now holds
# its track until the cap instead of failing fast.
CREW_TURN_IDLE_TIMEOUT_S = float(
    os.environ.get("OBSERVATORY_CREW_TURN_IDLE_TIMEOUT_S", "86400"))  # no progress for 24h
CREW_TURN_TIMEOUT_S = float(
    os.environ.get("OBSERVATORY_CREW_TURN_TIMEOUT_S", "86400"))       # 24h hard backstop
# PROCESS-TREE LIVENESS (live lesson, run 2026-07-13_0002): the screen is not the only truth. A
# coder running a 15-minute test suite inside ONE tool call renders a STATIC "running tool" box —
# the tail is byte-identical for the whole run, so both the idle sensor and the tail-change window
# read the pane as dead and the idle timeout killed a working turn. The pane's PROCESS TREE cannot
# fake that: if any descendant of the pane's shell is burning CPU, the role is working. This is
# the busy threshold, in CPU-cores (1.0 = one core saturated), measured over the poll interval.
# Calibrated against the LIVE panes on 2026-07-13 (30 polls x 3s, 3 idle claude panes vs 2 busy):
# an IDLE claude pane peaks at 0.013 cores (its own event loop + statusline child, zero process
# churn); a WORKING pane ran 0.128-0.170 cores, and a test suite saturates a core. 0.05 sits ~4x
# above the idle ceiling and well under any real work — high enough that a DEAD pane still dies on
# schedule (the timeout is extended, never removed), low enough that real work always registers.
CREW_PROC_BUSY_CORES = float(
    os.environ.get("OBSERVATORY_CREW_PROC_BUSY_CORES", "0.05"))
DEFAULT_CREW_ALL_ABOARD_S = 24 * 60 * 60
CREW_ALL_ABOARD_S = float(
    os.environ.get("OBSERVATORY_CREW_ALL_ABOARD_S", str(DEFAULT_CREW_ALL_ABOARD_S))
)                           # default 24h; operator YAML may update this at runtime
CREW_SU_STALL_S = 120.0        # Engine B: SU idle this long with no directive -> nudge once
CREW_ASKING_LIMIT_S = 90.0     # agent stuck on a permission/approval prompt this long -> needs-operator
CREW_RENUDGE_VERDICT_TIMEOUT_S = float(
    os.environ.get("OBSERVATORY_CREW_RENUDGE_VERDICT_TIMEOUT_S", "120"))  # after re-nudge, wait this long for verdict before needs-operator
# How long a gate that logged something short of a verdict must sit QUIET (no liveness signal at
# all) before the engine types "Append exactly one verdict now" into its pane. The briefing
# already requires a verdict every turn, so the ask is only a backstop for a gate that stopped
# without one — and asking early hurries a reviewer into a thinner verdict (train run
# 2026-10-02_0002). Any sign of work restarts the wait.
CREW_VERDICT_ASK_QUIET_S = float(
    os.environ.get("OBSERVATORY_CREW_VERDICT_ASK_QUIET_S", "600"))  # 10 min
# How long Engine R keeps RETRYING a turn-prompt that did not land before handing the slot off to
# its row-wait. A delivery failure is usually transient — drive.brief refuses to type over a
# composer that still holds an unsubmitted prompt, and the next brief flushes it — so the old
# fail-on-first-error blocked crew 2026-08-14_0001 seven seconds in, over a pane that was fine
# moments later. Bounded because retries only fire on an IDLE pane, and some CLIs (codex,
# opencode) animate their status line so they never read idle; the row-wait, not this loop, owns
# what an undelivered turn finally means.
CREW_DELIVERY_RETRY_S = float(
    os.environ.get("OBSERVATORY_CREW_DELIVERY_RETRY_S", "300"))
# When a turn is PAUSED for the operator (token-stall, login screen, or a real question) the
# normal idle/hard timeouts are suspended so a recoverable pause isn't killed (the 2026-06-14
# freeze: a tester the operator recovered 2h+ later). This is the generous FINITE backstop for
# a TRULY abandoned crew — it blocks only after the operator never returns for this long.
CREW_OPERATOR_WAIT_TIMEOUT_S = float(
    os.environ.get("OBSERVATORY_CREW_OPERATOR_WAIT_TIMEOUT_S", "86400"))  # 24h

# AI runtimes a crew agent can be spawned as — AUTONOMOUS (auto-accept) so a crew runs
# unattended. SEPARATE from AGENT_ARGV (the interactive entries the UI spawn buttons use):
# the UI keeps prompting for permission; crew agents bypass so the orchestrator can drive them.
# Use only in a trusted sandbox. Every runtime here is WIRED — there is no plain `gemini` entry:
# Antigravity IS Google's Gemini CLI (`agy`), so a second `gemini` runtime would be a redundant,
# confusing duplicate. `CREW_RUNTIME_PLACEHOLDERS` (below) is the seam for any FUTURE not-yet-wired
# runtime — it is empty today, and the placeholder-refusal path stays in place for when one is added.
# opencode has NO CLI auto-accept flag (verified opencode 1.16.2: no --yes/--dangerously-*/env
# var). The auto-accept lives in the user's opencode config (~/.config/opencode/opencode.json,
# `{"permission":"allow"}`). The crew spawn inherits that config and runs unattended for any
# operator who has pre-authorised it. Without it, opencode will pop TUI permission prompts
# at every tool use — the crew will block; the operator must answer via the Live-page prompt-bar.
CREW_RUNTIMES = {
    "claude": ["claude", "--dangerously-skip-permissions"],
    "codex": ["codex", "--dangerously-bypass-approvals-and-sandbox"],
    "opencode": ["opencode"],
    # Qwen Code's explicit autonomous mode. Keep this aligned with the manual + Qwen
    # terminal so crew turns never pause for tool approval.
    "qwen": ["qwen", "--yolo"],
    # Antigravity's explicit autonomous mode, shared with the manual spawn button. This IS Google's
    # Gemini CLI (`agy`); there is deliberately no separate `gemini` runtime — it would duplicate this.
    "antigravity": ["agy", "--dangerously-skip-permissions"],
    # Kimi Code CLI (Moonshot K2.7) autonomous crew runtime. --auto is kimi's Never Ask mode —
    # per `kimi --help` (0.40.1):
    #     -y, --yolo   Start in Ask When Needed mode: routine edits and commands run
    #                  automatically; risky actions, questions, and plans still ask.
    #     --auto       Start in Never Ask mode: never interrupts you; everything runs
    #                  and is decided automatically.
    # --yolo was wrong for an unattended crew: it still ASKS on dangerous commands, and live train
    # runs stalled 20+ minutes on that menu waiting for a human. Under --auto kimi refuses the
    # dangerous command, says so, and carries on. Kept identical to the interactive + Kimi button
    # (AGENT_ARGV) so button / crew / crew-train all launch the same. (No --no-thinking: current
    # kimi rejects it as an unknown option and exits before the TUI renders.)
    "kimi": ["kimi", "--auto"],
    # wavefront soldier on the LOCAL model (:8090) — our clean harness, autonomous (--yes).
    # The venv is gitignored and therefore is NOT copied into train/crew worktrees. Derive the
    # real installation root from SUITE_ROOT's known worktree layout; normal checkouts still use
    # SUITE_ROOT itself. Override for an unusual external worktree or external installation.
    "local": [os.environ.get(
        "OBSERVATORY_WAVEFRONT_BIN",
        str(SUITE_INSTALL_ROOT / "holo_army" / ".venv" / "bin" / "wavefront"),
    ), "--headless", "--yes"],
    # Hermes Agent (Nous). --yolo bypasses ALL command-approval prompts (sets HERMES_YOLO_MODE,
    # frozen at process start in tools/approval.py — the crew-autonomous analog of claude's
    # --dangerously-skip-permissions); --accept-hooks auto-approves config-declared shell hooks
    # without a TTY prompt. A small catastrophic-pattern denylist stays hard-blocked even under
    # yolo (good for a crew sandbox). Named by COMMAND: `crew_runtime_argv` resolves it to the
    # absolute launcher wrapper (which execs its own venv), so the spawn is still PATH-independent
    # without baking in a ~/.local/bin install convention. The interactive + Hermes button
    # (AGENT_ARGV) is intentionally NOT given --yolo, so manual UI spawns still prompt.
    "hermes": ["hermes", "--yolo", "--accept-hooks"],
    # xAI Grok Build CLI autonomous crew runtime. --always-approve = "Auto-approve all tool
    # executions" (the crew analog of claude's --dangerously-skip-permissions / hermes --yolo);
    # set explicitly here so a crew is unattended regardless of the operator's global config.
    #
    # NO --no-alt-screen (removed): it ran grok INLINE to hand the pty-capture loop an append-only
    # stream instead of fullscreen redraws. That capture benefit is dead — grok is served from the
    # swept chat_history like qwen/antigravity (api/pane_live.py's terminal_kinds), which are both
    # plain alt-screen TUIs, and _grok_clean_convo already collapses its repaint variants. What the
    # flag still COST was the live tile: inline mode makes grok a full-canvas app doing ABSOLUTE
    # cursor addressing, which collides and garbles whenever the web tile's buffer geometry moves
    # under it. A crew pane the operator cannot read is a pane they cannot take over. Alt-screen
    # puts grok on exactly the same footing as every other crew runtime.
    #
    # Named by COMMAND, not by a ~/.local/bin path: that path is a POSIX-install convention grok
    # does not follow everywhere, and `resolve_agent_bin` finds the real binary on any OS (and
    # still hands the spawn an ABSOLUTE path, so PATH-independence at exec is unchanged).
    "grok": ["grok", "--always-approve"],
}
# No runtimes are placeholders today (the plain `gemini` entry was removed — Antigravity covers
# Gemini). This set is the seam for any FUTURE not-yet-wired CLI: add its name here and to
# CREW_RUNTIMES with a `crew-runtime-not-configured` argv, and every spawn/probe path refuses it
# cleanly instead of laundering a bare name off PATH into a real process.
CREW_RUNTIME_PLACEHOLDERS = frozenset()

# Per-CLI spawn environment, paired with the argv allowlists above.  The browser and crew
# callers still send only the allowlisted NAME; this table, like AGENT_ARGV/CREW_RUNTIMES,
# decides what the spawned process receives.  Return copies through spawn_env() so a provider
# plan can add a pane-local value without mutating the declaration for the next pane.
#
# Kimi 0.36.1's recursive repository watcher was measured on Linux at one inotify instance
# without these values and zero with them.  At the incident host's 116/128 live-instance load,
# avoiding even that one allocation is the difference between a portable app-layer fix and an
# intermittent EMFILE at boot.  A 1000 ms poll interval keeps idle traversal bounded; Chokidar
# honours both variables, while non-Chokidar processes ignore them.
_KIMI_WATCHER_ENV = {
    "CHOKIDAR_USEPOLLING": "1",
    "CHOKIDAR_INTERVAL": "1000",
}
SPAWN_ENV = {
    "interactive": {"kimi": _KIMI_WATCHER_ENV},
    "autonomous": {"kimi": _KIMI_WATCHER_ENV},
}

# CLIs whose normal startup opens a recursive file watcher.  The preflight is diagnostic only:
# it reports a scarce host budget and the spawn always proceeds (Kimi has the mitigation above).
#
# opencode belongs here for the same measured reason and now carries the same shape of
# mitigation (SPAWN_ENV_RESOLVERS below): its startup takes ~2 of the per-user inotify
# INSTANCES, and with none free it stops dead at `init` — no session, a defunct `git` child —
# while its TUI keeps painting and echoing keystrokes, so the pane looks alive and answers
# nothing, forever. Naming it here is what makes the diagnostic tell the truth about the host
# budget on an opencode spawn; the fix that stops it consuming the budget is the env.
WATCHER_HEAVY_CLIS = frozenset({"kimi", "opencode"})
WATCH_BUDGET_WARN_FREE_INSTANCES = 16

#: Declarations whose value DEPENDS on the environment the pane is about to get, and therefore
#: cannot be a fixed mapping in :data:`SPAWN_ENV`. Same seam, same (lane, name) key: resolved by
#: :func:`spawn_env` when it is handed that environment.
#:
#: opencode is the only one today, and it needs both properties a static table cannot express —
#: its ``OPENCODE_CONFIG_CONTENT`` is MERGED into whatever the operator already exports rather
#: than replacing it, and its plain keys only ever fill a blank so an operator export wins. The
#: lane is load-bearing: interactive panes get the watcher off-switch only, autonomous ones also
#: get the repository-safe snapshot scoping.
SPAWN_ENV_RESOLVERS = {
    "interactive": {"opencode": lambda env: opencode_watcher_env(env)},
    "autonomous": {"opencode": lambda env: opencode_launch_env(env)},
}

# --- opencode: LAUNCH-SCOPED, repository-safe project treatment ------------------------
# An Observatory-spawned autonomous opencode pane lives in a workspace WE minted and will throw
# away: a crew worktree, a research slot folder under `Research_from_Crew/`, a train worktree
# under `.train-worktrees/`. opencode does not see it that way. It walks UP from its cwd to the
# nearest `.git` to decide what "the project" is — and every one of those workspaces is nested
# under the operator's suite checkout, so the project it adopts is the WHOLE repository (V1's
# measurement: `git rev-parse --show-toplevel` from a research slot folder resolves to the
# ~31 GB /home/user/agent_observatory_v1; this V2 checkout is smaller today and the coupling is
# the same one — a disposable pane's cost is a function of a repo size we do not control). With snapshots on (the default) opencode then stands up a
# per-session snapshot git store for that repository: `git init` a private gitdir, point its
# `objects/info/alternates` INTO the operator's real `.git/objects`, copy the real index in, and
# run `git add --all` / `git write-tree` / periodic `git gc --prune=…` against it with
# `--work-tree` set to the whole checkout.
#
# HONEST SCOPE OF THE CLAIM, RESTATED FOR V2: this is hazard REMOVAL, not a fix for anything
# measured failing HERE. V1 measured the snapshot work cheap on this machine (cold `opencode
# debug snapshot track` from a research slot folder under its 31 GB parent: 1.12 s), and the
# operator's direct V2 probe (2026-08-18 ~10:40) proved V2 DELIVERY is fine at this repo size —
# a fresh pane accepted `hi` and answered it while the API reported `submitted:false`. The V2
# defect is READER blindness, fixed in observatory/pane_composer.py and its four consumers.
# What this block removes is the coupling that bit V1 and would bite V2 at V1's scale: a
# disposable crew/train pane should not enroll the operator's real repository into a durable
# snapshot store it will never revert.
#
# MECHANISM — launch-scoped and non-mutating. `OPENCODE_CONFIG_CONTENT` is an env var opencode
# merges LAST, on top of ~/.config/opencode + any project config (verified against opencode
# 1.18.18's own config loader and live with `opencode debug config`), so:
#   * we write NO file — not ~/.config/opencode, not a project config, not a temp config;
#   * the operator's global settings SURVIVE (proven live: with the override applied,
#     `permission` still resolves to the operator's `{"*":"allow"}`);
#   * the override dies with the process — nothing persists, nothing to restore.
# Applied ONLY at the AUTONOMOUS spawn surface (`actions.spawn_crew_agent`, i.e. crew + crew
# train). The interactive `+ opencode` button is deliberately untouched: an operator's own pane
# keeps opencode's undo/revert exactly as they configured it.
OPENCODE_SCOPED_SNAPSHOTS = os.environ.get(
    "OBSERVATORY_OPENCODE_SCOPED_SNAPSHOTS", "1") != "0"

#: The root-cause fix (see OPENCODE_LAUNCH_ENV) covers EVERY opencode pane the Observatory
#: spawns — the `+ opencode` button as well as crew/train — because the failure it prevents is
#: silent and total: the pane paints, echoes what you type, and answers nothing, forever. The
#: snapshot scoping above deliberately stays narrower (autonomous panes only); this does not,
#: because an operator staring at a dead pane is exactly the experience this card exists to end.
#: Its own door, so an operator who wants opencode's file watcher back can have it.
OPENCODE_DISABLE_FILEWATCHER = os.environ.get(
    "OBSERVATORY_OPENCODE_DISABLE_FILEWATCHER", "1") != "0"


def opencode_watcher_env(env=None) -> dict:
    """The file-watcher off-switch for ANY Observatory-spawned opencode pane, or ``{}``.

    Split out of :func:`opencode_launch_env` so the two boundaries stay visibly different: this
    one is the root-cause fix and applies everywhere; the snapshot scoping is autonomous-only.
    An operator export of the same key always wins (we only ever fill a blank)."""
    if not OPENCODE_DISABLE_FILEWATCHER:
        return {}
    out = {}
    for key, value in OPENCODE_LAUNCH_ENV.items():
        if not str((env or {}).get(key) or "").strip():
            out[key] = value
    return out

#: What a launch-scoped autonomous opencode pane overrides. `snapshot` is opencode 1.18.18's
#: own key (its snapshot gate reads `config.snapshot !== false`). Deliberately tiny: every key
#: added here is a user setting we are overriding, so it needs its own reason.
OPENCODE_LAUNCH_OVERRIDES = {"snapshot": False}

#: THE ROOT CAUSE FIX for the 2026-08-15 R8 stall — opencode's file watcher, off for autonomous
#: panes only. Proven causally on 2026-08-18, on the production spawn path:
#:
#:   * opencode's startup takes ~2 `inotify` INSTANCES. That quota is PER USER and small
#:     (`fs.inotify.max_user_instances` = 128 here) and it is shared with the whole desktop —
#:     this machine idles at 124/128 with no opencode running at all.
#:   * With ZERO free instances, opencode's boot stops dead at `init`: no session is ever
#:     created, the process keeps a defunct `git` child, and its log's last line is `init` —
#:     the exact fingerprint in the incident report. But its TUI has ALREADY rendered and still
#:     ECHOES keystrokes, so a bootstrap lands visibly in the composer and every Enter is a
#:     no-op. That is why the pane looked alive and the crew waited forever.
#:   * Measured, with an unrelated process holding the last 2 instances and no other opencode
#:     alive: baseline spawn -> wedged at `init`, prompt never submitted. Same spawn with
#:     `OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER=true` -> full init, session created, prompt
#:     submitted on the first Enter. Quota freed, baseline works again. 3/3.
#:   * Each extra opencode pane takes ~2 more instances, which is why the failure looked like
#:     "the second opencode never joins", and why relaunching a crew "fixed" it: killing the
#:     wedged panes handed the quota back. Repository size is NOT a factor — the instance count
#:     is per process, not per watched file.
#:
#: A crew/train pane is a headless worker: it reads and writes through its own tools and nobody
#: is watching its TUI for external edits, so the watcher buys it nothing and costs it the one
#: resource that can silently kill it. An operator's own `+ opencode` pane keeps its watcher.
OPENCODE_LAUNCH_ENV = {"OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "true"}


def opencode_launch_env(env=None) -> dict:
    """Env vars to MERGE into an AUTONOMOUS opencode spawn, or ``{}`` for "change nothing".

    Two things, one seam — both launch-scoped, both dying with the process:
    :data:`OPENCODE_LAUNCH_ENV` (the file-watcher off-switch that keeps a headless pane out of
    the per-user inotify-instance quota — THE root-cause fix) and
    :data:`OPENCODE_LAUNCH_OVERRIDES`, folded into ``OPENCODE_CONFIG_CONTENT`` (the
    repository-safe snapshot scoping).

    THE TWO DOORS ARE INDEPENDENT, and the ORDER below is what makes that true. The watcher
    off-switch is collected FIRST, before anything about snapshots is consulted, because the two
    answer to different switches and protect against different things: turning the snapshot
    scoping off (``OBSERVATORY_OPENCODE_SCOPED_SNAPSHOTS=0``) is a statement about the operator's
    repository, and it must never cost a crew/train pane the root-cause fix that keeps it out of
    the inotify-instance quota — that would silently re-arm the init wedge on exactly the panes
    this card exists to protect. Each door has its own env var and its own test in BOTH
    directions; neither may be reached through the other.

    `env` is the spawn environment as it stands (so an operator who already exports
    ``OPENCODE_CONFIG_CONTENT`` — or one of the plain env keys — is merged INTO, never
    overwritten). Fail-safe by construction — every uncertain case leaves THAT PART alone (and
    only that part) and the pane launches exactly as it does today:

    * the snapshot scoping is switched off (``OBSERVATORY_OPENCODE_SCOPED_SNAPSHOTS=0``) — the
      watcher key still ships;
    * the watcher fix is switched off (``OBSERVATORY_OPENCODE_DISABLE_FILEWATCHER=0``) — the
      snapshot scoping still ships;
    * the inherited value is not parseable JSON, or is JSON that is not an object — we will not
      guess at, rewrite, or discard a config document we do not understand;
    * the operator already set one of our keys explicitly (``setdefault``, so THEIR value wins —
      an operator who asks for ``{"snapshot": true}`` gets snapshots).

    Pure: reads only the mapping it is handed, touches no filesystem, mutates no argument.
    """
    # Door 1 — the root-cause fix. Collected FIRST and gated ONLY by its own switch.
    out: dict = dict(opencode_watcher_env(env))
    # Door 2 — the repository-safe snapshot scoping, autonomous panes only.
    if not OPENCODE_SCOPED_SNAPSHOTS:
        return out
    base: dict = {}
    inherited = str((env or {}).get("OPENCODE_CONFIG_CONTENT") or "").strip()
    if inherited:
        try:
            parsed = json.loads(inherited)
        except (TypeError, ValueError):
            return out       # malformed operator JSON: leave it alone, keep the env-only keys
        if not isinstance(parsed, dict):
            return out
        base = parsed
    merged = dict(base)
    for key, value in OPENCODE_LAUNCH_OVERRIDES.items():
        merged.setdefault(key, value)
    if merged != base:
        out["OPENCODE_CONFIG_CONTENT"] = json.dumps(merged, sort_keys=True,
                                                    separators=(",", ":"))
    return out



# --- Portable binary resolution (ONE seam: every spawn + every probe) ---------
# CREW_RUNTIMES above is a DECLARATION — the command plus its autonomous flags — not a path this
# OS can exec. A BARE command name is not portable: the npm-shipped CLIs (codex/opencode/qwen/agy)
# install on Windows as `.cmd` shims, and `CreateProcess("codex")` only ever tries `codex.exe` — it
# never consults PATHEXT — so a bare name raises FileNotFoundError before the CLI is even reached.
# `shutil.which()` DOES consult PATHEXT, which is what turns "codex" into the thing this OS runs.
#
# Resolution is a CALL, never import time: this module does no I/O at import (see the module
# docstring), and a lazy resolver is also the only kind a test can steer by overriding PATH/env.

def _bin_env_override(*names: str) -> str:
    """An explicit ``<NAME>_BIN`` / ``OBSERVATORY_<NAME>_BIN`` override, or ``""``."""
    for name in names:
        key = re.sub(r"[^A-Za-z0-9]", "_", str(name or "")).upper()
        if not key:
            continue
        for var in (f"OBSERVATORY_{key}_BIN", f"{key}_BIN"):
            val = os.environ.get(var, "").strip()
            if val:
                return val
    return ""


# A few CLIs ship under MORE THAN ONE executable name depending on the install method, so a single
# hardcoded name (or a hand-made symlink) is fragile. Resolution tries each candidate on PATH and
# takes the first that exists — the declared name stays canonical, and the ``<COMMAND>_BIN`` env
# override still wins over all of them. kimi: ``uv tool install kimi-cli`` exposes ``kimi-cli`` (and
# ``kimi-legacy``); npm/other installs expose ``kimi``.
_BIN_ALIASES = {
    "kimi": ("kimi", "kimi-cli"),
}


# --- Known install directories (the PATH-independent fallback) ----------------
# PATH is not a complete answer, and the gap is not theoretical: every service here is started by a
# desktop launcher / systemd unit / cron, none of which source the operator's shell rc. The vendor
# installers, meanwhile, put the CLI somewhere and APPEND that dir to the rc — so the operator's own
# terminal finds `codex` while every spawned pane gets "exec failed: ['codex']" (live: the V2
# checkout, 2026-08-13, whose npm/nvm-installed codex+opencode+qwen were invisible to the services).
#
# So resolution consults the directories the install contract SAYS a CLI lands in, as a step AFTER
# PATH. This is not "search the disk until something matches": the list is declared, it is the same
# contract `suite_control.agents.AGENT_RECIPES` installs against, and a hit is LOGGED with the fix
# (put the dir on PATH) — an operator is never left guessing which binary a pane actually ran.
#
# Two dir families:
#   * vendor installers that land OUTSIDE ~/.local/bin and say so in their own recipe note;
#   * the npm/node globals — codex, opencode and qwen are npm packages, so `npm i -g` (very often
#     into an nvm-managed node) is the single most common install route the recipes do NOT produce.
# The layouts below are per-OS on purpose. This suite targets Linux, macOS and Windows, and the
# three disagree about every one of these paths — a POSIX-only list would reproduce, on the other
# two, exactly the Linux-shaped assumption the portable resolver exists to remove.
#
#   (a) VENDOR installers — where each CLI's own script puts it. opencode's script is the one that
#       tries several: $OPENCODE_INSTALL_DIR, then $XDG_BIN_DIR, then ~/bin, then ~/.opencode/bin,
#       so all four are listed rather than just the recipe's last-resort default.
#   (b) NODE toolchains — codex, opencode and qwen are npm packages, so wherever the operator's
#       node puts global bins is a real install dir: plain npm prefixes, and the version managers
#       (nvm, fnm, volta, pnpm, bun, asdf, mise), each of which has its own tree AND its own OS
#       differences (fnm is ~/.local/share on Linux but ~/Library/Application Support on macOS).
#   (c) WINDOWS package managers — scoop, chocolatey and winget all publish shims into fixed dirs
#       that a service's PATH may not carry.
#
# Env vars come first within each family: when a toolchain exports its own home (VOLTA_HOME,
# PNPM_HOME, …) that answer beats any default we could guess.
_ENV_ROOT_DIRS = (
    # (env var, subdirectory under it) — the tool's own declaration of where it installs.
    ("OPENCODE_INSTALL_DIR", ""),
    ("XDG_BIN_DIR", ""),
    ("VOLTA_HOME", "bin"),
    ("PNPM_HOME", ""),
    ("BUN_INSTALL", "bin"),
    # npm's own prefix. POSIX puts shims in <prefix>/bin, Windows directly in <prefix> — list both
    # and let the is_dir() filter settle it, rather than branching on an OS we may be wrong about.
    ("npm_config_prefix", "bin"), ("npm_config_prefix", ""),
    ("NPM_CONFIG_PREFIX", "bin"), ("NPM_CONFIG_PREFIX", ""),
)
_POSIX_BIN_DIRS = (
    "~/.local/bin", "~/bin",                                    # (a) claude, codex, qwen, agy, XDG
    "~/.opencode/bin", "~/.kimi-code/bin", "~/.grok/bin",       # (a) the three that install elsewhere
    "~/.npm-global/bin", "~/.npm-packages/bin", "~/.yarn/bin",  # (b) hand-set npm prefixes
    "~/.volta/bin", "~/.bun/bin", "~/.asdf/shims",              # (b) version managers with a fixed bin
    "~/.local/share/pnpm", "~/.local/share/mise/shims",         # (b) Linux XDG-style homes
    "~/Library/pnpm",                                           # (b) macOS pnpm home
    "/usr/local/bin", "/opt/homebrew/bin",                      # (b) system node; Homebrew arm64 macOS
)
_WINDOWS_BIN_DIRS = (
    r"%APPDATA%\npm",                                            # (b) npm global shims (.cmd)
    r"%USERPROFILE%\.local\bin", r"%USERPROFILE%\bin",           # (a) claude/codex installers
    r"%USERPROFILE%\.opencode\bin", r"%USERPROFILE%\.kimi-code\bin", r"%USERPROFILE%\.grok\bin",
    r"%LOCALAPPDATA%\Volta\bin", r"%LOCALAPPDATA%\pnpm",         # (b)
    r"%USERPROFILE%\.bun\bin",                                   # (b)
    r"%USERPROFILE%\scoop\shims",                                # (c)
    r"%ProgramData%\chocolatey\bin",                             # (c)
    r"%LOCALAPPDATA%\Microsoft\WinGet\Links",                    # (c)
)
#: (root directory, glob under it) for managers that keep ONE tree per installed node version.
#: Every hit is a candidate; newest version first (see ``_version_key``).
_VERSIONED_LAYOUTS = (
    ("NVM_DIR",  "~/.nvm",                             "versions/node/*/bin"),
    # nvm-windows keeps node itself in the version dir (no bin/), and global npm shims land there.
    ("NVM_HOME", r"%APPDATA%\nvm",                     "v*"),
    ("FNM_DIR",  "~/.local/share/fnm",                 "node-versions/*/installation/bin"),
    ("FNM_DIR",  "~/Library/Application Support/fnm",  "node-versions/*/installation/bin"),
    ("FNM_DIR",  r"%APPDATA%\fnm",                     "node-versions/*/installation"),
)
_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")


_PERCENT_VAR_RE = re.compile(r"%([^%]+)%")


def _expand(raw: str) -> Path | None:
    """``~``, ``$VAR`` and ``%VAR%`` → a concrete path; None when a referenced variable is unset.

    ``%VAR%`` is expanded HERE rather than through ``os.path.expandvars``, which only understands
    that syntax when it is running ON Windows (posixpath ignores it silently) — so the Windows
    table would have been dead weight everywhere else, including in the tests that are supposed to
    prove it. An unset variable yields None: the entry simply is not this machine's layout, which
    is not an error. Backslashes in a ``%``-style entry become the local separator, so one
    declarative table serves both families.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if "%" in text:
        missing = False

        def _sub(match: "re.Match[str]") -> str:
            nonlocal missing
            value = os.environ.get(match.group(1), "")
            missing = missing or not value
            return value

        text = _PERCENT_VAR_RE.sub(_sub, text).replace("\\", "/")
        if missing:
            return None
    return Path(os.path.expandvars(text)).expanduser()


def _version_key(path: Path) -> tuple:
    """Sort key for a versioned install dir: the LAST version-looking path part, parsed as ints.

    Parsed, never lexical — ``v10.0.0`` must outrank ``v9.9.9``, and a string sort gets that
    backwards. Anything unparseable sorts last instead of raising.
    """
    for part in reversed(path.parts):
        match = _VERSION_RE.match(part)
        if match:
            return tuple(int(n) for n in match.group(1).split("."))
    return (-1,)


def _versioned_bin_dirs() -> list[Path]:
    """Every per-node-version bin dir that exists on this machine, NEWEST VERSION FIRST."""
    out: list[Path] = []
    for env_var, default_root, pattern in _VERSIONED_LAYOUTS:
        root = _expand(os.environ.get(env_var) or default_root)
        if root is None:
            continue
        try:
            found = [p for p in root.glob(pattern) if p.is_dir()]
        except OSError:
            continue
        out.extend(sorted(found, key=_version_key, reverse=True))
    return out


def known_bin_dirs() -> list[str]:
    """Directories an agent CLI can land in that a service's PATH may not carry.

    ``OBSERVATORY_AGENT_BIN_DIRS`` (os.pathsep-separated) is PREPENDED, so an operator with an
    unusual install can extend the contract without a code change — the same escape-hatch shape as
    ``<NAME>_BIN``, one level up. Only EXISTING directories are returned, so a caller can search
    the list blindly, and both OS families are offered unconditionally rather than behind an
    ``os.name`` branch: "does this directory exist" is the stronger test, and it costs one stat
    per absent entry. The mixed case is real, not hypothetical — a POSIX-flavoured Python under
    Windows tooling (Cygwin/MSYS) reports ``os.name == "posix"`` while ``%APPDATA%`` is exactly
    where its npm CLIs live. Computed per call — no import-time I/O, and a test can steer the
    whole result with HOME.
    """
    candidates: list[Path] = []
    extra = os.environ.get("OBSERVATORY_AGENT_BIN_DIRS", "")
    candidates += [p for p in (_expand(x) for x in extra.split(os.pathsep)) if p is not None]
    for env_var, subdir in _ENV_ROOT_DIRS:
        root = _expand(os.environ.get(env_var, ""))
        if root is not None:
            candidates.append(root / subdir if subdir else root)
    candidates += _versioned_bin_dirs()
    candidates += [p for p in (_expand(x) for x in (*_POSIX_BIN_DIRS, *_WINDOWS_BIN_DIRS))
                   if p is not None]
    out: list[str] = []
    for path in candidates:
        try:
            if not path.is_dir():
                continue
        except OSError:                 # unreadable mount, permission denied — not our business
            continue
        text = str(path)
        if text not in out:
            out.append(text)
    return out


def resolve_agent_bin(declared: str, *, runtime: str = "", search_path: str | None = None) -> str:
    """The executable to actually exec for ``declared``, resolved for the OS we are ON.

    Order, first hit wins:

    1. an explicit env override — ``<RUNTIME>_BIN`` / ``<COMMAND>_BIN`` (or the ``OBSERVATORY_``
       -prefixed form): the escape hatch for an out-of-tree or renamed install;
    2. a DECLARED path that EXISTS — a runtime that names its own launcher means it (hermes's
       wrapper execs its own venv; the wavefront binary is the one the sandbox binds are pinned
       to), and must never be re-pointed at a same-named binary that happens to sit on PATH;
    3. ``shutil.which(command)`` — the portable answer, and the whole point: PATHEXT on Windows
       (``codex`` → ``codex.cmd``), an absolute path on Mac/Linux (so the spawned pane never
       depends on ITS OWN PATH — the property the old hardcoded paths were reaching for);
    4. ``known_bin_dirs()`` — the declared install directories PATH may not carry, searched in
       order and LOGGED when one wins, because a service started by a desktop launcher / cron
       never sees the shell rc the vendor installers append to (see that function). Skipped when
       the caller pins ``search_path``: such a caller is asking "is it on THIS path", and
       ``suite_control.agents.detect`` asks exactly that twice to tell "on PATH" from
       "installed where your PATH cannot see it". Answering more than was asked would collapse
       that distinction and hide the very problem step 4 exists to report;
    5. ``declared``, unchanged — nothing resolved anywhere, so let the exec fail loudly and
       honestly rather than silently substituting something else.

    A declared path that does NOT exist (``~/.local/bin/hermes`` on Windows) falls through to (3),
    so the POSIX-shaped declarations are fallbacks, never dead ends.
    """
    declared = str(declared or "").strip()
    command = os.path.basename(declared) or declared
    override = _bin_env_override(runtime, command)
    if override:
        return override
    seps = (os.sep, os.altsep) if os.altsep else (os.sep,)
    if any(s in declared for s in seps) and Path(declared).exists():
        return declared
    names = _BIN_ALIASES.get(command, (command,))
    for name in names:
        found = (shutil.which(name) if search_path is None
                 else shutil.which(name, path=search_path))
        if found:
            return found
    if search_path is None:
        for directory in known_bin_dirs():
            for name in names:
                found = shutil.which(name, path=directory)
                if found:
                    log.warning(
                        "%r is not on this service's PATH; resolved it in the known install dir "
                        "%s. Add that directory to PATH (suite.local.toml [suite] extra_path, or "
                        "the launcher's .suite.local.env) to make the resolution explicit.",
                        command, directory,
                    )
                    return found
    return declared


def _spawn_command_override(kind: str, name: str) -> list:
    """The operator's spawn-command override (Settings → Agent spawn commands), or [].

    operator_settings is a sibling WRITER package — imported lazily at CALL time (this module
    does no I/O at import) and fail-safe: ANY hiccup (missing store, unreadable YAML, a
    hand-edited invalid entry) reads as "no override", so a settings problem can never break
    a spawn — the table default is always the fallback.
    """
    try:
        from operator_settings import store as _operator_settings
        return list(_operator_settings.spawn_command_override_argv(kind, name))
    except Exception:  # noqa: BLE001
        return []


def spawn_argv(kind: str, name: str) -> list:
    """The effective DECLARED argv for a spawn lane/agent: operator override or table default.

    ``kind`` is ``"interactive"`` (AGENT_ARGV — the UI ``+`` buttons) or ``"autonomous"``
    (CREW_RUNTIMES — crew + crew train, one shared entry by design). argv[0] is NOT resolved
    here: the exec seams (:func:`agent_argv` / :func:`crew_runtime_argv`) run
    :func:`resolve_agent_bin` on whatever this returns, so the precedence stays
    env ``<CLI>_BIN`` > settings override argv tail > code default.
    """
    kind = str(kind or "").strip().lower()
    name = str(name or "").strip().lower()
    if kind == "interactive":
        table = AGENT_ARGV
    elif kind == "autonomous":
        table = CREW_RUNTIMES
    else:
        table = {}
    return _spawn_command_override(kind, name) or list(table.get(name, []))


#: THE POP-UP GUARD'S INPUT-STATE EVIDENCE (audit rework #6, 2026-11-14). A pane the MACHINE drives
#: (a crew or train pane, a pre-flight scratch pane) must boot into an input box the guard can call
#: positively ready. claude 2.1.322 otherwise fills its empty box with a model-written prompt
#: suggestion after each turn (and a ``Try "…"`` example on a fresh session) — text no data can
#: recognise, so the guard would refuse every send to an idle claude pane. Its own env switch
#: (``CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION``, read by claude BEFORE its setting and feature flag)
#: turns both off for THIS process only: no settings file is written, nothing persists, and the
#: operator's own interactive panes keep their suggestions. Passed as ``extra_env`` at the spawn
#: (``actions.spawn_crew_agent``) by the train and crew callers — never folded into
#: ``_agent_env()``, whose byte-identical claude/codex env the HA-T-S-B contract pins.
AUTOMATED_PANE_ENV = {
    "claude": {"CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false"},
}


def automated_pane_env(runtime: str) -> dict[str, str]:
    """The env a machine-driven pane of ``runtime`` gets on top of its spawn env (``{}`` if none)."""
    return dict(AUTOMATED_PANE_ENV.get(str(runtime or "").strip().lower(), {}))


def spawn_env(kind: str, name: str, env=None) -> dict[str, str]:
    """The per-CLI environment paired with :func:`spawn_argv`.

    This is deliberately NOT an operator setting or a client-supplied mapping: it is executable
    policy attached to the same allowlisted lane/name pair as argv.  Unknown lanes and every CLI
    without a declaration get an empty mapping, preserving their existing spawn environment.

    `env` is the spawn environment AS IT STANDS, and it exists so that a declaration which must
    reason about that environment stays inside this one seam instead of becoming a second
    mechanism beside it.  Two things need it, and both are opencode's (see
    :data:`SPAWN_ENV_RESOLVERS`): a value that MERGES into what the operator already exports
    rather than replacing it, and a key that may only ever fill a blank.  Every CLI declared in
    the fixed :data:`SPAWN_ENV` table ignores the argument entirely, so omitting it returns
    exactly what it always returned.
    """
    kind = str(kind or "").strip().lower()
    name = str(name or "").strip().lower()
    out = dict(SPAWN_ENV.get(kind, {}).get(name, {}))
    resolver = SPAWN_ENV_RESOLVERS.get(kind, {}).get(name)
    if resolver is not None:
        out.update(resolver(env))
    return out


def crew_runtime_argv(runtime: str) -> list:
    """``CREW_RUNTIMES[runtime]`` with argv[0] resolved for this OS — the CREW spawn/probe seam.

    Every caller that actually EXECS a runtime (``actions.spawn_crew_agent``, the calibration
    probes) goes through here, so "which binary is codex?" is answered in exactly one place.
    The base argv comes from :func:`spawn_argv`, so an operator override (Settings → Agent
    spawn commands) applies here too — crew AND crew train read the same autonomous entry.
    """
    runtime = str(runtime or "").strip().lower()
    argv = spawn_argv("autonomous", runtime)
    if not argv or runtime in CREW_RUNTIME_PLACEHOLDERS:
        # A placeholder declares 'crew-runtime-not-configured' ON PURPOSE — there is nothing to
        # resolve, and nothing on PATH may be allowed to resolve it into a real spawn.
        return argv
    return [resolve_agent_bin(argv[0], runtime=runtime), *argv[1:]]


def agent_argv(agent: str) -> list:
    """``AGENT_ARGV[agent]`` with argv[0] resolved for this OS — the UI spawn seam.

    The sibling of :func:`crew_runtime_argv`, and it exists for the same reason: the ``+ Grok`` /
    ``+ Hermes`` / ``+ Kimi`` buttons used to hand ptyd a hardcoded ``~/.local/bin/<cli>`` path, which
    is a POSIX install convention — so those panes died on Windows with exactly the FileNotFoundError
    this resolver removes, and on any machine where the operator installed the CLI elsewhere. The
    CREW seam was fixed first and this one was missed; a test that asserted the UNRESOLVED path was
    correct is what let it slip. The base argv comes from :func:`spawn_argv`, so an operator
    override (Settings → Agent spawn commands) applies to the next ``+`` spawn with no restart.
    """
    agent = str(agent or "").strip().lower()
    argv = spawn_argv("interactive", agent)
    if not argv:
        return argv
    return [resolve_agent_bin(argv[0], runtime=agent), *argv[1:]]
CREW_POLL_S = 3.0              # crew runner sensing cadence

# --- Crew boot auto-resume (feature 2; crew/service.py resume() + app.py _lifespan) -----
# On obs startup, reconstruct each still-"running" crew's runner (so abort/close/UI work
# again after a restart) and AUTO-DRIVE engine-B crews whose supervisor pane is observed
# idle (the live-proven recovery). OFF -> the lifespan task does nothing. See §7b/§7c.
CREW_AUTORESUME = os.environ.get(
    "OBSERVATORY_CREW_AUTORESUME", "1") not in ("0", "", "false", "no")
# How long the boot auto-resume task waits for ptyd to become reachable before giving up
# (§7c "<=15s"). A knob so tests can shrink it; never relevant in production (default 15s).
CREW_AUTORESUME_PTYD_WAIT_S = float(
    os.environ.get("OBSERVATORY_CREW_AUTORESUME_PTYD_WAIT_S", "15"))

# --- Pane Recorder (feature 1; recorder/store.py owns every write under RECORDER_DIR) ----
# The observatory records every pane's rendered capture DELTAS to disk so the History view
# never depends on the agent's own (fragile) transcript files. ALL knobs are bounds — see
# SPEC_PANE_RECORDER.md §8/§11. RECORDER_ENABLED=0 is a complete no-op (no dirs, no serving).
RECORDER_ENABLED = os.environ.get(
    "OBSERVATORY_RECORDER_ENABLED", "1") not in ("0", "", "false", "no")
# The runtime data dir (registry.jsonl + open/ + closed/), a sibling of crew_runs/.
# Created lazily on first write; gitignored at the suite root (R12).
RECORDER_DIR = Path(
    os.environ.get("OBSERVATORY_RECORDER_DIR", str(SUITE_ROOT / "pane_logs")))
# Bounds the frame SIZE ingested per pass: a live 2MB ring renders 57k-78k lines, so we
# only ever diff the last RECORDER_FRAME_TAIL_LINES of each capture (S4).
RECORDER_FRAME_TAIL_LINES = int(
    os.environ.get("OBSERVATORY_RECORDER_FRAME_TAIL_LINES", "4000"))
# Cold-registration backfill cap: the FIRST recorded frame for a brand-new pane keeps at
# most this many lines (so registering a long-running pane can't dump its whole ring).
RECORDER_FIRST_FRAME_MAX_LINES = int(
    os.environ.get("OBSERVATORY_RECORDER_FIRST_FRAME_MAX_LINES", "10000"))
# Hard per-pane log cap (legacy safety bound; the rolling tail below keeps open/ logs far smaller).
RECORDER_PANE_MAX_BYTES = int(
    os.environ.get("OBSERVATORY_RECORDER_PANE_MAX_BYTES", str(64 * 1024 * 1024)))
# Rolling tail for the OPEN live log. open/<sid>.log is a recent-output buffer for the Cli_loop_Engine
# (error/limit detection), NOT a full record — the complete conversation lives in chat_history. So the
# recorder de-noises each frame (drops CR / spinner / ANSI / repaint dups) and trims open/ to the last
# RECORDER_OPEN_TAIL_LINES (and ≤ RECORDER_OPEN_TAIL_BYTES). closed/ inherits the tail on seal.
RECORDER_OPEN_TAIL_LINES = int(
    os.environ.get("OBSERVATORY_RECORDER_OPEN_TAIL_LINES", "500"))
RECORDER_OPEN_TAIL_BYTES = int(
    os.environ.get("OBSERVATORY_RECORDER_OPEN_TAIL_BYTES", str(96 * 1024)))
# Closed-history retention (days) — retention deletes closed items older than this.
RECORDER_RETAIN_DAYS = int(os.environ.get("OBSERVATORY_RECORDER_RETAIN_DAYS", "14"))
# PROBE retention (seconds) — a closed recording the fingerprint flags as a test artefact
# (recorder/probe.py: pytest transport probes, engine test shells, prober MARK_* panes, sandbox
# spawn probes) is deleted this long after it closed, INSIDE the same hourly retention phase and
# ahead of the size pass. Default 1 day: probes regrow continuously (a pytest/ptyd run mints a
# fresh batch), so they are junk within hours, while a REAL pane keeps the full RECORDER_RETAIN_DAYS.
RECORDER_PROBE_RETAIN_S = int(
    os.environ.get("OBSERVATORY_RECORDER_PROBE_RETAIN_S", str(86400)))
# Whole-store budget: oldest closed items are deleted first beyond this.
RECORDER_DIR_MAX_BYTES = int(
    os.environ.get("OBSERVATORY_RECORDER_DIR_MAX_BYTES", str(2 * 1024 * 1024 * 1024)))
# registry.jsonl rotation cap: rotated ONCE to registry.jsonl.1 (overwrite) -> bounded ~16MB.
REGISTRY_MAX_BYTES = int(
    os.environ.get("OBSERVATORY_REGISTRY_MAX_BYTES", str(8 * 1024 * 1024)))

# --- Chat History (chat_history/ owns every write under CHAT_HISTORY_DIR) ----------------
# A clean, human-readable Markdown transcript per live chat — separate from the raw pane
# recorder (which records terminal CAPTURE deltas) and from the Hermes-only parsed JSON
# cache. Every real user message sent through POST /api/pane/{addr}/send is appended here
# with its local date/time + timezone. CHAT_HISTORY_ENABLED=0 is a complete no-op (no dirs,
# no writes). The dir is a sibling of the recorder's open/closed trees under pane_logs/.
CHAT_HISTORY_ENABLED = os.environ.get(
    "OBSERVATORY_CHAT_HISTORY_ENABLED", "1") not in ("0", "", "false", "no")
CHAT_HISTORY_DIR = Path(os.environ.get(
    "OBSERVATORY_CHAT_HISTORY_DIR", str(RECORDER_DIR / "chat_history")))
# Sibling categorized stores (see docs/archive/HISTORY_SPLIT_PLAN.md): the per-CLI parsers fan a pane's
# terminal output into chat (prose) + code_history (file changes the CLI displayed) + tool_calls
# (tool invocations). They share chat_history's identity/chat_id, dedup, and caps. Terminal-only —
# never read any CLI's private storage. Each ENABLED flag is an independent no-op kill switch.
CODE_HISTORY_ENABLED = os.environ.get(
    "OBSERVATORY_CODE_HISTORY_ENABLED", "1") not in ("0", "", "false", "no")
CODE_HISTORY_DIR = Path(os.environ.get(
    "OBSERVATORY_CODE_HISTORY_DIR", str(RECORDER_DIR / "code_history")))
TOOL_CALLS_ENABLED = os.environ.get(
    "OBSERVATORY_TOOL_CALLS_ENABLED", "1") not in ("0", "", "false", "no")
TOOL_CALLS_DIR = Path(os.environ.get(
    "OBSERVATORY_TOOL_CALLS_DIR", str(RECORDER_DIR / "tool_calls")))
# Kinds whose tool/code evidence is not reliably on the VISIBLE screen when the sweep reads it,
# so the code/tool extractors read the (memoized) scrollback STRIP instead — the stores dedup
# the repaint repeats. Two measured classes share the row:
#   qwen    its Ink/gemini-cli TUI REPAINTS each tool line off the visible screen the instant it
#           finishes, and per-token reply repaints push it ~1k+ lines back while the sweep fires.
#   claude  MEASURED 2026-08-11 under the direct (like-V1) spawn: with the operator's real
#           settings (auto-approve, no approval menus pinning the frame) claude's `● Write(...)`
#           headers scroll off the 43-row visible screen between 10 s sweeps — a full journey leg
#           recorded tool=1/code=0 while claude's own session log proved Write/Edit/Bash all ran.
#           The menus the confined era forced were what kept the headers on screen long enough.
# claude is NOT in SCREEN_TOOL_BLIND_KINDS: the scroll-off is a sweep-cadence problem for the
# EXTRACTORS, not an evidence problem for the state machine — a claude tool row on screen is
# valid evidence whenever one is present, and pure-reasoning frames must keep reading
# 'thinking' (tests/test_terminals.py pins that). kimi is deliberately ABSENT from both sets:
# its tool rows persist on the visible screen (6/6 extracted live in the same render) and its
# code=0 had a different cause (a verb-tense pattern gap, fixed in kimi_code_history.py).
# See holo_terminal._has_extractor + app._sync_code_and_tools.
#
# "SCROLLBACK" HERE MEANS *AS WELL AS* THE SCREEN, NOT INSTEAD OF IT — `runtime.loops.
# _extract_frames` reads both, and the measurement is in its docstring: the strip carries the
# rows that have scrolled off (they enter the ring with real newlines), while the rows still
# ON screen are a newline-free repaint blob inside that same strip, so a strip-only read can
# see an entire live session as ONE line and extract nothing from it. Measured live on claude
# 2026-08-11, both directions, on the same ring.
SCROLLBACK_EXTRACT_KINDS = {"qwen", "claude"}
# Kinds whose tool calls aren't reliably on the LIVE SCREEN the visual-state machine reads, so
# _has_extractor returns False for them and they footer-promote to 'working' (else the tool-driven
# gate strands them on 'thinking' the whole turn, issue #2): qwen repaints them off-screen (its store
# is fed from the scrollback strip above), grok reports a write only LATE, in flickery reply prose.
# This governs ONLY the state machine — the code/tool STORES are still fed for these kinds.
SCREEN_TOOL_BLIND_KINDS = {"qwen", "grok"}
# Phase 2 — assistant reply capture. Only assistant prose from the listed STABLE parsed
# transcript sources is appended: the durable kinds whose turns arrive COMPLETE (not
# token-streamed) so exact-hash dedupe is correct — the agent JSONL kinds (claude/codex) and
# opencode (its SQLite DB is written one complete message+parts at a time, the same durability
# guarantee as a JSONL turn, so its parsed source is trustworthy too). The screen-scrape sources
# (pty/hermes/capture/recorded-raw/startup/pending) are repaint-polluted and excluded by default.
# Qwen and Antigravity are terminal-derived trusted sources: their dedicated parsers emit only
# completed replies (a following user turn or returned input prompt is the completion gate), and
# the chat-history writer hash-dedupes repeated screen paints.
CHAT_HISTORY_ASSISTANT_ENABLED = os.environ.get(
    "OBSERVATORY_CHAT_HISTORY_ASSISTANT_ENABLED", "1") not in ("0", "", "false", "no")
CHAT_HISTORY_ASSISTANT_SOURCES = tuple(
    s.strip() for s in os.environ.get(
        "OBSERVATORY_CHAT_HISTORY_ASSISTANT_SOURCES",
        "claude,codex,opencode,qwen,antigravity,hermes,grok,wavefront,kimi").split(",") if s.strip())

# Background ARCHIVER (bulletproofs the on-view capture). The assistant capture above only runs
# when a pane's History is fetched, so a turn that finishes while the pane is never opened could be
# missed. A periodic sweep reads each live durable-source pane's transcript and syncs it into
# chat_history (hash-deduped → idempotent with the on-view path), so durable agents are archived
# even when nobody's looking. Only kinds with a COMPLETE re-readable source qualify: the JSONL kinds
# (claude/codex), opencode (SQLite), and the completion-gated Qwen/Antigravity terminal parsers.
# Other terminal-only runtimes (hermes/grok/wavefront) have no stable sweep source. A short interval
# keeps the archive in turn order (the assistant turn lands before the next user message).
# 0/disabled = no sweep.
CHAT_HISTORY_ARCHIVE_ENABLED = os.environ.get(
    "OBSERVATORY_CHAT_HISTORY_ARCHIVE_ENABLED", "1") not in ("0", "", "false", "no")
CHAT_HISTORY_ARCHIVE_INTERVAL_S = float(
    os.environ.get("OBSERVATORY_CHAT_HISTORY_ARCHIVE_INTERVAL_S", "8"))
CHAT_HISTORY_ARCHIVE_KINDS = tuple(
    s.strip() for s in os.environ.get(
        "OBSERVATORY_CHAT_HISTORY_ARCHIVE_KINDS",
        "claude,codex,opencode,qwen,antigravity,hermes,grok,wavefront,kimi").split(",") if s.strip())

# The LEDGER CONSUMER (chat_history/ledger_consumer.py) — the authoritative reader of
# ptyd's input ledger, and the identity source for human turns from EITHER door. It is
# deliberately NOT slaved to CHAT_HISTORY_ARCHIVE_ENABLED: that flag governs the legacy
# SCREEN archiver, and when the screen-derived user lane retires (the card's remaining
# work 4), the ledger consumer must keep running whenever chat history itself is enabled.
# 0 disables the consumer alone (a kill switch, not a normal operating mode).
CHAT_HISTORY_LEDGER_CONSUMER_ENABLED = os.environ.get(
    "OBSERVATORY_CHAT_LEDGER_CONSUMER_ENABLED", "1") not in ("0", "", "false", "no")

# Which agent kinds may have a user turn ingested from their own TERMINAL (the direct_terminal
# door of chat_history/ingress.py). ARMED PER CLI, BY EVIDENCE — a kind joins this list only when
# its OWN live corpus replays clean through the three stores at the sweep's real sampling rate
# (``scripts/cli_shape_rig.py``: every protocol step a user turn exactly once with the right
# door, the repeated "hi" two turns, no user turn the run did not send, one section per reply,
# tools and code in their own stores). The same "one CLI, one row, its own evidence" discipline
# as the per-CLI STORES rows — and for the same reason: writing a mid-repaint TEAR as a user turn
# attributes the model's words to the operator, which is worse than the missing turn.
#
#   (claude is NOT here: its corpus is clean at sampling PHASES 0 and 1 but fabricates at 2 and 3
#    — 9 user turns for 6 sends. The live sweep has no privileged phase, so a result that holds at
#    one offset holds nowhere. See cli_shape_rig `--phase`.)
#   opencode  …/opencode                          — 24 screens; 0 tears (needs CONFIRM_SWEEPS=1)
#   kimi      …/kimi                              — 59 screens; 0 tears, clean first try
#   qwen      …/qwen                              — 45 screens; 0 tears once its right-edge box
#             border / block cursor is peeled (qwen_transcript._SCROLLBAR_RE)
#   hermes    …/hermes                            — 177 screens (its footer clock repaints every
#             second); 0 tears, 10/10 clean, and the run that proves the hermes STORES row: one
#             section for the streamed reply, zero growing prefixes
#   antigravity …/antigravity                     — 19 screens; 0 tears, richest code stream
#             (Write + Edit). Its parser merges identical prompts by TEXT, so a repeat collapses
#   grok      …/grok                              — 40 screens; 0 tears. Its screen shows one
#             turn at a time, so a REPEAT of the same text cannot be expressed (documented)
#
# NOT armed yet: codex (its build never paints the submitted prompt at all — 65 screens, zero
# user blocks, so there is nothing to ingest from the screen feed), and the runtimes whose
# corpora are still being collected. ``*`` arms every kind (what the rig sets). The SEND-BOX
# door is never gated.
#: THE ONE PLACE the shipped arming list is written. It was duplicated as a literal in
#: `scripts/simulate_ingress_both_sides.py`, which meant the simulator could keep proving a
#: configuration production had stopped shipping — and the card's 2.6 names exactly that:
#: "reflect the production arming list, and make it one guarded constant rather than a literal
#: in two places". Anything that needs the production list imports THIS.
DEFAULT_DIRECT_TERMINAL_KINDS = ("opencode", "kimi", "qwen", "grok", "hermes", "antigravity")

CHAT_HISTORY_DIRECT_TERMINAL_KINDS = tuple(
    s.strip() for s in os.environ.get(
        "OBSERVATORY_CHAT_DIRECT_TERMINAL_KINDS",
        ",".join(DEFAULT_DIRECT_TERMINAL_KINDS)).split(",") if s.strip())

# INJECT (panel): paste a past chat into a live pane's input. FULL mode is hard-capped so a giant
# chat can't choke the PTY (over the cap → refused with a "use Compact" hint, never silently cut).
# COMPACT mode feeds the conversation to the active LAB model; its INPUT is tail-capped to fit the
# model context, and the briefing it returns is bounded by MAX_TOKENS. All loopback / read-only
# (the only write is the keystroke through actions.send_to_pane_by_id).
CHAT_HISTORY_INJECT_MAX_CHARS = int(
    os.environ.get("OBSERVATORY_CHAT_HISTORY_INJECT_MAX_CHARS", "100000"))
CHAT_HISTORY_COMPACT_INPUT_MAX_CHARS = int(
    os.environ.get("OBSERVATORY_CHAT_HISTORY_COMPACT_INPUT_MAX_CHARS", "32000"))
CHAT_HISTORY_COMPACT_MAX_TOKENS = int(
    os.environ.get("OBSERVATORY_CHAT_HISTORY_COMPACT_MAX_TOKENS", "1024"))

# --- Per-runtime spawn POLICY (the Arena LOCAL-ONLY jail mechanism, SANDBOX_PLAN §3) --
# The ONE table that decides whether a runtime is jailed. Only `sandbox:True` runtimes take
# the bwrap+netns branch in spawn_crew_agent; claude/codex run the exact unchanged path they
# run today (proven byte-identical by the HA-T-S-B pinning test). A runtime ABSENT from this
# table is treated as sandbox:False — fail-OPEN to the unchanged claude path, so a new runtime
# is never silently jailed (jailing is opt-in here). `cwd`: "worktree" = ws_plan.path (claude/
# codex); "arena" = the validated $BOX (local). `briefing`: "standard" = full protocol;
# "lean" = the compact /workspace-addressed brief for small models.
CREW_RUNTIME_POLICY = {
    "claude":   {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    "codex":    {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    "opencode": {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    "qwen":     {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    "antigravity": {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    "local":    {"sandbox": True,  "cwd": "arena",    "briefing": "lean"},
    "hermes":   {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    # xAI Grok Build CLI: hosted third-party coding agent — runs in the crew worktree like
    # claude/codex/hermes (NOT arena-jailed; bwrap/netns would only add overhead).
    "grok":     {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
    # Kimi Code CLI: hosted like the rest. STATED rather than left to the fail-open default —
    # it was the only one of the eight hosted runtimes absent from this table, so "all eight
    # hosted crews run direct, in their worktree" (operator correction 2026-08-11) was true for
    # kimi only by a fallback, and read as an omission. Behaviour is unchanged: absent already
    # meant sandbox:False / standard briefing, which is exactly what this says out loud.
    "kimi":     {"sandbox": False, "cwd": "worktree", "briefing": "standard"},
}

# --- Research engines (R1 pair / R2 swarm; crew/research_workspace.py + engine_r.py) ---
# Each research crew mints Research_from_Crew/<topic-slug>_research_<date>_<time>/ holding ONLY
# the deliverables (STATUS.txt + per-slot research.md + synthesis/); orchestration artifacts
# stay in crew_runs/<id>/ like every crew. Runtime output — gitignored, like crew_runs/.
# The operator's personal research hub (drag-dropped .md files / folders) lives in a separate
# Research_main/ root and is exposed by the /research page under its own group — see
# ``app._RESEARCH_ROOTS``. The env override name is unchanged so existing setups keep
# working; only the default path moved.
RESEARCH_MAIN_DIR = Path(os.environ.get(
    "OBSERVATORY_RESEARCH_MAIN", str(SUITE_ROOT / "Research_from_Crew"))).resolve()
RESEARCH_SLUG_MAX = 40            # topic-slug cap (session folder name prefix)
RESEARCH_STATUS_FILE = "STATUS.txt"
RESEARCH_MIN_DONE_R2 = int(os.environ.get(
    "OBSERVATORY_RESEARCH_MIN_DONE_R2", "2"))   # R2 quorum: synthesize with >= this many DONE
# Research runtimes allowed on R-presets v1 (the jailed `local` soldier is excluded — its
# arena cwd model conflicts with the research session dir; revisit if ever needed). Hosted
# autonomous runtimes are distinct families, so they can satisfy R-presets' cross-family
# diversity requirement.
RESEARCH_RUNTIMES = frozenset({
    "claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "kimi",
})

# The disposable arena root: every local soldier's $BOX must resolve UNDER this dir or
# prepare_box() refuses it (SANDBOX_PLAN §3.3). Default = SUITE_ROOT/Local_AI_Testing_Arena/runs.
# .resolve() so the is_relative_to() containment check in prepare_box is sound.
ARENA_RUNS_DIR = Path(os.environ.get(
    "OBSERVATORY_ARENA_RUNS_DIR",
    str(SUITE_ROOT / "Local_AI_Testing_Arena" / "runs"))).resolve()

# The holo_army tree (wavefront SOURCE + its venv) the jailed `local` soldier needs bound at its
# REAL absolute path: the venv shebang and the editable-install finder bake in absolute paths,
# so the binds MUST match the wavefront binary actually executed (CREW_RUNTIMES["local"][0]) — NOT
# a SUITE_ROOT-derived path, which differs inside a crew worktree. Derived from the allowlist
# entry (no fresh /home hardcoding); bind wavefront/ + .venv/ only (NOT the whole tree) to shrink
# the read surface (SANDBOX_PLAN §7.4).
_WAVEFRONT_BIN = Path(CREW_RUNTIMES["local"][0])              # …/holo_army/.venv/bin/wavefront
WAVEFRONT_VENV_DIR = str(_WAVEFRONT_BIN.parents[1])               # …/holo_army/.venv
WAVEFRONT_SRC_DIR = str(_WAVEFRONT_BIN.parents[2] / "wavefront")      # …/holo_army/wavefront

# Arena resource caps (HA-S-C cgroup scope; read host-side). Env-overridable.
ARENA_MEM = os.environ.get("OBSERVATORY_ARENA_MEM", "2G")
ARENA_CPU = os.environ.get("OBSERVATORY_ARENA_CPU", "150")     # CPUQuota percent
ARENA_TASKS = os.environ.get("OBSERVATORY_ARENA_TASKS", "256") # TasksMax (NOT PidsMax)
# Wrap the jailed local spawn in a `systemd-run --user --scope` cgroup (defense-in-depth: the
# bwrap jail + netns are the real walls — the cgroup just bounds resource blast radius). ON by
# default; set OBSERVATORY_ARENA_CGROUP=0 on a host without a user systemd manager (the spawn
# then fails-open to the unwrapped jail — security is unaffected, only the resource cap is lost).
ARENA_CGROUP = os.environ.get("OBSERVATORY_ARENA_CGROUP", "1") not in ("0", "", "false", "no")

# --- Local-LLM-backed claude variants (HoloChat / experimental) --------------
# The claude CLI HARNESS pointed at a LOCAL model via ANTHROPIC_BASE_URL (a LiteLLM proxy
# in Anthropic-format -> llama.cpp). The pane LABEL is the LOCAL MODEL NAME, never "claude",
# so the UI always shows which brain is really running (operator requirement). ANTHROPIC_MODEL
# also sets what Claude Code itself displays. OPT-IN / experimental — deliberately SEPARATE
# from CREW_RUNTIMES: never a crew default; only used where the operator picks it (the /talk
# HoloChat spawn button). The local stack (llama-server + LiteLLM, see ../local_llm/) must be
# running; if it's down the pane still spawns but can't reach a model.
LOCAL_LLM_BASE_URL = os.environ.get("OBSERVATORY_LOCAL_LLM_BASE_URL", "http://localhost:4000")
LOCAL_LLM_AUTH_TOKEN = os.environ.get("OBSERVATORY_LOCAL_LLM_AUTH_TOKEN", "local")
LOCAL_AGENT_VARIANTS = {
    # key == model name shown in the UI; argv is the plain claude harness (interactive,
    # still permission-prompting — this is the gentle HoloChat surface, not an autonomous crew).
    "gemma4-12b-it": {
        "argv": ["claude"],
        "model": "gemma4-12b-it",   # ANTHROPIC_MODEL -> LiteLLM model_name -> llama.cpp
        "label": "gemma4-12b-it",   # pane label / display name (NOT "claude")
    },
}

# --- Holo Army "wavefront" soldier (clean-provenance LOCAL-LLM harness) -----------
# The wavefront harness is OUR OWN agent loop (holo_army/wavefront), driven by a LOCAL model on
# llama-server's OpenAI-compatible endpoint via the raw `openai` client — NOT the claude CLI.
# It is the clean spawn variant: no ANTHROPIC_* env, no LiteLLM hop, no `claude` binary. The
# pane LABEL is always the MODEL NAME (never "wavefront" generically, never "claude") so the UI
# shows which brain is running (operator rule). argv is a fixed allowlist; the UI sends only a
# spawn key, never argv or env.
WAVEFRONT_ARGV = ["wavefront"]                              # interactive soldier (UI "+ Local LLM" button — banner + prompt)
WAVEFRONT_CREW_ARGV = ["wavefront", "--headless", "--yes"]  # autonomous soldier (crew runtime, HA-Crew)
# The local OpenAI-compatible endpoint the wavefront soldier talks to. NEVER an Anthropic URL.
WAVEFRONT_MODEL_BASE_URL = os.environ.get("WAVEFRONT_MODEL_BASE_URL", "http://127.0.0.1:8090/v1")
# The wavefront harness lives in the sibling holo_army package's OWN venv (import name "wavefront").
# The observatory venv does NOT install it, so the bare `wavefront` argv only resolves if the
# spawn env's PATH includes this bin dir. Derived from SUITE_ROOT (no hardcoded /home), and
# overridable for an out-of-tree install. The spawner PREPENDS this to PATH so the fixed
# `wavefront` argv launches without baking an absolute path into the allowlist.
WAVEFRONT_BIN_DIR = os.environ.get(
    "WAVEFRONT_BIN_DIR", str(SUITE_ROOT / "holo_army" / ".venv" / "bin")
)
# Where a spawned wavefront pane writes its own transcript (one root per spawn, handed to wavefront
# as WAVEFRONT_SESSIONS_ROOT and to ptyd as the session's transcript_path hint). The submit check,
# the status state and latest_reply read it — observatory/wavefront_session.py.
WAVEFRONT_SESSIONS_DIR = Path(os.environ.get(
    "OBSERVATORY_WAVEFRONT_SESSIONS_DIR", str(RECORDER_DIR / "wavefront_sessions")))

# --- Poll cadences (seconds) -------------------------------------------------
HOLO_TERMINAL_POLL_S = 10.0      # re-query live panes via ptyd (pane state)
MTIME_POLL_S = 2.0      # filesystem mtime safety-net poll (in case watchdog misses)

# --- Status / state tunables -------------------------------------------------
STALE_AFTER_S = 1800    # pair not 'done' with no updated_at within this -> Stale
IDLE_MS = 4000          # pane tail-hash unchanged at least this long -> IDLE
STATE_HISTORY_CAP = 30  # per-pane in-RAM ring of recent PROCESSING/IDLE/WAITING transitions
STATE_MAX_PANES = 256   # hard backstop on distinct panes tracked in RAM (evict least-recent over this)
FINISHED_DISPLAY_S = float(os.environ.get("OBSERVATORY_FINISHED_DISPLAY_S", "12"))
LONG_IDLE_S = float(os.environ.get("OBSERVATORY_LONG_IDLE_S", "2700"))
THINKING_TIMEOUT_S = float(os.environ.get("OBSERVATORY_THINKING_TIMEOUT_S", "45"))
# How long the tail-hash must be continuously stable before "working" → "finished".
# Covers inter-tool-call pauses (typically 2-10 s) where the terminal goes quiet
# mid-turn. With HOLO_TERMINAL_POLL_S=10 the very next poll after a pause would
# see IDLE and flip the hologram — this grace period absorbs those gaps.
WORK_SETTLE_S = float(os.environ.get("OBSERVATORY_WORK_SETTLE_S", "20"))
# A pane the observatory prompted shows "thinking" until a tool call is detected — but claude renders
# tools as a collapsed summary that scrolls off the tail, so its extractor can miss them all turn. Cap
# the wait: once it has been BUSY (PROCESSING footer) this long with no tool seen, call it "working".
PROCESSING_THINKING_GRACE_S = float(os.environ.get("OBSERVATORY_PROCESSING_THINKING_GRACE_S", "10"))
PANE_VIEW_LINES = 30    # lines shown in the live pane peek

# HologramChat draft guard, STRICT mode (off by default): refuse every guarded Station send
# unless ptyd itself enforces the line (a guard-aware ptyd answers `pending_chars`). Off, the
# line is kept exclusive through this server's doors only (its terminal relay and all its own
# writes) — a process writing to ptyd directly is outside that until ptyd has the guard. On,
# Station/voice sends are refused on an older running ptyd until it is restarted.
TALK_REQUIRE_PTYD_LINE_GUARD = os.environ.get(
    "OBSERVATORY_TALK_REQUIRE_PTYD_LINE_GUARD", "0").strip().lower() in ("1", "true", "yes")

# Rows agent panes are SPAWNED at. The 3-way history sweep extracts tool/code from each pane's
# clean rendered screen, and a clean capture can never exceed the PTY's real height (pyte keeps no
# usable history past the visible screen — the raw scrollback is repaint-mangled). At the old 34
# rows a code write taller than the screen scrolled off before the ~8 s sweep, so hermes/opencode
# lost the full diff (claude was unaffected — it self-collapses files to a short preview). 120 rows
# fits a typical agent write in ONE clean sweep (proven: a full 83-line diff captured intact). The
# live peek still windows to PANE_VIEW_LINES and the TUIs pin their input box to the bottom row, so
# the taller pane only adds a little whitespace to the peek of a very short session.
PANE_SPAWN_ROWS = int(os.environ.get("OBSERVATORY_PANE_SPAWN_ROWS", "300"))
PANE_SPAWN_COLS = int(os.environ.get("OBSERVATORY_PANE_SPAWN_COLS", "300"))

# --- Reconstructed scrollback (observatory/scrollback_recon.py) ----------------
# On an xterm-grid attach whose replay frame is a zero-LF absolute-positioned feed
# (grok), prepend the stitched visual-history rows so scrolling the tile up shows a
# readable scrollback instead of reflow fragments. Conventional scrollers (their
# xterm scrollback already works) are never touched. 0 disables the injection; the
# /api/pane/{addr}/scrollback read endpoint works regardless.
SCROLLBACK_INJECT = os.environ.get("OBSERVATORY_SCROLLBACK_INJECT", "1") != "0"

# --- Live page (terminal-centric mirror) -------------------------------------
LIVE_PANE_LINES = 200       # lines captured for the LARGE Live-terminal view (vs the 30-line peek)
# ANY non-None value here means "the STRIP render" — the full ANSI-stripped ring, however long.
# The number is inert. `holo_terminal.capture` uses `scrollback` in exactly one place —
# `render = "strip" if scrollback is not None else "screen"` — and never reads the value again;
# only `lines=` trims. So `scrollback=1` (antigravity) and `scrollback=400` (qwen/hermes/kimi) are
# the SAME CALL. The `-S -<this>` phrasing was true under the pre-ptyd terminal backend and has
# outlived it, and it cost a
# real measurement: an offline stub built to the comment tail-capped its answer at N rows, which
# invented a whole CLI's worth of failures at N=1 and understated another's at N=400.
# Kept as 400 rather than True because it is passed positionally in several call sites and a
# rename is a wider change than this comment; `test_capture_scrollback_semantics` pins the
# behaviour so the next reader is not relying on prose either.
LIVE_PANE_SCROLLBACK = 400  # inert magnitude; only "is not None" is read

# Workflow scanning: cap how much of each agent-*.jsonl 'result' payload we keep.
RESULT_PAYLOAD_CAP = 2000   # chars; results can be large blobs
AGENT_LABEL_CAP = 120       # chars; best-effort label from first user message

# --- Session history ("see more text") ---------------------------------------
# Phase E (HISTORY_SPLIT_PLAN.md): the History view + chat/code/tool history are now derived ONLY
# from the rendered terminal screen — the app no longer reads any agent's on-disk transcript. The
# old durable-transcript base dirs + resolver tuning constants (CLAUDE_HOME_DEFAULT / CODEX_HOME_
# DEFAULT / OPENCODE_BASE + TRANSCRIPT_*) were removed with the reader subsystem (transcript.py is
# now /proc + startup-screen helpers only; opencode_transcript.py is deleted).
# Capture fallback accumulator (panes with no resolvable transcript, e.g. shells).
# RAM-only (the read-only self-check forbids the package writing any file); bounded.
SESSION_LOG_MAX_LINES = 5000      # per-key rolling line cap held in memory
SESSION_STORE_KEYS_MAX = 256      # hard backstop on distinct keys tracked (evict least-recent)

# --- Phase 2 write surface (observatory/actions.py only) ---------------------
# (Retired) The old skill tool that shelled out to open a new agent pane lived here.
# Under ptyd the "new terminal" button drives ptyd_client.spawn directly — no
# subprocess — so the path is gone (see test_actions_spawn_uses_ptyd).
