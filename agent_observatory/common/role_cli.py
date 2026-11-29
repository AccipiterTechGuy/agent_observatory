#!/usr/bin/env python3
"""common/role_cli.py — THE role-command dispatcher behind every train run's and crew's
``bin/<role>`` (``bin/coder log "…"``, ``bin/auditor verdict PASS "…"``,
``bin/supervisor landing-check`` …), and the writer that installs it.

It replaces the two generated bash dispatchers (``conveyor_engine/runs.py
_TRAIN_DISPATCHER`` and ``crew/manifest.py _CREW_DISPATCHER``), which needed bash,
``flock(1)``, GNU ``date -Iseconds`` and ``realpath -m`` — so no run could even ``join`` on
macOS or Windows. This module is stdlib-only and behaves byte-identically to them on Linux:
same arguments, exit codes, stdout/stderr text, log lines and side files
(``tests/test_role_cli_parity.py`` runs the old bash text side by side to prove it). The one
addition is :data:`TEXT_FILE_FLAG` — text read from a file, for the 8,191-character cmd.exe
line a Windows ``.cmd`` launcher is held to; a command line without it is untouched.

Two halves:

* **The dispatcher** (:func:`main`) — run as a script, never imported by a role. Every
  subcommand of both bash dispatchers lives here; ``argv[0]`` picks the flavour (``train`` or
  ``crew``), the rest is exactly the argv the bash dispatcher took. Appends take the run's
  ``.train.lock`` / ``.crew.lock`` through :func:`observatory.platform.make_file_lock` — on
  POSIX the very lock ``flock(1)`` takes, so a bash script still running in an older run and
  this dispatcher exclude each other.
* **The writer** (:func:`install_lib`, :func:`write_launcher`, :func:`role_command`) — what
  ``conveyor_engine.runs.write_run_cli`` and ``crew.manifest.write_crew_cli`` call to lay a run's
  ``bin/`` out.

Every run is self-contained and frozen at creation, exactly like the bash scripts were: the
writer COPIES this file to ``bin/lib/role_cli.py`` and the platform package it needs to
``bin/lib/observatory/platform/`` (stdlib-only on import), and each launcher runs that copy.
So a later change here never reaches a run already in flight, a reaped worktree never
strands one, and a jailed crew soldier — who sees only ``/workspace`` — finds its dispatcher
through the read-only ``/workspace/.crew/bin`` bind like it found the bash one.
"""
from __future__ import annotations

import codecs
import datetime as _dt
import os
import re
import stat
import sys
import time
from pathlib import Path

#: Where a run's ``bin/`` keeps its frozen copy of this module + the platform package.
LIB_DIR = "lib"
SCRIPT_NAME = "role_cli.py"

#: The lock file each flavour's appends serialise on (unchanged from the bash dispatchers).
_LOCK_NAME = {"train": ".train.lock", "crew": ".crew.lock"}


# ================================================================== the dispatcher

def _iso() -> str:
    """What ``date -Iseconds`` prints: local time, numeric offset with a colon, no
    microseconds — the stamp ``normalize._ENTRY_RE`` and every log reader parse."""
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _b(text: str) -> bytes:
    # argv arrives fs-decoded (surrogateescape on POSIX): this hands back the exact bytes the
    # caller passed, which is what bash's printf wrote.
    return text.encode("utf-8", "surrogateescape")


