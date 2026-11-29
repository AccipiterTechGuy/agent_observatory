#!/usr/bin/env python3
"""Panel stress test for the Agent Observatory: how many agent panes before something chokes?

One round = one command:

    python3 scripts/stress_panels.py 50          # then 100, 200, 300 ...

What a round does
  1. Preflight: ptyd cap (live + N must fit), Codex model/effort from ~/.codex/config.toml,
     baseline memory/swap/load, trading dashboard health.
  2. Starts a WATCHER (every 2 s → watch.csv): MemAvailable, SwapFree, load, ptyd live count,
     latency of the Observatory /api/terminals and ptyd /health, RSS+CPU of ptyd, the Observatory
     and all codex processes, and the trading dashboard (:8001/health).
     It ABORTS the round (closes every pane it opened) when free RAM < --min-free-gb,
     free swap < --min-swap-free-gb, or the trading dashboard fails 3 checks in a row.
  3. Spawns N panes through POST /api/terminal/new (rate-limited by --spawn-rate per second).
  4. Waits until each pane shows the Codex prompt, and checks its status line reads "Luna low".
  5. Sends --prompt to ALL ready panes at the same instant (thread barrier), Enter included.
  6. Watches each pane for --watch seconds: first output, done ("Worked for"), errors.
  7. Takes a Terminal Page screenshot (webshot, if on PATH).
  8. Closes every pane it opened (unless --keep) and writes summary.json, plus one line in
     stress_runs/results.csv so rounds can be compared side by side.

It only ever closes the panes it opened itself. Ctrl+C also cleans up.

Raising the ptyd cap for a big round (not persisted; a normal restart returns to 32):
    PTYD_MAX_SESSIONS=320 python3 suitectl.py restart ptyd
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SUITE = Path(__file__).resolve().parent.parent
OBS = "http://127.0.0.1:8131"
PTYD = "http://127.0.0.1:8132"
TRADING_HEALTH = "http://127.0.0.1:8001/health"

READY_RE = re.compile(r"Ask Codex to do anything|›\s*$")
DONE_RE = re.compile(r"Worked for \d")
WORKING_RE = re.compile(r"Working \(|esc to interrupt")
# Codex prints failures as "■ <message>"; the phrases catch rate/usage limits and transport errors.
# Case-sensitive on purpose so a story that says "error" is not counted as a failure.
ERROR_RE = re.compile(r"^\s*■|(?i:rate.?limit reached|usage limit|stream disconnected|"
                      r"error sending request|unexpected status)|\b429\b")


# ----------------------------------------------------------------------------- http helpers
def http(method: str, url: str, body: dict | None = None, timeout: float = 30.0):
    """Return (status, json_or_None, seconds). Status 0 = no answer (timeout/refused)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"content-type": "application/json"} if data else {})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    except Exception:
        return 0, None, time.monotonic() - t0
    dt = time.monotonic() - t0
    try:
        return status, json.loads(raw or b"null"), dt
    except ValueError:
        return status, None, dt


def pane_lines(pid: str, timeout: float = 15.0) -> list[str] | None:
    st, j, _ = http("GET", f"{OBS}/api/pane/{pid}", timeout=timeout)
    if st != 200 or not isinstance(j, dict):
        return None
    return [l for l in j.get("lines", []) if isinstance(l, str)]


# ----------------------------------------------------------------------------- host metrics
def meminfo() -> dict:
    out = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        out[k] = int(v.split()[0]) * 1024
    return out


def gb(b: float) -> float:
    return round(b / 1024 ** 3, 2)


def pidfile_pid(name: str) -> int | None:
    try:
        return int(json.loads((SUITE / f"{name}.pid").read_text())["pid"])
    except Exception:
        return None


def proc_stat(pid: int) -> tuple[int, int] | None:
    """(rss_bytes, cpu_ticks) for a pid."""
    try:
        parts = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        ticks = int(parts[11]) + int(parts[12])
        rss = int(parts[21]) * os.sysconf("SC_PAGE_SIZE")
        return rss, ticks
    except Exception:
        return None


def codex_pids() -> list[int]:
    pids = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            cmd = (d / "cmdline").read_bytes()
        except Exception:
            continue
        if b"codex-linux-x64" in cmd and b"/bin/codex" in cmd:
            pids.append(int(d.name))
    return pids


