"""`wavefront` / `python -m holo_army.wavefront` — the Holo Army soldier entrypoint.

Modes:
  * **interactive** (default): a banner, then a read-goal/run-turn REPL driven over the PTY (NL in,
    rendered stream out via the TUI). Used by the observatory "+ Local LLM" spawn button.
  * **--headless**: run goals non-interactively. With ``--yes`` (crew mode) exec is auto-approved so
    the soldier never blocks on a human; otherwise gated commands are refused (and reflected).
    A goal may be passed on the command line; absent one, goals are read from stdin (one per line),
    so a spawned pane behaves like an agent pane waiting for work.

The pane LABEL / banner is the MODEL NAME (``WAVEFRONT_MODEL`` / ``--model``), never "wavefront"/"claude"
(operator rule). The harness talks ONLY to the local endpoint (``WAVEFRONT_MODEL_BASE_URL``) — no
Anthropic API/CLI anywhere.
"""
from __future__ import annotations

import os
import sys
import time

from . import commands as custom_commands
from . import config
from .gate.policy import (
    confine_exec_args_from_env,
    exec_allowlist_from_env,
    exec_allowlist_released_from_env,
    release_from_jail_from_env,
)
from .loop.controller import new_session, run_turn
from .model import probe
from .tui import Renderer


def _parse(argv: list[str]) -> tuple[dict, str]:
    """Split argv into flags + a trailing free-text goal. Tiny, dependency-free."""
    opts = {"headless": False, "yes": False, "model": None, "cwd": None}
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--headless":
            opts["headless"] = True
        elif a in ("--yes", "-y"):
            opts["yes"] = True
        elif a == "--model" and i + 1 < len(argv):
            opts["model"] = argv[i + 1]; i += 1
        elif a == "--cwd" and i + 1 < len(argv):
            opts["cwd"] = argv[i + 1]; i += 1
        elif a == "--":
            rest.extend(argv[i + 1:]); break
        else:
            rest.append(a)
        i += 1
    return opts, " ".join(rest).strip()


def _model_label(opts: dict, caps) -> str:
    """The display/label name: --model > WAVEFRONT_MODEL env > the resolved server model > 'wavefront'."""
    return (opts.get("model") or os.environ.get("WAVEFRONT_MODEL")
            or (caps.model or "").strip() or "wavefront")


def _run_goal(sess, goal: str) -> int:
    t0 = time.monotonic()
    result = run_turn(sess, goal)
    renderer = getattr(sess, "renderer", None)
    if renderer is not None and result is not None:
        renderer.turn_end(result.stop_reason, result.steps, time.monotonic() - t0)
    return 0  # any healthy stop (finish / no-action / a bounded limit) is a successful turn


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    opts, goal = _parse(argv)
    workspace = opts.get("cwd") or os.getcwd()

    caps = probe(config.MODEL_BASE_URL)
    if not caps.model and config.MODEL_WAIT_S > 0:
        # The endpoint can lag the process at startup (a crew spawns the soldier and its model
        # bridge together), and probe() is single-shot — so a momentary not-ready endpoint would
        # otherwise kill the soldier on launch with "no model resolved". Retry briefly first.
        import time as _t
        deadline = _t.monotonic() + config.MODEL_WAIT_S
        while not caps.model and _t.monotonic() < deadline:
            _t.sleep(0.5)
            caps = probe(config.MODEL_BASE_URL)
    label = _model_label(opts, caps)
    renderer = Renderer(label)
    renderer.banner(endpoint=config.MODEL_BASE_URL, family=caps.family,
                    native_tools=caps.native_tools, workspace=workspace)

    if not caps.model:
        print("  ! no model resolved — is the local server up on the configured endpoint?",
              file=sys.stderr)
        return 1

    # Exec release: EITHER the soldier's own --yes flag (crew mode) OR the observatory's Settings
    # checkbox (WAVEFRONT_RELEASE_JAIL="1", release-jail card) auto-approves bash — the operator flag
    # never narrows what --yes already granted, it only adds another way to grant it.
    auto_yes = bool(opts.get("yes")) or release_from_jail_from_env()

    # Operator-defined custom commands (item 12), delivered as the WAVEFRONT_CUSTOM_COMMANDS JSON env
    # var by the observatory Settings page. Empty/absent == today's behavior exactly. Surfaced in
    # /help and invocable as /<name> at the REPL below.
    custom = custom_commands.from_env()

    # Operator exec allowlist (release-jail card): commands the soldier's own bash tool may run
    # WITHOUT approval while still jailed, delivered as WAVEFRONT_EXEC_ALLOWLIST. Empty/absent ==
    # today's behavior (everything gated); the Gate consults it before the approval fallback.
    exec_allowlist = exec_allowlist_from_env()

    # Two-allowlists card: the OUT-OF-JAIL ceiling + argument containment. A released soldier with a
    # non-empty released list may auto-run ONLY matching commands (anything else falls back to the
    # approval gate); an empty list keeps today's blanket release exactly. Containment defaults ON
    # even when the env var is absent, so a hand-run soldier is contained too.
    exec_allowlist_released = exec_allowlist_released_from_env()
    confine_exec_args = confine_exec_args_from_env()

    # ONE persistent session per pane — goals accumulate into a continuing conversation (the soldier
    # is a long-lived agent in its pane), so the transcript stays coherent across turns.
    sess = new_session(workspace, caps=caps, renderer=renderer, auto_approve_exec=auto_yes,
                       exec_allowlist=exec_allowlist,
                       exec_allowlist_released=exec_allowlist_released,
                       confine_exec_args=confine_exec_args)

    # Headless with an inline goal: run it once and exit.
    if opts["headless"] and goal:
        return _run_goal(sess, goal)

    # Otherwise read goals (one per line) until EOF — interactive REPL or headless stdin feed.
    # Interactive panes get the affordance layer (POLISH_PLAN P1): a one-time empty-state hint
    # under the banner, then the branded GOLD ``◆ <model> ›`` prompt before each read and after each
    # turn, so a human can see the pane is waiting for a goal (not a bare cursor). The headless stdin
    # feed (crew/programmatic) stays quiet.
    interactive = not opts["headless"]
    if interactive:
        renderer.empty_state_hint()
        renderer.prompt()
    try:
        for line in sys.stdin:
            line = line.strip()
            if line in ("/quit", "/exit"):
                break
            if line == "/help":
                if interactive:
                    renderer.help(custom)
                    renderer.prompt()
                continue
            # Operator custom command: /<name> runs the configured line verbatim in the workspace
            # (pre-approved — the operator set it in Settings and typed it here). Surfaced only when
            # a matching command was delivered; otherwise the line falls through as a normal goal.
            if line.startswith("/") and len(line) > 1:
                cmd = custom_commands.find(custom, line[1:])
                if cmd is not None:
                    output = custom_commands.run(cmd, workspace)
                    if interactive:
                        renderer.command_output(cmd.name, output)
                        renderer.prompt()
                    continue
            if not line:
                if interactive:
                    renderer.prompt()
                continue
            _run_goal(sess, line)
            if interactive:
                renderer.prompt()
    except (EOFError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