def _s(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def _out(text: str) -> None:
    sys.stdout.buffer.write(_b(text))
    sys.stdout.buffer.flush()


def _err(text: str) -> None:
    sys.stderr.buffer.write(_b(text))
    sys.stderr.buffer.flush()


def _read(path: str):
    """The file's bytes, or ``None`` when it cannot be read (bash's ``2>/dev/null``)."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _lines(data: bytes) -> list:
    """Split on ``\\n`` only, as sed/awk/tail do, keeping each line's terminator; a last line
    with no newline stays a (terminator-less) line."""
    parts = data.split(b"\n")
    lines = [p + b"\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _bare(line: bytes) -> bytes:
    """A line without its terminator — ``\\r\\n`` as well as ``\\n``: crew.md is written in text
    mode, so on Windows its lines end in CRLF, and the front-matter markers (``---``,
    ``engine:``) must still match there. Linux never writes a CR, so nothing changes there."""
    line = line[:-1] if line.endswith(b"\n") else line
    return line[:-1] if line.endswith(b"\r") else line


def _head(data, n: int) -> bytes:          # sed -n '1,<n>p'
    return b"".join(_lines(data)[:n]) if data else b""


def _tail(data, n: int) -> bytes:          # tail -n <n>
    return b"".join(_lines(data)[-n:]) if data else b""


def _sed_values(path: str, key: str, value_re: str) -> str:
    """``sed -n 's/.*"<key>": *<value_re>.*/\\1/p' <path>`` — every matching line's capture,
    newline-joined, as ``$(…)`` would hand it back (trailing newlines stripped)."""
    data = _read(path)
    if data is None:
        return ""
    pat = re.compile(rb'.*"' + re.escape(key.encode()) + rb'": *' + value_re.encode())
    found = []
    for line in _lines(data):
        m = pat.match(line.rstrip(b"\n"))
        if m:
            found.append(m.group(1))
    return _s(b"\n".join(found)).rstrip("\n")


def _strip_sep(p: str) -> str:
    stripped = p.rstrip("/" + os.sep)
    return stripped or p[:1]


def _basename(p: str) -> str:              # basename "$p"
    return os.path.basename(_strip_sep(p)) or _strip_sep(p)


def _dirname(p: str) -> str:               # dirname "$p"
    return os.path.dirname(_strip_sep(p)) or "."


def _platform():
    import observatory.platform as platform
    return platform


def role_command(run_dir, token: str) -> str:
    """The command an agent types to run role ``token`` of the run/crew at ``run_dir``:
    ``<run_dir>/bin/<token>`` on Linux and macOS, ``<run_dir>\\bin\\<token>.cmd`` on Windows.
    The OS decision is :func:`observatory.platform.current_os`'s, never a local probe."""
    if _platform().current_os() == "windows":
        return f"{run_dir}\\bin\\{token}.cmd"
    return f"{run_dir}/bin/{token}"


def long_text_note(cmd: str) -> str:
    """The briefing section that tells an agent how to hand over LONG text — only where the role
    command is a ``.cmd`` launcher (Windows; see :data:`TEXT_FILE_FLAG`). ``""`` on Linux and
    macOS, where an argument is good for ~128 KiB and the briefings stay as they were."""
    if _platform().current_os() != "windows":
        return ""
    return ("\n## Long text (Windows)\n"
            "Every role command runs through cmd.exe, which cuts a command line at 8,191 characters "
            "and\nmangles text that holds double quotes. Text that may be long or quote-heavy (a "
            "verdict\nreason, blocker, summary or note over ~2,000 characters) goes in a file: write "
            "it, then pass\n`--text-file <path>` IN PLACE of the quoted text — "
            f"`{cmd} verdict NEEDS_FIX --text-file <path>`,\n"
            f"`{cmd} done --text-file <path>`, `{cmd} blocker --text-file <path>`, … "
            "(`--text-file -` reads stdin).\n")


def long_text_hint() -> str:
    """The one-line form of :func:`long_text_note` for a typed nudge (leading space included);
    ``""`` off Windows, so a Linux/macOS nudge is unchanged."""
    if _platform().current_os() != "windows":
        return ""
    return " Long text: write it to a file and pass `--text-file <path>` in place of the quoted text."


class _Usage(Exception):
    """A bash ``echo … >&2; exit <code>``: the message (newline included) and the code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class _Dispatch:
    """One invocation: the baked flags (``--dir/--role/--name`` …) plus the subcommand."""

    def __init__(self, kind: str, opts: dict) -> None:
        self.kind = kind
        self.dir = opts.get("dir", "")
        self.role = opts.get("role", "")
        self.name = opts.get("name", "")
        self.work_order = opts.get("work-order", "")
        self.obs_root = opts.get("obs-root", "")
        self.log = f"{self.dir}/log.md"
        self.lock = f"{self.dir}/{_LOCK_NAME[kind]}"

    # ---- the one writer ------------------------------------------------------------
    def emit(self, text: str) -> None:
        """Append ``[<iso>] <name> (<role>): <text>`` under the run's lock (the stamp is taken
        INSIDE the lock, as the bash subshell did, so log order is stamp order)."""
        with open(self.lock, "ab") as lk:
            with _platform().make_file_lock().hold(lk):
                line = f"[{_iso()}] {self.name} ({self.role}): {text}\n"
                with open(self.log, "ab") as fh:
                    fh.write(_b(line))

    def _path(self, *parts: str) -> str:
        return "/".join((self.dir,) + parts)

    def _file_has(self, rel: str, needle: bytes) -> bool:      # grep -q '<needle>' <file>
        data = _read(self._path(rel))
        return data is not None and needle in data

    def _status_tail(self) -> None:
        _out("--- recent log ---\n")
        sys.stdout.buffer.write(_tail(_read(self.log), 25))
        sys.stdout.buffer.flush()


# ------------------------------------------------------------------ train subcommands

#: ``^\[[^]]*\] [^(]*\((auditor|operator)\): CODER SWITCH:`` — the switch line, anchored.
_SWITCH_RE = re.compile(rb"^\[[^]]*\] [^(]*\((auditor|operator)\): CODER SWITCH:")

_TRAIN_COMMANDS = ("join|log|done|verdict|blocker|blocker-real|blocker-overruled|blocker-hold|"
                   "question|switch-coder|landed|landing-check|queue-restart|status")


def _arg(args: list, i: int, default: str = "") -> str:
    """``${N:-default}`` — an empty argument counts as missing, exactly like bash's ``:-``."""
    return args[i] if len(args) > i and args[i] != "" else default