class Watcher(threading.Thread):
    def __init__(self, out: Path, args, abort: threading.Event):
        super().__init__(daemon=True)
        self.out, self.args, self.abort = out, args, abort
        self.stop = threading.Event()
        self.rows: list[dict] = []
        self.abort_reason = ""
        self.trading_was_ok = http("GET", TRADING_HEALTH, timeout=3)[0] == 200
        self._trade_fail = 0
        self._prev: dict[int, int] = {}
        self._prev_t = time.monotonic()
        self.hz = os.sysconf("SC_CLK_TCK")
        self.cpu_s = {"codex": 0.0, "ptyd": 0.0, "obs": 0.0}   # CPU-seconds burnt during the round

    def cpu_pct(self, pid: int | None, ticks: int | None, dt: float) -> float | None:
        if pid is None or ticks is None:
            return None
        prev = self._prev.get(pid)
        self._prev[pid] = ticks
        return None if prev is None or dt <= 0 else round(100 * (ticks - prev) / self.hz / dt, 1)

    def sample(self) -> dict:
        now = time.monotonic()
        dt = now - self._prev_t
        self._prev_t = now
        m = meminfo()
        row = {
            "t": round(time.time(), 1),
            "mem_avail_gb": gb(m["MemAvailable"]),
            "swap_free_gb": gb(m["SwapFree"]),
            "load1": float(Path("/proc/loadavg").read_text().split()[0]),
        }
        st, j, lat = http("GET", f"{PTYD}/health", timeout=10)
        row["ptyd_live"] = (j or {}).get("live") if st == 200 else None
        row["ptyd_health_s"] = round(lat, 3) if st == 200 else None
        st, j, lat = http("GET", f"{OBS}/api/terminals", timeout=20)
        row["obs_terminals_s"] = round(lat, 3) if st == 200 else None
        for name in ("ptyd", "obs"):
            pid = pidfile_pid(name)
            s = proc_stat(pid) if pid else None
            row[f"{name}_rss_gb"] = gb(s[0]) if s else None
            row[f"{name}_cpu_pct"] = self.cpu_pct(pid, s[1] if s else None, dt)
            self.cpu_s[name] += (row[f"{name}_cpu_pct"] or 0) * dt / 100
        cps = codex_pids()
        tot_rss, tot_cpu = 0, 0.0
        for p in cps:
            s = proc_stat(p)
            if s:
                tot_rss += s[0]
                c = self.cpu_pct(p, s[1], dt)
                tot_cpu += c or 0
        row["codex_procs"] = len(cps)
        row["codex_rss_gb"] = gb(tot_rss)
        row["codex_cpu_pct"] = round(tot_cpu, 1)
        self.cpu_s["codex"] += tot_cpu * dt / 100
        st, _, _ = http("GET", TRADING_HEALTH, timeout=5)
        row["trading_ok"] = st == 200
        return row

    def check_abort(self, row: dict) -> None:
        a = self.args
        if row["mem_avail_gb"] < a.min_free_gb:
            self.abort_reason = f"free RAM {row['mem_avail_gb']} GB < {a.min_free_gb} GB"
        elif row["swap_free_gb"] < a.min_swap_free_gb:
            self.abort_reason = f"free swap {row['swap_free_gb']} GB < {a.min_swap_free_gb} GB"
        if self.trading_was_ok:
            self._trade_fail = 0 if row["trading_ok"] else self._trade_fail + 1
            if self._trade_fail >= 3:
                self.abort_reason = "trading dashboard :8001 failed 3 health checks in a row"
        if self.abort_reason and not self.abort.is_set():
            log(f"!! ABORT: {self.abort_reason}")
            self.abort.set()

    def run(self) -> None:
        with self.out.open("w", newline="") as f:
            w = None
            while not self.stop.is_set():
                row = self.sample()
                self.rows.append(row)
                if w is None:
                    w = csv.DictWriter(f, fieldnames=list(row))
                    w.writeheader()
                w.writerow(row)
                f.flush()
                self.check_abort(row)
                self.stop.wait(2.0)


# ----------------------------------------------------------------------------- the round
T0 = time.monotonic()


def log(msg: str) -> None:
    print(f"[{time.monotonic() - T0:7.1f}s] {msg}", flush=True)


CODEX_SESSIONS = Path.home() / ".codex" / "sessions"


def _last_token_count(path: Path) -> dict | None:
    """Last token_count payload of a Codex rollout file (tokens + plan rate limits)."""
    last = None
    try:
        with path.open() as f:
            for line in f:
                if '"token_count"' in line:
                    last = line
    except Exception:
        return None
    try:
        return json.loads(last)["payload"] if last else None
    except Exception:
        return None


