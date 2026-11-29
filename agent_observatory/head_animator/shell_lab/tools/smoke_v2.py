#!/usr/bin/env python3
"""smoke_v2.py — headless GPU proof that lumencore_avatar_v2.html (the de-bundled shell) is honest.

Isolated from /talk: serves agent_observatory/ statically and drives the NEW shell directly in GPU
headless Chrome (same flags as scripts/screenshot_gpu.sh), proving the gate-critical behaviours on
the rebuilt source before any iframe swap:
  1. boots + exposes window.__ariaComp, no page errors;
  2. BALL-NEVER: __ariaComp.headGroup is undefined (no procedural head object exists at all), and
     the render canvas is empty until the real head is applied;
  3. the real ?head GLB loads (modelLoaded) with mesh children in modelGroup;
  4. talking mouth: mouthOpenNorm oscillates after a posted holo-phase 'talking'
     (verify_talk_mouth's rule: talk_amp >= 0.15 AND talk_amp - idle_amp >= 0.10);
  5. sleeping-mesh swap: after 'sleeping', sleepGroup.visible && !modelGroup.visible.

Run:  python3 head_animator/shell_lab/tools/smoke_v2.py            (from agent_observatory/)
      python3 tools/smoke_v2.py --head sagenode                    (from shell_lab/)
"""
import argparse, asyncio, os, sys, time, subprocess, http.server, socketserver, threading, functools

_SHELL_LAB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))            # .../head_animator/shell_lab
_HEAD_ANIMATOR = os.path.dirname(_SHELL_LAB)                                        # .../head_animator
_OBS = os.path.dirname(_HEAD_ANIMATOR)                                             # .../agent_observatory
sys.path.insert(0, os.path.join(_OBS, "scripts"))
from verify_talk_mouth import CDP  # reuse the exact GPU-headless CDP driver


def serve(directory: str, port: int):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
    httpd = socketserver.TCPServer(("127.0.0.1", port), handler)
    httpd.allow_reuse_address = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


async def sample_amp(cdp: CDP, seconds=2.4, interval=0.08):
    """max-min of __ariaComp.mouthOpenNorm over a window (the bob-robust jaw signal)."""
    vals = []
    t0 = time.time()
    while time.time() - t0 < seconds:
        v = await cdp.js("(function(){var c=window.__ariaComp;return c?c.mouthOpenNorm:null;})()")
        if isinstance(v, (int, float)):
            vals.append(v)
        await asyncio.sleep(interval)
    return (max(vals) - min(vals)) if vals else 0.0, vals


async def state(cdp: CDP):
    return await cdp.js(
        "(function(){var c=window.__ariaComp;if(!c)return null;"
        "function v(g){return g?{visible:!!g.visible,children:g.children?g.children.length:0}:null;}"
        "return{phase:c.phase,modelLoaded:!!c.modelLoaded,sleepLoaded:!!c.sleepLoaded,"
        "mouthOpen:c.mouthOpen,mouthOpenNorm:c.mouthOpenNorm,hasHeadGroup:(c.headGroup!==undefined),"
        "headGroup:v(c.headGroup),modelGroup:v(c.modelGroup),sleepGroup:v(c.sleepGroup)};})()")


