#!/usr/bin/env python3
"""Page-switch probe for the Agent Observatory: can a person still use the UI?

Opens a real (headless Chromium) browser and keeps switching between Observatory pages for
--duration seconds, like someone clicking through the nav. For every switch it records:

  dom_s     seconds until the page's HTML is there (the page "appears")
  ready_s   seconds until its data calls have settled (network idle) — the page is usable
  status    ok | slow (no network idle within --settle) | failed (no HTML within --timeout)
  shown     on the Terminal Page: the "terminals N" counter it shows (0 while panes run = broken)

One JSON object per line → --out. Needs Playwright; stress_panels.py runs it with the first
Python that can import it (WEBSHOT_PYTHON, then python3).

    python ui_probe.py --out probe.jsonl --duration 120
"""
from __future__ import annotations

import argparse
import json
import re
import time

PAGES = ["/live_pty", "/", "/crew", "/train", "/closed", "/settings"]


def ptyd_live() -> int | None:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8132/health", timeout=5) as r:
            return int(json.loads(r.read())["live"])
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8131")
    ap.add_argument("--out", required=True)
    ap.add_argument("--duration", type=float, default=60)
    ap.add_argument("--timeout", type=float, default=30, help="s to wait for the HTML (default 30)")
    ap.add_argument("--settle", type=float, default=10,
                    help="s a page gets to become usable (network idle; on the Terminal Page: the right "
                         "terminal count shown) — longer than this counts as not usable (default 10)")
    ap.add_argument("--label", default="")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    end = time.monotonic() + args.duration
    with sync_playwright() as p, open(args.out, "a") as out:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 900})

        # The page's own data calls (fetch/XHR). A page is "usable" once every data call it made
        # while loading has come back — pages that poll never go network-quiet, so plain
        # networkidle would call a working page slow.
        reqs: dict = {}        # request -> [start, end or None, failed]

        def on_req(r):
            if r.resource_type in ("fetch", "xhr"):
                reqs[r] = [time.monotonic(), None, False]

        def on_end(r, failed=False):
            if r in reqs and reqs[r][1] is None:
                reqs[r][1] = time.monotonic()
                reqs[r][2] = failed

        page.on("request", on_req)
        page.on("requestfinished", on_end)
        page.on("requestfailed", lambda r: on_end(r, True))

        i = 0
        while time.monotonic() < end:
            path = PAGES[i % len(PAGES)]
            i += 1
            rec = {"t": round(time.time(), 1), "label": args.label, "page": path}
            expected = ptyd_live() if path == "/live_pty" else None
            reqs.clear()
            t0 = time.monotonic()
            try:
                page.goto(args.base + path, wait_until="domcontentloaded", timeout=args.timeout * 1000)
                rec["dom_s"] = round(time.monotonic() - t0, 2)
                stop = t0 + args.settle
                # initial data load = the calls started in the first 3 s; done when they have all
                # answered and nothing new started for 0.5 s (or 3 s passed)
                while time.monotonic() < stop:
                    now = time.monotonic()
                    initial = [v for v in reqs.values() if v[0] - t0 < 3]
                    pending = [v for v in initial if v[1] is None]
                    last_start = max((v[0] for v in initial), default=t0)
                    if not pending and now - t0 >= 0.8 and (now - last_start >= 0.5 or now - t0 >= 3):
                        break
                    page.wait_for_timeout(100)
                initial = [v for v in reqs.values() if v[0] - t0 < 3]
                data_ok = all(v[1] is not None for v in initial)
                failed = sum(1 for v in initial if v[2])
                data_done = max((v[1] for v in initial if v[1] is not None), default=t0 + rec["dom_s"])
                rec["calls"] = len(initial)
                rec["failed_calls"] = failed
                shown = None
                if path == "/live_pty":
                    # usable = it shows the panes that are really running (ptyd's live count)
                    rec["expected"] = expected
                    while True:
                        try:
                            shown = int(page.locator("#h-terms").text_content(timeout=1000) or "x")
                        except Exception:
                            shown = None
                        if shown is not None and expected is not None and shown >= expected:
                            break
                        if time.monotonic() >= stop:
                            break
                        page.wait_for_timeout(300)
                    rec["shown"] = shown
                if path == "/live_pty" and expected and (shown or 0) < expected:
                    rec["status"] = "wrong_count"
                elif data_ok and failed == 0:
                    rec["status"] = "ok"
                    rec["ready_s"] = round(max(data_done, t0 + rec["dom_s"]) - t0, 2)
                    if path == "/live_pty":
                        rec["ready_s"] = round(time.monotonic() - t0, 2)
                else:
                    rec["status"] = "slow"
            except Exception as e:
                rec["status"] = "failed"
                rec["dom_s"] = round(time.monotonic() - t0, 2)
                rec["error"] = str(e).splitlines()[0][:160]
            out.write(json.dumps(rec) + "\n")
            out.flush()
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
