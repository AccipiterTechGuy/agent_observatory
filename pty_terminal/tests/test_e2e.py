"""
End-to-end verification against a LIVE ptyd + web app.

Covers PLAN.md "Verification":
  - spawn a shell, write `echo hi`, assert it appears in the WS stream
  - restart the web app, assert the session persists with backlog
  - spawn 50 in a guarded loop, assert the cap holds + RSS stays bounded (no OOM)

Assumes start_ptyd.sh + start_web.sh are already running (the runner script does
that). Uses only stdlib + httpx + websockets (already in the venv).
"""
import asyncio
import os
import subprocess
import sys
import time

import httpx
import websockets

WEB = os.environ.get("WEB_URL", "http://127.0.0.1:8121")
WEB_WS = WEB.replace("http", "ws")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  — {detail}" if detail else ""))


async def collect(ws, want: bytes, timeout=3.0) -> bytes:
    buf = bytearray()
    end = time.time() + timeout
    while time.time() < end:
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=end - time.time())
        except (asyncio.TimeoutError, Exception):
            break
        if isinstance(frame, (bytes, bytearray)):
            buf.extend(frame)
            if want in buf:
                break
    return bytes(buf)


async def main():
    async with httpx.AsyncClient(base_url=WEB, timeout=10) as c:
        h = (await c.get("/api/health")).json()
        check("health reachable", h.get("ok") is True, str(h))

        # ---- spawn a bash + echo over WS ----
        r = await c.post("/api/sessions", json={"argv": ["/bin/bash", "--norc", "-i"],
                                                "cols": 100, "rows": 30, "label": "e2e-bash"})
        check("spawn 201", r.status_code == 201, str(r.status_code))
        sid = r.json()["id"]

        async with websockets.connect(f"{WEB_WS}/ws/{sid}", max_size=None) as ws:
            await ws.send(b"echo MARK_alpha_123\n")
            out = await collect(ws, b"MARK_alpha_123")
            check("echo round-trips over WS", b"MARK_alpha_123" in out)
            # write something into the ring for the persistence check
            await ws.send(b"echo PERSIST_token_777\n")
            await collect(ws, b"PERSIST_token_777")

        # ---- restart the web app; session must survive in ptyd ----
        subprocess.run(["bash", os.path.join(ROOT, "teardown_web_only.sh")],
                       cwd=ROOT, check=False, capture_output=True)
        time.sleep(0.5)
        subprocess.run(["bash", os.path.join(ROOT, "start_web.sh")],
                       cwd=ROOT, check=False, capture_output=True)
        time.sleep(1.2)

    async with httpx.AsyncClient(base_url=WEB, timeout=10) as c:
        lst = (await c.get("/api/sessions")).json()["sessions"]
        survived = next((s for s in lst if s["id"] == sid), None)
        check("session survives web restart", survived is not None and survived["alive"])

        async with websockets.connect(f"{WEB_WS}/ws/{sid}", max_size=None) as ws:
            backlog = await collect(ws, b"PERSIST_token_777", timeout=2.0)
            check("backlog replays on reattach", b"PERSIST_token_777" in backlog)
            # still interactive after restart?
            await ws.send(b"echo AFTER_restart_999\n")
            out = await collect(ws, b"AFTER_restart_999")
            check("still interactive after restart", b"AFTER_restart_999" in out)

        # ---- guarded spawn loop: cap holds, RSS bounded ----
        rss0 = _ptyd_rss_mb()
        spawned, rejected = 0, 0
        for i in range(50):  # GUARD: fixed bound, never infinite
            rr = await c.post("/api/sessions", json={"argv": ["/bin/sleep", "120"],
                                                     "label": f"flood-{i}"})
            if rr.status_code == 201:
                spawned += 1
            elif rr.status_code == 429:
                rejected += 1
        lst = (await c.get("/api/sessions")).json()["sessions"]
        live = sum(1 for s in lst if s["alive"])
        check("cap holds under 50-spawn flood", live <= h.get("max", 16) + 1,
              f"live={live} max={h.get('max')} spawned={spawned} rejected={rejected}")
        check("excess spawns rejected (429)", rejected > 0, f"rejected={rejected}")
        rss1 = _ptyd_rss_mb()
        check("ptyd RSS bounded (no OOM)", (rss1 - rss0) < 200,
              f"rss {rss0:.0f}->{rss1:.0f} MB (+{rss1 - rss0:.0f})")

        # cleanup flood
        for s in lst:
            if str(s.get("label", "")).startswith("flood-") or s["id"] == sid:
                await c.delete(f"/api/sessions/{s['id']}", params={"force": 1})

    # ---- regression: /attach must ALWAYS unsubscribe on disconnect ----
    # Guards the CancelledError-escapes-suppress(Exception) leak that pegged the
    # daemon at 100% CPU (one orphaned subscriber per disconnect). Talk to ptyd
    # DIRECTLY to isolate the daemon fix from any web-relay behaviour.
    PTYD = os.environ.get("PTYD_URL", "http://127.0.0.1:8122")
    PTYD_WS = PTYD.replace("http", "ws")
    async with httpx.AsyncClient(base_url=PTYD, timeout=10) as c:
        r = await c.post("/sessions", json={"argv": ["/bin/sleep", "120"],
                                            "label": "leak-regress"})
        lsid = r.json()["id"]

        async def subs(sid):
            sl = (await c.get("/sessions")).json()["sessions"]
            s = next((x for x in sl if x["id"] == sid), None)
            return s["subscribers"] if s else -1

        base = await subs(lsid)
        # Clean attach + clean close, repeated. An idle session keeps pump_output
        # parked on queue.get — exactly the case the old finally leaked on. The
        # count must return to baseline after EVERY close (no monotonic growth).
        leaked = False
        for i in range(3):
            async with websockets.connect(f"{PTYD_WS}/attach/{lsid}", max_size=None):
                await asyncio.sleep(0.2)
                opened = await subs(lsid)
            await asyncio.sleep(0.4)
            closed = await subs(lsid)
            if not (opened == base + 1 and closed == base):
                leaked = True
            check(f"attach #{i}: subscribers return to baseline after clean close",
                  opened == base + 1 and closed == base,
                  f"base={base} opened={opened} closed={closed}")
        check("no subscriber leak across 3 attach/close cycles", not leaked)

        # gc_subscribers relief endpoint responds with the expected shape.
        g = await c.post(f"/sessions/{lsid}/gc_subscribers")
        gj = g.json()
        check("gc_subscribers endpoint works",
              g.status_code == 200 and {"before", "dropped", "after"} <= set(gj), str(gj))

        await c.delete(f"/sessions/{lsid}", params={"force": 1})

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} E2E checks passed")
    return 0 if passed == len(results) else 1


def _ptyd_rss_mb() -> float:
    try:
        pid = int(open(os.path.join(ROOT, "ptyd.pid")).read().strip())
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
