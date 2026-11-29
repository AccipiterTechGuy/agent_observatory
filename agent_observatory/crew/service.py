"""service.py — CrewRegistry (create/send_pair/abort/shutdown) + per-crew CrewRunner.

The only module app.py route handlers import. Owns crew lifecycle: build state from a
preset + pane assignments, prepare the workspace, write the manifest, brief every pane on
Send-Pair, and run the engine as a per-crew asyncio task. Drives agents only through
crew.drive (-> observatory.actions). Registry tasks are cancelled on app shutdown via
shutdown().

# CREW-PAGE CODE (pre-train) — this whole module is pre-existing /crew pane-touching code,
# marked (not modified) for the TRAIN-MODULE vs CREW-PAGE CODE collision map — see
# docs/archive/CREW_TRAIN_PLAN.md "CODE MARKING convention". The train's engine (conveyor_engine/)
# is a SEPARATE package with its own pane-touching surface (panes.py) — it never imports
# this module.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import os
import signal
import threading
from pathlib import Path
from typing import Optional

import time as _time

from common import popup_log
from observatory import actions, config, holo_terminal
from operator_settings import store as operator_settings
from . import arena, drive, inject, manifest, presets, roles, sensing, workspace
from . import research_workspace, runtime_args
from .engine_a import EngineA
from .models import (CrewState, CrewMember, role_token, ROLE_TITLES, RESEARCH_MODES,
                     clean_research_mode, FORMING, RUNNING, BLOCKED, DONE, ABORTED)

log = logging.getLogger("crew.service")


def bind_crew_pane(crew_id: str, member, tok: str) -> None:
    """Tell the pop-up log (``common.popup_log``, card 2026-11-28) who drives a crew pane: the
    Crew Deck, this crew, this role — with one short line in the crew's log per event."""
    pane = getattr(member, "pane_id", "") or ""
    if not pane or not crew_id:
        return
    try:
        popup_log.bind(pane, system="crew", run_id=crew_id, role=tok,
                       cli=getattr(member, "runtime", "") or "",
                       run_log=lambda text: manifest.append_log(crew_id, "crew-engine", "system",
                                                                text))
    except Exception:  # noqa: BLE001 — a log binding is never worth a failed brief
        pass


def _ancestor_pids() -> set:
    """The set of this process's ancestor pids (self + parents up to init), via the platform
    process sensor (/proc on Linux, psutil on macOS/Windows).

    Used to identify the operator's controlling terminal: if a ptyd agent pane's process
    is one of our ancestors, the dashboard server was launched from inside it, so it is the
    human's own session and must not be offered as a crew agent. Returns just {self} if
    the process table is unreadable (e.g. server detached under systemd — then nothing is
    excluded)."""
    import os

    from observatory.platform import make_process_sensor
    sensor = make_process_sensor()
    pids = set()
    pid = os.getpid()
    for _ in range(64):  # bounded walk
        if pid <= 0 or pid in pids:
            break
        pids.add(pid)
        ppid = sensor.ppid(pid)
        if ppid is None:
            break
        pid = ppid
    return pids


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _today() -> str:
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d")


def _disambiguate_order(order) -> list:
    """Suffix repeated role codes -> RS#1, RS#2 (the researchers of R1 AND R2). Unchanged if unique."""
    counts: dict = {}
    for c in order:
        counts[c] = counts.get(c, 0) + 1
    seen: dict = {}
    out = []
    for c in order:
        if counts[c] > 1:
            seen[c] = seen.get(c, 0) + 1
            out.append(f"{c}#{seen[c]}")
        else:
            out.append(c)
    return out


def _dynamic_research_order(keys) -> tuple:
    """R2 (dynamic_roles): derive [RS#1..RS#n, SY] from the provided role keys (the UI's
    assignments dict / the CLI's spawn map). Requires contiguous RS#1..RS#n (n>=2) plus
    exactly one SY. Returns (order, "") or ([], error)."""
    ks = {str(k).upper() for k in (keys or {})}
    rs_nums = []
    sy = []
    for k in ks:
        base = k.split("#", 1)[0]
        if base == "RS" and "#" in k and k.split("#", 1)[1].isdigit():
            rs_nums.append(int(k.split("#", 1)[1]))
        elif base == "SY":
            sy.append(k)
        else:
            return [], f"R2 accepts only RS#n + SY roles, got {k!r}"
    if sy != ["SY"]:
        return [], f"R2 needs exactly one SY (got {sorted(sy) or 'none'})"
    rs_nums.sort()
    if len(rs_nums) < 2 or rs_nums != list(range(1, len(rs_nums) + 1)):
        return [], f"R2 needs contiguous researcher slots RS#1..RS#n (n>=2), got {rs_nums}"
    return [f"RS#{i}" for i in rs_nums] + ["SY"], ""


def _validate_research_kinds(pr, order, kinds: dict) -> str:
    """Research family rules (R1 spec §2 / R2 spec §2). Every member must run a runtime
    from RESEARCH_RUNTIMES; researchers must span the required family diversity — static
    research presets (R8): ALL researchers distinct; dynamic (R9): >=2 distinct families
    (the SY is exempt from the count). Returns "" or the refusal reason."""
    for c in order:
        k = kinds.get(c, "")
        if k not in config.RESEARCH_RUNTIMES:
            allowed = "/".join(sorted(config.RESEARCH_RUNTIMES))
            return f"research role {c} needs an AI runtime ({allowed}), got {k or 'unknown'!r}"
    rs = [c for c in order if c.split("#", 1)[0] == "RS"]
    fams = {kinds[c] for c in rs}
    if not pr.dynamic_roles and len(fams) != len(rs):
        return (f"{pr.code} needs a DIFFERENT family per researcher "
                f"(got {', '.join(sorted(fams))})")
    if pr.dynamic_roles and len(fams) < 2:
        return (f"{pr.code} needs researchers from >=2 distinct families "
                f"(got {', '.join(sorted(fams))})")
    return ""


class CrewRunner:
    def __init__(self, state: CrewState, *, is_ai: dict, ws_plan=None, ensure=None) -> None:
        self.state = state
        self.is_ai = is_ai
        self.ws_plan = ws_plan
        self.task: Optional[asyncio.Task] = None
        self.engine: Optional[EngineA] = None
        # `ensure(code)` — open a role's pane and deliver its bootstrap the first time its turn
        # comes. Engine A drives its panes' whole lifecycle through it; engine R (research)
        # runs every member from the first beat, so it is handed panes that already exist.
        self.ensure = ensure

    @property
    def lazy(self) -> bool:
        """Does this crew spawn its OWN panes, one per turn? (vs. panes handed to it already open)"""
        return bool(self.state.spawn_plan)

    async def run(self) -> None:
        if self.state.engine == "R":
            from .engine_r import EngineR
            self.engine = EngineR(self.state, is_ai=self.is_ai)
        elif self.state.engine == "C":
            from .engine_c import EngineC
            self.engine = EngineC(self.state, is_ai=self.is_ai, ensure=self.ensure)
        else:
            self.engine = EngineA(self.state, is_ai=self.is_ai, ensure=self.ensure)
        try:
            await self.engine.run()
        except asyncio.CancelledError:
            # shutdown — do NOT emit any final keystroke
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("crew %s runner crashed: %s", self.state.crew_id, exc)
            self.state.status = BLOCKED
            try:
                # PERSIST it. Blocking only in memory left crew.md saying "running" for a crew
                # whose engine had crashed: the board read it as alive forever, and `crewctl
                # resume` — which gates on the DISK status — refused it ("crew is 'running', not
                # blocked"). The same one-crew-two-states split as the cached-runner resume bug,
                # in the other direction.
                with manifest.with_lock(self.state.crew_id):
                    manifest.write_crew_md(self.state)
            except Exception:
                pass
            try:
                manifest.append_log(self.state.crew_id, "crew-engine", "system",
                                    f"runner error: {exc}")
            except Exception:
                pass


