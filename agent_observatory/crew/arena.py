"""Arena jail for the wavefront `local` crew runtime (SANDBOX_PLAN §A/§F/§H).

This is the security boundary that makes the autonomous `local` soldier safe to run
`--yes`: the WHOLE wavefront process is wrapped in a bubblewrap jail whose only writable
surface is a disposable arena box bound to `/workspace`, on its OWN network namespace
that can reach only the model on :8090, with a clean env (HOME=/workspace, no ANTHROPIC_*).

A SIBLING of the read-only `observatory/` package: the AST startup self-check scans only
`observatory/**.py`, so the validated `mkdir` + file I/O legitimately lives HERE (never in
`observatory/actions.py`, which must stay free of fs mutation — SANDBOX_PLAN §0.4.3).

LOCAL-ONLY: nothing here runs for claude/codex — `spawn_crew_agent` only reaches this module
on the `CREW_RUNTIME_POLICY[runtime]["sandbox"] is True` branch. `bwrap_argv`/`wavefront_jail_env`
are PURE (no I/O) so `actions.py` can import them without tripping the gate; `prepare_box`
and `setup_jail_net` do the I/O and stay callable only from `crew/`.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlparse

from observatory import config


def model_endpoint() -> tuple:
    """(host, port) of the local model the jailed soldier is allowed to reach — parsed from
    config.WAVEFRONT_MODEL_BASE_URL (NEVER an Anthropic URL). The ONLY socket the netns forwards."""
    u = urlparse(config.WAVEFRONT_MODEL_BASE_URL)
    return (u.hostname or "127.0.0.1", u.port or 8090)


# --- $BOX validation + creation (the trap is movable but NOT aimable) ---------------------

def prepare_box(crew_id: str, box: Optional[str] = None) -> Path:
    """Resolve + VALIDATE + create the disposable arena box, returning the real path.

    The ONE place a box path becomes real (SANDBOX_PLAN §3.3). REFUSES any box that does not
    resolve strictly UNDER `config.ARENA_RUNS_DIR` — `.resolve()` collapses `..` and follows
    symlinks BEFORE the containment check, so neither `runs/../../agent_observatory` nor a
    symlink planted under `runs/` can escape (an unguarded $BOX aimed at the repo root made the
    restart script read-AND-writable — the bind is rw — reintroducing the full incident). The
    bind in `bwrap_argv` must use THIS returned path, never the raw request value.
    """
    root = config.ARENA_RUNS_DIR                       # already .resolve()'d (config §3.2)
    # Reject a symlinked box on the RAW input, BEFORE resolution: a symlink planted under runs/
    # (even one that resolves back inside the arena) must not be usable to alias the bind target —
    # .resolve() would silently follow it, so the symlink guard has to inspect the value as given.
    if box is not None and (Path(box).is_symlink() or any(p.is_symlink() for p in Path(box).parents
                                                          if str(p).startswith(str(root)))):
        raise ValueError(f"box {box} is (or is under) a symlink — refused")
    target = (Path(box).resolve() if box else (root / str(crew_id)).resolve())
    if not target.is_relative_to(root):                # py3.9+: PurePath.is_relative_to
        raise ValueError(f"box {target} is outside the arena {root} — refused")
    if target.is_symlink():                            # belt-and-suspenders (resolve usually clears it)
        raise ValueError(f"box {target} is a symlink — refused")
    target.mkdir(parents=True, exist_ok=True)          # I/O lives in crew/, never actions.py
    return target


def prepare_transcripts(crew_id: str) -> Path:
    """A per-crew rw transcripts dir bound at /transcripts (SANDBOX_PLAN §7.5) — survives box
    teardown, so the observatory transcript panel can read it after the disposable box is gone.
    Lives under CREW_RUNS_DIR (gitignored), NOT the disposable /workspace."""
    d = (Path(config.CREW_RUNS_DIR) / str(crew_id) / "wavefront-sessions")
    d.mkdir(parents=True, exist_ok=True)
    return d


def prepare_jail_etc(crew_id: str) -> dict:
    """Write synthetic /etc/{passwd,group,hosts} for the jail under CREW_RUNS_DIR/<crew>/etc/.

    Uses the REAL spawn uid/gid (os.getuid()/os.getgid()) — the arena has no --unshare-user so
    in-jail uid == host uid; a wrong number would re-introduce getpwuid() crash or dubious-ownership
    block. Host files are NEVER bound (that would leak every account name). Returns a dict of
    {passwd, group, hosts} paths to pass to bwrap_argv(). I/O belongs here (crew/), not actions.py.
    """
    uid = os.getuid()
    gid = os.getgid()
    etc_dir = Path(config.CREW_RUNS_DIR) / str(crew_id) / "etc"
    etc_dir.mkdir(parents=True, exist_ok=True)

    passwd_path = etc_dir / "passwd"
    passwd_path.write_text(f"soldier:x:{uid}:{gid}:soldier:/workspace:/bin/bash\n")
    passwd_path.chmod(0o644)

    group_path = etc_dir / "group"
    group_path.write_text(f"soldier:x:{gid}:\n")
    group_path.chmod(0o644)

    hosts_path = etc_dir / "hosts"
    hosts_path.write_text("127.0.0.1 localhost\n::1 localhost ip6-localhost ip6-loopback\n")
    hosts_path.chmod(0o644)

    return {"passwd": passwd_path, "group": group_path, "hosts": hosts_path}


def jail_provision_paths() -> dict:
    """Return the optional provision dirs for the jail — None for each not yet provisioned.

    Safe to call on a fresh box: missing dirs return None and bwrap_argv skips the bind.
    Provision dirs live under CREW_RUNS_DIR/_provision (gitignored, outside repo + /home).
    Run provision_arena_tools.sh once on the host to populate them.
    """
    prov = Path(config.CREW_RUNS_DIR) / "_provision"
    wheelhouse = prov / "wheelhouse"
    toolbox = prov / "toolbox"
    scripts_dir = Path(__file__).parent
    return {
        "wheelhouse_dir": str(wheelhouse) if wheelhouse.is_dir() else None,
        "toolbox_dir": str(toolbox) if toolbox.is_dir() else None,
        "scripts_dir": str(scripts_dir) if scripts_dir.is_dir() else None,
    }


# --- the jail env (ALLOWLIST, HOME pin, fixed PATH) — independent literal dict --

# The ONLY host env keys/prefixes a jailed soldier inherits. Everything else is DROPPED.
# An ALLOWLIST (not a denylist) is the whole point: the old "copy all of os.environ minus
# ANTHROPIC_*/AWS_/OPENAI_API_KEY" strip leaked every host secret it didn't explicitly name —
# KIMI_API_KEY, GITHUB_TOKEN, any other *_API_KEY/*_TOKEN — straight into the jail. Keep this
# TIGHT: only what wavefront + its bash-tool children genuinely need.
#   - locale (LANG/LANGUAGE/LC_*): Python + curses need a UTF-8 locale or box-drawing/banner break
#   - WAVEFRONT_*: operator-set wavefront knobs (temperature, timeouts, model id) must reach the soldier
#   - USER/LOGNAME/COLORTERM: harmless niceties (git identity hint, truecolor rendering)
_JAIL_ENV_PASS_KEYS = ("LANG", "LANGUAGE", "USER", "LOGNAME", "COLORTERM")
_JAIL_ENV_PASS_PREFIXES = ("LC_", "WAVEFRONT_")


def wavefront_jail_env() -> dict:
    """The env dict passed to ptyd_client.spawn for the JAILED soldier (SANDBOX_PLAN §3.4).

    An ALLOWLIST built as an INDEPENDENT literal dict (NOT a mutation of `_agent_env()`'s shared
    output — HA-T-S-H asserts this). Start from EMPTY and copy through ONLY the allowlisted host
    keys, then pin the jail-specific values. Anything not allowlisted — every API key/token in the
    spawner's environment — simply never reaches the soldier. This is strictly stronger than the
    old denylist strip, which leaked any secret it didn't name (e.g. KIMI_API_KEY). bwrap's
    `--clearenv` + per-key `--setenv` in `bwrap_argv` is the SECOND wall; this dict is the first.
    HOME=/workspace so git/pip/~/.cache resolve to a real in-jail path (host /home is not bound);
    WAVEFRONT_SESSIONS_ROOT=/transcripts → the durable rw bind, not the disposable box.
    """
    src = os.environ
    env = {k: v for k, v in src.items()
           if k in _JAIL_ENV_PASS_KEYS or k.startswith(_JAIL_ENV_PASS_PREFIXES)}
    env["TERM"] = src.get("TERM") or "xterm-256color"
    env["SHELL"] = "/bin/bash"
    env["HOME"] = "/workspace"
    env["GIT_EDITOR"] = "true"   # a stray `git` in a bash-tool never hangs waiting on an editor
    # Git identity — env overrides any gitconfig, so `git commit` works with no gitconfig at all.
    env["GIT_AUTHOR_NAME"] = "wavefront-soldier"
    env["GIT_AUTHOR_EMAIL"] = "soldier@wavefront.local"
    env["GIT_COMMITTER_NAME"] = "wavefront-soldier"
    env["GIT_COMMITTER_EMAIL"] = "soldier@wavefront.local"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    # Locale — setdefault so an explicit host LANG still wins; C.UTF-8 is verified present.
    env.setdefault("LANG", "C.UTF-8")
    # Stop host-username leak: getpass.getuser() uses env first; pin to in-jail name.
    env["USER"] = "soldier"
    env["LOGNAME"] = "soldier"
    # Offline pip defaults (meaningful once wheelhouse bind lands; harmless before).
    env["PIP_NO_INDEX"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_FIND_LINKS"] = "/wheelhouse"
    # A FIXED system PATH (/opt/arena-tools first, then venv) — do NOT inherit the host PATH:
    # its entries point at host-only dirs (~/.local, NVM, .opencode, …) not bound into the jail.
    venv_bin = str(Path(config.WAVEFRONT_VENV_DIR) / "bin")
    env["PATH"] = os.pathsep.join(["/opt/arena-tools", venv_bin, "/usr/local/bin", "/usr/bin", "/bin"])
    # Jail-correct wavefront endpoints (override any inherited WAVEFRONT_* of the same name).
    env["WAVEFRONT_MODEL_BASE_URL"] = config.WAVEFRONT_MODEL_BASE_URL
    env["WAVEFRONT_SESSIONS_ROOT"] = "/transcripts"
    return env


# --- the bwrap (+ optional cgroup scope) argv — PURE, no I/O ------------------------------

def bwrap_argv(
    inner_argv: Iterable[str],
    box,
    *,
    env: Optional[dict] = None,
    transcripts_dir=None,
    crew_bin_dir=None,
    crew_state_dir=None,
    unshare_net: bool = True,
    model_sock=None,
    cgroup_scope: bool = False,
    scope_name: Optional[str] = None,
    etc_passwd=None,
    etc_group=None,
    etc_hosts=None,
    wheelhouse_dir=None,
    toolbox_dir=None,
    scripts_dir=None,
) -> list:
    """Return the full `[bwrap …, *inner_argv]` invocation that jails the wavefront soldier — PURE
    (no I/O), importable by `actions.py` without tripping the AST gate (SANDBOX_PLAN §A).

    The jail sees ONLY: a rw `/workspace` (the validated $BOX), a read-only system, `/tmp`,
    `/transcripts` (rw, durable), and the bound wavefront source + venv at their REAL paths. NO
    `/home`, no path up to the repo (closes R1). `--clearenv` + a `--setenv` per allowlisted key
    from `env` means even a mis-built spawn-env dict cannot leak a token into the jail.

    NETWORK (closes R2, SANDBOX_PLAN §F): with `unshare_net` the jail gets its OWN empty net
    namespace — a fresh private loopback with NOTHING else, so the incident's `curl 127.0.0.1:8031`
    hits the jail's own (empty) loopback and is refused, and there is NO route off-box (no general
    egress). When `model_sock` (a host-side UNIX socket bridged to the model by `start_model_bridge`)
    is given, the inner command first backgrounds a per-jail `socat` that exposes ONLY 127.0.0.1:<port>
    inside the netns, forwarding it across that UNIX socket to the host model — so the soldier reaches
    the model and NOTHING else. (This deny-all-then-forward-one approach is strictly stronger than
    `slirp4netns --disable-host-loopback`, which still grants general internet egress — failing the
    §F "no general egress" assertion. `slirp4netns` remains available as the single swap point.)
    """
    env = wavefront_jail_env() if env is None else env
    wavefront_src = config.WAVEFRONT_SRC_DIR                     # …/holo_army/wavefront (editable finder maps here)
    venv = config.WAVEFRONT_VENV_DIR                         # …/holo_army/.venv

    argv: list = []
    if cgroup_scope:
        # cgroup OUTSIDE the jail (verified to layer cleanly): caps mem/cpu/pids host-side, so the
        # jailed soldier can't OOM the host or fork-bomb it (SANDBOX_PLAN §C). TasksMax, NOT PidsMax
        # (verified: systemd-run rejects PidsMax). A `--unit` name (when given) lets a caller — and
        # HA-T-S-C — read the enforced limit back HOST-SIDE (`systemctl --user show <scope>
        # -p MemoryMax`, or the scope's `memory.max`); the limit is NOT readable INSIDE the jail
        # (under --unshare-pid --proc /proc the cgroup sysfs path is not present — verified).
        argv += ["systemd-run", "--user", "--scope", "--quiet"]
        if scope_name:
            argv += ["--unit", str(scope_name)]
        argv += ["-p", f"MemoryMax={config.ARENA_MEM}",
                 "-p", f"CPUQuota={config.ARENA_CPU}%",
                 "-p", f"TasksMax={config.ARENA_TASKS}", "--"]

    argv += ["bwrap", "--clearenv"]
    for k, v in env.items():
        argv += ["--setenv", k, str(v)]
    argv += [
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf",
        "--bind", str(box), "/workspace",               # the VALIDATED, resolved box (§3.3)
    ]
    # Synthetic /etc files — host files are NEVER bound (would leak account names).
    if etc_passwd is not None:
        argv += ["--ro-bind", str(etc_passwd), "/etc/passwd"]
    if etc_group is not None:
        argv += ["--ro-bind", str(etc_group), "/etc/group"]
    if etc_hosts is not None:
        argv += ["--ro-bind", str(etc_hosts), "/etc/hosts"]
    if transcripts_dir is not None:
        argv += ["--bind", str(transcripts_dir), "/transcripts"]
    # The crew bin/ scripts + their state dir, so a jailed soldier can run `{cmd} join/log/...`
    # in-jail (the scripts bake in absolute host paths — bind BOTH, SANDBOX_PLAN §4.2).
    if crew_bin_dir is not None:
        argv += ["--ro-bind", str(crew_bin_dir), "/workspace/.crew/bin"]
    if crew_state_dir is not None:
        argv += ["--bind", str(crew_state_dir), "/workspace/.crew/state"]
        # bin/ usually lives INSIDE the state dir: without this later ro mount the very same
        # host files would be writable through /workspace/.crew/state/bin (a bind's ro flag is
        # per mount point, not per inode) — and un-jailed roles exec those wrappers on the host.
        if crew_bin_dir is not None:
            try:
                rel = Path(crew_bin_dir).resolve().relative_to(Path(crew_state_dir).resolve())
            except ValueError:
                rel = None
            if rel is not None and str(rel) != ".":
                argv += ["--ro-bind", str(crew_bin_dir), f"/workspace/.crew/state/{rel.as_posix()}"]
    if model_sock is not None:
        # The host-side model bridge socket — its dir (containing ONLY the socket) is rw-bound so
        # the per-jail socat can UNIX-CONNECT to it across the netns boundary (§F).
        argv += ["--bind", str(Path(model_sock).parent), "/run/arena"]
    # Offline wheelhouse — conditional: only bind when provisioned (fresh box spawns without it).
    if wheelhouse_dir is not None:
        argv += ["--ro-bind", str(wheelhouse_dir), "/wheelhouse"]
    # ripgrep toolbox — conditional bind at a fresh mountpoint (cannot sub-bind under ro /usr).
    if toolbox_dir is not None:
        argv += ["--ro-bind", str(toolbox_dir), "/opt/arena-tools"]
    # Crew scripts (probe.sh, invariant.sh) — bound ro at /opt/arena-scripts.
    if scripts_dir is not None:
        argv += ["--ro-bind", str(scripts_dir), "/opt/arena-scripts"]
    argv += [
        "--ro-bind", wavefront_src, wavefront_src,              # editable finder MAPPING points here
        "--ro-bind", venv, venv,                        # the venv (NOT the whole holo_army tree)
        "--tmpfs", "/tmp",
        "--proc", "/proc",
        "--dev", "/dev",
        "--chdir", "/workspace",
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-uts",
        "--new-session",
    ]
    if unshare_net:
        argv += ["--unshare-net"]                       # own empty netns: R2 closed, no egress

    inner = list(inner_argv)
    if model_sock is not None and unshare_net:
        # Background a per-jail forwarder exposing ONLY 127.0.0.1:<port> in the netns → the host
        # model, then exec the real soldier. socat is in the ro-bound /usr; lo is already up.
        _host, port = model_endpoint()
        sockname = Path(model_sock).name
        fwd = (
            f"socat TCP-LISTEN:{port},bind=127.0.0.1,fork,reuseaddr "
            f"UNIX-CONNECT:/run/arena/{shlex.quote(sockname)} >/dev/null 2>&1 &\n"
            f"exec {shlex.join(inner)}"
        )
        inner = ["/bin/sh", "-c", fwd]
    argv += inner
    return argv


# --- network isolation: own netns forwarding ONLY :8090 (SANDBOX_PLAN §F) ----------------

def net_tool_available() -> bool:
    """True iff the chosen net-isolation tool (`socat`, used for the per-jail :model bridge) is
    present. The §F test SKIPS LOUDLY when this is False — never silently passes (mirrors the
    bwrap-absent skip discipline). bwrap's own `--unshare-net` (which closes R2 + denies egress)
    needs no extra tool; socat is needed only to RE-EXPOSE the one allowed socket (:8090)."""
    return shutil.which("socat") is not None


def start_model_bridge(sock_path, *, model_host: Optional[str] = None,
                       model_port: Optional[int] = None) -> subprocess.Popen:
    """Start the HOST-side half of the :model bridge: a `socat` serving a UNIX-domain socket at
    `sock_path` and forwarding every connection to the host model (config.WAVEFRONT_MODEL_BASE_URL).

    The jail's per-jail forwarder (see `bwrap_argv`) UNIX-CONNECTs to this socket across the netns
    boundary — UNIX sockets are filesystem objects, so they cross net namespaces a TCP socket can't.
    The result: the ONLY thing the jailed soldier can reach off its private loopback is the model.
    Returns the Popen so the caller kills it on crew teardown; raises if socat is missing.
    """
    if not net_tool_available():
        raise RuntimeError("socat not installed — cannot bridge the model into the jail netns")
    host, port = model_endpoint()
    model_host = model_host or host
    model_port = model_port or port
    sock = Path(sock_path)
    sock.parent.mkdir(parents=True, exist_ok=True)
    if sock.exists() or sock.is_symlink():
        sock.unlink()
    return subprocess.Popen(
        ["socat", f"UNIX-LISTEN:{sock},fork,reuseaddr,mode=0600",
         f"TCP:{model_host}:{model_port}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def prepare_jail_net(crew_id: str, slot: str = ""):
    """Create a bridge socket dir + start the host bridge. Returns `(sock_path, bridge_proc)`;
    pass `sock_path` as `bwrap_argv(model_sock=…)` and kill `bridge_proc` on teardown. Lives
    under CREW_RUNS_DIR (gitignored), NOT the disposable box.

    `slot` MUST be unique per soldier in a crew (e.g. the role code). Each soldier gets its OWN
    socket at net/<slot>/model.sock + a dedicated host bridge. This is load-bearing: a crew
    spawns this once per soldier, and `start_model_bridge` unlinks any stale path before it
    listens — so if two soldiers shared one net/model.sock, the 2nd spawn would unlink the 1st's
    live socket, orphaning that bridge on a dead inode and breaking the first soldier's model
    access. (Observed: the auditor's spawn clobbered the coder's bridge; the auditor's own first
    model call then hit the broken socket and wavefront crashed before joining.) Empty slot keeps the
    legacy flat path for back-compat with single-soldier callers/tests."""
    sock_dir = Path(config.CREW_RUNS_DIR) / str(crew_id) / "net"
    if slot:
        sock_dir = sock_dir / str(slot)
    sock_dir.mkdir(parents=True, exist_ok=True)
    sock_path = sock_dir / "model.sock"
    proc = start_model_bridge(sock_path)
    return str(sock_path), proc
