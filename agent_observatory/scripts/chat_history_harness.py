#!/usr/bin/env python3
"""chat_history reliability harness.

Sends a scripted exchange to a live pane (one message at a time, waiting for each reply to
finish), then reads what chat_history captured and reports: are all user + assistant messages
present EXACTLY ONCE, in order, with no duplicates and no misses?

Usage:  chat_history_harness.py <pane_id> "msg1" "msg2" ...
Reads OBSERVATORY_PORT (default 8031) and the chat_history dir from config.
"""
from __future__ import annotations
import json, os, re, sys, time, urllib.request
from pathlib import Path

# Reuse the observatory's canonical chat-history dir (derived from THIS checkout's location,
# never a hardcoded main-tree path) so a worktree run reports against the instance under test.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from observatory import config  # noqa: E402

PORT = os.environ.get("OBSERVATORY_PORT", "8131")
BASE = f"http://127.0.0.1:{PORT}"
CHAT_DIR = str(config.CHAT_HISTORY_DIR)


def _get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=15) as r:
        return json.loads(r.read())


def _post(path: str, body: dict):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def _state(pane: str) -> str:
    for t in _get("/api/terminals").get("terminals", []):
        if (t.get("pane_id") or "").startswith(pane[:8]):
            return (t.get("visual_state") or "") + "/" + (t.get("state") or "")
    return "?"


def _wait_idle(pane: str, timeout=120):
    """Wait for the pane to start working then settle back to idle/finished."""
    t0 = time.time()
    started = False
    while time.time() - t0 < timeout:
        s = _state(pane)
        if any(k in s for k in ("working", "thinking", "PROCESSING")):
            started = True
        if started and ("idle" in s or "finished" in s):
            time.sleep(3)  # settle
            return True
        time.sleep(2)
    return False


def _chat_file(pane: str):
    """Find the chat_history .md for this pane (newest if several)."""
    hits = []
    for fn in os.listdir(CHAT_DIR):
        if not fn.endswith(".md"):
            continue
        p = os.path.join(CHAT_DIR, fn)
        head = open(p, encoding="utf-8", errors="replace").read(600)
        if f"pane_id: {pane}" in head:
            hits.append((os.path.getmtime(p), p))
    return sorted(hits)[-1][1] if hits else None


# The role heading, with a user turn's optional ``[<ingress source>]`` provenance marker
# (chat_history/ingress.py). Anchoring the newline straight after the role would skip every
# stamped user turn.
_BLOCK = re.compile(
    r"^## .*? - (user|assistant)(?:\s+\[[a-z][a-z0-9_]*(?:\#\d+)?\])?\n(.*?)(?=^## |\Z)", re.M | re.S)


def _captured(pane: str):
    """[(role, text)] from the pane's chat_history file, in order."""
    p = _chat_file(pane)
    if not p:
        return []
    text = open(p, encoding="utf-8", errors="replace").read()
    return [(role, body.strip()) for role, body in _BLOCK.findall(text)]


def run(pane: str, messages: list[str]) -> dict:
    print(f"[harness] pane={pane}  {len(messages)} scripted messages")
    for i, m in enumerate(messages, 1):
        r = _post(f"/api/pane/{pane}/send", {"text": m, "enter": True})
        ok = r.get("ok") and r.get("sent")
        print(f"  send {i}: {m[:40]!r} -> {'ok' if ok else r}")
        if not _wait_idle(pane):
            print(f"  !! pane never settled after msg {i}")
        time.sleep(2)
    time.sleep(8)  # let the archive sweep flush
    cap = _captured(pane)

    users = [t for role, t in cap if role == "user"]
    assts = [t for role, t in cap if role == "assistant"]
    # checks
    missing_users = [m for m in messages if m not in users]
    dup_users = [m for m in set(users) if users.count(m) > 1]
    dup_assts = [a[:30] for a in set(assts) if assts.count(a) > 1]
    result = {
        "captured_blocks": len(cap),
        "user_msgs": len(users), "assistant_msgs": len(assts),
        "expected_users": len(messages),
        "missing_users": missing_users,
        "duplicate_users": dup_users,
        "duplicate_assistants": dup_assts,
        "order": [role for role, _ in cap],
    }
    ok = (not missing_users and not dup_users and not dup_assts
          and len(assts) >= len(messages))   # at least one reply per message
    result["PASS"] = ok
    return result


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__); sys.exit(2)
    pane = sys.argv[1]
    msgs = sys.argv[2:]
    res = run(pane, msgs)
    print("\n=== RESULT ===")
    for k, v in res.items():
        print(f"  {k}: {v}")
    sys.exit(0 if res["PASS"] else 1)