class CrewRegistry:
    def __init__(self) -> None:
        self.crews: dict[str, CrewRunner] = {}
        self.claimed_panes: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self._claim_lock = threading.Lock()   # guards claimed_panes test-and-set
        self._roster_sensor = sensing.CrewSensor()   # live pane state for the roster avatars
        self._net_bridges: dict[str, list] = {}   # crew_id -> host-side :model bridge procs (§F)

    def _kill_net_bridges(self, crew_id: str) -> None:
        """Terminate the host-side model-bridge socat(s) for a crew (idempotent).

        First the in-process Popen handles we hold; THEN a restart-proof sweep by the on-disk
        socket path. A server restart drops `self._net_bridges`, orphaning bridges the previous
        process started — so closing a crew after a restart would otherwise leak its socat
        forever. The path-based fallback reaps those too.
        """
        for proc in self._net_bridges.pop(crew_id, []):
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        self._reap_bridges_by_path(crew_id)

    @staticmethod
    def _reap_bridges_by_path(crew_id: str) -> None:
        """Restart-proof bridge cleanup: SIGTERM any host `socat` whose cmdline references THIS
        crew's bridge-socket dir (CREW_RUNS_DIR/<crew_id>/net). The match is doubly specific —
        process NAME must be exactly `socat` AND the cmdline must contain this crew's net path —
        so it can never hit another crew's bridge, nor an unrelated process: a sandboxed desktop
        app (e.g. a flatpak) runs under `bwrap`, not `socat`, and never references this path.
        Linux-only (/proc); a no-op elsewhere."""
        needle = str(Path(config.CREW_RUNS_DIR) / str(crew_id) / "net")
        me = os.getpid()
        try:
            entries = [e for e in os.listdir("/proc") if e.isdigit()]
        except OSError:
            return
        for entry in entries:
            pid = int(entry)
            if pid == me:
                continue
            try:
                if Path(f"/proc/{pid}/comm").read_text().strip() != "socat":
                    continue
                cmdline = (Path(f"/proc/{pid}/cmdline").read_bytes()
                           .replace(b"\x00", b" ").decode("utf-8", "replace"))
            except OSError:
                continue  # process vanished or unreadable — skip
            if needle in cmdline:
                try:
                    os.kill(pid, signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    pass

    # ---- helpers ------------------------------------------------------------
    def lock_for(self, crew_id: str) -> asyncio.Lock:
        lk = self._locks.get(crew_id)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[crew_id] = lk
        return lk

    def _new_crew_id(self) -> str:
        """Next free ``<today>_NNNN``: one past the highest suffix on disk (any dir, with or
        without crew.md yet) — a count of crews would re-mint an id after a deleted or
        half-created dir — and never one an overlapping create already reserved."""
        today = _today()
        reserved = self.__dict__.setdefault("_reserved_ids", set())
        taken = set(reserved)
        try:
            taken.update(p.name for p in manifest._root().iterdir() if p.name.startswith(today))
        except OSError:
            pass
        taken.update(c for c in manifest.list_crews() if c.startswith(today))
        n = 0
        for name in taken:
            tail = name[len(today) + 1:]
            if name[len(today):len(today) + 1] == "_" and tail.isdigit():
                n = max(n, int(tail))
        crew_id = f"{today}_{n + 1:04d}"
        while crew_id in taken:
            n += 1
            crew_id = f"{today}_{n + 1:04d}"
        reserved.add(crew_id)
        return crew_id

    def roster(self) -> list:
        """Live robots available to assign (read-only). One per ptyd session.

        EXCLUDES the operator's own controlling terminal: the pane whose agent process is
        an ancestor of this observatory server process (so a crew can never hijack the
        session the operator is driving the dashboard from)."""
        out = []
        try:
            panes = holo_terminal.list_panes_rich()
        except Exception:  # noqa: BLE001
            panes = []
        claimed = self.claimed_panes
        self_pids = _ancestor_pids()
        recorded = self._operator_panes()   # panes that have ever driven the dashboard
        new_ops = set()
        for p in panes:
            pid = p.get("pane_id")
            if not pid:
                continue
            try:
                proc_pid = holo_terminal.pane_pid(pid)   # read-only (ptyd get_session)
            except Exception:  # noqa: BLE001
                proc_pid = None
            is_op = proc_pid is not None and proc_pid in self_pids
            if is_op:
                new_ops.add(pid)   # remember it, so a restart from another session still excludes it
            if is_op or pid in recorded:
                continue  # the operator's own controlling session — never assignable
            try:
                state = self._roster_sensor.pane_state(pid, _time.time())
            except Exception:  # noqa: BLE001
                state = "IDLE"
            out.append({
                "pane_id": pid,
                "command": p.get("command"),
                "agent_kind": p.get("agent_kind"),
                "cwd": p.get("cwd"),
                "alive": p.get("alive", True),
                "is_ai": inject.is_ai_pane(p.get("agent_kind"), None),
                "claimed": pid in claimed,
                "state": state,
            })
        if new_ops - recorded:
            self._record_operator_panes(new_ops)
        return out

    def _op_file(self) -> Path:
        return Path(config.CREW_RUNS_DIR) / ".operator_panes"

    def _operator_panes(self) -> set:
        try:
            return set(json.loads(self._op_file().read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            return set()

    def _record_operator_panes(self, panes) -> None:
        try:
            f = self._op_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(sorted(self._operator_panes() | set(panes))), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _agent_kind_for(self, pane_id: str) -> Optional[str]:
        for p in self.roster():
            if p["pane_id"] == pane_id:
                return p.get("agent_kind")
        return None

    # ---- custom briefings ---------------------------------------------------
    def _resolve_briefing(self, spec) -> str:
        """Resolve a per-role briefing spec {mode,text,file} -> markdown ("" = default)."""
        if not spec or not isinstance(spec, dict):
            return ""
        mode = str(spec.get("mode", "default")).lower()
        if mode == "paste":
            return str(spec.get("text", "") or "")
        if mode == "file":
            return self._read_briefing_file(spec.get("file", ""))
        return ""

    def _read_briefing_file(self, name_or_path) -> str:
        """Read a *.md from CREW_BRIEFINGS_DIR, path-contained. '' on any problem."""
        root = Path(config.CREW_BRIEFINGS_DIR).resolve()
        try:
            raw = str(name_or_path or "")
            p = (Path(raw) if raw.startswith("/") else (root / raw)).resolve()
            p.relative_to(root)  # containment — refuse anything outside the root
            if p.suffix == ".md" and p.is_file():
                return p.read_text(encoding="utf-8")
        except (ValueError, OSError):
            pass
        return ""

    def briefing_files(self) -> list:
        """List *.md under CREW_BRIEFINGS_DIR as [{name, path}] for the UI picker."""
        root = Path(config.CREW_BRIEFINGS_DIR)
        out = []
        try:
            for p in sorted(root.rglob("*.md")):
                if p.is_file():
                    out.append({"name": str(p.relative_to(root)), "path": str(p)})
        except OSError:
            pass
        return out

    # ---- create -------------------------------------------------------------
    def _resolve_spawn_map(self, order, spawn, runtime) -> dict:
        """Normalize a spawn request into {role_code: runtime} over the disambiguated
        order. `spawn` is a per-role {ROLE: runtime} dict; `runtime` is the default for
        any role not named. A base code (CO) covers its duplicates (CO#1/CO#2)."""
        raw = {str(k).upper(): str(v).strip().lower() for k, v in (spawn or {}).items()}
        default_rt = str(runtime or "claude").strip().lower()
        out = {}
        for c in order:
            base = c.split("#", 1)[0]
            out[c] = raw.get(c) or raw.get(base) or default_rt
        return out

    # ---- spawning ONE role (shared by eager create + lazy turn-time spawn) ---
    def _role_plan(self, crew_id: str, code: str, runtime: str, ws_plan, *,
                   box, research: bool) -> dict:
        """How to spawn ONE role's pane — everything the spawn needs, and nothing live.

        Plain data (it is persisted in crew.md), so a role whose turn has not come yet can still
        be spawned by a runner rebuilt after a restart.
        """
        # LOCAL-ONLY: only a sandbox:True runtime gets jailed in a VALIDATED arena box. The box is
        # resolved and validated HERE, at create — not at the spawn it will be used for. Deferring
        # it would let a crew form around an out-of-arena or symlinked box and only refuse it an
        # hour later, when that role's turn came (prepare_box refuses both, §3.3). It raises, so
        # create() fails clean and nothing is spawned. For claude/codex the box is inert — they
        # take the unchanged worktree path.
        if config.CREW_RUNTIME_POLICY.get(runtime, {}).get("sandbox"):
            resolved = arena.prepare_box(crew_id, box)
            return {"runtime": runtime, "sandbox": True, "box": str(resolved),
                    "cwd": ws_plan.path}
        cwd = ws_plan.path
        if research:
            # researcher panes start INSIDE their own slot folder; the SY (no folders entry)
            # starts at the session root. Comfort, not correctness — briefings use absolute
            # paths throughout.
            folder = getattr(ws_plan, "folders", {}).get(code)
            if folder:
                cwd = str(Path(ws_plan.path) / folder)
        return {"runtime": runtime, "sandbox": False, "cwd": cwd}

    def _spawn_role(self, crew_id: str, code: str, plan: dict, *,
                    bridges: Optional[list] = None) -> dict:
        """Spawn ONE role's agent pane from its plan. Returns {ok, pane_id} | {ok: False, error}.

        The single spawn surface: create() calls it in a loop for an eager crew, and the engines
        call it (through `ensure_role`) when a lazily-spawned role's turn comes — so the two paths
        cannot drift apart. `bridges` collects any host-side :model bridge this spawn starts, so
        the caller can kill it if the crew never forms.
        """
        rt = str(plan.get("runtime") or "")
        if not plan.get("sandbox"):
            # a crew pane is machine-driven: its input box must be one the pop-up guard can call
            # ready (claude: no prompt suggestions in it; see config.AUTOMATED_PANE_ENV)
            kw: dict = {}
            extra = config.automated_pane_env(rt)
            if extra:
                kw["extra_env"] = extra
            # pane-local start flags: the role's chosen model/effort, and codex's update check off
            # (crew/runtime_args.py — a start flag changes this process only, never the
            # operator's settings files)
            args = runtime_args.spawn_args(rt, plan)
            if args:
                kw["extra_args"] = args
            return actions.spawn_crew_agent(rt, plan.get("cwd") or "", **kw)
        # The box was resolved + validated at create (_role_plan). Re-running prepare_box on that
        # resolved path re-checks containment at the moment of the bind — cheap, and it means a box
        # that was swapped for a symlink between create and this spawn is still refused.
        resolved_box = arena.prepare_box(crew_id, plan.get("box") or None)
        transcripts = arena.prepare_transcripts(crew_id)
        # Net isolation (§F): own netns (R2 closed, no egress) + a host-side bridge re-exposing
        # ONLY :8090. If socat is missing we still jail with NO net (secure, but the soldier can't
        # reach the model) and warn loudly.
        model_sock = None
        if arena.net_tool_available():
            # PER-SOLDIER socket (slot=role code): each jailed soldier gets its own
            # net/<c>/model.sock + dedicated host bridge. A shared per-crew socket let the 2nd
            # spawn unlink the 1st's bridge, crashing one soldier's model access (the auditor
            # died this way).
            model_sock, bridge = arena.prepare_jail_net(crew_id, slot=code)
            if bridges is not None:
                bridges.append(bridge)
            else:
                self._net_bridges.setdefault(crew_id, []).append(bridge)
        else:
            log.warning("crew %s: socat absent — jailing %s with NO model net "
                        "(R2 stays closed; soldier cannot reach :8090)", crew_id, rt)
        # Bind the crew's coordination dir into the jail at /workspace/.crew so the jailed soldier
        # can run `/workspace/.crew/bin/<role>` + read its briefing in /workspace/.crew/state (the
        # bin scripts are generated jail-addressed). Without this the jail seals the soldier off
        # from the crew protocol entirely.
        _crew_dir = manifest.crew_dir(crew_id)
        return actions.spawn_crew_agent(
            rt, plan.get("cwd") or "", box=str(resolved_box), crew_id=crew_id,
            transcripts_dir=str(transcripts),
            crew_bin_dir=str(_crew_dir / "bin"),
            crew_state_dir=str(_crew_dir),
            model_sock=model_sock,
            # per-soldier systemd scope: a crew-wide name made the 2nd soldier collide on the
            # 1st's --unit and die before wavefront started.
            slot=code)

    def create(self, *, preset: str, goal: str, assignments: Optional[dict] = None,
               engine: Optional[str] = None, target_repo: Optional[str] = None,
               base_ref: str = "HEAD", briefings: Optional[dict] = None,
               spawn: Optional[dict] = None, runtime: Optional[str] = None,
               box: Optional[str] = None, research_mode: Optional[str] = None,
               models: Optional[dict] = None) -> dict:
        """Build a crew. Two pane-sourcing modes:

        - **assignments** (web UI): {ROLE: pane_id} — claim already-open panes.
        - **spawn / runtime** (CLI/skill): spawn a FRESH autonomous agent per role into
          the crew workspace, then proceed identically. `spawn={ROLE: runtime}` overrides
          per role; `runtime` (default "claude") fills the rest.

        `models` ({ROLE: "model[:effort]"}, spawn mode only, claude/codex roles) starts a role's
        agent on that model and effort — by START FLAG, so the operator's own CLI settings are
        never touched (crew/runtime_args.py). Checked against the calibrated registry before
        anything spawns; carried in the role's spawn plan, so a lazily spawned or respawned role
        gets it too.

        `research_mode` (auto|repo|fresh) is recorded on the crew: which of the researcher's two
        prompt boxes it will be served. Unspecified = "auto"; an unknown value is REFUSED here
        (never quietly downgraded to auto — the operator picked something we don't have).
        """
        operator_settings.apply_to_config(config)
        pr = presets.get(preset)
        if pr is None:
            return {"ok": False, "error": f"unknown preset {preset!r}"}
        mode = clean_research_mode(research_mode)
        if mode is None:
            return {"ok": False, "error": f"unknown research_mode {research_mode!r} "
                                          f"(use {'|'.join(RESEARCH_MODES)})"}
        research = (pr.topology == "research")
        # Disambiguate repeated role codes (-> RS#1/RS#2 …). Every CREW preset (S1-S6) is
        # unique-role today and passes through unchanged; the RESEARCH presets both repeat the
        # researcher — R1 is (RS, RS), R2 (RS, RS, SY) — so this is live for them, and R2 builds
        # its order from the role keys below.
        # dynamic_roles presets (R9): N is implied by the provided role keys — derive the
        # order from the assignments (UI) / spawn map (CLI); the preset tuple is only the
        # minimum template (used for a runtime-only spawn with no per-role keys).
        if pr.dynamic_roles:
            key_src = spawn or (assignments if not runtime else None)
            if key_src:
                order, _dyn_err = _dynamic_research_order(key_src)
                if _dyn_err:
                    return {"ok": False, "error": _dyn_err}
            else:
                order = _disambiguate_order(pr.order)
        else:
            order = _disambiguate_order(pr.order)
        if len(order) < 2:
            return {"ok": False, "error": "a crew needs at least 2 agents"}
        if len(order) > config.CREW_MAX_AGENTS:
            return {"ok": False, "error": f"too many agents (max {config.CREW_MAX_AGENTS})"}

        spawn_mode = bool(spawn) or bool(runtime)
        spawn_map = {}
        if spawn_mode:
            spawn_map = self._resolve_spawn_map(order, spawn, runtime)
            # Validate every runtime BEFORE spawning anything (fail clean, leak nothing).
            for c, rt in spawn_map.items():
                if rt not in config.CREW_RUNTIMES:
                    allowed = "|".join(sorted(config.CREW_RUNTIMES))
                    return {"ok": False, "error": f"unknown runtime {rt!r} for role {c} (use {allowed})"}
                if rt in config.CREW_RUNTIME_PLACEHOLDERS:
                    return {"ok": False, "error": f"runtime {rt!r} is a placeholder — not configured yet"}
        elif models:
            return {"ok": False, "error": "models choose what a SPAWNED agent starts on — a crew "
                                          "of panes you opened yourself keeps their own models"}
        else:
            assignments = {str(k).upper(): str(v) for k, v in (assignments or {}).items()}
            missing = [c for c in order if c not in assignments]
            if missing:
                return {"ok": False, "error": f"unassigned roles: {', '.join(missing)}"}
        role_models: dict = {}
        if spawn_mode and models:
            from train_store import read_agent_config   # the calibrated registry (read-only)
            role_models, _model_err = runtime_args.validate(models, spawn_map, read_agent_config())
            if _model_err:
                return {"ok": False, "error": _model_err}

        # Research presets: every member must be an AI runtime from the research pool, and
        # the researchers must satisfy the family rule (R1 static: ALL distinct; R2 dynamic:
        # >=2 distinct, SY exempt). Validated BEFORE any spawn/claim — fail clean.
        research_kinds: dict = {}
        if research:
            if spawn_mode:
                research_kinds = dict(spawn_map)
            else:
                research_kinds = {c: (self._agent_kind_for(assignments[c]) or "")
                                  for c in order}
            _fam_err = _validate_research_kinds(pr, order, research_kinds)
            if _fam_err:
                return {"ok": False, "error": _fam_err}

        eng = (engine or pr.engine).upper()
        if eng == "B":
            # S7, the one preset that ever rode this engine, was retired and its code later
            # reclaimed for EngineC (see presets.py's module docstring) — nothing validates a
            # hub-shaped order/briefing set any more, so a forced override onto EngineB would
            # only produce a crew CrewRunner.run() can no longer dispatch correctly. Refuse it
            # clean rather than silently misrouting it onto EngineA. EngineB itself is
            # untouched — it is still what R1/R2 (engine "R") run on.
            return {"ok": False, "error": "engine B has no preset left (S7 was reclaimed by "
                                          "engine C) — EngineB survives only as the research substrate"}
        # LAZY SPAWN — engine A (and engine C, S7's reborn linear pipeline) opens each role's pane
        # only when its turn comes (GOAL 1; the shape the /train conveyor live-proved). It needs a
        # spawn plan to execute later, so it applies only to a crew that spawns its OWN agents: a
        # UI crew is handed panes the operator already opened, and a research crew (engine R) runs
        # its members in parallel from the first beat, so both stay eager.
        lazy_spawn = spawn_mode and eng in ("A", "C") and not research
        spawn_plan: dict = {}

        claimed_here: list = []   # panes this call actually reserved (released on failure)
        spawned_pids: list = []   # freshly spawned panes to kill if create fails later
        net_bridges: list = []    # host-side :model bridges started for jailed soldiers (§F)
        ws_plan = None            # worktree, prepared below — torn down if create fails later
        try:
            crew_id = self._new_crew_id()
            # Workspace FIRST: spawned agents start directly inside it (no cd needed).
            # Research crews mint a deliverable session dir (Research_main/<slug>_…)
            # instead of a git worktree; workspace.teardown() is a no-op on its plan
            # (is_worktree=False) so the session dir is never destroyed after agents start.
            if research:
                researchers = {c: research_kinds[c] for c in order
                               if c.split("#", 1)[0] == "RS"}
                ws_plan = research_workspace.prepare(crew_id, goal, researchers)
            else:
                ws_plan = workspace.prepare(crew_id, target_repo, base_ref=base_ref)

            if spawn_mode:
                assignments = {}
                for c in order:
                    spawn_plan[c] = self._role_plan(crew_id, c, spawn_map[c], ws_plan,
                                                    box=box, research=research)
                    if c in role_models:
                        spawn_plan[c].update(role_models[c])
                if lazy_spawn:
                    # LAZY SPAWN (the conveyor's proven start sequence): open NO pane now. Each
                    # role's agent is spawned when its turn comes, so a 5-role crew does not park
                    # four idle agents burning context while the coder works. The plan above is
                    # what the engine spawns from; `assignments` stays empty and every member is
                    # created PENDING (pane_id "").
                    assignments = {c: "" for c in order}
                    log.info("crew %s: %d role(s) will be spawned at their turn (lazy)",
                             crew_id, len(order))
                else:
                    for c in order:
                        res = self._spawn_role(crew_id, c, spawn_plan[c], bridges=net_bridges)
                        if not res.get("ok"):
                            raise RuntimeError(
                                f"spawn {spawn_map[c]!r} for role {c} failed: {res.get('error')}")
                        spawned_pids.append(res["pane_id"])
                        assignments[c] = res["pane_id"]

            # Atomically RESERVE the panes (test-and-set under a lock) so two concurrent
            # creates can never double-claim the same pane into two crews. A pending (lazy)
            # role has no pane to reserve yet — it claims one when it spawns.
            want = [assignments[c] for c in order if assignments[c]]
            with self._claim_lock:
                for pid in want:
                    if pid in self.claimed_panes:
                        raise RuntimeError(f"pane {pid} already in a live crew")
                self.claimed_panes.update(want)
                claimed_here = list(want)

            members = {}
            is_ai = {}
            for c in order:
                pid = assignments[c]
                # spawn mode KNOWS the kind (the runtime); UI mode reads it from the roster.
                kind = spawn_map[c] if spawn_mode else (self._agent_kind_for(pid) or "")
                members[c] = CrewMember(
                    role=c, pane_id=pid, name=kind or ROLE_TITLES.get(c, c).lower(),
                    runtime=kind,   # STABLE per-role runtime for the briefing layer (§4.1)
                    briefing=self._resolve_briefing((briefings or {}).get(c)))
                is_ai[c] = inject.is_ai_pane(kind, None)

            state = CrewState(
                crew_id=crew_id, engine=eng, preset=pr.code, goal=goal,
                order=order, members=members, status=FORMING, research_mode=mode,
                workspace=ws_plan.path, branch=ws_plan.branch, repo_root=ws_plan.repo_root,
                created_at=_now_iso(),
                all_aboard_deadline=(_dt.datetime.now().astimezone()
                                     + _dt.timedelta(seconds=config.CREW_ALL_ABOARD_S)
                                     ).isoformat(timespec="seconds"),
                spawn_plan=(spawn_plan if lazy_spawn else None),
            )
            manifest.init_crew(state)
        except Exception as exc:  # noqa: BLE001 — release reservation + kill spawned panes
            if claimed_here:
                with self._claim_lock:
                    self.claimed_panes.difference_update(claimed_here)
            for pid in spawned_pids:
                try:
                    actions.close_pane(pid)
                except Exception:  # noqa: BLE001
                    pass
            for bridge in net_bridges:   # kill any host-side :model bridges we started (§F)
                try:
                    bridge.terminate()
                except Exception:  # noqa: BLE001
                    pass
            if ws_plan is not None:   # tear down the worktree + branch we created (leak nothing)
                try:
                    if research:
                        # deletes ONLY a still-untouched scaffold (never agent output)
                        research_workspace.rollback(ws_plan)
                    else:
                        workspace.teardown(crew_id, ws_plan, keep_branch=False)
                except Exception:  # noqa: BLE001
                    pass
            log.warning("crew create failed (%s) — released panes, killed %d spawned, tore down ws",
                        exc, len(spawned_pids))
            return {"ok": False, "error": f"create failed: {exc}"}

        runner = CrewRunner(state, is_ai=is_ai, ws_plan=ws_plan)
        runner.ensure = self._ensurer(runner) if eng in ("A", "C") else None
        self.crews[crew_id] = runner
        if net_bridges:
            self._net_bridges.setdefault(crew_id, []).extend(net_bridges)
        log.info("crew %s created (%s, ws=%s, spawn=%s)", crew_id, pr.code, ws_plan.path,
                 spawn_mode)
        return {"ok": True, "crew_id": crew_id, "state": state.to_dict(),
                "workspace": ws_plan.path, "branch": ws_plan.branch,
                "worktree": ws_plan.is_worktree, "ws_note": ws_plan.note,
                "spawned": spawn_mode}

    # ---- runner reconstruction / task start (shared by send_pair + resume) --
    def _reconstruct_runner(self, crew_id: str) -> Optional["CrewRunner"]:
        """Get the live runner for a crew, or rebuild it from the persisted crew.md after a
        server restart. PURE EXTRACTION of send_pair's old `if runner is None` block (R14) —
        same `if runner is None` placement semantics; otherwise re-derives is_ai from the live
        roster, rebuilds the workspace plan from crew.md (so abort can still teardown a worktree,
        and shell panes aren't briefed with AI prose), registers it, and claims its panes. None
        iff no such crew.

        ONE runner per crew, and it ALWAYS comes back holding the persisted status — a cached
        runner adopts crew.md's (see _adopt_persisted_status). A rebuilt runner reads crew.md by
        construction; a cached one used to be handed back untouched, which is what made an
        operator resume a silent no-op while the app was up (below)."""
        runner = self.crews.get(crew_id)
        if runner is None:
            st = manifest.read_crew_md(crew_id)
            if st is None:
                return None
            ai_map = {}
            for c in st.order:
                m = st.members[c]
                # A role whose pane has not been spawned yet (lazy) has no live pane to read a
                # kind from — its runtime is already recorded from the spawn plan.
                kind = m.runtime or (self._agent_kind_for(m.pane_id) or "")
                ai_map[c] = inject.is_ai_pane(kind, None)
            ws_plan = None
            if st.workspace:
                ws_plan = workspace.WorkspacePlan(
                    path=st.workspace, branch=st.branch, is_worktree=bool(st.branch),
                    repo_root=st.repo_root, base_ref="")
            runner = CrewRunner(st, is_ai=ai_map, ws_plan=ws_plan)
            runner.ensure = self._ensurer(runner) if st.engine in ("A", "B", "C") else None
            self.crews[crew_id] = runner
            with self._claim_lock:
                self.claimed_panes.update(
                    st.members[c].pane_id for c in st.order if st.members[c].pane_id)
        else:
            self._adopt_persisted_status(runner)
        return runner

    def _adopt_persisted_status(self, runner: "CrewRunner") -> None:
        """Pull crew.md's status into an IDLE cached runner's in-memory state.

        A cached runner and crew.md are two views of ONE crew, and an operator status flip writes
        only the disk one: resume_blocked reads a CrewState off disk, flips it to running, and
        persists it. The engine, however, is built on the RUNNER's state object — and EngineA.run()
        returns at its first line for a BLOCKED state. So while the app that blocked the crew was
        still up (its runner still cached, still holding 'blocked'), a resume opened no pane, sent
        no prompt and hit no timeout: the board read 'running' forever while nothing ran. Resume
        only ever "worked" after an obs restart, i.e. when the runner was rebuilt FROM disk.

        Adopting here — one runner per crew, no second one — closes that for every disk-first flip,
        so the runner that will actually run always sees what the operator wrote.

        ONLY while the runner is idle (no live task). A running engine owns its state object and
        already re-reads crew.md itself every poll (engine_a.run: abort/block/done take effect
        there); writing into it from another coroutine would race that loop.
        """
        if runner.task is not None and not runner.task.done():
            return
        st = manifest.read_crew_md(runner.state.crew_id)
        if st is None or st.status == runner.state.status:
            return
        log.info("crew %s: cached runner adopts persisted status %s -> %s (turn %s)",
                 runner.state.crew_id, runner.state.status, st.status, st.current_turn)
        runner.state.status = st.status
        # ...and the turn it stopped on: engine_a._resume_index re-enters the pipeline there, and
        # the engine writes the two fields as a pair (status+current_turn are persisted together),
        # so adopting one without the other would hand the engine a half-stale view.
        runner.state.current_turn = st.current_turn

    def _ensure_task(self, runner: "CrewRunner") -> None:
        """Start the runner's engine task if not already running; release its panes when it
        finishes (done/blocked/aborted). PURE EXTRACTION of send_pair's :603-606 block (R14),
        identical `task is None or task.done()` guard so a manual send_pair stays safe (R10)."""
        if runner.task is None or runner.task.done():
            runner.task = asyncio.create_task(runner.run())
            runner.task.add_done_callback(
                lambda _t, cid=runner.state.crew_id: self._release_panes(cid))

    # ---- operator resume (crewctl resume) ----------------------------------
    async def resume_blocked(self, crew_id: str) -> dict:
        """Operator-driven resume of a BLOCKED crew. Flip status -> running and re-drive the
        engine FROM current_turn (engine_a._resume_index), so completed turns are not re-run.
        For: the operator-pause cap firing, a BLOCKER the operator has since cleared, an obs
        restart that orphaned an engine-A crew, or an agent's pane dying under it.

        The keystrokes are the engine's normal ones: a re-prompt of the resumed role, or — for a
        role whose pane died and is respawned here (_recover_dead_panes) — the bootstrap its fresh
        pane would get at any first turn."""
        st = manifest.read_crew_md(crew_id)
        if st is None:
            return {"ok": False, "error": "no such crew"}
        if st.status != BLOCKED:
            return {"ok": False, "error": f"crew is '{st.status}', not blocked — nothing to resume"}
        # Flip on disk FIRST, then take the crew's runner: _reconstruct_runner returns it holding
        # the status we just wrote — rebuilt from crew.md after a restart, or the CACHED one with
        # crew.md's status adopted into it (_adopt_persisted_status). Both matter: the engine is
        # built on the runner's state object and run() returns at its first line for a BLOCKED
        # one, so a resume that repaints only the disk is a silent no-op. The engine re-persists
        # RUNNING on its next turn anyway.
        st.status = RUNNING
        with manifest.with_lock(crew_id):
            manifest.write_crew_md(st)
        runner = self._reconstruct_runner(crew_id)
        if runner is None:
            return {"ok": False, "error": "could not reconstruct crew"}
        self._recover_dead_panes(runner)
        manifest.append_log(crew_id, "crew-engine", "system",
                            f"operator resumed crew — re-driving from {st.current_turn or 'start'}")
        self._ensure_task(runner)
        return {"ok": True, "resumed": True, "from": st.current_turn}

    def _recover_dead_panes(self, runner: "CrewRunner") -> None:
        """Un-assign any DEAD pane a spawn plan can replace, so the resume can re-open it.

        The other half of an operator resume. A crew often blocks BECAUSE its agent's pane died
        (the turn then times out), and a member still points at that dead session — so re-driving
        the engine walks into `ensure_role`'s live-pane branch, which reports "pane for X is gone"
        and blocks the crew straight back. The resume reported success and nothing came back.

        Clearing the member's pane hands the role to the branch that CAN open one: the lazy-spawn
        path spawns it from the crew's own spawn_plan and bootstraps it exactly as it would at a
        first turn. Nothing in that path changes — a role with a live pane never reaches here, so
        delivery semantics for a healthy crew are untouched.

        Only a role the plan can actually respawn: a UI crew was handed panes the operator opened
        himself, and there is nothing to re-open them from — that role still refuses, as before.
        Every role is swept, not just current_turn: a gate that PASSes may still route the pipeline
        back to a coder whose pane died long before.
        """
        st = runner.state
        for code in st.order:
            m = st.members.get(code)
            if m is None or not m.pane_id:
                continue                      # never spawned — the plan opens it at its turn anyway
            if not (st.spawn_plan or {}).get(code):
                continue                      # not ours to respawn (a pane the operator supplied)
            if drive.pane_exists(m.pane_id):
                continue
            dead, m.pane_id, m.briefed = m.pane_id, "", False
            with self._claim_lock:
                self.claimed_panes.discard(dead)
            with manifest.with_lock(st.crew_id):
                manifest.write_crew_md(st)
            manifest.append_log(
                st.crew_id, "crew-engine", "system",
                f"{role_token(code)}: its pane ({dead}) is gone — cleared, so the resume opens a "
                f"fresh one from the crew's spawn plan when its turn comes")

    # ---- bootstrap onboarding (shared by the EAGER send_pair + the LAZY ensure_role) -------
    #: A bootstrap that is PROVEN still sitting in the composer gets this many delivery attempts
    #: before the role is called blocked. Bounded on purpose — the point is to survive a runtime
    #: that renders and echoes before it can accept a message (measured live on opencode: a pane
    #: that reported ready in 6.5s still refused the very next brief), not to hammer a dead pane.
    #: ONE delivery per bootstrap (card 2026-11-28, audit rework #1): a bootstrap still in the
    #: composer is NOT re-delivered — that resubmitted it (an extra Enter on the leftover) — it is
    #: reported NOT DELIVERED and the member is not marked briefed.
    _BOOTSTRAP_TRIES = 1
    _BOOTSTRAP_RETRY_S = 5.0

    async def _onboard_and_deliver(self, state, code: str, ptr: str, *, is_ai: bool) -> dict:
        """Clear a pane's startup gates, deliver its bootstrap, and PROVE it left the composer.

        ONE implementation for both onboarding paths. The eager (`send_pair`) and lazy
        (`ensure_role`) paths used to carry their own copies of "prepare, brief, hope"; the eager
        one — the path every RESEARCH crew takes, because research is never lazy — silently
        dropped `prepare_pane`'s verdict, read `brief`'s `ok:true` as success, and marked the
        member briefed even when the bootstrap was still visibly sitting in the box. That is the
        2026-08-15 R8 incident exactly: nothing was reported until the 24h all-aboard timeout.

        Returns ``{ok, briefed, reason, attempts}``. `ok` False means the bootstrap was NOT
        delivered — the caller must not mark the member briefed.

        Retries only on `held`, never on an unreadable screen: see the note on `drive.brief`'s
        return. A held composer is remembered by `drive._pending`, so the next attempt FLUSHES it
        rather than typing a second copy — delivery stays exactly-once across every attempt.
        """
        tok = role_token(code)
        m = state.members[code]
        bind_crew_pane(state.crew_id, m, tok)       # the pop-up log: who drives this pane
        if is_ai:
            ready = await drive.prepare_pane(m.pane_id, is_ai=True)
            if not ready.get("ready"):
                # BOUNDED failure signal, not a shrug: prepare_pane names WHY it could not prove
                # the input box takes keystrokes (no screen at all / screen but no echo / a
                # consent dialog that never cleared) and how long it waited. Without the reason a
                # wedged pane looked exactly like a slow one. We still go on to brief — a runtime
                # whose probe is blind can be perfectly healthy (kimi/antigravity report not-ready
                # today and work) — but the log now says what was actually observed.
                manifest.append_log(
                    state.crew_id, "crew-engine", "system",
                    f"{tok}: input box never confirmed ready after "
                    f"{ready.get('waited_s', '?')}s ({ready.get('reason') or 'unknown'}"
                    f"{', ' + str(ready.get('rows')) + ' rows' if ready.get('rows') else ''}) "
                    f"— briefing anyway (delivery is verified below)")
        last: dict = {}
        for attempt in range(1, self._BOOTSTRAP_TRIES + 1):
            if attempt > 1:
                await asyncio.sleep(self._BOOTSTRAP_RETRY_S)
            last = await drive.brief(m.pane_id, ptr)
            if not last.get("ok"):
                return {"ok": False, "briefed": False, "attempts": attempt,
                        "reason": f"brief refused: {last.get('error') or 'unknown'}"}
            # THE THREE ANSWERS, and which key carries each:
            #   `submitted` ABSENT      -> this producer does not report submission at all, so
            #                              `ok` is the only signal there is. Treat as delivered;
            #                              that is the pre-existing contract and the only one a
            #                              caller without the key can honour.
            #   `submitted` TRUE        -> proven delivered.
            #   `submitted` FALSE       -> explicitly NOT delivered. `held` then decides whether
            #                              re-delivering is SAFE (see below).
            if "submitted" not in last or last.get("submitted"):
                if attempt > 1:
                    manifest.append_log(state.crew_id, "crew-engine", "system",
                                        f"{tok}: bootstrap submitted on attempt {attempt}")
                return {"ok": True, "briefed": True, "attempts": attempt, "reason": "submitted"}
            # `held` DEFAULTS TRUE once `submitted: False` has been stated. `drive.brief` always
            # states `held` explicitly, so this default is only reached by another producer of a
            # brief-shaped result — and for one of those, "it told me it did not submit" must
            # read as NOT DELIVERED, never as a quiet success. Only an explicit `held: False`
            # (the unreadable-screen case, which only the real brief can report) takes the
            # no-retry branch below.
            if not bool(last.get("held", True)):
                # Not shown to be taken (no echo / no busy line, or the screen could not be read):
                # NOT DELIVERED all the same (card 2026-11-28, audit rework #2) — the member is
                # NOT marked briefed, and nothing is typed again (that is how a prompt is
                # delivered twice). Said with the shared verdict's reason.
                why = str((last.get("delivery") or {}).get("why") or "delivery could NOT be "
                                                                      "verified")
                manifest.append_log(
                    state.crew_id, "crew-engine", "system",
                    f"{tok}: bootstrap NOT DELIVERED: {why} — not re-typed; check the pane, "
                    f"submit it by hand if it is still there")
                return {"ok": False, "briefed": False, "attempts": attempt,
                        "reason": f"NOT DELIVERED: {why}"}
            manifest.append_log(
                state.crew_id, "crew-engine", "system",
                f"{tok}: bootstrap is HELD in the composer — NOT DELIVERED: text still in the box "
                f"after its one Enter (attempt {attempt}/{self._BOOTSTRAP_TRIES}). It is not "
                f"resubmitted and not typed again: submit or clear it in the pane. (A runtime "
                f"that has not finished starting up looks exactly like this.)"
                + ("" if attempt >= self._BOOTSTRAP_TRIES else " Re-delivering."))
        return {"ok": False, "briefed": False, "attempts": self._BOOTSTRAP_TRIES,
                "reason": "NOT DELIVERED: bootstrap never left the composer"}

    # ---- lazy pane lifecycle (engines A + B + C) ----------------------------
    def _ensurer(self, runner: "CrewRunner"):
        """Bind `ensure_role` to a runner — the engines' single door to a pane."""
        async def _ensure(code: str, *, carries_turn: bool = True) -> dict:
            return await self.ensure_role(runner, code, carries_turn=carries_turn)
        return _ensure

    async def ensure_role(self, runner: "CrewRunner", code: str, *,
                          carries_turn: bool = True) -> dict:
        """Make sure a role has a live, briefed pane — spawning it if its turn has just come.

        Returns {ok, pane_id, fresh} where `fresh` means "this call delivered a bootstrap that
        CARRIES the role's turn", i.e. the agent is waking up ON its turn and must NOT also be sent
        a turn prompt. `carries_turn=False` for an engine-B teammate, whose task is only known to
        the supervisor and arrives in the directive right after this.

        This is the LAZY-SPAWN start sequence (GOAL 1). A crew used to open every role's pane at
        create: four agents sat burning context while the coder worked, and each of them had to be
        briefed and then re-prompted at its turn. Now a pane opens when its role is actually
        needed, its bootstrap carries its first turn, and the engine's delivery net covers the
        bootstrap that does not take.
        """
        state = runner.state
        m = state.members.get(code)
        if m is None:
            return {"ok": False, "error": f"no role {code} in this crew", "fresh": False}
        tok = role_token(code)
        is_ai = runner.is_ai.get(code, True)

        if m.pane_id and m.briefed:
            if not drive.pane_exists(m.pane_id):
                return {"ok": False, "error": f"pane for {tok} is gone", "fresh": False}
            # Briefed at Send-Pair, i.e. up front with every other role — so this pane was never
            # opened FOR a turn and its bootstrap carries none. It is owed a turn prompt like any
            # returning role: fresh is False.
            return {"ok": True, "pane_id": m.pane_id, "fresh": False}

        if not m.pane_id:
            plan = (state.spawn_plan or {}).get(code)
            if not plan:
                # No pane and nothing to spawn it from: a UI crew whose pane was closed.
                return {"ok": False, "error": f"no pane for {tok} and no spawn plan", "fresh": False}
            manifest.append_log(state.crew_id, "crew-engine", "system",
                                f"lazy-spawning pane for {tok} ({plan.get('runtime')}) — its turn")
            res = await asyncio.to_thread(self._spawn_role, state.crew_id, code, plan)
            if not res.get("ok"):
                return {"ok": False, "error": f"spawn for {tok} failed: {res.get('error')}",
                        "fresh": False}
            pid = res["pane_id"]
            with self._claim_lock:
                if pid in self.claimed_panes:
                    return {"ok": False, "error": f"pane {pid} already in a live crew",
                            "fresh": False}
                self.claimed_panes.add(pid)
            m.pane_id = pid
            with manifest.with_lock(state.crew_id):
                manifest.write_crew_md(state)

        # Boot gates BEFORE the bootstrap: a fresh CLI shows a trust/consent menu that swallows
        # typed input until it is answered — and codex's is NUMBERED, so a bootstrap's digits
        # would select "No, exit" and kill the pane. prepare_pane answers it and then PROVES the
        # input box takes keystrokes.
        ptr = roles.bootstrap_pointer(code, state, str(manifest.crew_dir(state.crew_id)),
                                      is_ai=is_ai, carries_turn=carries_turn)
        # ONE onboarding implementation, shared with the eager send_pair path (see
        # _onboard_and_deliver): prepare, deliver, and PROVE the bootstrap left the composer.
        res = await self._onboard_and_deliver(state, code, ptr, is_ai=is_ai)
        if not res.get("ok"):
            return {"ok": False, "error": f"could not brief {tok}: {res.get('reason')}",
                    "fresh": False}
        m.briefed = True
        with manifest.with_lock(state.crew_id):
            manifest.write_crew_md(state)
        # A shell pane's bootstrap is a literal command line, not a turn carrier — it still needs
        # its turn prompt. An AI agent's says "This wake IS your turn" (unless a directive is
        # about to bring the task it cannot know).
        return {"ok": True, "pane_id": m.pane_id, "fresh": bool(is_ai and carries_turn)}

    # ---- send pair (brief + start) -----------------------------------------
    async def send_pair(self, crew_id: str) -> dict:
        """Start the crew. The /crew page's Send-Pairs button and `crewctl start` both land here.

        A crew that spawns its OWN agents (crewctl / the page's runtime pickers) briefs LAZILY:
        it has no panes yet, and the engine opens each role's at its turn and bootstraps it there.
        A crew handed panes the operator already opened briefs them all here, as before — there is
        nothing to defer, the panes are sitting there.

        ONLY A PANE OPENED BECAUSE ITS TURN CAME MAY CARRY THAT TURN. The panes briefed here are
        all opened up front, so none of them is on its turn — the LAST role is briefed at the same
        instant as the first. A bootstrap saying "begin now" would therefore start every role at
        once (an auditor auditing an empty workspace), and — because the engine skips the turn
        prompt of a role it believes woke up on its turn — that role would then never be told when
        its real turn arrived. So these bootstraps only point the agent at the crew, and the engine
        sends each role exactly one turn prompt when its turn comes, as it always has.
        """
        runner = self._reconstruct_runner(crew_id)
        if runner is None:
            return {"ok": False, "error": "no such crew"}
        state = runner.state
        if state.status in (DONE, ABORTED):
            # abort/done released the panes for reuse — briefing them again would type a crew
            # bootstrap into panes that are no longer the crew's (CREWUI-13)
            return {"ok": False, "error": f"crew is {state.status} — nothing to start"}
        crew_dir = str(manifest.crew_dir(crew_id))

        if runner.lazy:
            self._ensure_task(runner)
            pending = [role_token(c) for c in state.order if not state.members[c].pane_id]
            manifest.append_log(
                crew_id, "crew-engine", "system",
                "crew started — each role's pane opens when its turn comes"
                + (f" (pending: {', '.join(pending)})" if pending else ""))
            return {"ok": True, "briefed": [], "pending": pending, "blocked": [],
                    "deadline": state.all_aboard_deadline}

        # Each pane: clear its startup gates (claude's bypass/trust menu swallows input
        # until answered) THEN immediately brief it — as one tight unit per pane, so the
        # brief never races a stale render. Panes run concurrently (independent).
        async def _onboard_and_brief(code):
            m = state.members[code]
            if not drive.pane_exists(m.pane_id):
                return (code, False, "pane no longer exists")
            is_ai = runner.is_ai.get(code, True)
            # carries_turn=False: this pane was NOT opened for its turn — every role is briefed
            # here at once, so "begin now" would start them all simultaneously and cost each of
            # them the turn prompt it is actually owed. See the docstring.
            ptr = roles.bootstrap_pointer(code, state, crew_dir, is_ai=is_ai, carries_turn=False)
            # THE SAME onboarding the lazy path uses (_onboard_and_deliver): readiness verdict
            # logged with its reason, delivery PROVEN out of the composer, bounded re-delivery on
            # a held one. This path is the one every RESEARCH crew takes — research is never lazy
            # — so the 2026-08-15 R8 incident ran through here, marked the member briefed on a
            # bootstrap that was still sitting in the box, and reported nothing for 24 hours.
            res = await self._onboard_and_deliver(state, code, ptr, is_ai=is_ai)
            if res.get("briefed"):
                m.briefed = True
            return (code, bool(res.get("ok")), str(res.get("reason") or ""))

        results = await asyncio.gather(
            *[_onboard_and_brief(c) for c in state.order], return_exceptions=True)
        briefed, blocked = [], []
        for res in results:
            if isinstance(res, Exception) or not res[1]:
                code = res[0] if isinstance(res, tuple) else "?"
                blocked.append(code)
                manifest.append_log(
                    crew_id, "crew-engine", "system",
                    f"{role_token(code) if code != '?' else '?'}: bootstrap NOT delivered — "
                    f"{res[2] if isinstance(res, tuple) else res!r}. This role cannot join, so "
                    f"the crew must not sit out its all-aboard window waiting for it.")
            else:
                briefed.append(res[0])
        if blocked:
            manifest.append_log(crew_id, "crew-engine", "system",
                                f"send_pair: bootstrap undelivered for: {blocked}")
        # start the runner task; release its panes when it finishes (done/blocked/aborted)
        self._ensure_task(runner)
        return {"ok": True, "briefed": briefed, "blocked": blocked,
                "deadline": state.all_aboard_deadline}

    # ---- boot auto-resume (additive — N1 remedy: scoped auto-drive) ---------
    async def resume(self, crew_id: str) -> dict:
        """Reconstruct a crew's runner after an obs restart (SPEC_PANE_RECORDER.md §7b rev 4).

        resume() sends ZERO keystrokes (R9): no engine is resumable (restarting run()
        re-drives the pipeline from the top), so every crew is reconstructed ONLY
        (registry/abort/close/UI restored) — the operator runs send_pair manually when
        they judge it safe (single-pass pipelines re-execute). crew.md is NEVER mutated
        here. (The engine-B auto-drive that used to live here rode S7, the one preset that ever
        ran engine B; S7's code was reclaimed for engine C, and create() now refuses an
        engine="B" override outright, so no NEW crew can hold engine "B" any more — only a
        historical one recorded before the reclaim.)
        """
        runner = self._reconstruct_runner(crew_id)
        if runner is None:
            return {"ok": False, "error": "no such crew"}
        st = runner.state
        cid = st.crew_id
        manifest.append_log(
            cid, "crew-engine", "system",
            f"engine {st.engine} reconstructed after restart — NOT auto-driven "
            f"(single-pass pipelines re-execute; run send_pair manually when safe)")
        return {"ok": True, "resumed": False, "reconstructed": True}

    def _release_panes(self, crew_id: str) -> None:
        """Free a finished crew's panes so they can be reused (DONE/BLOCKED don't abort)."""
        runner = self.crews.get(crew_id)
        st = runner.state if runner else manifest.read_crew_md(crew_id)
        if not st:
            return
        for c in st.order:
            m = st.members.get(c)
            if m:
                self.claimed_panes.discard(m.pane_id)

    # ---- reads --------------------------------------------------------------
    def get_state(self, crew_id: str) -> Optional[CrewState]:
        st = manifest.read_crew_md(crew_id)
        return st

    def list_states(self) -> list:
        out = []
        for cid in manifest.list_crews():
            st = manifest.read_crew_md(cid)
            if st:
                out.append(st.to_dict())
        return out

    # ---- pane <-> crew/role/position (badges the Terminal & Live grids) -----
    def pane_crew_info(self) -> dict:
        """Map each crewed pane_id -> {crew_id, role, role_token, pos, total} — its 1-based position
        in the crew order (PL->CO->PO->TE->AU...). Sourced from the on-disk manifest so CLI-started
        crews count too. Read-only, best-effort, and CACHED (8s) so the per-poll /api/terminals call
        never re-reads every crew .md. Active crews win over finished ones for a shared pane.

        DECISION (idle-CPU card, nro 1): this stays on the full `list_states()` scan rather than
        being narrowed to the live-crew index, because narrowing it would drop the "a just-finished
        crew still badges its panes for a few seconds" behavior the docstring above describes —
        the live index removes a crew the INSTANT it goes done/aborted (that is what makes it safe
        for ownership), which is exactly the moment this map is supposed to still show it. Its
        real cost (one O(all-crews) parse per 8s) is amortized across every poll in that window —
        and, in the specific scenario this card targets (an idle tab, zero ptyd sessions), this
        method is not even called: `api/pane_live.py`'s `/api/terminals` builder skips both crew
        enrichments outright when there are no panes to badge."""
        now = _time.time()
        c = getattr(self, "_pci_cache", None)
        if c is not None and (now - c[0]) < 8.0:
            return c[1]
        out: dict = {}
        best: dict = {}
        rank = {"running": 3, "blocked": 2, "forming": 1, "done": 0}   # active wins; "aborted" skipped
        try:
            states = self.list_states()
        except Exception:
            states = []
        for st in states:
            try:
                status = str(st.get("status", ""))
                if status == "aborted":
                    continue
                order = list(st.get("order") or [])
                roles = st.get("roles") or {}
                total = len(order)
                pr = rank.get(status, 0)
                for i, code in enumerate(order):
                    pid = str((roles.get(code) or {}).get("pane_id") or "")
                    if not pid or (pid in best and best[pid] >= pr):
                        continue
                    best[pid] = pr
                    out[pid] = {"crew_id": st.get("crew_id"), "role": code,
                                "role_token": role_token(code), "pos": i + 1, "total": total}
            except Exception:
                continue
        self._pci_cache = (now, out)
        return out

    # ---- abort / shutdown ---------------------------------------------------
    def _clear_coder_notes(self, st) -> None:
        """Delete this run's coder scratch-memory files (DONE cleanup / ABORT).

        Per-run scratch does not outlive its run: leaving it behind would silently hand the
        next crew in that dir the previous one's "memory". Never fatal — teardown continues
        even if the notes cannot be removed."""
        try:
            removed = manifest.clear_coder_notes(st)
        except Exception:  # noqa: BLE001 — scratch cleanup must never break run teardown
            return
        if removed:
            manifest.append_log(st.crew_id, "crew-engine", "system",
                                f"coder scratch notes cleared: {', '.join(removed)}")

    async def abort(self, crew_id: str) -> dict:
        runner = self.crews.get(crew_id)
        st = runner.state if runner else manifest.read_crew_md(crew_id)
        if st is None:
            return {"ok": False, "error": "no such crew"}
        if st.status in (DONE, ABORTED):
            # Nothing is in progress: for a DONE crew the (possibly uncommitted) worktree IS the
            # result. Aborting used to flip DONE -> ABORTED and FORCE-tear the worktree down,
            # destroying finished work that close_panes() deliberately refuses to touch. Use
            # close (which keeps a dirty tree) to clean up a finished crew.
            return {"ok": False, "error": f"crew is already {st.status} — nothing to abort "
                                          "(use close to clean up its panes)"}
        st.status = ABORTED
        with manifest.with_lock(crew_id):
            manifest.write_crew_md(st)
        if runner and runner.task and not runner.task.done():
            runner.task.cancel()
            try:
                await runner.task
            except (asyncio.CancelledError, Exception):
                pass
        # release panes + teardown workspace (keep branch)
        for c in st.order:
            self.claimed_panes.discard(st.members[c].pane_id)
        self._kill_net_bridges(crew_id)   # stop the host-side :model bridge(s) (§F)
        self._clear_coder_notes(st)       # scratch memory does not outlive the run
        if runner and runner.ws_plan:
            # abort discards in-progress work by contract — override the dirty-skip safety
            workspace.teardown(crew_id, runner.ws_plan, keep_branch=True, force=True)
        return {"ok": True}

    async def close_panes(self, crew_id: str) -> dict:
        """Close (kill) a FINISHED crew's agent panes — the cleanup step after DONE.

        A done/blocked crew leaves its spawned agent sessions alive (the work is on the
        branch; the operator may still want to read the panes). This kills them and frees
        their pane ids. Refuses while the crew is still running (abort it first) so we never
        kill a working agent out from under the engine loop.

        ALSO reaps the crew's worktree to stop the leak: `.crew-worktrees/<id>/` is removed
        from disk. The branch is kept by default (committed work stays for the human/IN to
        review/merge); it is deleted only when it is already MERGED into the trunk.

        SAFETY: if the worktree has uncommitted changes, teardown is SKIPPED (a clear warning
        is logged + returned) — never destroy unsaved work. Run `crewctl gc` once the work is
        saved/committed.

        Returns {ok, closed, failed, worktree, branch} where:
          worktree ∈ {"reaped", "skipped_dirty", "not_a_worktree", "missing"}
          branch   ∈ {"deleted_merged", "kept_unmerged", "kept", "skipped_dirty", None}
        """
        runner = self.crews.get(crew_id)
        st = runner.state if runner else manifest.read_crew_md(crew_id)
        if st is None:
            return {"ok": False, "error": "no such crew"}
        if runner and runner.task and not runner.task.done():
            return {"ok": False, "error": "crew is still running — abort it first (crewctl abort)"}
        closed, failed = [], []
        for c in st.order:
            m = st.members.get(c)
            if not m or not m.pane_id:
                continue          # never spawned (its turn never came) — nothing to close
            r = await drive.close(m.pane_id)
            (closed if r.get("ok") else failed).append(m.pane_id)
            self.claimed_panes.discard(m.pane_id)
        self._kill_net_bridges(crew_id)   # the model bridge dies with the crew (§F)
        manifest.append_log(crew_id, "crew-engine", "system",
                            f"panes closed: {closed}" + (f" (failed: {failed})" if failed else ""))

        # ---- reap the worktree (stops the .crew-worktrees/<id>/ + branch leak) ----
        ws_plan = None
        if runner and runner.ws_plan:
            ws_plan = runner.ws_plan
        elif st.workspace:
            # Reconstruct a minimal plan from the persisted state — close after an obs
            # restart (runner=None) still works. base_ref defaults to "" so is_branch_merged
            # falls back to "merged into HEAD" which is what we want post-close.
            ws_plan = workspace.WorkspacePlan(
                path=st.workspace, branch=st.branch or "", is_worktree=bool(st.branch),
                repo_root=st.repo_root or "", base_ref="")
        self._clear_coder_notes(st)       # scratch memory does not outlive the run
        worktree_outcome = "missing"
        branch_outcome: Optional[str] = None
        if ws_plan and ws_plan.is_worktree and ws_plan.repo_root:
            td = workspace.teardown(crew_id, ws_plan, keep_branch=False)
            if td.get("ok") is False:
                worktree_outcome = "skipped_dirty" if td.get("skipped_dirty") else "error"
                branch_outcome = "skipped_dirty" if td.get("skipped_dirty") else None
                manifest.append_log(
                    crew_id, "crew-engine", "system",
                    f"worktree reaped: SKIPPED — {td.get('reason', td.get('error', '?'))}")
            else:
                worktree_outcome = "reaped" if td.get("removed") else "skipped_dirty"
                if td.get("skipped_dirty"):
                    branch_outcome = "skipped_dirty"
                    manifest.append_log(
                        crew_id, "crew-engine", "system",
                        f"worktree reaped: SKIPPED (uncommitted changes) — {ws_plan.path} "
                        f"still on disk; run `crewctl gc` after committing.")
                else:
                    if td.get("branch_deleted"):
                        branch_outcome = "deleted_merged"
                    elif td.get("reason"):
                        branch_outcome = "kept_unmerged"
                    else:
                        branch_outcome = "kept"
                    manifest.append_log(
                        crew_id, "crew-engine", "system",
                        f"worktree reaped: {worktree_outcome}; "
                        f"branch {branch_outcome} ({ws_plan.branch or '(none)'})")
        elif st.workspace:
            # plain-dir workspace — no worktree leak to stop
            worktree_outcome = "not_a_worktree"

        return {"ok": True, "closed": closed, "failed": failed,
                "worktree": worktree_outcome, "branch": branch_outcome}

    async def nudge(self, crew_id: str, role: str, text: str) -> dict:
        st = manifest.read_crew_md(crew_id)
        if st is None:
            return {"ok": False, "error": "no such crew"}
        if st.status in (DONE, ABORTED):
            # a finished crew's panes were released for reuse — never type into them from here
            return {"ok": False, "error": f"crew is {st.status} — its panes are no longer the crew's"}
        if not isinstance(role, str) or not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "role and a non-empty text (strings) are required"}
        code = role.upper()
        m = st.members.get(code)
        if not m:
            return {"ok": False, "error": f"no role {role}"}
        # An agent mid-turn cannot be typed into safely (drive.mid_turn): say so BEFORE typing,
        # instead of leaving half a message in its box. An unreadable screen is left to the send
        # path's own guard, which refuses a pane it cannot read.
        try:
            screen = await asyncio.to_thread(holo_terminal.capture, m.pane_id)
        except Exception:  # noqa: BLE001
            screen = ""
        bind_crew_pane(getattr(st, "crew_id", ""), m, role_token(code))
        if drive.mid_turn(screen):
            return {"ok": False, "sent": False, "busy": True,
                    "error": f"{role_token(code)} is mid-turn (its screen shows 'esc to "
                             f"interrupt') — nothing was typed. Nudge again when it is idle, or "
                             f"type in its pane on /crew."}
        return await drive.nudge(m.pane_id, text)

    async def shutdown(self) -> None:
        for runner in list(self.crews.values()):
            t = runner.task
            if t and not t.done():
                t.cancel()
        for runner in list(self.crews.values()):
            t = runner.task
            if t:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass


_registry: Optional[CrewRegistry] = None


def get_registry() -> CrewRegistry:
    global _registry
    if _registry is None:
        _registry = CrewRegistry()
    return _registry