class _Train(_Dispatch):

    def switched(self) -> bool:
        data = _read(self.log)
        return data is not None and any(_SWITCH_RE.match(line) for line in _lines(data))

    def obs_repo(self) -> bool:
        """True iff this run's card repo IS the observatory's repo — the only runs whose
        landing restarts the observatory. An unreadable repo_root counts as yes."""
        repo = _sed_values(self._path("run.json"), "repo_root", r'"([^"]*)"').split("\n")[0]
        if not repo:
            return True
        if repo.startswith("~"):
            repo = (os.environ.get("HOME") or os.path.expanduser("~")) + repo[1:]
        return (os.path.normcase(os.path.realpath(repo))
                == os.path.normcase(os.path.realpath(self.obs_root)))

    def run(self, cmd: str, args: list) -> int:
        if (self.role == "coder" and cmd not in ("status", "popups", "")
                and self._file_has("run.json", b'"coder_switch"')):
            raise _Usage("train: this run switched to coder 2 — coder 1 is stopped; "
                         "do not log anything more\n")
        if cmd == "popups":
            # READ-ONLY, any role (card 2026-11-28). Not in the usage line below, which stays
            # byte-identical to the retired bash dispatcher's (tests/test_role_cli_parity.py).
            return self.cmd_popups(cmd, args) or 0
        handler = getattr(self, "cmd_" + cmd.replace("-", "_"), None) if cmd else None
        if handler is None or cmd not in _TRAIN_COMMANDS.split("|"):
            raise _Usage(f"train: unknown command '{cmd}' ({_TRAIN_COMMANDS})\n")
        return handler(cmd, args) or 0

    def cmd_join(self, cmd, args):
        self.emit("joined, ready.")

    def cmd_log(self, cmd, args):
        self.emit(_arg(args, 0, "(no text)"))

    def cmd_done(self, cmd, args):
        # THE WORKER HANDOFF — a non-gate role completes its turn ONLY on this line; the
        # `DONE:` prefix is anchored at the start of the entry text, like `DECISION:`.
        summary = _arg(args, 0)
        if not summary:
            raise _Usage('usage: done "summary of what you finished"\n')
        self.emit(f"DONE: {summary}")

    def cmd_verdict(self, cmd, args):
        kind, reason = _arg(args, 0), _arg(args, 1)
        if kind not in ("PASS", "NEEDS_FIX", "FAIL"):
            raise _Usage('usage: verdict PASS|NEEDS_FIX|FAIL "reason"\n')
        self.emit(f"DECISION: {kind} — {reason}")

    def cmd_blocker(self, cmd, args):
        self.emit(f"BLOCKER: {_arg(args, 0, '(no reason)')}")

    def _supervisor_only(self, what: str) -> None:
        if self.role != "supervisor":
            raise _Usage(f"train: {what}\n")

    def cmd_blocker_real(self, cmd, args):
        # T4a SU adjudication — supervisor-only: the two rulings on an open BLOCKER.
        self._supervisor_only(f"{cmd} is a supervisor-only adjudication command")
        self.emit(f"ADJUDICATION: REAL — {_arg(args, 0, '(no reason)')}")

    def cmd_blocker_overruled(self, cmd, args):
        self._supervisor_only(f"{cmd} is a supervisor-only adjudication command")
        self.emit(f"ADJUDICATION: OVERRULED — {_arg(args, 0, '(no ruling)')}")

    def cmd_blocker_hold(self, cmd, args):
        # The THIRD ruling: the blocker is REAL but an operator ruling can clear it; the ruling
        # then goes VERBATIM to the role named here (--to CO|SU, default CO).
        self._supervisor_only("blocker-hold is a supervisor-only adjudication command")
        usage = 'usage: blocker-hold [--to CO|SU] "<what the operator must decide>"\n'
        to = "CO"
        if _arg(args, 0) == "--to":
            to = _arg(args, 1)
            if len(args) >= 2:            # bash `shift 2 || true`: a lone --to shifts nothing
                args = args[2:]
        if to not in ("CO", "SU"):
            raise _Usage(usage)
        question = _arg(args, 0)
        if not question:
            raise _Usage(usage)
        self.emit(f"ADJUDICATION: HOLD (ruling goes to {to}) — {question}")

    def cmd_question(self, cmd, args):
        # `question --operator "<q>"` asks the OPERATOR (the engine HOLDS the run until an
        # OPERATOR RULING lands); a plain question keeps its ordinary routing.
        if _arg(args, 0) == "--operator":
            q = _arg(args, 1)
            if not q:
                raise _Usage('usage: question --operator "what the operator must decide"\n')
            self.emit(f"QUESTION: OPERATOR: {q}")
        else:
            self.emit(f"QUESTION: {_arg(args, 0, '(no question)')}")

    def cmd_landed(self, cmd, args):
        # LANDING GATE — supervisor-only. Writes .landed (the autoclose sweep's "nothing left to
        # protect"). Refused before ✅ SHIPPED; the loop records the ship within a poll of the
        # PASS verdict, so wait it out (TRAIN_LANDED_WAIT_S is the ops/test door on that wait).
        self._supervisor_only("landed is a supervisor-only command")
        try:
            tries = int(float(os.environ.get("TRAIN_LANDED_WAIT_S") or "60"))
        except ValueError:
            tries = 0
        shipped = False
        for _ in range(tries):
            if self._file_has("run.json", b'"status": "shipped"'):
                shipped = True
                break
            time.sleep(1)
        if not shipped:
            raise _Usage("train: this run has not SHIPPED — file your PASS verdict first, "
                         "then run 'landed'\n")
        with open(self._path(".landed"), "wb") as fh:
            fh.write(_b(_iso() + "\n"))
        self.emit("LANDED — landing checklist complete; this run's panes may close now "
                  "(the next train departs once they do).")
        _out("landing signed off — your panes close on the next sweep; the next train departs "
             "once they are closed\n")

    def cmd_landing_check(self, cmd, args):
        # THE RESTART GUARD: is any OTHER run departing or running right now, on ANY lane? Every
        # lane's conveyor engine lives INSIDE the observatory, so restarting it would kill that
        # run's engine mid-flight. Only an observatory-repo run has anything to guard.
        if not self.obs_repo():
            _out(f"NOT YOURS — this run's repo is not the observatory's ({self.obs_root}): "
                 "its landing never\n"
                 "restarts the observatory, so there is nothing to check or queue. "
                 "Deploy-verify your\n"
                 "project's own service only (if it has one) and leave the observatory alone.\n")
            return 0
        held = ""
        parent, me = _dirname(self.dir), _basename(self.dir)
        for lock in (f"{parent}/.active.json", f"{parent}/.active.lane2.json",
                     f"{parent}/.active.lane3.json"):
            if not os.path.isfile(lock):
                continue
            rid = _sed_values(lock, "run_id", r'"([^"]*)"')
            pid = _sed_values(lock, "pid", r"([0-9]*)")
            # `kill -0 "$pid"` — the stdlib probe, not psutil: this may run on a bare interpreter
            if rid and rid != me and re.fullmatch(r"[0-9]+", pid) \
                    and _platform().make_pid_probe().alive(int(pid)):
                held += f" run {rid} (pid {pid}, {_basename(lock)});"
        if held:
            _out(f"HOLD —{held} departing/running. Do NOT restart the observatory now: it would "
                 "kill\n"
                 "that run's in-memory conveyor engine. QUEUE the restart instead:\n"
                 f"  {role_command(self.dir, 'supervisor')} queue-restart\n"
                 "The engine restarts the observatory by itself the moment no lane is departing "
                 "or\n"
                 "running, and logs it in this run's log. Say so in your verdict / log.\n")
            return 3
        _out("SAFE — no other run is departing/running; the deploy-restart may proceed.\n")
        return 0

    def cmd_queue_restart(self, cmd, args):
        # R1 — the restart a HOLD forbids right now is QUEUED, never skipped: the autofeed
        # performs it once no lane is departing/running (and no lane departs while it is queued).
        self._supervisor_only("queue-restart is a supervisor-only command")
        if not self.obs_repo():
            raise _Usage(f"train: queue-restart refused — this run's repo is not the "
                         f"observatory's ({self.obs_root});\n"
                         "its landing never restarts the observatory\n")
        q = f"{_dirname(self.dir)}/.restart_pending.json"
        if os.path.isfile(q):
            queued = _sed_values(q, "run_id", r'"([^"]*)"')
            _out(f"an observatory restart is already queued ({queued}) — it serves this run too\n")
        else:
            body = ('{\n'
                    f'  "run_id": "{_basename(self.dir)}",\n'
                    f'  "requested_at": "{_iso()}",\n'
                    f'  "requested_ts": {int(time.time())}\n'
                    '}\n')
            with open(q + ".tmp", "wb") as fh:
                fh.write(_b(body))
            os.replace(q + ".tmp", q)
            _out("observatory restart QUEUED — the engine performs it once no lane is "
                 "departing/running\n")
        self.emit("RESTART QUEUED — landing-check said HOLD; the engine restarts the observatory "
                  "once no lane is departing or running.")

    def cmd_switch_coder(self, cmd, args):
        # The auditor hands the run to the SECOND CODER (CO2) — BEFORE filing the NEEDS_FIX that
        # sends the work back. Auditor-only, a reason is required, refused when the run has no
        # CO2 (no bin/coder2), and ONCE per run.
        if self.role != "auditor":
            raise _Usage("train: switch-coder is an auditor-only command\n")
        reason = _arg(args, 0)
        if not reason:
            raise _Usage('usage: switch-coder "<why coder 1 cannot finish>"\n')
        if not os.access(self._path("bin", "coder2"), os.X_OK):
            raise _Usage("train: switch-coder refused — this run has no second coder "
                         "(the card's loadout sets no CO2)\n")
        if self.switched():
            raise _Usage("train: switch-coder refused — this run already switched to coder 2 "
                         "(once per run)\n")
        self.emit(f"CODER SWITCH: {reason}")
        _out("switched: coder 2 takes over at the next coder step — now file your verdict "
             "as usual\n")

    def cmd_status(self, cmd, args):
        _out(f"=== train run {self.dir} ===\n")
        sys.stdout.buffer.write(_head(_read(self._path("run.json")), 40))
        self._status_tail()

    def cmd_popups(self, cmd, args):
        """``bin/supervisor popups [N]`` — READ-ONLY: the run's pop-up log (``popups.jsonl``,
        written by the engine — ``common/popup_log.py``): every pop-up the guard saw on this
        run's panes, every write it refused, every hold, and every DELIVERED / NOT DELIVERED,
        one line each, with the saved screen's path. ``N``: only the last N."""
        import json
        n = _arg(args, 0)
        if n and not n.isdigit():
            raise _Usage("train: popups takes an optional count, e.g. `popups 20`\n")
        data = _read(self._path("popups.jsonl"))
        rows = []
        for raw in _lines(data) if data is not None else []:
            try:
                row = json.loads(_s(_bare(raw)))
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        if n:
            rows = rows[-int(n):]
        _out(f"=== pop-ups of train run {self.dir} (popups.jsonl) ===\n")
        if not rows:
            _out("no pop-ups logged for this run\n")
            return 0
        for row in rows:
            _out(_popup_row(row) + "\n")
        return 0


