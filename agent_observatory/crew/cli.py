"""crewctl — an agent-friendly CLI to start & inspect crews from the shell.

A human gives directions, an agent (Claude/Codex/…) distils them into a goal file, then
runs ONE command — `crewctl start --preset Sx --goal-file crew_goal.md --runtime claude` —
which spawns a fresh autonomous agent per role, creates the crew, and Send-Pairs it. Because
every call goes through the SAME `/api/crew` surface the web page uses, any crew started here
shows up live on `/crew` (and on `/closed` once finished) — wiring is correct by construction.

This module is a thin HTTP client over the running observatory (default
`http://127.0.0.1:${OBSERVATORY_PORT:-8131}`); it owns no crew state and drives no agent —
the server registry does. stdlib argparse + httpx (already in the package venv). Exits
non-zero with a clear message if the server is down or a runtime is a placeholder.

Subcommands:
  presets                 list scenario presets S1–S7 + research R8/R9
  runtimes                list AI runtimes + which are wired vs placeholder (none today)
  start                   spawn agents + create + send-pair a crew

Research crews (R1 pair / R2 swarm): the deliverable is research markdown in a minted
Research_main/ session dir — the GOAL FILE'S FIRST LINE is the topic (it names the folder).
Researchers must span different families:
  crewctl start --preset R1 --goal-file topic.md --role-runtime "RS#1=claude,RS#2=codex"
  crewctl start --preset R9 --goal-file topic.md \
      --role-runtime "RS#1=claude,RS#2=codex,RS#3=opencode,SY=claude"   # N from the RS#n keys
  status [crew_id]        one crew's status + per-role session ids (newest active if no id)
  list                    all crews (active + recent)
  abort <crew_id>         abort a RUNNING crew (cancel loop + teardown worktree)
  close <crew_id>         close a FINISHED crew's agent sessions + reap its worktree
  gc [--yes] [--repo PATH] [--base REF]
                          sweep stale crew worktrees + merged crew/* branches
                          (dry-run by default; --yes applies)
"""

# `gc` operates locally (subprocess over the working dir's git), NOT through the observatory
# HTTP API — the leaks (worktrees on disk + branches in the repo) predate any live server.
# It's the operator's "I haven't closed crews through the dashboard in a while, clean up"
# tool, and a noisy dry-run listing is its primary UX.
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx

# Real (wired) runtimes vs placeholders are derived from config so the CLI and the
# server never disagree about what "claude"/"codex"/"kimi" mean.
from observatory import config


def _base_url() -> str:
    port = os.environ.get("OBSERVATORY_PORT", "8131")
    host = os.environ.get("OBSERVATORY_HOST", "127.0.0.1")
    base = os.environ.get("CREWCTL_BASE", f"http://{host}:{port}")
    return base.rstrip("/")


# Reads + most POSTs are fast. Two are NOT: creating and send-pairing a crew of
# JAILED `local` soldiers spawns bwrap + a netns + a socat bridge per soldier, which
# can run well past 30s for a multi-soldier crew. If the client gives up at 30s,
# `crewctl start` aborts BEFORE the send_pair call and the crew is left created-but-
# unbriefed, stuck at [forming] forever. So the slow spawn-bound calls get a generous
# timeout; everything else keeps the snappy default.
_DEFAULT_TIMEOUT = 30.0
_SPAWN_TIMEOUT = 300.0


def _client(timeout: float = _DEFAULT_TIMEOUT) -> httpx.Client:
    return httpx.Client(base_url=_base_url(), timeout=timeout)


def _die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"crewctl: {msg}", file=sys.stderr)
    raise SystemExit(code)


def _get(path: str) -> dict:
    try:
        with _client() as c:
            r = c.get(path)
    except httpx.HTTPError as exc:
        _die(f"cannot reach observatory at {_base_url()} ({exc}). Is it running? "
             f"(start it with restart_observatory.sh)")
    if r.status_code >= 500:
        _die(f"server error {r.status_code} on GET {path}: {r.text[:200]}")
    return r.json()


