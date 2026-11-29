"""The shallow turn cycle (HA-0.2): call model -> parse action -> execute -> feed result back.

Stops are *healthy* states, not crashes:
  * ``finish``           — the model called the finish tool.
  * ``no_action``        — the model emitted no parseable action (a natural end).
  * ``max_steps``        — the step cap tripped.
  * ``reflect_exhausted``— too many consecutive failed tool results (the reflection bound).
  * ``no_progress``      — K steps with no progress: failed calls, or SUCCESSFUL calls re-emitted
                           verbatim (same tool + args + observation), which move nothing.

Every message appended to the conversation is logged to the transcript as the exact OpenAI dict that
was sent, so the run reconstructs byte-for-byte. One tool per turn (parallel_tool_calls=False); extras
are noted back to the model as a reflection.
"""
from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..gate import Gate
from ..model import caps as caps_mod
from ..model.client import Client, Reply
from ..prompt import build_system_prompt, with_turn_reminder
from ..tools import ToolContext, build_core_registry
from ..tools.parse import Action, parse_actions
from ..tools.registry import Registry
from ..transcript import TranscriptStore
from .reflect import Reflector, corrective_observation, repeat_observation

# A *successful* call is only "a repeat" once it has been re-emitted identically this many times in a
# row (tool + arguments + observation all unchanged). 2 => the 3rd identical call is the first one
# nudged and charged to no_progress; one accidental re-run stays free.
REPEAT_SPIN_AFTER = 2


@dataclass
class Session:
    id: str
    workspace: Path
    store: TranscriptStore
    client: Client
    caps: caps_mod.Caps
    registry: Registry
    gate: Gate
    messages: list[dict] = field(default_factory=list)
    sent_prompts: list[list[dict]] = field(default_factory=list)  # snapshots of each model call
    # (path, unified-diff) per applied edit — a SIDE channel for the TUI to colorize (HA-0.10).
    # Never fed back to the model; the model-facing observation stays terse.
    render_diffs: list[tuple[str, str]] = field(default_factory=list)
    renderer: Any = None  # optional tui.Renderer; the loop streams text/tool-lines/diffs to it


@dataclass
class RunResult:
    stop_reason: str
    steps: int
    finish_message: str | None = None


def new_session(
    workspace: str | Path,
    *,
    session_id: str | None = None,
    sessions_root: str | Path | None = None,
    client: Client | None = None,
    caps: caps_mod.Caps | None = None,
    registry: Registry | None = None,
    gate: Gate | None = None,
    approver: Callable[[str], bool] | None = None,
    auto_approve_exec: bool = False,
    exec_allowlist: list[str] | None = None,
    exec_allowlist_released: list[str] | None = None,
    confine_exec_args: bool = True,
    system_prompt: str | None = None,
    renderer: Any = None,
) -> Session:
    workspace = Path(workspace).resolve()
    session_id = session_id or uuid.uuid4().hex[:12]
    root = Path(sessions_root) if sessions_root else Path(config.SESSIONS_ROOT)
    store = TranscriptStore(root / session_id)
    client = client or Client()
    caps = caps or caps_mod.probe(client.base_url)
    registry = registry or build_core_registry()
    gate = gate or Gate(workspace, approver=approver, auto_approve_exec=auto_approve_exec,
                        exec_allowlist=exec_allowlist,
                        exec_allowlist_released=exec_allowlist_released,
                        confine_exec_args=confine_exec_args)

    sess = Session(
        id=session_id, workspace=workspace, store=store, client=client,
        caps=caps, registry=registry, gate=gate, renderer=renderer,
    )
    sys_text = system_prompt or build_system_prompt(
        registry, workspace=str(workspace), native=caps.native_tools
    )
    _add(sess, {"role": "system", "content": sys_text}, "system")
    return sess


def _ctx(s: Session) -> ToolContext:
    return ToolContext(workspace=s.workspace, gate=s.gate, session=s)


def _add(s: Session, message: dict, ev_type: str, **fields: Any) -> None:
    s.messages.append(message)
    s.store.append(ev_type, message=message, **fields)


def _assistant_message(reply: Reply, action: Action | None) -> dict:
    """The exact assistant dict appended to the conversation (one tool_call max, for validity)."""
    if action is not None and action.source == "json":
        return {
            "role": "assistant",
            "content": reply.text or None,
            "tool_calls": [{
                "id": action.id,
                "type": "function",
                "function": {"name": action.name, "arguments": json.dumps(action.arguments)},
            }],
        }
    return {"role": "assistant", "content": reply.text or ""}


def _tool_result_message(action: Action, observation: str) -> dict:
    if action.source == "json":
        return {"role": "tool", "tool_call_id": action.id, "content": observation}
    # TEXT floor: no tool-call id channel — feed the observation back as a user turn.
    return {"role": "user", "content": f"Observation:\n{observation}"}


def _tool_arg_hint(action: Action) -> str:
    """A short one-line argument hint for the TUI tool log (e.g. the path being edited)."""
    a = action.arguments or {}
    for k in ("path", "file", "cmd", "command", "pattern", "message"):
        v = a.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().splitlines()[0][:80]
    return ""


def _execute(s: Session, action: Action) -> tuple[str, bool]:
    """Run a (validated) action. Returns (observation, failed)."""
    if action.error:
        return action.error, True
    spec = s.registry.get(action.name)
    if spec is None:
        return f"error: unknown tool `{action.name}`", True
    try:
        obs = spec.handler(action.arguments, _ctx(s))
    except Exception as e:  # never let a tool bug crash the loop
        return f"error: {spec.name} raised {type(e).__name__}: {e}", True
    return obs, obs.lstrip().lower().startswith("error")