def _popup_row(row: dict) -> str:
    """One pop-up log line as text (the same shape as ``common.popup_log.format_line``)."""
    t = str(row.get("time") or "")[11:19] or "?"
    who = f"{row.get('role') or '?'} {row.get('cli') or ''}".strip()
    ver = f" {row['cli_version']}" if row.get("cli_version") else ""
    count = f" x{row['count']}" if row.get("count") else ""
    reason = f" — {row['reason']}" if row.get("reason") else ""
    shot = f"\n      screen: {row['screen']}" if row.get("screen") else ""
    return (f"{t}  {who}{ver} [{row.get('system') or '?'}] pane {row.get('pane') or '?'}: "
            f"{row.get('what') or '?'} -> {row.get('decision') or '?'}{count}{reason}{shot}")


# ------------------------------------------------------------------- crew subcommands

_CREW_COMMANDS = "join|log|done|verdict|blocker|question|msg|take|directive|status"


class _Crew(_Dispatch):

    def crew_engine(self) -> str:
        """The crew's REAL engine, read straight off crew.md's own front matter — never a
        caller-supplied flag (a baked ``--engine`` could be forged by calling the dispatcher
        directly; crew.md is what every engine itself trusts)."""
        data = _read(self._path("crew.md"))
        fm = 0
        for line in _lines(data or b""):
            line = _bare(line)
            if re.fullmatch(rb"---\s*", line):
                fm += 1
                continue
            if fm == 1 and line.startswith(b"engine:"):
                return _s(re.sub(rb"^engine:[ \t]*", b"", line))
        return ""

    def _routing_refused(self, what: str) -> None:
        if self.crew_engine() == "C":
            raise _Usage(f"crew: '{what}' is not available on this crew — all routing goes "
                         "through the engine, no pane addresses another\n")

    def run(self, cmd: str, args: list) -> int:
        handler = getattr(self, "cmd_" + cmd, None) if cmd else None
        if handler is None or cmd not in _CREW_COMMANDS.split("|"):
            raise _Usage(f"crew: unknown command '{cmd}' ({_CREW_COMMANDS})\n")
        return handler(cmd, args) or 0

    def cmd_join(self, cmd, args):
        self.emit("joined, ready.")

    def cmd_log(self, cmd, args):
        self.emit(_arg(args, 0, "(no text)"))

    def cmd_done(self, cmd, args):
        summary = _arg(args, 0)
        if not summary:
            raise _Usage('usage: done "summary of what you finished"\n')
        self.emit(f"DONE: {summary}")

    def cmd_verdict(self, cmd, args):
        kind, reason = _arg(args, 0), _arg(args, 1)
        if kind not in ("PASS", "NEEDS_FIX", "FAIL", "REJECT"):
            raise _Usage('usage: verdict PASS|NEEDS_FIX|FAIL|REJECT "reason"\n')
        self.emit(f"DECISION: {kind} — {reason}")

    def cmd_blocker(self, cmd, args):
        self.emit(f"BLOCKER: {_arg(args, 0, '(no reason)')}")

    def cmd_question(self, cmd, args):
        self.emit(f"QUESTION: {_arg(args, 0, '(no question)')}")

    def cmd_msg(self, cmd, args):
        self._routing_refused("msg")
        to, body = _arg(args, 0), _arg(args, 1)
        if not to:
            raise _Usage('usage: msg <role> "text"\n')
        box = self._path("inbox", to)
        os.makedirs(box, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%dT%H%M%S")
        with open(f"{box}/{stamp}__from_{self.role}.md", "wb") as fh:
            fh.write(_b(body + "\n"))
        self.emit(f"@{to} {body}")

    def cmd_take(self, cmd, args):
        self.emit(f"taking {_arg(args, 0)} turn")

    def cmd_directive(self, cmd, args):
        self._routing_refused("directive")
        to, task = _arg(args, 0), _arg(args, 1)
        if not to:
            raise _Usage('usage: directive <role> "task"\n')
        self.emit(f"DIRECTIVE: @{to} {task}")

    def cmd_status(self, cmd, args):
        _out(f"=== crew {self.dir} ===\n")
        data = _read(self._path("crew.md"))
        if self.work_order:
            # This role comes AFTER the planner: the PLAN is its goal and the crew's ORIGINAL
            # GOAL TEXT is not fed to it (plan-file contract §3). Print the front matter with
            # the goal block REDACTED — the goal is a YAML block scalar, so it runs from
            # `goal:` to the next line starting in column 0 — and stop at the closing `---`
            # (the markdown body below repeats the goal raw).
            _out(f"work order: {self.work_order}\n"
                 "  ^ the PLAN is your goal — read that file. The crew's original goal text is\n"
                 "    deliberately not shown here: from the planner's handoff on, the plan IS "
                 "the goal.\n")
            kept, fm, skip = [], 0, False
            for raw in _lines(data or b""):
                line = _bare(raw)
                if line == b"---":
                    fm += 1
                    if fm == 2:
                        break
                    continue
                if fm == 1:
                    if line.startswith(b"goal:"):
                        skip = True
                        continue
                    if skip and line[:1] and not line[:1].isspace():
                        skip = False
                    if not skip:
                        kept.append(raw.rstrip(b"\n") + b"\n")
            sys.stdout.buffer.write(b"".join(kept[:40]))
        else:
            sys.stdout.buffer.write(_head(data, 40))
        self._status_tail()


# ------------------------------------------------------------------------- entry point

_FLAVOURS = {
    "train": (_Train, ("dir", "role", "name", "obs-root")),
    # --work-order: baked ONLY into the wrapper of a role that comes AFTER the planner; its
    # presence is what makes `status` serve the PLAN instead of the goal.
    "crew": (_Crew, ("dir", "code", "role", "name", "work-order")),
}


#: ``--text-file <path>`` stands in for ANY text argument (a verdict reason, a blocker, a ``done``
#: summary, a note): the dispatcher reads the text from the file (``-`` = stdin) instead of the
#: command line. On Windows every role command goes through a ``.cmd`` launcher, and cmd.exe cuts
#: a command line at 8,191 characters and re-parses embedded quotes — so long or quote-heavy text
#: can only travel this way. A command line without the flag is handled exactly as before.
TEXT_FILE_FLAG = "--text-file"


def _read_text_file(kind: str, path: str) -> str:
    """The text a ``--text-file`` names: the file's bytes (stdin for ``-``) with CRLF turned to LF
    — a log line ends in LF only — and the trailing newlines stripped, as ``$(cat file)`` would.
    A byte-order mark is honoured: Windows PowerShell 5.1's ``>`` writes UTF-16, Notepad may
    prefix UTF-8 with one; anything else is read as UTF-8, exactly like an argument."""
    if path == "-":
        data = sys.stdin.buffer.read()
    else:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            raise _Usage(f"{kind}: cannot read {TEXT_FILE_FLAG} {path}: {exc.strerror or exc}\n",
                         1) from None
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        data = _b(data.decode("utf-16", "replace"))
    elif data.startswith(codecs.BOM_UTF8):
        data = data[len(codecs.BOM_UTF8):]
    return _s(data.replace(b"\r\n", b"\n")).rstrip("\n")


def _expand_text_files(kind: str, args: list) -> list:
    """Every ``--text-file <path>`` pair in a command's arguments, replaced by that file's text."""
    out, i = [], 0
    while i < len(args):
        if args[i] != TEXT_FILE_FLAG:
            out.append(args[i])
            i += 1
            continue
        if i + 1 >= len(args) or args[i + 1] == "":
            raise _Usage(f"{kind}: {TEXT_FILE_FLAG} needs a file path (or - for stdin)\n")
        out.append(_read_text_file(kind, args[i + 1]))
        i += 2
    return out


def main(argv: list) -> int:
    """``role_cli.py <train|crew> [--flag value]... <command> [args]...`` → the exit code."""
    if not argv or argv[0] not in _FLAVOURS:
        _err("role_cli: first argument must be 'train' or 'crew'\n")
        return 2
    kind, rest = argv[0], list(argv[1:])
    cls, known = _FLAVOURS[kind]
    opts: dict = {}
    # bash: `while [[ "${1:-}" == --* ]]` — every leading --flag is consumed, an unknown one
    # ends the flags (and becomes the command, as it did there).
    while rest and rest[0].startswith("--") and rest[0][2:] in known:
        if len(rest) < 2:
            _err(f"{kind}: {rest[0]} needs a value\n")
            return 1
        opts[rest[0][2:]] = rest[1]
        rest = rest[2:]
    cmd, args = (rest[0], rest[1:]) if rest else ("", [])
    try:
        if TEXT_FILE_FLAG in args:
            args = _expand_text_files(kind, args)
        return cls(kind, opts).run(cmd, args)
    except _Usage as exc:
        _err(exc.message)
        return exc.code
    except OSError as exc:              # set -e: a failed write/mkdir ends the script, rc 1
        _err(f"{kind}: {exc}\n")
        return 1


# ======================================================================== the writer

def _chmod_x(p: Path) -> None:
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _write_atomic(path: Path, data: bytes, *, executable: bool = False) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    if executable:
        _chmod_x(path)


def _platform_src() -> Path:
    return Path(_platform().__file__).resolve().parent


def install_lib(bindir) -> Path:
    """Freeze this dispatcher + the platform package into ``<bindir>/lib/``; returns the
    dispatcher copy's path (what every launcher runs).

    ``lib/observatory/__init__.py`` is written EMPTY so the frozen copy is a regular package
    that wins over any other ``observatory`` an inherited path could offer. Only ``.py``
    sources are copied (no READMEs, no caches)."""
    lib = Path(bindir) / LIB_DIR
    pkg = lib / "observatory"
    src = _platform_src()
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        if "__pycache__" in rel.parts:
            continue
        dst = pkg / "platform" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(dst, path.read_bytes())
    _write_atomic(pkg / "__init__.py", b"")
    script = lib / SCRIPT_NAME
    _write_atomic(script, Path(__file__).resolve().read_bytes(), executable=True)
    return script


#: Where a jailed launcher looks for Python after the observatory's own base interpreter:
#: the jail binds /usr and /bin read-only, so the distro's python3 is visible there.
_JAIL_PYTHONS = ("/usr/bin/python3", "/bin/python3")


def interpreter(*, jailed: bool = False):
    """The Python every launcher execs: the observatory's own (``sys.executable``, so the
    dispatcher sees the same stdlib + psutil the observatory does).

    A JAILED soldier cannot see the observatory's venv — only the bound ``/usr``/``/bin`` — so
    its launcher gets a list to try in order: the real file behind the venv's interpreter (the
    base install the venv was made from), then the distro's ``python3`` (a base install outside
    ``/usr`` — pyenv, uv, a CI tool cache — is not visible in the jail). The frozen dispatcher is
    stdlib-only, so any Python 3 the jail can see runs it."""
    if not jailed:
        return sys.executable
    base = os.path.realpath(getattr(sys, "_base_executable", None) or sys.executable)
    return [base] + [p for p in _JAIL_PYTHONS if p != base]


def _flag_words(flags) -> list:
    return [f'{flag} "{value}"' for flag, value in flags]


def write_launcher(path, *, script, kind: str, flags=(), python=None, os_name=None) -> None:
    """Write ONE launcher at ``path`` (``bin/<role>``, or ``bin/train`` / ``bin/crew`` for the
    bare dispatcher): a ``#!/bin/sh`` script that execs ``python -I -B <script> <kind>`` with the
    baked ``--flag "value"`` pairs, then the caller's own arguments — and on Windows a sibling
    ``<path>.cmd`` doing the same with ``%*``.

    ``-I`` keeps an inherited ``PYTHONPATH``/``PYTHONHOME`` (or a user site) from changing what
    the dispatcher imports — the launcher runs from any fresh shell, with any environment. ``-B``
    keeps it from writing ``__pycache__`` into the run's ``bin/`` (read-only inside a jail).
    Values are baked inside double quotes; the callers strip ``" ' $ `` from them first."""
    path = Path(path)
    python = python or interpreter()
    os_name = os_name or _platform().current_os()
    if isinstance(python, (list, tuple)):
        # A candidate list (the jailed launcher): exec the first one that exists, then fall back
        # to whatever `python3` the environment's PATH offers.
        tail = " ".join(["-I", "-B", f'"{script}"', kind] + _flag_words(flags)) + ' "$@"'
        body = "#!/bin/sh\n" + "".join(
            f'[ -x "{py}" ] && exec "{py}" {tail}\n' for py in python) + f"exec python3 {tail}\n"
        _write_atomic(path, body.encode("utf-8"), executable=True)
        return
    words = [f'"{python}"', "-I", "-B", f'"{script}"', kind] + _flag_words(flags)
    _write_atomic(path, ("#!/bin/sh\nexec " + " ".join(words) + ' "$@"\n').encode("utf-8"),
                  executable=True)
    if os_name == "windows":
        line = " ".join(words).replace("%", "%%")
        _write_atomic(path.with_name(path.name + ".cmd"),
                      f"@{line} %*\r\n@exit /b %ERRORLEVEL%\r\n".encode("utf-8"))


if __name__ == "__main__":
    # A frozen copy finds its platform package beside it (bin/lib/observatory); run from the
    # source tree (common/role_cli.py) it finds the observatory root one level up.
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, _here if os.path.isdir(os.path.join(_here, "observatory"))
                    else os.path.dirname(_here))
    sys.exit(main(sys.argv[1:]))