def _post(path: str, payload: dict, timeout: float = _DEFAULT_TIMEOUT) -> tuple[int, dict]:
    try:
        with _client(timeout=timeout) as c:
            r = c.post(path, json=payload)
    except httpx.HTTPError as exc:
        _die(f"cannot reach observatory at {_base_url()} ({exc}). Is it running?")
    try:
        return r.status_code, r.json()
    except Exception:  # noqa: BLE001
        return r.status_code, {"ok": False, "error": r.text[:200]}


# ---- goal resolution --------------------------------------------------------
def _resolve_goal(args) -> str:
    """Goal precedence: --goal > --goal-file > default crew_goal.md in cwd."""
    if args.goal:
        return args.goal.strip()
    path = args.goal_file or "crew_goal.md"
    p = Path(path)
    if not p.is_file():
        if args.goal_file:
            _die(f"goal file not found: {p}")
        _die("no goal given: pass --goal \"…\", or --goal-file PATH, or create crew_goal.md "
             "in the current directory")
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        _die(f"goal file is empty: {p}")
    return text


def _parse_role_runtime(spec: str) -> dict:
    """`CO=claude,AU=codex` -> {'CO': 'claude', 'AU': 'codex'}."""
    out: dict = {}
    for pair in (spec or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            _die(f"bad --role-runtime token {pair!r} (expected ROLE=runtime)")
        role, rt = pair.split("=", 1)
        out[role.strip().upper()] = rt.strip().lower()
    return out


def _parse_role_model(spec) -> dict:
    """`RS#1=opus:xhigh,RS#2=gpt-6.1-sol` -> {'RS#1': 'opus:xhigh', 'RS#2': 'gpt-6.1-sol'}.
    Only the shape is checked here; the server checks every model and effort against the
    calibrated registry (crew/runtime_args.py)."""
    out: dict = {}
    for pair in (spec or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        role, sep, model = pair.partition("=")
        if not sep or not role.strip() or not model.strip():
            _die(f"bad --role-model token {pair!r} (expected ROLE=model[:effort])")
        out[role.strip().upper()] = model.strip()
    return out


def _parse_briefings(specs) -> dict:
    """`--briefing CO=plan.md` (repeatable) -> {'CO': {mode:'file', file:'plan.md'}}."""
    out: dict = {}
    for spec in (specs or []):
        if "=" not in spec:
            _die(f"bad --briefing token {spec!r} (expected ROLE=FILE.md)")
        role, fname = spec.split("=", 1)
        out[role.strip().upper()] = {"mode": "file", "file": fname.strip()}
    return out


# ---- subcommands ------------------------------------------------------------
def cmd_presets(args) -> int:
    d = _get("/api/crew/presets")
    presets = d.get("presets", [])
    default = d.get("default", "")
    print(f"{'CODE':5} {'ENGINE':7} {'ROLES':28} LABEL")
    for p in presets:
        roles = "→".join(p.get("order", []))
        star = " *" if p.get("code") == default else ""
        print(f"{p.get('code',''):5} {p.get('engine',''):7} {roles:28} {p.get('label','')}{star}")
    print(f"\n* default preset ({default})")
    return 0


def cmd_runtimes(args) -> int:
    print(f"{'RUNTIME':10} {'STATUS':12} ARGV")
    for name, argv in config.CREW_RUNTIMES.items():
        placeholder = name in config.CREW_RUNTIME_PLACEHOLDERS
        status = "placeholder" if placeholder else "ready"
        print(f"{name:10} {status:12} {' '.join(argv)}")
    print("\nplaceholders are not wired yet — spawning one fails cleanly. default: claude")
    return 0


def _build_create_payload(args, goal: str) -> dict:
    """Build the /api/crew POST body from parsed args — PURE (no I/O), so the parity test can
    assert the web field and `crewctl --box` produce the IDENTICAL body (HA-T-S-E (d))."""
    payload: dict = {
        "preset": args.preset.upper(),
        "goal": goal,
        "runtime": (args.runtime or "claude").lower(),
    }
    role_rt = _parse_role_runtime(args.role_runtime) if args.role_runtime else {}
    if role_rt:
        payload["spawn"] = role_rt
    role_models = _parse_role_model(getattr(args, "role_model", None))
    if role_models:
        payload["models"] = role_models
    if args.repo:
        payload["target_repo"] = args.repo
    # 🪤 LOCAL-ONLY trap pointer: same key the /crew web field sends; the server VALIDATES it
    # (must resolve under the arena) and uses it ONLY for jailed `local` soldiers (HA-S-E).
    if getattr(args, "box", None):
        payload["box"] = args.box
    if args.engine:
        payload["engine"] = args.engine.upper()
    briefings = _parse_briefings(args.briefing)
    if briefings:
        payload["briefings"] = briefings
    return payload


def cmd_start(args) -> int:
    goal = _resolve_goal(args)
    payload = _build_create_payload(args, goal)

    # Generous timeout: spawning jailed `local` soldiers (bwrap+netns+socat per role)
    # can take well over the default 30s. Bailing here would orphan the crew at [forming].
    code, res = _post("/api/crew", payload, timeout=_SPAWN_TIMEOUT)
    if not res.get("ok"):
        _die(f"create failed: {res.get('error', f'HTTP {code}')}")
    crew_id = res.get("crew_id", "")
    print(f"crew {crew_id} created  (preset {payload['preset']}, runtime {payload['runtime']})")
    print(f"  workspace: {res.get('workspace','')}")
    if res.get("branch"):
        print(f"  branch:    {res.get('branch')}")

    # Send-Pair: prepare every fresh pane + brief it, then start the engine loop.
    # Also slow for jailed crews (per-pane prepare + Ink-safe briefing), so same timeout.
    code, sp = _post(f"/api/crew/{crew_id}/send_pair", {}, timeout=_SPAWN_TIMEOUT)
    if not sp.get("ok"):
        _die(f"crew {crew_id} created but send_pair failed: {sp.get('error', f'HTTP {code}')}")
    print(f"  briefed:   {', '.join(sp.get('briefed', [])) or '(none)'}")
    if sp.get("blocked"):
        print(f"  blocked:   {', '.join(sp.get('blocked', []))}  (panes unreachable)")
    print(f"\nwatch it live:  {_base_url()}/crew")
    print(f"  status:       crewctl status {crew_id}")
    print(f"  history when done: {_base_url()}/closed")
    return 0


def cmd_status(args) -> int:
    crew_id = args.crew_id
    if not crew_id:
        d = _get("/api/crew")
        crews = d.get("crews", [])
        active = [c for c in crews if c.get("status") in ("forming", "running", "all_aboard")]
        pool = active or crews
        if not pool:
            _die("no crews found")
        pool.sort(key=lambda c: c.get("crew_id", ""))
        crew_id = pool[-1].get("crew_id")
    d = _get(f"/api/crew/{crew_id}")
    if not d.get("ok"):
        _die(d.get("error", "no such crew"))
    st = d.get("state", {})
    print(f"crew {st.get('crew_id','')}  [{st.get('status','?')}]  preset {st.get('preset','')} "
          f"engine {st.get('engine','')}")
    print(f"  goal:      {st.get('goal','')}")
    print(f"  order:     {'→'.join(st.get('order', []))}")
    print(f"  workspace: {st.get('workspace','')}")
    aboard = d.get("aboard", {})
    if aboard:
        joined = ", ".join(t for t, ok in aboard.items() if ok) or "(none yet)"
        print(f"  aboard:    {joined}")
    if d.get("missing"):
        print(f"  waiting:   {', '.join(d.get('missing', []))}")
    # Session details, so a human/agent knows EXACTLY which sessions this crew owns
    # (same ids shown on the /crew page) — e.g. before closing them.
    roles = st.get("roles", {})
    if roles:
        print("  sessions:")
        for code in st.get("order", []):
            m = roles.get(code, {})
            print(f"    {code:5} {m.get('name','') or '?':8} session {m.get('pane_id','?')}")
    tail = d.get("log_tail", [])
    if tail:
        print("  --- log tail ---")
        for line in tail[-12:]:
            print(f"  {line}")
    return 0


def cmd_list(args) -> int:
    d = _get("/api/crew")
    crews = d.get("crews", [])
    if not crews:
        print("(no crews)")
        return 0
    crews.sort(key=lambda c: c.get("crew_id", ""), reverse=True)
    print(f"{'CREW_ID':18} {'STATUS':10} {'PRESET':7} GOAL")
    for c in crews:
        print(f"{c.get('crew_id',''):18} {c.get('status',''):10} {c.get('preset',''):7} "
              f"{(c.get('goal','') or '')[:50]}")
    return 0


def cmd_abort(args) -> int:
    code, res = _post(f"/api/crew/{args.crew_id}/abort", {})
    if not res.get("ok"):
        _die(res.get("error", f"abort failed (HTTP {code})"))
    print(f"crew {args.crew_id} aborted")
    return 0


def cmd_resume(args) -> int:
    code, res = _post(f"/api/crew/{args.crew_id}/resume", {})
    if not res.get("ok"):
        _die(res.get("error", f"resume failed (HTTP {code})"))
    print(f"crew {args.crew_id} resumed — re-driving from {res.get('from') or 'start'}")
    return 0


def cmd_close(args) -> int:
    code, res = _post(f"/api/crew/{args.crew_id}/close", {})
    if not res.get("ok"):
        _die(res.get("error", f"close failed (HTTP {code})"))
    closed = res.get("closed", [])
    print(f"crew {args.crew_id}: closed {len(closed)} session(s)"
          + (f": {', '.join(closed)}" if closed else ""))
    if res.get("failed"):
        print(f"  could not close: {', '.join(res['failed'])} (already gone?)")
    # New: report the worktree reap so the operator sees where the leak stopper fired.
    wt = res.get("worktree")
    if wt and wt not in (None, "not_a_worktree"):
        if wt == "skipped_dirty":
            print(f"  worktree: SKIPPED (uncommitted changes) — `.crew-worktrees/{args.crew_id}/` "
                  f"still on disk; commit or `crewctl gc --force` later.")
        else:
            branch = res.get("branch")
            msg = {
                "deleted_merged": "removed + its merged branch deleted",
                "kept_unmerged": "removed + its unmerged branch kept",
                "kept": "removed + its branch kept",
                "missing": "not present on disk (already reaped)",
            }.get(branch, "reaped")
            print(f"  worktree: REAPED ({msg}).")
    return 0


def cmd_gc(args) -> int:
    """Reap stale crew worktrees + merged crew/* branches. Dry-run by default — pass --yes
    to actually remove. `--repo` overrides the repo to sweep (default: $AGENT_SPAWN_CWD)."""
    repo = args.repo or os.environ.get("AGENT_SPAWN_CWD") or os.getcwd()
    from . import workspace as _ws   # local import — keep HTTP-mode CLI hot-path lean
    apply = bool(getattr(args, "yes", False))
    res = _ws.gc_crew(_ws._repo_root(repo) or repo, apply=apply, base=args.base or "HEAD")
    if not res.get("ok"):
        _die(res.get("error", "gc failed"))
    removed = res.get("removed_worktrees", [])
    skipped = res.get("skipped_dirty", [])
    removed_br = res.get("removed_branches", [])
    kept_br = res.get("kept_unmerged_branches", [])
    label = "WOULD REMOVE" if not apply else "REMOVED"
    print(f"crew gc ({'apply' if apply else 'dry-run'}) — base={res.get('base','HEAD')} repo={repo}")
    if removed:
        for w in removed:
            mark = " (dir)" if w.get("would_remove") else ""
            print(f"  {label} worktree: {w['path']}  [{w['branch']}]{mark}")
    if skipped:
        for w in skipped:
            print(f"  SKIP worktree:    {w['path']}  [{w.get('branch','')}]  — {w.get('reason','?')}")
    if removed_br or kept_br:
        print(f"  branches: {len(removed_br)} {label.lower()}, {len(kept_br)} kept (unmerged):")
        for b in removed_br:
            print(f"    {label} branch:   {b}")
        for b in kept_br:
            print(f"    KEEP   branch:   {b}  (not merged into {res.get('base','HEAD')})")
    if not (removed or skipped or removed_br or kept_br):
        print("  (nothing to reap — repo is clean.)")
    if not apply:
        print("\n  pass --yes to apply.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="crewctl",
        description="Start & inspect agent_observatory crews from the shell.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("presets", help="list scenario presets S1–S7 + R8/R9").set_defaults(func=cmd_presets)
    sub.add_parser("runtimes", help="list AI runtimes").set_defaults(func=cmd_runtimes)

    s = sub.add_parser("start", help="spawn agents + create + send-pair a crew")
    s.add_argument("--preset", required=True, help="scenario code, e.g. S1, S5, S6, R8, R9 (R1/R2 still resolve)")
    s.add_argument("--goal", help="goal text (highest precedence)")
    s.add_argument("--goal-file", help="path to a goal file (default: crew_goal.md in cwd). "
                                       "Research presets (R8/R9): the FIRST LINE is the topic "
                                       "— it names the Research_main/ session folder.")
    s.add_argument("--runtime", default="claude",
                   help="AI runtime for every role (default: claude)")
    s.add_argument("--role-runtime",
                   help="per-role overrides, e.g. CO=claude,AU=codex — research presets need "
                        "mixed families, e.g. RS#1=claude,RS#2=codex (R2: N from the RS#n keys "
                        "+ exactly one SY)")
    s.add_argument("--role-model",
                   help="per-role model and effort a spawned claude/codex agent STARTS on, "
                        "model[:effort], e.g. RS#1=opus:xhigh,RS#2=gpt-6.1-sol:xhigh. Checked "
                        "against the calibrated registry; never changes your CLI settings.")
    s.add_argument("--repo", help="target git repo (a worktree is made; blank = sandbox)")
    s.add_argument("--box", help="LOCAL-ONLY: filesystem box for local soldiers (default: arena). "
                                 "Must resolve under the arena runs dir or the server refuses it.")
    s.add_argument("--engine", help="force engine A|C|R (default: the preset's) — "
                                     "B is refused: S7, its one preset, now rides engine C")
    s.add_argument("--briefing", action="append", default=[],
                   help="per-role brief file, e.g. CO=plan.md (repeatable)")
    s.set_defaults(func=cmd_start)

    st = sub.add_parser("status", help="one crew's status (newest active if no id)")
    st.add_argument("crew_id", nargs="?", help="crew id (default: newest active)")
    st.set_defaults(func=cmd_status)

    sub.add_parser("list", help="all crews (active + recent)").set_defaults(func=cmd_list)

    ab = sub.add_parser("abort", help="abort a crew (cancel loop + tear down worktree)")
    ab.add_argument("crew_id", help="crew id to abort")
    ab.set_defaults(func=cmd_abort)

    rs = sub.add_parser("resume", help="resume a BLOCKED crew (re-drive from where it stopped)")
    rs.add_argument("crew_id", help="crew id to resume")
    rs.set_defaults(func=cmd_resume)

    cl = sub.add_parser("close", help="close a finished crew's agent sessions (cleanup)")
    cl.add_argument("crew_id", help="crew id whose panes to close")
    cl.set_defaults(func=cmd_close)

    gc = sub.add_parser("gc", help="reap stale crew worktrees + merged crew/* branches "
                                   "(dry-run; --yes applies)")
    gc.add_argument("--yes", action="store_true",
                    help="actually remove — without this, gc only reports what it would do")
    gc.add_argument("--repo", help="repo to sweep (default: $AGENT_SPAWN_CWD, then cwd)")
    gc.add_argument("--base", default="HEAD",
                    help="ref to test 'merged into' against (default: HEAD)")
    gc.set_defaults(func=cmd_gc)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    from common.stdio import utf8_stdio
    utf8_stdio()
    raise SystemExit(main())