async def post(cdp: CDP, phase: str):
    await cdp.js("window.postMessage({type:'holo-phase',phase:%r},'*');'ok'" % phase)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--head", default="lumencore")
    ap.add_argument("--port", type=int, default=18077)
    ap.add_argument("--cdp-port", type=int, default=9466)
    ap.add_argument("--headful", action="store_true")
    args = ap.parse_args()

    httpd = serve(_OBS, args.port)
    url = (f"http://127.0.0.1:{args.port}/head_animator/shell_lab/lumencore_avatar_v2.html"
           f"?head={args.head}&name=LumenCore")
    print(f"[smoke] serving {_OBS} on :{args.port}")
    print(f"[smoke] url = {url}")

    cdp = CDP(url, args.cdp_port, args.headful)
    results = []
    def check(name, ok, detail=""):
        results.append((name, ok, detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")

    try:
        await cdp.start()
        # capture page errors from the very first document
        await cdp.cmd("Page.addScriptToEvaluateOnNewDocument", {"source":
            "window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message||e)));"
            "addEventListener('unhandledrejection',e=>__errs.push('rej:'+e.reason));"})
        await cdp.navigate(url)

        # (2) ball-never DURING load: within the first ~1.2s the ball must not exist / not paint
        await asyncio.sleep(1.2)
        s0 = await state(cdp)
        check("boots (window.__ariaComp present)", bool(s0), "" if s0 else "no __ariaComp")
        if s0:
            check("ball-never (no headGroup object exists)", s0.get("hasHeadGroup") is False,
                  f"hasHeadGroup={s0.get('hasHeadGroup')} headGroup={s0.get('headGroup')}")
            check("empty scene pre-load (modelGroup has no children yet)",
                  (s0.get("modelGroup") or {}).get("children", 0) == 0 or s0.get("modelLoaded"),
                  f"modelGroup={s0.get('modelGroup')} modelLoaded={s0.get('modelLoaded')}")

        # (3) real head loads
        t0 = time.time()
        while time.time() - t0 < 60:
            s = await state(cdp)
            if s and s.get("modelLoaded"):
                break
            await asyncio.sleep(0.5)
        s = await state(cdp)
        loaded = bool(s and s.get("modelLoaded"))
        check("real ?head GLB loaded (modelLoaded)", loaded,
              f"after {time.time()-t0:.1f}s modelGroup={s.get('modelGroup') if s else None}")
        if loaded:
            check("modelGroup has mesh children", (s.get("modelGroup") or {}).get("children", 0) > 0,
                  f"children={(s.get('modelGroup') or {}).get('children')}")

        # (4) talking mouth oscillates — same acceptance criterion as verify_talk_mouth.py:
        #     talk_amp >= 0.15 AND (talk_amp - idle_amp) >= 0.10 (mouthOpenNorm, bob-robust).
        await post(cdp, "idle")
        await asyncio.sleep(1.5)                       # let the mouth settle to rest
        idle_amp, _ = await sample_amp(cdp, seconds=2.5)
        await post(cdp, "talking")
        talk_amp, vals = await sample_amp(cdp, seconds=5.0)
        AMP_MIN, MARGIN = 0.15, 0.10
        check("talking mouth oscillates (talk>=0.15 & talk-idle>=0.10)",
              talk_amp >= AMP_MIN and (talk_amp - idle_amp) >= MARGIN,
              f"mouthOpenNorm talk_amp={talk_amp:.3f} idle_amp={idle_amp:.3f} "
              f"talk_max={max(vals) if vals else 0:.3f} (n={len(vals)})")

        await post(cdp, "idle")
        await asyncio.sleep(1.0)

        # (5) sleeping-mesh swap (sleeping.glb is deferred until modelLoaded, then ~40MB fetch+parse)
        t0 = time.time()
        while time.time() - t0 < 75:
            s = await state(cdp)
            if s and s.get("sleepLoaded"):
                break
            await asyncio.sleep(0.5)
        s = await state(cdp)
        check("sleeping.glb loaded (sleepLoaded)", bool(s and s.get("sleepLoaded")),
              f"after {time.time()-t0:.1f}s")
        await post(cdp, "sleeping")
        await asyncio.sleep(1.2)
        s = await state(cdp)
        if s:
            sg = s.get("sleepGroup") or {}
            mg = s.get("modelGroup") or {}
            check("sleeping swap: sleepGroup visible & modelGroup hidden",
                  bool(sg.get("visible")) and not bool(mg.get("visible")),
                  f"sleepGroup.visible={sg.get('visible')} modelGroup.visible={mg.get('visible')}")

        # (1) no page errors
        errs = await cdp.js("JSON.stringify(window.__errs||[])")
        check("no page errors", errs in ("[]", None, ""), f"errors={errs}")

        img = await cdp.shot()
        out = os.path.join(_SHELL_LAB, "tools", "_smoke_shot.png")
        img.save(out)
        print(f"[smoke] screenshot -> {out}")
    finally:
        await cdp.close(keep=False)
        httpd.shutdown()

    ok = all(r[1] for r in results)
    print(f"\n[smoke] {'ALL PASS' if ok else 'FAIL'} — {sum(1 for r in results if r[1])}/{len(results)} checks")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