def _call_signature(action: Action, observation: str) -> tuple:
    """Identity of a successful call for spin detection: tool + arguments + what it returned."""
    try:
        args = json.dumps(action.arguments or {}, sort_keys=True, default=str)
    except (TypeError, ValueError):
        args = repr(action.arguments)
    return (action.name, args, observation)


def run_turn(
    session: Session,
    user_msg: str,
    *,
    max_steps: int = 12,
    max_reflections: int = 3,
    no_progress_limit: int = 4,
) -> RunResult:
    s = session
    _add(s, {"role": "user", "content": user_msg}, "user")
    reflector = Reflector(max_reflections)
    no_progress = 0
    last_ok_sig: tuple | None = None  # signature of the last SUCCESSFUL call
    ok_repeats = 0                    # consecutive re-emissions of that same signature

    for step in range(1, max_steps + 1):
        prompt = copy.deepcopy(s.messages)  # the durable conversation (what the transcript reconstructs)
        s.sent_prompts.append(prompt)
        # Re-pin the format reminder every turn (small models forget the grammar across a long
        # transcript). It's an ephemeral tail on the wire only — never accumulated into s.messages and
        # never logged — so the durable transcript still reconstructs the conversation exactly (HA-0.6).
        wire = with_turn_reminder(prompt)
        tools = s.registry.openai_tools() if s.caps.native_tools else None
        reply = s.client.complete(wire, tools=tools)

        actions = parse_actions(reply, s.registry, native=s.caps.native_tools)
        action = actions[0] if actions else None
        if action is not None and action.source == "json" and not action.id:
            action.id = f"call_{s.store.seq + 1}"  # ensure assistant/tool ids agree

        _add(s, _assistant_message(reply, action), "assistant")
        if s.renderer is not None and reply.text:
            # Show the prose only: each TEXT-route call's exact span (a ```tool fence or the
            # fence-less bare-name block) is cut out — the call shows as its own ▸ line.
            shown = reply.text
            for a in actions:
                if a.source == "text" and a.raw:
                    shown = shown.replace(a.raw, "", 1)
            s.renderer.assistant_text(shown)

        if action is None:
            s.store.append("finish", reason="no_action", text=reply.text)
            return RunResult("no_action", step, reply.text)

        s.store.append(
            "tool_call", name=action.name, arguments=action.arguments,
            source=action.source, tool_call_id=action.id or None,
            extra_actions=action.extra_count or None,
        )

        diff_mark = len(s.render_diffs)  # diffs produced by THIS action start here
        t_tool = time.monotonic()
        observation, failed = _execute(s, action)
        tool_seconds = time.monotonic() - t_tool
        if action.extra_count:
            observation += (
                f"\n\n(note: you emitted {action.extra_count + 1} actions; only the first ran. "
                f"One tool per turn.)"
            )
        # Spin detection on SUCCESS: same tool + same args + same observation carries no new
        # information, yet the failure-based bounds never see it. Compare the RAW observation (before
        # any note is appended) so the signature stays stable across repeats.
        repeat_spin = False
        if failed:
            last_ok_sig, ok_repeats = None, 0
            observation = corrective_observation(action.name, observation)
        else:
            sig = _call_signature(action, observation)
            if sig == last_ok_sig:
                ok_repeats += 1
            else:
                last_ok_sig, ok_repeats = sig, 0
            if ok_repeats >= REPEAT_SPIN_AFTER:
                repeat_spin = True
                observation = repeat_observation(action.name, observation)

        _add(s, _tool_result_message(action, observation), "tool_result",
             name=action.name, ok=not failed, repeat_spin=repeat_spin or None)

        if s.renderer is not None:
            # A successful finish is drawn once, as its "✓ done <message>" line below — not also
            # as a "▸ finish <message> ✓" tool line repeating the same sentence.
            if not (action.name == "finish" and not failed):
                s.renderer.tool_line(action.name, arg=_tool_arg_hint(action), ok=not failed,
                                     seconds=tool_seconds)
            # A gated exec (bash execution refused) renders as a highlighted "bash refused" line
            # so the blocked command is obvious in the pane.
            if failed and action.name == "bash" and "bash execution is refused" in observation:
                s.renderer.bash_refused(_tool_arg_hint(action))
            for _path, unified in s.render_diffs[diff_mark:]:  # colorized inline diff for the edit
                s.renderer.diff(unified)

        if action.name == "finish" and not failed:
            if s.renderer is not None:
                s.renderer.finish(observation)
            s.store.append("finish", reason="finish", finish_message=observation)
            return RunResult("finish", step, observation)

        if failed:
            if not reflector.note_failure():
                s.store.append("error", reason="reflect_exhausted")
                return RunResult("reflect_exhausted", step)
            no_progress += 1
        else:
            reflector.note_success()
            # A repeat is a ✓ that moved nothing — charge it to no_progress so a pure success-spin
            # terminates on the existing bound instead of burning every step.
            no_progress = no_progress + 1 if repeat_spin else 0

        if no_progress >= no_progress_limit:
            s.store.append("error", reason="no_progress")
            return RunResult("no_progress", step)

    s.store.append("error", reason="max_steps")
    return RunResult("max_steps", max_steps)
