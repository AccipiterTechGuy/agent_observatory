#!/usr/bin/env python3
"""supervisor_status_tracker — watch a run's log and PING the moment its supervisor rules.

Every multi-agent system on this box writes the same append-only entry shape:

    [<iso-ts>] <who> (<role>): <text>

...so one parser covers all three: the CREW TRAIN (`train_runs/<id>/log.md`), the CREW
(`crew_runs/<id>/log.md`), and SPACE HUB (`space_hub/runs/<id>/run.log`). This tool tails
whichever one you point it at, prints one line per meaningful event, and **exits when the run
reaches a terminal state** — so it works as a notifier for an agent or a human:

    # exit 0 the moment the supervisor PASSes; non-zero if the run dies instead
    python3 supervisor_status_tracker.py --latest
    python3 supervisor_status_tracker.py 2026-08-22_0001
    python3 supervisor_status_tracker.py --list

EXIT CODES — the point of the tool. A caller can branch on these without reading the text:
    0  supervisor filed DECISION: PASS      (the run shipped)
    1  terminal FAILURE — BLOCKER, supervisor FAIL, or the run was stopped
    2  timeout — nothing terminal within --timeout
    3  usage / run not found

SILENCE IS NOT SUCCESS. It reports every terminal state, not just the happy path: a watcher
that only greps for PASS stays quiet through a blocker and looks identical to "still running".

Stdlib only, read-only. It never writes to a run, a board, or a daemon.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

#: Other installations to search after this checkout's own: ``OBSERVATORY_EXTRA_RUN_ROOTS``, a
#: list of suite roots separated by ``os.pathsep``. Each contributes its ``train_runs/``,
#: ``crew_runs/`` and ``agent_observatory/space_hub/runs/``. Lets a copy of this tool that lives
#: outside any checkout still watch a known installation. (This replaced a hard-coded list of
#: one machine's checkout paths.)
EXTRA_ROOTS_ENV = "OBSERVATORY_EXTRA_RUN_ROOTS"


def extra_roots(environ=None):
    environ = os.environ if environ is None else environ
    out = []
    for suite in filter(None, (environ.get(EXTRA_ROOTS_ENV) or "").split(os.pathsep)):
        out += [
            ("train", os.path.join(suite, "train_runs"), "log.md"),
            ("crew", os.path.join(suite, "crew_runs"), "log.md"),
            ("hub", os.path.join(suite, "agent_observatory", "space_hub", "runs"), "run.log"),
        ]
    return tuple(out)


def checkout_roots(tool_file: str = __file__, environ=None):
    """The run folders of the checkout THIS file belongs to, wherever it is installed.

    Added 2026-11-11 (MAC-027): ``ROOTS`` used to be a fixed list of one machine's checkouts,
    so on any other machine — a Mac checkout in ``~/Projects``, a fresh clone — every lookup
    answered "no runs found" / "run not found" (exit 3) while runs were on disk.

    The suite root is derived from this file's own path (``<root>/agent_observatory/Tool/``).
    A train or crew worktree keeps its runs in the installation that owns it, so
    ``<root>/.train-worktrees/<id>`` and ``<root>/.crew-worktrees/<id>`` map back to
    ``<root>`` — the same lexical rule as ``observatory/config.py::_suite_install_root``.
    ``OBSERVATORY_TRAIN_RUNS_DIR`` / ``OBSERVATORY_CREW_RUNS_DIR`` are honoured because the
    engines that write the runs honour them.
    """
    environ = os.environ if environ is None else environ
    obs = os.path.dirname(os.path.dirname(os.path.abspath(tool_file)))
    suite = os.path.dirname(obs)
    owner = os.path.dirname(suite)
    if os.path.basename(owner) in (".train-worktrees", ".crew-worktrees"):
        suite = os.path.dirname(owner)
        obs = os.path.join(suite, "agent_observatory")
    return (
        ("train", environ.get("OBSERVATORY_TRAIN_RUNS_DIR") or os.path.join(suite, "train_runs"),
         "log.md"),
        ("crew", environ.get("OBSERVATORY_CREW_RUNS_DIR") or os.path.join(suite, "crew_runs"),
         "log.md"),
        ("hub", os.path.join(obs, "space_hub", "runs"), "run.log"),
    )


def _all_roots(tool_file: str = __file__, environ=None):
    """This checkout's roots first, then any extra installations — each real directory once.

    Deduplicated by resolved path: an extra root may BE this checkout, and a run listed twice
    would make ``find_run`` see two hits for one log."""
    seen, out = set(), []
    for kind, root, name in (*checkout_roots(tool_file, environ), *extra_roots(environ)):
        key = (kind, os.path.realpath(root))
        if key in seen:
            continue
        seen.add(key)
        out.append((kind, root, name))
    return tuple(out)


#: Every root a run can live under. Missing ones are skipped.
ROOTS = _all_roots()

ENTRY = re.compile(r"^\[(?P<ts>[^\]]+)\]\s+(?P<who>.+?)\s+\((?P<role>[^)]*)\):\s*(?P<text>.*)$")

#: Reserved tokens count ONLY as an entry's LEADING token — a mid-prose mention is never one.
#: (Both engines anchor them the same way; a substring match would let "this could be a
#: blocker" halt a watcher that is meant to report reality.)
DECISION = re.compile(r"^DECISION:\s*(PASS|NEEDS_FIX|FAIL|REJECT)\b(?:\s*@(?P<target>\S+))?", re.I)
BLOCKER = re.compile(r"^BLOCKER:\s*(?P<why>.*)", re.I)
DONE = re.compile(r"^DONE:\s*(?P<what>.*)", re.I)
ADJUDICATION = re.compile(r"^ADJUDICATION:\s*(REAL|OVERRULED)\b", re.I)
#: An engine-authored terminal line (hub writes these; the train mirrors to the card).
RUN_END = re.compile(r"^run (STOPPED|BLOCKED|DONE)\b", re.I)


def is_supervisor(role: str, who: str) -> bool:
    """The SUPERVISOR seat, however the writing system spells it.

    train: `Supervisor (supervisor)` · crew: `(su)` · hub: `(SUPERVISOR)` and a node id `07`.
    Deliberately does NOT match `auditor` — an auditor PASS is a gate, not the run's verdict.
    """
    r, w = (role or "").strip().lower(), (who or "").strip().lower()
    if r.startswith("su") or "supervisor" in r:
        return True
    return "supervisor" in w


def find_run(run_id: str, kind_filter: str = ""):
    """(kind, log_path) for a run id, or None. A bare path is accepted too.

    RUN IDS COLLIDE ACROSS SYSTEMS — they are per-day sequences minted independently by the
    train, the crew and the hub, so `2026-08-23_0001` routinely names three different runs.
    Without `--kind` the first root wins, which silently tracks the wrong run (observed while
    testing this tool: it followed a live train card instead of the hub run asked for). So an
    ambiguous id is REFUSED, not guessed.
    """
    if os.path.isfile(run_id):
        return ("file", run_id)
    hits = []
    for kind, root, name in ROOTS:
        p = os.path.join(root, run_id, name)
        if os.path.isfile(p) and (not kind_filter or kind == kind_filter):
            hits.append((kind, p))
    if not hits:
        return None
    kinds = {k for k, _ in hits}
    if len(kinds) > 1:
        print(f"ambiguous run id {run_id!r} — it exists in {', '.join(sorted(kinds))}. "
              f"Disambiguate with --kind, or pass the log path directly:", file=sys.stderr)
        for k, p in hits:
            print(f"    --kind {k:6} -> {p}", file=sys.stderr)
        return "AMBIGUOUS"
    return hits[0]


def list_runs(limit: int = 12, kind_filter: str = ""):
    rows = []
    for kind, root, name in ROOTS:
        if kind_filter and kind != kind_filter:
            continue
        if not os.path.isdir(root):
            continue
        for rid in os.listdir(root):
            log = os.path.join(root, rid, name)
            if os.path.isfile(log):
                rows.append((os.path.getmtime(log), kind, rid, log))
    rows.sort(reverse=True)
    return rows[:limit]


def latest(kind_filter: str = ""):
    rows = list_runs(1, kind_filter)
    return (rows[0][1], rows[0][3]) if rows else None


def classify(entry: dict):
    """(level, label) for one parsed entry, or None if it is not worth a ping.

    level: 'pass' terminal-good · 'fail' terminal-bad · 'note' progress worth seeing.
    """
    text, role, who = entry["text"], entry["role"], entry["who"]
    m = BLOCKER.match(text)
    if m:
        return ("fail", f"BLOCKER from {who} ({role}): {m.group('why')[:120]}")
    m = RUN_END.match(text)
    if m:
        word = m.group(1).upper()
        detail = text.split("—", 1)[1].strip() if "—" in text else ""
        return ("pass" if word == "DONE" else "fail",
                f"engine: run {word}" + (f" — {detail[:110]}" if detail else ""))
    m = ADJUDICATION.match(text)
    if m:
        return ("note", f"ADJUDICATION {m.group(1).upper()} by {who}")
    m = DECISION.match(text)
    if m:
        verdict = m.group(1).upper()
        sup = is_supervisor(role, who)
        seat = "SUPERVISOR" if sup else f"{who} ({role})"
        if sup and verdict == "PASS":
            return ("pass", f"SUPERVISOR PASS — {text[:130]}")
        if sup and verdict in ("FAIL", "REJECT"):
            return ("fail", f"SUPERVISOR {verdict} — {text[:130]}")
        return ("note", f"{seat}: {verdict}{' @' + m.group('target') if m.group('target') else ''}")
    m = DONE.match(text)
    if m:
        return ("note", f"{who} ({role}) handed off: {m.group('what')[:90]}")
    return None


def read_entries(path: str):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        m = ENTRY.match(line)
        if m:
            out.append(m.groupdict())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Ping when a run's SUPERVISOR rules. Exit 0 = PASS, 1 = failed, 2 = timeout.",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("run", nargs="?", help="run id (2026-08-22_0001) or a path to its log")
    ap.add_argument("--latest", action="store_true", help="watch the most recently active run")
    ap.add_argument("--kind", default="", choices=["", "train", "crew", "hub"],
                    help="restrict to one system — REQUIRED when a run id exists in more than one")
    ap.add_argument("--list", action="store_true", help="list recent runs and exit")
    ap.add_argument("--timeout", type=float, default=0.0, help="seconds; 0 = wait forever")
    ap.add_argument("--poll", type=float, default=20.0, help="seconds between reads (default 20)")
    ap.add_argument("--quiet", action="store_true", help="only print terminal states")
    a = ap.parse_args(argv)

    if a.list:
        rows = list_runs(kind_filter=a.kind)
        if not rows:
            print("no runs found"); return 3
        for mt, kind, rid, log in rows:
            print(f"  {kind:6} {rid:22} {time.strftime('%Y-%m-%d %H:%M', time.localtime(mt))}  {log}")
        return 0

    if a.latest:
        hit = latest(a.kind)
        if not hit:
            print("no runs found", file=sys.stderr); return 3
        kind, path = hit
    elif a.run:
        hit = find_run(a.run, a.kind)
        if hit == "AMBIGUOUS":
            return 3
        if not hit:
            print(f"run not found: {a.run}", file=sys.stderr); return 3
        kind, path = hit
    else:
        ap.print_usage(sys.stderr); return 3

    run_id = os.path.basename(os.path.dirname(path))
    print(f"tracking {kind} run {run_id}  ({path})", flush=True)

    seen = 0
    deadline = (time.time() + a.timeout) if a.timeout else None
    while True:
        entries = read_entries(path)
        for e in entries[seen:]:
            hit = classify(e)
            if not hit:
                continue
            level, label = hit
            if level == "note" and a.quiet:
                continue
            print(f"[{e['ts']}] {label}", flush=True)
            if level == "pass":
                print(f"RESULT: PASS — {run_id}", flush=True)
                return 0
            if level == "fail":
                print(f"RESULT: FAILED — {run_id}", flush=True)
                return 1
        seen = len(entries)
        if deadline and time.time() >= deadline:
            print(f"RESULT: TIMEOUT — {run_id} after {a.timeout:.0f}s", flush=True)
            return 2
        time.sleep(max(1.0, a.poll))


if __name__ == "__main__":
    raise SystemExit(main())
