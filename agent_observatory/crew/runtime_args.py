"""Pane-local START flags for a crew agent: the model and effort it starts on, and codex's update
check off. Plain functions over plain data — no I/O; the registry is handed in.

WHY A START FLAG, NOT A TYPED ``/model`` (crew 2026-11-18_0001). Crews had no way to say "this
researcher runs Opus at xhigh". The operator typed ``/model opus`` into the claude pane — and
claude 2.1.322 answered "Set model to Opus 5.5 and saved as your default for new sessions": the
operator's own ``~/.claude/settings.json`` changed under every claude session on the machine. A
flag given at START changes that one process and nothing else. Live 2026-11-18, both files
byte-identical afterwards:

    claude --model sonnet --settings '{"effortLevel":"low"}'   -> "Sonnet 5.5 with low effort"
    codex -m gpt-6.1-sol -c model_reasoning_effort=high          -> "GPT-6.1-Sol high"

WHY CODEX'S UPDATE CHECK. ``actions.spawn_crew_agent`` expects the operator's
``~/.codex/config.toml`` to keep ``check_for_update_on_startup = false`` for every role pane, but
nothing writes that line and a fresh install does not have it. codex 0.169.0 then draws its
"Update available" menu ~11 s after boot — AFTER its input box, over an agent the crew already
called ready (its row 1 runs an install script). A crew pane now passes the setting itself, for
its own process only. The train is untouched: its role panes keep the documented config, and its
pre-flight still opens the one pane that is meant to see the menu.
"""
from __future__ import annotations

import json
from typing import Optional

#: codex, every crew pane: no update menu at boot (see the module docstring).
CODEX_CREW_ARGS = ("-c", "check_for_update_on_startup=false")

#: The runtimes a crew can START on a chosen model and effort (the flags above are proven live for
#: these two only). Any other runtime with a model choice is refused at create, never ignored.
MODEL_RUNTIMES = ("claude", "codex")

#: Values that mean "the CLI's own default" — the same 'auto' the /train selectors offer.
_AUTO = ("", "auto", "default")

#: claude's registry lists ``ultracode`` among its efforts, but it is a separate Tab toggle in the
#: CLI (see train/agent_config.json `observed`), not an ``effortLevel`` a start flag can set.
_NOT_A_START_EFFORT = {"claude": ("ultracode",)}


def model_args(runtime: str, model: Optional[str], effort: Optional[str]) -> list:
    """The start flags that put ``runtime`` on ``model`` at ``effort`` (``[]`` for neither)."""
    rt = str(runtime or "").strip().lower()
    args: list = []
    if rt == "claude":
        if model:
            args += ["--model", model]
        if effort:
            # --settings applies to this process only; nothing is written to settings.json
            args += ["--settings", json.dumps({"effortLevel": effort})]
    elif rt == "codex":
        if model:
            args += ["-m", model]
        if effort:
            args += ["-c", f"model_reasoning_effort={effort}"]
    return args


def spawn_args(runtime: str, plan: Optional[dict]) -> list:
    """Every pane-local flag a crew role's pane starts with — ``extra_args`` for
    ``actions.spawn_crew_agent``. ``[]`` for a claude role with no model choice, so that spawn
    stays byte-identical to before."""
    rt = str(runtime or "").strip().lower()
    plan = plan or {}
    args = list(CODEX_CREW_ARGS) if rt == "codex" else []
    return args + model_args(rt, plan.get("model"), plan.get("effort"))


def parse_spec(spec) -> tuple:
    """``"opus:xhigh"`` / ``"opus"`` / ``":xhigh"`` / ``{"model": …, "effort": …}`` ->
    ``(model, effort)``, each ``None`` when it is the CLI's default. Raises ValueError on
    anything else."""
    if isinstance(spec, dict):
        model, effort = spec.get("model"), spec.get("effort")
    elif isinstance(spec, str):
        if spec.count(":") > 1:
            raise ValueError(f"bad model spec {spec!r} (use model[:effort])")
        model, _, effort = spec.partition(":")
    else:
        raise ValueError(f"bad model spec {spec!r} (use model[:effort])")
    for v in (model, effort):
        if v is not None and not isinstance(v, str):
            raise ValueError(f"bad model spec {spec!r} (use model[:effort])")
    model = (model or "").strip()
    effort = (effort or "").strip().lower()
    return (None if model.lower() in _AUTO else model,
            None if effort in _AUTO else effort)


def validate(models: Optional[dict], spawn_map: dict, registry: dict) -> tuple:
    """Check a create's ``models`` ({ROLE: spec}) against each role's runtime and the CALIBRATED
    registry (``train/agent_config.json`` — never a hand-kept list). Returns
    ``({ROLE: {"model": m, "effort": e}}, "")`` or ``({}, error)``.

    A base code (``RS``) covers its numbered roles (``RS#1``, ``RS#2``), like ``spawn``. Every
    problem is refused BEFORE anything spawns: an unknown role, a runtime that cannot start on a
    chosen model, a model or effort the CLI does not offer, a registry that cannot say."""
    if not models:
        return {}, ""
    if not isinstance(models, dict):
        return {}, "models must be {ROLE: 'model[:effort]'}"
    agents = (registry or {}).get("agents") or {}
    raw: dict = {}
    for k, v in models.items():
        try:
            raw[str(k).strip().upper()] = parse_spec(v)
        except ValueError as exc:
            return {}, str(exc)
    bases = {c.split("#", 1)[0] for c in spawn_map}
    unknown = [k for k in raw if k not in spawn_map and k not in bases]
    if unknown:
        return {}, (f"models names role(s) this crew does not have: {', '.join(sorted(unknown))} "
                    f"(roles: {', '.join(spawn_map)})")
    out: dict = {}
    for code, rt in spawn_map.items():
        spec = raw.get(code) or raw.get(code.split("#", 1)[0])
        if not spec or spec == (None, None):
            continue
        model, effort = spec
        if rt not in MODEL_RUNTIMES:
            return {}, (f"role {code} runs {rt}, which a crew cannot start on a chosen model yet "
                        f"(only {', '.join(MODEL_RUNTIMES)})")
        entry = agents.get(rt) if isinstance(agents.get(rt), dict) else None
        if entry is None:
            return {}, (f"no calibrated model list for {rt} in train/agent_config.json — run "
                        f"CALIBRATE on /train, then try again")
        offered = [str(m) for m in entry.get("models") or []]
        if model and model not in offered:
            return {}, (f"{rt} has no model {model!r} (calibrated: "
                        f"{', '.join(offered) or 'none'})")
        if effort:
            by_model = entry.get("efforts_by_model") or {}
            efforts = by_model.get(model) if model and model in by_model else entry.get("efforts")
            efforts = [str(e) for e in efforts or []
                       if str(e) not in _NOT_A_START_EFFORT.get(rt, ())]
            if effort not in efforts:
                return {}, (f"{rt}{' ' + model if model else ''} has no effort {effort!r} "
                            f"(offered: {', '.join(efforts) or 'none'})")
        out[code] = {"model": model, "effort": effort}
    return out, ""