def codex_limits_now() -> dict | None:
    """Plan usage as Codex last saw it: newest rollout file that has a token_count."""
    files = sorted(CODEX_SESSIONS.rglob("rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files[:30]:
        tc = _last_token_count(p)
        if tc and tc.get("rate_limits"):
            return tc["rate_limits"]
    return None


def _iso(ts: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def round_sessions(since_epoch: float) -> list[Path]:
    """Codex rollout files of sessions STARTED at/after since_epoch (i.e. this round's panes)."""
    out = []
    for p in CODEX_SESSIONS.rglob("rollout-*.jsonl"):
        try:
            if p.stat().st_mtime < since_epoch:
                continue
            with p.open() as f:
                meta = json.loads(f.readline())
            if _iso(meta.get("payload", {}).get("timestamp") or meta["timestamp"]) >= since_epoch - 2:
                out.append(p)
        except Exception:
            continue
    return out


def codex_progress(files: list[Path]) -> list[dict]:
    """Per session, from Codex's own log: when the turn started / completed, and any error event.
    This is the source of truth for 'done' — the screen can scroll the 'Worked for' line away."""
    res = []
    for p in files:
        rec = {"file": p.name, "started": None, "completed": None, "error": None}
        try:
            with p.open() as f:
                for line in f:
                    if '"task_started"' in line and rec["started"] is None:
                        rec["started"] = _iso(json.loads(line)["timestamp"])
                    elif '"task_complete"' in line:
                        rec["completed"] = _iso(json.loads(line)["timestamp"])
                    elif '"type":"error"' in line or '"stream_error"' in line:
                        e = json.loads(line)
                        rec["error"] = str((e.get("payload") or {}).get("message") or "error")[:200]
        except Exception:
            pass
        res.append(rec)
    return res


def codex_round_cost(since_epoch: float) -> dict:
    """Sum the token use of every Codex session created at or after since_epoch, and the highest
    plan-limit percentages those sessions reported."""
    tok = {"sessions": 0, "sessions_with_usage": 0, "input_tokens": 0, "cached_input_tokens": 0,
           "output_tokens": 0, "reasoning_output_tokens": 0, "total_tokens": 0}
    limits = {"primary_pct": None, "secondary_pct": None, "plan": None, "limit_reached": None}
    for p in CODEX_SESSIONS.rglob("rollout-*.jsonl"):
        try:
            if p.stat().st_mtime < since_epoch:
                continue
            with p.open() as f:
                meta = json.loads(f.readline())
            started = meta.get("payload", {}).get("timestamp") or meta.get("timestamp", "")
            from datetime import datetime
            if datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp() < since_epoch - 2:
                continue
        except Exception:
            continue
        tok["sessions"] += 1
        tc = _last_token_count(p)
        if not tc:
            continue
        usage = ((tc.get("info") or {}).get("total_token_usage")) or {}
        if usage:
            tok["sessions_with_usage"] += 1
            for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
                      "total_tokens"):
                tok[k] += int(usage.get(k) or 0)
        rl = tc.get("rate_limits") or {}
        for key, src in (("primary_pct", "primary"), ("secondary_pct", "secondary")):
            v = (rl.get(src) or {}).get("used_percent")
            if v is not None:
                limits[key] = max(limits[key] or 0, v)
        limits["plan"] = rl.get("plan_type") or limits["plan"]
        if rl.get("rate_limit_reached_type"):
            limits["limit_reached"] = rl["rate_limit_reached_type"]
    return {"tokens": tok, "limits_after": limits}


# A Python that can import Playwright: WEBSHOT_PYTHON (machine-local, e.g. the venv webshot uses),
# then python3. No user-specific path here: this file ships in the repo.
PW_PYTHONS = [os.environ.get("WEBSHOT_PYTHON"), shutil.which("python3")]


def playwright_python() -> str | None:
    for py in PW_PYTHONS:
        if py and Path(py).exists() and subprocess.run([py, "-c", "import playwright"],
                                                       capture_output=True).returncode == 0:
            return py
    return None


def ui_probe_cmd(py: str, out: Path, duration: float, label: str) -> list[str]:
    return [py, str(Path(__file__).with_name("ui_probe.py")), "--out", str(out),
            "--duration", str(duration), "--label", label]


def ui_summary(path: Path) -> dict:
    """Per phase (idle / load): how many page switches worked, and how long they took."""
    if not path.exists():
        return {}
    recs = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    out = {}
    for label in sorted({r["label"] for r in recs}):
        rs = [r for r in recs if r["label"] == label]
        def st_(vals):
            v = sorted(vals)
            return None if not v else {"p50": v[len(v) // 2], "max": v[-1]}
        shown = [f"{r.get('shown')}/{r.get('expected')}" for r in rs if r["page"] == "/live_pty" and "shown" in r]
        out[label] = {
            "switches": len(rs),
            "ok": sum(r["status"] == "ok" for r in rs),
            "slow": sum(r["status"] == "slow" for r in rs),
            "wrong_count": sum(r["status"] == "wrong_count" for r in rs),
            "failed": sum(r["status"] == "failed" for r in rs),
            "page_appears_s": st_([r["dom_s"] for r in rs if r["status"] != "failed"]),
            "page_usable_s": st_([r["ready_s"] for r in rs if "ready_s" in r]),
            "terminal_page_counter": shown,
            "by_page": {pg: {"ok": sum(r["status"] == "ok" for r in rs if r["page"] == pg),
                             "of": sum(1 for r in rs if r["page"] == pg),
                             "usable_p50_s": (st_([r["ready_s"] for r in rs if r["page"] == pg and "ready_s" in r])
                                              or {}).get("p50")}
                        for pg in dict.fromkeys(r["page"] for r in rs)},
        }
    return out


def close_leftovers() -> int:
    """Close panes that a killed round left open: every round appends its pane ids to
    stress_runs/*/open_panes.txt as they spawn and deletes that file after its own cleanup."""
    files = list((SUITE / "stress_runs").glob("*/open_panes.txt"))
    if not files:
        return 0
    st, j, _ = http("GET", f"{OBS}/api/terminals", timeout=30)
    live = {t.get("pane_id") for t in (j or {}).get("terminals", [])} if st == 200 else set()
    ids = {l.strip() for f in files for l in f.read_text().splitlines() if l.strip()} & live
    with ThreadPoolExecutor(32) as ex:
        list(ex.map(lambda p: http("POST", f"{OBS}/api/pane/{p}/close", {"pane_id": p}, timeout=60), ids))
    if st == 200:
        for f in files:
            f.unlink(missing_ok=True)
    return len(ids)


def codex_default() -> str:
    try:
        txt = (Path.home() / ".codex" / "config.toml").read_text()
        model = re.search(r'^model\s*=\s*"([^"]+)"', txt, re.M)
        eff = re.search(r'^model_reasoning_effort\s*=\s*"([^"]+)"', txt, re.M)
        return f"{model.group(1) if model else '?'} {eff.group(1) if eff else '?'}"
    except Exception:
        return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("n", type=int, nargs="?", help="number of panes to open this round")
    ap.add_argument("--agent", default="codex")
    ap.add_argument("--prompt", default="tell a long story")
    ap.add_argument("--spawn-rate", type=float, default=5.0, help="spawns per second (default 5)")
    ap.add_argument("--ready-timeout", type=float, default=0, help="s to wait for prompts (default 60 + n/2)")
    ap.add_argument("--watch", type=float, default=240, help="s to watch replies after the send (default 240)")
    ap.add_argument("--min-free-gb", type=float, default=16)
    ap.add_argument("--min-swap-free-gb", type=float, default=2)
    ap.add_argument("--max-weekly-pct", type=float, default=30,
                    help="don't start, and stop mid-round, once the Codex WEEKLY limit is this %% used (default 30)")
    ap.add_argument("--max-5h-pct", type=float, default=95,
                    help="same for the 5-hour limit (default 95)")
    ap.add_argument("--ui-probe", action="store_true",
                    help="also time switching between Observatory pages in a real browser: "
                         "30 s on the idle system first, then for the whole time the stories run")
    ap.add_argument("--close-leftovers", action="store_true",
                    help="only close panes earlier (killed) rounds left open, then exit")
    ap.add_argument("--keep", action="store_true", help="leave the panes open at the end")
    ap.add_argument("--no-screenshot", action="store_true")
    args = ap.parse_args()
    if args.n is None and not args.close_leftovers:
        ap.error("give the number of panes, e.g. 50")
    closed = close_leftovers()
    if closed:
        log(f"closed {closed} pane(s) an earlier, killed round had left open")
    if args.close_leftovers:
        return 0
    n = args.n
    ready_timeout = args.ready_timeout or 60 + n / 2

    run_dir = SUITE / "stress_runs" / time.strftime(f"%Y-%m-%d_%H%M%S_n{n}")
    run_dir.mkdir(parents=True, exist_ok=True)
    log(f"round n={n} agent={args.agent} → {run_dir}")

    # ---- preflight
    st, h, _ = http("GET", f"{PTYD}/health", timeout=10)
    if st != 200:
        log("ptyd is not answering on :8132 — start the suite first")
        return 2
    live, cap = h.get("live", 0), h.get("max", 0)
    if live + n > cap:
        log(f"ptyd cap too low: {live} live + {n} new > max {cap}. Raise it with:\n"
            f"    PTYD_MAX_SESSIONS={max(320, live + n)} python3 {SUITE}/suitectl.py restart ptyd")
        return 2
    model = codex_default()
    log(f"ptyd live={live} max={cap} · codex default = {model}")
    if args.agent == "codex" and model != "gpt-6-luna low":
        log("   (warning: codex default is not 'gpt-6-luna low' — panes will start on that model)")
    m = meminfo()
    log(f"baseline: free RAM {gb(m['MemAvailable'])} GB · free swap {gb(m['SwapFree'])} GB · "
        f"load {Path('/proc/loadavg').read_text().split()[0]}")
    limits_before = codex_limits_now() if args.agent == "codex" else None
    lb_p = ((limits_before or {}).get("primary") or {}).get("used_percent")
    lb_s = ((limits_before or {}).get("secondary") or {}).get("used_percent")
    if limits_before:
        log(f"codex plan '{limits_before.get('plan_type')}': 5-hour limit {lb_p}% used · weekly {lb_s}% used")
        if (lb_s or 0) >= args.max_weekly_pct or (lb_p or 0) >= args.max_5h_pct:
            log(f"plan usage over the guard (weekly ≥ {args.max_weekly_pct}% or 5-hour ≥ {args.max_5h_pct}%)"
                " — not starting")
            return 2
    ui_py = None
    ui_file = run_dir / "ui_probe.jsonl"
    if args.ui_probe:
        ui_py = playwright_python()
        if not ui_py:
            log("--ui-probe: no Python with Playwright found (set WEBSHOT_PYTHON=/path/to/python) "
                "— skipping the page-switch probe")
        else:
            log("page-switch probe on the idle system (30 s) …")
            subprocess.run(ui_probe_cmd(ui_py, ui_file, 30, "idle"), timeout=120,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            idle = ui_summary(ui_file).get("idle", {})
            log(f"   idle: {idle.get('ok')}/{idle.get('switches')} switches ok · page usable p50 "
                f"{(idle.get('page_usable_s') or {}).get('p50')}s")
    round_start_epoch = time.time()

    abort = threading.Event()
    watcher = Watcher(run_dir / "watch.csv", args, abort)
    watcher.start()

    panes: dict[str, dict] = {}       # pane_id -> record
    lock = threading.Lock()
    spawn_fail: list[str] = []
    recovery: dict = {}

    def cleanup(*_):
        if args.keep:
            log(f"--keep: leaving {len(panes)} panes open")
            return
        ids = list(panes)
        log(f"closing {len(ids)} panes …")
        t_close = time.monotonic()
        # The Observatory closes (and archives) panes about one at a time; give each request time.
        with ThreadPoolExecutor(16) as ex:
            list(ex.map(lambda p: http("POST", f"{OBS}/api/pane/{p}/close", {"pane_id": p}, timeout=600), ids))
        # wait until ptyd is back to where it started, then until the Observatory answers again
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            st, h, _ = http("GET", f"{PTYD}/health", timeout=10)
            if st == 200 and h.get("live", 0) <= live:
                break
            time.sleep(3)
        recovery["closed_s"] = round(time.monotonic() - t_close, 1)
        while time.monotonic() < deadline:
            if http("GET", f"{OBS}/api/terminals", timeout=10)[0] == 200:
                break
            time.sleep(3)
        recovery["obs_answering_s"] = round(time.monotonic() - t_close, 1)
        log(f"all panes closed after {recovery['closed_s']}s · Observatory answering after "
            f"{recovery['obs_answering_s']}s")
        open_file.unlink(missing_ok=True)

    def on_signal(signum, _frame):
        log(f"{signal.Signals(signum).name} — aborting round, closing its panes")
        abort.set()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    open_file = run_dir / "open_panes.txt"

    # ---- spawn
    def spawn_one(i: int):
        if abort.is_set():
            return
        st, j, dt = http("POST", f"{OBS}/api/terminal/new", {"agent": args.agent}, timeout=120)
        if st == 200 and isinstance(j, dict) and j.get("ok"):
            with lock:
                panes[j["pane_id"]] = {"i": i, "spawn_s": round(dt, 2), "spawned_at": time.monotonic()}
                with open_file.open("a") as f:
                    f.write(j["pane_id"] + "\n")
        else:
            err = (j or {}).get("error") if isinstance(j, dict) else None
            with lock:
                spawn_fail.append(f"#{i}: status {st} {err or ''}".strip())

    log(f"spawning {n} panes at {args.spawn_rate}/s …")
    t_spawn = time.monotonic()
    with ThreadPoolExecutor(max(4, int(args.spawn_rate * 4))) as ex:
        futs = []
        for i in range(n):
            if abort.is_set():
                break
            futs.append(ex.submit(spawn_one, i))
            time.sleep(1.0 / args.spawn_rate)
        for f in futs:
            f.result()
    spawn_wall = time.monotonic() - t_spawn
    log(f"spawned {len(panes)}/{n} in {spawn_wall:.1f}s · failed {len(spawn_fail)}")
    for e in spawn_fail[:5]:
        log(f"   spawn failure {e}")

    # ---- wait for prompts
    pending = set(panes)
    wrong_model: list[str] = []
    deadline = time.monotonic() + ready_timeout
    poll_workers = min(48, max(8, n // 4))
    while pending and time.monotonic() < deadline and not abort.is_set():
        def check(pid):
            L = pane_lines(pid)
            if not L or not any(READY_RE.search(l) for l in L):
                return pid, None
            # Codex draws its "GPT-… <effort> · <cwd>" status line a moment after the prompt:
            # only judge the model once it is on screen.
            if args.agent == "codex" and not any("GPT-" in l for l in L):
                return pid, None
            return pid, L
        with ThreadPoolExecutor(poll_workers) as ex:
            for pid, L in ex.map(check, list(pending)):
                if L is not None:
                    pending.discard(pid)
                    panes[pid]["ready_s"] = round(time.monotonic() - panes[pid]["spawned_at"], 1)
                    status = " ".join(l for l in L if "GPT-" in l)
                    if args.agent == "codex" and "Luna low" not in status:
                        wrong_model.append(pid)
        if pending:
            time.sleep(2)
    ready = [p for p in panes if "ready_s" in panes[p]]
    log(f"ready {len(ready)}/{len(panes)} · not ready {len(pending)} · not on Luna low: {len(wrong_model)}")

    # ---- send to all at once
    send_ok = 0
    send_errs: list[str] = []
    nonlocal_send_wall = [time.time()]
    if ready and not abort.is_set():
        barrier = threading.Barrier(len(ready))

        def send(pid):
            try:
                barrier.wait(timeout=60)
            except threading.BrokenBarrierError:
                pass
            t = time.monotonic()
            st, j, dt = http("POST", f"{OBS}/api/pane/{pid}/send",
                             {"pane_id": pid, "text": args.prompt, "enter": True}, timeout=120)
            panes[pid]["send_status"] = st
            panes[pid]["send_s"] = round(dt, 2)
            panes[pid]["sent_at"] = t
            return pid, st, j

        log(f"sending {args.prompt!r} to {len(ready)} panes at the same instant …")
        t_send = time.monotonic()
        nonlocal_send_wall[0] = time.time()
        with ThreadPoolExecutor(len(ready)) as ex:
            for pid, st, j in ex.map(send, ready):
                if st == 200:
                    send_ok += 1
                else:
                    send_errs.append(f"{pid}: {st} {(j or {}).get('error') if isinstance(j, dict) else ''}")
        log(f"send done in {time.monotonic() - t_send:.1f}s · ok {send_ok} · failed {len(send_errs)}")

    # ---- watch replies (and, with --ui-probe, keep switching pages the whole time)
    # Under load the Observatory types the prompt but its HTTP reply can time out, so a send
    # that did not answer 200 still counts once Codex's log shows the turn (checked below).
    sent = [p for p in ready if panes[p].get("send_status") == 200]
    if args.agent == "codex" and len(sent) < len(ready):
        time.sleep(5)
        started = sum(1 for r in codex_progress(round_sessions(round_start_epoch)) if r["started"])
        if started > len(sent):
            log(f"{len(ready) - len(sent)} send replies timed out, but Codex logged {started} turns "
                f"started — watching all {len(ready)}")
            sent = list(ready)
    ui_proc = None
    if ui_py and sent and not abort.is_set():
        ui_proc = subprocess.Popen(ui_probe_cmd(ui_py, ui_file, args.watch + 120, "load"),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log("page-switch probe running while the stories are written …")
    watch_end = time.monotonic() + args.watch
    open_ = set(sent)
    poll_every = max(5.0, len(sent) / 25)
    while open_ and time.monotonic() < watch_end and not abort.is_set():
        def look(pid):
            return pid, pane_lines(pid)
        with ThreadPoolExecutor(poll_workers) as ex:
            for pid, L in ex.map(look, list(open_)):
                rec = panes[pid]
                if L is None:
                    rec["poll_fail"] = rec.get("poll_fail", 0) + 1
                    continue
                text = "\n".join(L)
                since = round(time.monotonic() - rec["sent_at"], 1)
                if "first_s" not in rec and (WORKING_RE.search(text) or DONE_RE.search(text)
                                             or text.count("\n• ") or "•" in text):
                    rec["first_s"] = since
                if ERROR_RE.search(text) and "error" not in rec:
                    rec["error"] = next((l.strip() for l in L if ERROR_RE.search(l)), "error")[:200]
                if DONE_RE.search(text):
                    rec["done_s"] = since
                    open_.discard(pid)
                elif "error" in rec and not WORKING_RE.search(text):
                    open_.discard(pid)
        if args.agent == "codex":
            lim = codex_limits_now() or {}
            wk = (lim.get("secondary") or {}).get("used_percent") or 0
            fh = (lim.get("primary") or {}).get("used_percent") or 0
            if wk >= args.max_weekly_pct or fh >= args.max_5h_pct:
                watcher.abort_reason = f"Codex plan guard: weekly {wk}% / 5-hour {fh}% used"
                log(f"!! ABORT: {watcher.abort_reason}")
                abort.set()
                break
        prog = codex_progress(round_sessions(round_start_epoch)) if args.agent == "codex" else []
        done = (sum(1 for r in prog if r["completed"]) if prog
                else sum(1 for p in sent if "done_s" in panes[p]))
        errs = (sum(1 for r in prog if r["error"] and not r["completed"]) if prog
                else sum(1 for p in sent if "error" in panes[p]))
        if prog and done + errs >= len(sent):
            open_.clear()   # Codex logged every turn as finished/failed
        last = watcher.rows[-1] if watcher.rows else {}
        log(f"watch: done {done}/{len(sent)} · errors {errs} · still going {len(sent) - done - errs} · "
            f"free RAM {last.get('mem_avail_gb')} GB · obs api {last.get('obs_terminals_s')}s · "
            f"ptyd cpu {last.get('ptyd_cpu_pct')}% · obs cpu {last.get('obs_cpu_pct')}%")
        if open_:
            time.sleep(poll_every)

    if ui_proc:
        # let the probe finish the switch it is on (≤ timeout + settle), then stop it
        try:
            ui_proc.terminate()
            ui_proc.wait(timeout=60)
        except Exception:
            ui_proc.kill()

    # ---- screenshot while the panes are still up
    shot = None
    if not args.no_screenshot and shutil.which("webshot"):
        shot = run_dir / "terminal_page.png"
        try:
            subprocess.run(["webshot", f"{OBS}/live_pty", "-o", str(shot), "--width", "1920",
                            "--height", "1080", "--ms", "20000"], timeout=90,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log(f"screenshot → {shot}")
        except Exception as e:
            log(f"screenshot failed: {e}")
            shot = None

    cleanup()
    time.sleep(3)
    watcher.stop.set()
    watcher.join(timeout=15)

    # ---- summary
    def stats(key, ids):
        v = sorted(panes[p][key] for p in ids if key in panes[p])
        if not v:
            return None
        return {"n": len(v), "min": v[0], "p50": v[len(v) // 2], "p95": v[int(len(v) * 0.95) - 1 if len(v) > 1 else 0],
                "max": v[-1]}

    rows = watcher.rows
    def peak(k, fn=max):
        v = [r[k] for r in rows if r.get(k) is not None]
        return fn(v) if v else None

    errors = [panes[p]["error"] for p in sent if "error" in panes[p]]

    # ---- Codex's own log: authoritative done count and timings (seconds after the send)
    log_timing = {}
    if args.agent == "codex":
        prog = codex_progress(round_sessions(round_start_epoch))
        sw = nonlocal_send_wall[0]
        def st_(vals):
            v = sorted(round(x, 1) for x in vals)
            return None if not v else {"n": len(v), "min": v[0], "p50": v[len(v) // 2],
                                       "p95": v[max(0, int(len(v) * 0.95) - 1)], "max": v[-1]}
        log_timing = {
            "sessions": len(prog),
            "done": sum(1 for r in prog if r["completed"]),
            "failed": sum(1 for r in prog if r["error"] and not r["completed"]),
            "started_s": st_([r["started"] - sw for r in prog if r["started"]]),
            "done_s": st_([r["completed"] - sw for r in prog if r["completed"]]),
            "error_samples": sorted({r["error"] for r in prog if r["error"]})[:10],
        }
        errors = errors + [r["error"] for r in prog if r["error"] and not r["completed"]]

    # ---- cost: what the round spent on the Codex plan, and on this PC
    cost = codex_round_cost(round_start_epoch) if args.agent == "codex" else {"tokens": {}, "limits_after": {}}
    tk, la = cost["tokens"], cost["limits_after"]
    per = max(1, tk.get("sessions_with_usage") or 0)
    max_procs = peak("codex_procs") or 0
    pc = {
        "codex_cpu_s": round(watcher.cpu_s["codex"], 1),
        "ptyd_cpu_s": round(watcher.cpu_s["ptyd"], 1),
        "obs_cpu_s": round(watcher.cpu_s["obs"], 1),
        "ram_per_panel_mb": round(1024 * (peak("codex_rss_gb") or 0) / max_procs) if max_procs else None,
        "ram_used_gb": round(m["MemAvailable"] / 1024 ** 3 - (peak("mem_avail_gb", min) or 0), 2),
        "swap_used_gb": round(m["SwapFree"] / 1024 ** 3 - (peak("swap_free_gb", min) or 0), 2),
        "panels_ram_gb": peak("codex_rss_gb"),
    }
    cost_out = {
        "tokens": tk,
        "tokens_per_panel": {k: round(tk[k] / per) for k in ("input_tokens", "cached_input_tokens",
                                                             "output_tokens", "total_tokens")} if tk else {},
        "plan": la.get("plan") or (limits_before or {}).get("plan_type"),
        "five_hour_pct": {"before": lb_p, "after": la.get("primary_pct"),
                          "used": None if lb_p is None or la.get("primary_pct") is None
                          else round(la["primary_pct"] - lb_p, 1)},
        "weekly_pct": {"before": lb_s, "after": la.get("secondary_pct"),
                       "used": None if lb_s is None or la.get("secondary_pct") is None
                       else round(la["secondary_pct"] - lb_s, 1)},
        "limit_reached": la.get("limit_reached"),
        "pc": pc,
    }

    summary = {
        "n_requested": n, "agent": args.agent, "codex_default": model, "prompt": args.prompt,
        "spawned": len(panes), "spawn_failures": spawn_fail, "spawn_wall_s": round(spawn_wall, 1),
        "spawn_s": stats("spawn_s", panes), "ready": len(ready), "ready_s": stats("ready_s", ready),
        "not_luna_low": len(wrong_model),
        "sent_ok": send_ok, "send_failures": send_errs, "send_s": stats("send_s", ready),
        "first_output_s": stats("first_s", sent),
        "done": log_timing.get("done", sum(1 for p in sent if "done_s" in panes[p])),
        "done_s": log_timing.get("done_s") or stats("done_s", sent),
        "started_s": log_timing.get("started_s"),
        "done_on_screen": sum(1 for p in sent if "done_s" in panes[p]),
        "errored": len(errors), "error_samples": sorted(set(errors))[:10],
        "aborted": watcher.abort_reason or ("ctrl+c" if abort.is_set() else ""),
        "peak": {
            "min_free_ram_gb": peak("mem_avail_gb", min), "min_free_swap_gb": peak("swap_free_gb", min),
            "max_load1": peak("load1"), "max_codex_procs": peak("codex_procs"),
            "max_codex_rss_gb": peak("codex_rss_gb"), "max_ptyd_cpu_pct": peak("ptyd_cpu_pct"),
            "max_obs_cpu_pct": peak("obs_cpu_pct"), "max_ptyd_rss_gb": peak("ptyd_rss_gb"),
            "max_obs_rss_gb": peak("obs_rss_gb"), "max_obs_api_s": peak("obs_terminals_s"),
            "max_ptyd_health_s": peak("ptyd_health_s"),
            "obs_api_timeouts": sum(1 for r in rows if r.get("obs_terminals_s") is None),
            "trading_failed_checks": sum(1 for r in rows if not r.get("trading_ok")),
        },
        "cost": cost_out,
        "ui": ui_summary(ui_file),
        "recovery": recovery,
        "delivered": sum(1 for r in prog if r["started"]) if args.agent == "codex" else send_ok,
        "screenshot": str(shot) if shot else None,
        "run_dir": str(run_dir),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    (run_dir / "panes.json").write_text(json.dumps(
        {p: {k: v for k, v in r.items() if not k.endswith("_at")} for p, r in panes.items()}, indent=2))

    res = SUITE / "stress_runs" / "results.csv"
    flat = {
        "when": time.strftime("%F %T"), "n": n, "spawned": len(panes), "ready": len(ready),
        "sent_ok": send_ok, "done": summary["done"], "errored": len(errors),
        "ready_p50_s": (summary["ready_s"] or {}).get("p50"), "started_p50_s": (summary["started_s"] or {}).get("p50"),
        "done_p50_s": (summary["done_s"] or {}).get("p50"), "done_p95_s": (summary["done_s"] or {}).get("p95"),
        "done_max_s": (summary["done_s"] or {}).get("max"), **summary["peak"],
        "tokens_total": tk.get("total_tokens"), "tokens_output": tk.get("output_tokens"),
        "tokens_input_uncached": (tk.get("input_tokens") or 0) - (tk.get("cached_input_tokens") or 0) if tk else None,
        "five_hour_pct_used": cost_out["five_hour_pct"]["used"], "weekly_pct_used": cost_out["weekly_pct"]["used"],
        "five_hour_pct_after": cost_out["five_hour_pct"]["after"], "weekly_pct_after": cost_out["weekly_pct"]["after"],
        "limit_reached": cost_out["limit_reached"], **pc, "delivered": summary["delivered"],
        "closed_s": recovery.get("closed_s"), "obs_answering_s": recovery.get("obs_answering_s"),
        "ui_idle_ok": f"{(summary['ui'].get('idle') or {}).get('ok')}/{(summary['ui'].get('idle') or {}).get('switches')}",
        "ui_idle_usable_p50_s": ((summary["ui"].get("idle") or {}).get("page_usable_s") or {}).get("p50"),
        "ui_load_ok": f"{(summary['ui'].get('load') or {}).get('ok')}/{(summary['ui'].get('load') or {}).get('switches')}",
        "ui_load_failed": (summary["ui"].get("load") or {}).get("failed"),
        "ui_load_usable_p50_s": ((summary["ui"].get("load") or {}).get("page_usable_s") or {}).get("p50"),
        "ui_load_usable_max_s": ((summary["ui"].get("load") or {}).get("page_usable_s") or {}).get("max"),
        "aborted": summary["aborted"],
    }
    new = not res.exists()
    with res.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(flat))
        if new:
            w.writeheader()
        w.writerow(flat)

    p = summary["peak"]
    print("\n================ ROUND SUMMARY ================")
    print(f" panes      : asked {n} · spawned {len(panes)} · ready {len(ready)} · send replies ok {send_ok} · "
          f"prompts delivered {summary['delivered']} · "
          f"done {summary['done']} · errored {len(errors)}")
    d_s = summary["done_s"] or {}
    print(f" timings    : ready p50 {(summary['ready_s'] or {}).get('p50')}s · Codex started p50 "
          f"{(summary['started_s'] or {}).get('p50')}s · done p50 {d_s.get('p50')}s / p95 {d_s.get('p95')}s / "
          f"max {d_s.get('max')}s after the send (done on screen: {summary['done_on_screen']})")
    print(f" machine    : min free RAM {p['min_free_ram_gb']} GB · min free swap {p['min_free_swap_gb']} GB · "
          f"max load {p['max_load1']}")
    print(f" codex      : {p['max_codex_procs']} procs · {p['max_codex_rss_gb']} GB RSS")
    print(f" ptyd       : max CPU {p['max_ptyd_cpu_pct']}% · max /health {p['max_ptyd_health_s']}s")
    print(f" observatory: max CPU {p['max_obs_cpu_pct']}% · max /api/terminals {p['max_obs_api_s']}s · "
          f"timeouts {p['obs_api_timeouts']}")
    print(f" trading    : failed health checks {p['trading_failed_checks']}")
    print(f" COST / PC  : RAM used at peak {pc['ram_used_gb']} GB (panels themselves {pc['panels_ram_gb']} GB, "
          f"~{pc['ram_per_panel_mb']} MB per panel) · swap used {pc['swap_used_gb']} GB")
    print(f"            : CPU-seconds codex {pc['codex_cpu_s']} · ptyd {pc['ptyd_cpu_s']} · "
          f"observatory {pc['obs_cpu_s']}")
    if tk:
        print(f" cost/plan  : {tk['total_tokens']:,} tokens ({tk['output_tokens']:,} output, "
              f"{tk['input_tokens'] - tk['cached_input_tokens']:,} uncached input) over "
              f"{tk['sessions_with_usage']} sessions · ~{cost_out['tokens_per_panel'].get('total_tokens', 0):,}/panel")
        print(f"            : {cost_out['plan']} plan · 5-hour limit {lb_p}% → {la.get('primary_pct')}% · "
              f"weekly {lb_s}% → {la.get('secondary_pct')}%"
              + (f" · LIMIT REACHED: {la['limit_reached']}" if la.get("limit_reached") else ""))
    if recovery:
        print(f" recovery   : all panes closed {recovery.get('closed_s')}s after cleanup began · "
              f"Observatory answering at {recovery.get('obs_answering_s')}s")
    for label, u in summary["ui"].items():
        print(f" UI ({label:4}) : {u['ok']}/{u['switches']} page switches usable · {u['slow']} slow · "
              f"{u['failed']} failed · {u.get('wrong_count', 0)} Terminal Page missing panes · appears p50 {(u['page_appears_s'] or {}).get('p50')}s · usable p50 "
              f"{(u['page_usable_s'] or {}).get('p50')}s / max {(u['page_usable_s'] or {}).get('max')}s")
        print(f"              per page: " + ", ".join(f"{pg} {b['ok']}/{b['of']}" for pg, b in u["by_page"].items())
              + f" · Terminal Page showed/running {u['terminal_page_counter']}")
    if errors:
        print(f" errors     : {summary['error_samples'][:3]}")
    if summary["aborted"]:
        print(f" ABORTED    : {summary['aborted']}")
    print(f" files      : {run_dir}")
    print("===============================================")
    return 1 if summary["aborted"] else 0


if __name__ == "__main__":
    sys.exit(main())
