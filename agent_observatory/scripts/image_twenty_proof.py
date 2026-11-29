"""The 20-image proof for one CLI (card 2026-10-27_0001): one message, twenty pixel-challenge images.

Spawns a DISPOSABLE pane through ``POST /api/terminal/new`` (never types into any other pane),
makes twenty challenge PNGs (``image_phase0_challenge.py`` — each carries its own random code that
exists only in its pixels), uploads them through the real upload route, sends ONE message through
the ordinary ``/send`` door with ``attachment_ids`` and a caption asking for every code, waits for
the reply, grades it, and writes the evidence file.

A CLI PASSES when its reply lists all 20 codes AND the turn is one clean ``observatory_sendbox``
ledger event with ``mixed`` False. When a CLI misses codes, ``--count N`` repeats the proof at a
smaller N to find the largest count that passes (that number becomes the CLI's ``max_images``).

    python3 scripts/image_twenty_proof.py http://127.0.0.1:8191 claude \\
        --out docs/evidence/image_turns_phase0/claude_20.json [--count 20] [--wait 600]

Run it against a scratch Observatory with ``chat_history.transcript_source: provider`` (the replies
are read from the CLI's own transcript). The pane is closed afterwards.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import image_phase0_challenge as challenge  # noqa: E402

#: The wording the Live-composer proof uses: it does NOT say how many images there are (the model must count).
CAPTION_NO_COUNT = ("Each image has a 6-character code. Reply ONLY with a numbered list `1: CODE` … in order.")
CAPTION = ("Each of the {n} images attached to this message has a 6-character code written in it. "
           "Read every one. Reply with ONLY a numbered list, one per line, in the order the images "
           "were given: `1: CODE`, `2: CODE`, and so on. No other text.")


def call(base: str, method: str, path: str, body=None, timeout: float = 60, raw: bytes | None = None,
         headers: dict | None = None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {}
    except Exception as e:  # noqa: BLE001
        return 0, {"error": str(e)}


def upload(base: str, pane: str, path: str) -> dict:
    boundary = "----proof" + uuid.uuid4().hex
    with open(path, "rb") as fh:
        data = fh.read()
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="files"; '
            f'filename="{os.path.basename(path)}"\r\nContent-Type: image/png\r\n\r\n').encode() \
        + data + f"\r\n--{boundary}--\r\n".encode()
    status, d = call(base, "POST", f"/api/pane/{pane}/attachments?surface=live&gesture=drop",
                     raw=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    if status != 200 or not d.get("ok"):
        raise SystemExit(f"upload failed ({status}): {d}")
    return d["attachments"][0]


def tail(base: str, pane: str, n: int = 40) -> str:
    _, d = call(base, "GET", f"/api/pane/{pane}")
    lines = d.get("lines")
    text = "\n".join(lines) if isinstance(lines, list) else (d.get("screen") or d.get("text") or "")
    return "\n".join([ln for ln in text.splitlines() if ln.strip()][-n:])


def wait_ready(base: str, pane: str, boot: float) -> str:
    deadline = time.time() + boot
    state = ""
    while time.time() < deadline:
        _, d = call(base, "GET", "/api/terminals")
        row = next((r for r in d.get("terminals") or [] if r.get("pane_id") == pane), {})
        state = str(row.get("state") or "")
        if state in ("WAITING", "IDLE") and not row.get("busy"):
            time.sleep(4)
            return state
        time.sleep(2)
    return state


def grade(reply: str, keys: list[dict]) -> dict:
    found = [k["code"] for k in keys if k["code"] in reply.upper().replace(" ", "")
             or k["code"] in reply.upper()]
    return {"expected": len(keys), "found": len(found), "found_codes": found,
            "missing": [k["code"] for k in keys if k["code"] not in found]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("cli")
    ap.add_argument("--out", required=True)
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--wait", type=float, default=600, help="seconds to wait for the reply")
    ap.add_argument("--boot", type=float, default=90, help="seconds to wait for the CLI to be ready")
    ap.add_argument("--stall", type=float, default=240,
                    help="stop waiting when the transcript has not grown for this many seconds")
    ap.add_argument("--settle", type=float, default=0,
                    help="extra seconds to wait after the CLI reads idle (hermes needs ~60: a line typed while "
                         "it is still starting is swallowed)")
    ap.add_argument("--no-count", action="store_true",
                    help="caption does not state how many images there are (the Live proof's wording)")
    ap.add_argument("--keep-pane", action="store_true")
    ap.add_argument("--pane", help="reuse a disposable pane this run spawned (skips the spawn)")
    ap.add_argument("--pre-keys", help="comma-separated keys sent once after boot (e.g. a trust prompt)")
    a = ap.parse_args(argv)
    base, cli, n = a.base.rstrip("/"), a.cli, a.count
    ev: dict = {"cli": cli, "count": n, "door": "POST /api/pane/{id}/send {text, enter:true, attachment_ids}",
                "started_at": time.time()}
    if a.pane:
        pane = a.pane
    else:
        status, d = call(base, "POST", "/api/terminal/new", {"agent": cli})
        if not d.get("ok"):
            raise SystemExit(f"spawn failed: {d}")
        pane = d["pane_id"]
    ev["pane_id"], ev["spawned_via"] = pane, "POST /api/terminal/new (disposable pane of this run)"
    try:
        ev["boot_state"] = wait_ready(base, pane, a.boot)
        time.sleep(a.settle)
        if a.pre_keys:
            call(base, "POST", f"/api/pane/{pane}/send",
                 {"pane_id": pane, "keys": a.pre_keys.split(",")})
            time.sleep(6)
        _, sup = call(base, "GET", f"/api/pane/{pane}/image_support")
        ev["image_support"] = sup
        if not sup.get("enabled"):
            ev["result"] = "NOT RUN — image paste is not enabled for this pane"
            raise SystemExit(json.dumps(ev["image_support"]))
        work = tempfile.mkdtemp(prefix="img20_")
        keys, atts = [], []
        for i in range(n):
            k = challenge.make(work)
            keys.append({"n": i + 1, "code": k["code"], "shape": k["shape"], "colour": k["colour"]})
            atts.append(upload(base, pane, k["path"]))
        ev["answer_key"] = keys
        ev["attachment_ids"] = [x["id"] for x in atts]
        caption = CAPTION_NO_COUNT if a.no_count else CAPTION.format(n=n)
        t0 = time.time()
        status, resp = call(base, "POST", f"/api/pane/{pane}/send",
                            {"pane_id": pane, "text": caption, "enter": True,
                             "attachment_ids": ev["attachment_ids"]}, timeout=120)
        ev["send_status"], ev["send_response"] = status, resp
        events = resp.get("input_events") or []
        line = (events[0].get("text") if events else "") or ""
        ev["typed_line_chars"] = len(line)
        time.sleep(3)
        scr = tail(base, pane, 60)
        ev["pasted_text_block_seen"] = bool(re.search(r"\[Pasted (text|content)", scr, re.I))
        seq = events[0].get("seq") if events else None
        reply, deadline = "", t0 + a.wait
        # PASS needs the BOUND reply: the chat's latest_reply for THIS ledger seq (complete, assistant,
        # durable stored_chat) listing every code. The raw provider transcript is recorded too, but it
        # is not the grade: a CLI can read all the images and still have its reply parked unbound
        # (Claude rewrote a 20-path prompt to "[Image #1]…", so the reply never joined the turn).
        last_len, last_growth = -1, time.time()
        raw = ""
        while time.time() < deadline:
            _, sl = call(base, "GET", f"/api/session_log/{pane}?tools=1")
            raw = "\n".join(str(x) for x in sl.get("lines") or [])
            _, lr = call(base, "GET", f"/api/session_log/{pane}/latest_reply")
            # bound to THIS turn: by ledger seq when the reply carries one; a provider-record reply
            # (codex) has no seq and binds by the prompt it answers, so match the caption + time
            same_turn = (lr.get("input_seq") == seq if "input_seq" in lr
                         else (lr.get("prompt_at") or 0) >= t0 - 5 and caption[:40] in str(lr.get("prompt") or ""))
            bound = bool(same_turn and lr.get("complete") and lr.get("role") == "assistant"
                         and lr.get("text"))
            if bound:
                ev["latest_reply"] = lr
                reply = lr["text"]
                if sum(1 for k in keys if k["code"] in reply.upper()) == n:
                    break
            if len(raw) != last_len:
                last_len, last_growth = len(raw), time.time()
            if time.time() - t0 > 60 and time.time() - last_growth > a.stall:
                reply = reply or ""
                break
            time.sleep(5)
        ev["raw_transcript_codes_found"] = sum(1 for k in keys if k["code"] in raw.upper())
        ev["raw_transcript"] = raw[-6000:]
        ev["reply_seconds"] = round(time.time() - t0, 1)
        ev["reply_text"] = reply
        _, il = call(base, "GET", f"/api/pane/{pane}/input_log")
        ev["input_log"] = il
        _, sl = call(base, "GET", f"/api/session_log/{pane}?tools=1")
        ev["session_log"] = {k: sl.get(k) for k in ("source", "total", "requested_source",
                                                    "effective_source", "fallback_reason")}
        ev["screen_tail"] = tail(base, pane, 40)
        sent = [e for e in (il.get("events") or []) if e.get("seq") == seq]
        one_clean = (len(il.get("events") or []) == 1 and len(sent) == 1
                     and sent[0].get("source") == "observatory_sendbox" and not sent[0].get("mixed"))
        g = grade(reply, keys)
        ev["grade"] = g
        ev["one_clean_sendbox_event"] = one_clean
        ev["passed"] = bool(reply) and g["found"] == n and one_clean
        ev["result"] = "PASS" if ev["passed"] else "FAIL"
    finally:
        if not a.keep_pane:
            ev["closed"] = call(base, "POST", f"/api/pane/{pane}/close", {})[0]
        ev["finished_at"] = time.time()
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(ev, fh, indent=1, ensure_ascii=False)
    print(json.dumps({k: ev.get(k) for k in ("cli", "count", "result", "grade", "reply_seconds",
                                             "typed_line_chars", "pasted_text_block_seen",
                                             "one_clean_sendbox_event")}, indent=1))
    return 0 if ev.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
