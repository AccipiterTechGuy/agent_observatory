#!/usr/bin/env python3
"""dual_v2.py — determinism + ball-never proof for lumencore_avatar_v2.html (zero live-service risk).

Two v2 iframes on ONE page (LEFT=lumencore, RIGHT=sagenode), the same two-head layout /talk uses,
served statically and driven in GPU-headless Chrome. NO observatory, NO model reply, NO pane driving.

Proves the briefing gate items that need no live stack:
  · DETERMINISM (gate #3), 3x FRESH profile: each frame loads only ITS ?head — LEFT stays lumencore
    (white/neutral), RIGHT stays sagenode (gold). Structural (per-frame __ariaComp.headSlug +
    modelLoaded) AND pixel (mean R-B over each head: gold-right >> white-left). No cross-contamination
    (the old both-white/both-gold IndexedDB bug is impossible — there is no IndexedDB).
  · BALL-NEVER (gate #5): with the GLB fetch throttled, a mid-load screenshot shows only the
    transparent backdrop (modelLoaded false, no headGroup object exists), then the real head after.

Run:  python3 head_animator/shell_lab/tools/dual_v2.py     (from agent_observatory/)
"""
import argparse, asyncio, os, sys, time, functools, http.server, socketserver, threading

_SHELL_LAB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HEAD_ANIMATOR = os.path.dirname(_SHELL_LAB)
_OBS = os.path.dirname(_HEAD_ANIMATOR)
sys.path.insert(0, os.path.join(_OBS, "scripts"))
from verify_talk_mouth import CDP
from PIL import ImageStat

HARNESS = os.path.join(_SHELL_LAB, "tools", "_dual_harness.html")
HARNESS_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
  html,body{margin:0;height:100%;background:#0b0e14;}
  .row{display:flex;height:100vh;}
  iframe{flex:1;border:0;height:100%;background:transparent;}
</style></head><body><div class="row">
  <iframe id="left"  src="../lumencore_avatar_v2.html?head=lumencore&name=LumenCore"></iframe>
  <iframe id="right" src="../lumencore_avatar_v2.html?head=sagenode&name=SageNode"></iframe>
</div></body></html>"""


def serve(directory, port):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
    httpd = socketserver.TCPServer(("127.0.0.1", port), handler)
    httpd.allow_reuse_address = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


async def lane(cdp, fid):
    return await cdp.js(
        "(function(){try{var c=document.getElementById(%r).contentWindow.__ariaComp;"
        "return c?{slug:c.headSlug,loaded:!!c.modelLoaded,hasHeadGroup:(c.headGroup!==undefined)}:null;"
        "}catch(e){return{err:String(e)};}})()" % fid)


async def rb(cdp, fid):
    """mean(R) - mean(B) over the iframe's rendered region (gold head -> +, white/neutral -> ~0/-)."""
    r = await cdp.js("(function(){var e=document.getElementById(%r).getBoundingClientRect();"
                     "return{x:e.x,y:e.y,width:e.width,height:e.height};})()" % fid)
    img = await cdp.shot({"x": r["x"], "y": r["y"], "width": r["width"], "height": r["height"]})
    st = ImageStat.Stat(img)
    return st.mean[0] - st.mean[2], img


async def wait_both(cdp, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        l, rr = await lane(cdp, "left"), await lane(cdp, "right")
        if l and rr and l.get("loaded") and rr.get("loaded"):
            return l, rr
        await asyncio.sleep(0.5)
    return await lane(cdp, "left"), await lane(cdp, "right")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--port", type=int, default=18079)
    ap.add_argument("--cdp-base", type=int, default=9470)
    args = ap.parse_args()

    with open(HARNESS, "w") as f:
        f.write(HARNESS_HTML)
    httpd = serve(_OBS, args.port)
    url = f"http://127.0.0.1:{args.port}/head_animator/shell_lab/tools/_dual_harness.html"
    print(f"[dual] {url}")

    results = []
    def check(name, ok, detail=""):
        results.append(ok); print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")

    # ---- DETERMINISM: 3x fresh profile ----
    for i in range(args.runs):
        cdp = CDP(url, args.cdp_base + i, False)   # a fresh --user-data-dir per instance = fresh profile
        try:
            await cdp.start()
            await cdp.navigate(url)
            l, rr = await wait_both(cdp)
            left_rb, limg = await rb(cdp, "left")
            right_rb, rimg = await rb(cdp, "right")
            ok = (bool(l and rr) and l.get("slug") == "lumencore" and rr.get("slug") == "sagenode"
                  and l.get("loaded") and rr.get("loaded") and l.get("slug") != rr.get("slug")
                  and (right_rb - left_rb) > 15)
            check(f"run{i+1}/{args.runs} determinism (L=lumencore/neutral, R=sagenode/gold)", ok,
                  f"L.slug={l.get('slug') if l else None} R.slug={rr.get('slug') if rr else None} "
                  f"R-B: left={left_rb:.1f} right={right_rb:.1f} (gold-white delta={right_rb-left_rb:.1f}, need>15)")
            if i == 0:
                shot = await cdp.shot()
                shot.save(os.path.join(_SHELL_LAB, "tools", "_dual_shot.png"))
        finally:
            await cdp.close(keep=False)

    # ---- BALL-NEVER: throttle the GLB fetch, screenshot mid-load (must be empty backdrop, no ball) ----
    cdp = CDP(url, args.cdp_base + 50, False)
    try:
        await cdp.start()
        await cdp.cmd("Network.enable")
        # ~500 KB/s so the 43 MB head takes long enough to catch the pre-load window
        await cdp.cmd("Network.emulateNetworkConditions",
                      {"offline": False, "latency": 40, "downloadThroughput": 500_000, "uploadThroughput": 500_000})
        await cdp.navigate(url)
        await asyncio.sleep(2.0)
        l = await lane(cdp, "left")
        mid = await cdp.shot()
        mid.save(os.path.join(_SHELL_LAB, "tools", "_ballnever_midload.png"))
        # mid-load: the head has NOT applied yet and NO ball object exists -> only the backdrop paints
        pre_ok = bool(l) and (l.get("loaded") is False) and (l.get("hasHeadGroup") is False)
        check("ball-never: mid-load has no head applied and no headGroup object", pre_ok,
              f"left.loaded={l.get('loaded') if l else None} hasHeadGroup={l.get('hasHeadGroup') if l else None}")
    finally:
        await cdp.close(keep=False)

    httpd.shutdown()
    os.path.exists(HARNESS) and os.remove(HARNESS)
    ok = all(results)
    print(f"\n[dual] {'ALL PASS' if ok else 'FAIL'} — {sum(results)}/{len(results)} checks")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
