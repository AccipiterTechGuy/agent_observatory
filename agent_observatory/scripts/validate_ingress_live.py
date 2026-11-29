#!/usr/bin/env python3
"""validate_ingress_live.py — BOTH ingress doors against a REAL pane, one CLI at a time.

``simulate_ingress_both_sides.py`` proves the contract deterministically over scripted screens;
this proves it against what a real agent CLI actually paints, at real production geometry, with a
real model answering. Both matter, and neither replaces the other: the simulator can be wrong
about a screen, and the live run cannot be re-run cheaply on every edit.

The two doors, both REAL here:

  * ``observatory_sendbox`` — the worktree's own ``POST /api/pane/{addr}/send`` handler is called
    in-process, and its ``actions.send_to_pane_by_id`` really writes to the live ptyd pane. The
    route's ingress record, its delivery gate and the PTY write are all the production ones.
  * ``direct_terminal``    — bytes written STRAIGHT to the pane through ``ptyd_client.input``,
    never touching the route. This is the operator typing into the terminal, exactly.

The pane's rendered screen is captured repeatedly while the model answers, and every capture is
replayed through ``runtime.loops._archive_chat_history_once`` — the same function the observatory
runs on a timer — with only the pane list, the capture source and the pane-identity lookup
stubbed, so the sweep sees our pane and our real screens. The three stores are the real ones,
redirected to a scratch dir.

Isolation and hygiene (the rules this kind of harness has broken before):
  * the store roots are redirected via ``OBSERVATORY_*_DIR`` BEFORE ``observatory.config`` is
    imported, so the live ``pane_logs/`` is never touched;
  * the shared ptyd is NEVER restarted, and only the pane THIS run spawned is closed, via ptyd
    ``DELETE ?force=1`` — never ``pkill``;
  * the pane runs in a throwaway workspace that is removed at the end.

Usage::

    python3 scripts/validate_ingress_live.py --cli codex [--report out.md] [--keep]

Exit code 0 = VALIDATED, 1 = NOT VALIDATED, 2 = harness/setup error.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent.parent
if str(_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(_PKG_DIR))

#: Strict, unique markers — short enough that no CLI wraps them, odd enough that nothing else on
#: a screen can collide with them.
MARK_SB = "ZQINGRESSBOX"       # sent through the Observatory route
MARK_TT = "ZQINGRESSTTY"       # typed straight into the terminal
STORY_PROMPT = "tell me a long story about a lighthouse, several paragraphs"

#: runtime -> (spawn runtime name, boot seconds, seconds to let each answer settle).
PROFILES = {
    "claude":      ("claude", 12, 45),
    "codex":       ("codex", 12, 45),
    "opencode":    ("opencode", 18, 45),
    "antigravity": ("antigravity", 18, 45),
    "hermes":      ("hermes", 12, 45),
    "grok":        ("grok", 12, 45),
    "kimi":        ("kimi", 14, 45),
    "qwen":        ("qwen", 14, 45),
}


def _log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


@dataclass
class Findings:
    cli: str
    checks: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c[1] for c in self.checks)

    def add(self, name, ok, detail=""):
        self.checks.append((name, bool(ok), str(detail)))


def _import(scratch: Path):
    """Import the worktree's own modules with the store roots already redirected."""
    os.environ["OBSERVATORY_CHAT_HISTORY_DIR"] = str(scratch / "chat_history")
    os.environ["OBSERVATORY_CODE_HISTORY_DIR"] = str(scratch / "code_history")
    os.environ["OBSERVATORY_TOOL_CALLS_DIR"] = str(scratch / "tool_calls")
    os.environ["OBSERVATORY_RECORDER_DIR"] = str(scratch / "recordings")
    # ARM the direct-terminal door for this run — it ships DISARMED per CLI
    # (ingress.direct_armed). Arming it here is the whole point: this harness is how a
    # CLI earns its place on that list.
    os.environ["OBSERVATORY_CHAT_DIRECT_TERMINAL_KINDS"] = "*"
    from types import SimpleNamespace

    from chat_history import ingress, store as chat_store
    from observatory import actions, config, holo_terminal, ptyd_client
    from runtime import loops
    return SimpleNamespace(config=config, actions=actions, holo=holo_terminal,
                           ptyd=ptyd_client, loops=loops, chat=chat_store, ingress=ingress)


def _screen(m, pane_id: str) -> str:
    try:
        return m.holo.capture(pane_id) or ""
    except Exception:
        return ""


def _replay(m, cli: str, pane_id: str, captures: list, ident: dict) -> None:
    """Feed every captured screen through the REAL archive sweep, in order.

    ``ident`` is the pane's REAL identity, frozen while the pane was still alive. It has to be:
    identity is ``pane_id|pid|start``, so resolving it after the kill (or inventing one) would
    map the replay to a DIFFERENT chat than the one the send route already wrote into — the two
    doors would land in two files and the whole reconciliation this run exists to prove would
    never be exercised."""
    real_list, real_cap, real_resolve = (m.holo.list_panes_rich, m.holo.capture,
                                         m.chat.resolve_pane)
    cur = {"screen": ""}
    m.holo.list_panes_rich = lambda: [{"pane_id": pane_id, "agent_kind": cli, "command": cli}]
    m.holo.capture = lambda addr, **kw: cur["screen"]
    m.chat.resolve_pane = lambda pid: dict(ident)
    m.config.CHAT_HISTORY_ARCHIVE_KINDS = (cli,)
    m.config.CHAT_HISTORY_ASSISTANT_SOURCES = (cli,)
    try:
        for shot in captures:
            cur["screen"] = shot
            m.loops._archive_watch.clear()
            m.loops._archive_chat_history_once()
    finally:
        m.holo.list_panes_rich, m.holo.capture = real_list, real_cap
        m.chat.resolve_pane = real_resolve


def _send_via_route(m, pane_id: str, text: str) -> int:
    """Door 1: the worktree's REAL send handler, writing to the REAL pane."""
    import asyncio

    real_resolve = m.chat.resolve_pane
    from api.pane_actions import api_pane_send
    try:
        resp = asyncio.run(api_pane_send(pane_id, {"pane_id": pane_id, "text": text,
                                                   "enter": True}))
        return resp.status_code
    finally:
        m.chat.resolve_pane = real_resolve


def _type_directly(m, pane_id: str, text: str) -> None:
    """Door 2: bytes straight into the PTY — the route never sees this."""
    m.ptyd.input(pane_id, text.encode("utf-8"))
    time.sleep(0.6)
    m.ptyd.input(pane_id, b"\r")


def _poll(m, pane_id: str, seconds: float, captures: list, every: float = 4.0) -> None:
    """Capture the rendered screen repeatedly while the model works — the streaming window the
    growing-prefix defect lives in."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        shot = _screen(m, pane_id)
        if shot.strip():
            captures.append(shot)
        time.sleep(every)


def run(cli: str, args) -> int:
    runtime, boot_s, settle_s = PROFILES[cli]
    scratch = Path(tempfile.mkdtemp(prefix=f"ingress-live-{cli}-"))
    workdir = Path(tempfile.mkdtemp(prefix=f"ingress-ws-{cli}-"))
    m = _import(scratch)
    f = Findings(cli=cli)

    if not m.ptyd.health().get("ok"):
        _log("FATAL: ptyd is not reachable — cannot spawn a live pane")
        return 2
    spawn = m.actions.spawn_crew_agent(runtime=runtime, cwd=str(workdir))
    if not spawn.get("ok"):
        _log(f"FATAL: spawn failed: {spawn.get('error')}")
        return 2
    pane_id = spawn["pane_id"]
    _log(f"{cli}: spawned pane {pane_id} in {workdir}; stores -> {scratch}")

    captures: list = []
    geometry = ""
    ident: dict = {}
    try:
        time.sleep(boot_s)
        # PRODUCTION GEOMETRY (122x43): what a pane is resized to the moment a board
        # subscriber attaches — every pane an operator is actually looking at. It is not a
        # detail: at 43 rows a long reply scrolls its own role marker off the screen while it
        # is still streaming, which is exactly the window the growing-prefix defect lives in.
        # A 300-row pane would never reproduce it. Retry the SIGWINCH — a TUI can win the
        # startup race and keep its boot layout.
        cols, rows = args.cols, args.rows
        seen = 0
        for attempt in range(1, 5):
            m.ptyd.resize(pane_id, cols, rows)
            time.sleep(2.0 if attempt == 1 else 1.5)
            seen = len(_screen(m, pane_id).splitlines())
            if seen >= rows - 8:
                break
        geometry = f"{seen} rows (requested {rows}x{cols})"
        _log(f"{cli}: geometry {geometry}")
        try:                                     # a throwaway cwd always raises a trust dialog
            from conveyor_engine import panes
            _log(f"{cli}: trust confirm: {panes._confirm_trust(pane_id)}")
        except Exception as exc:                                        # noqa: BLE001
            _log(f"{cli}: trust confirm raised ({exc!r}) — continuing")
        time.sleep(1.0)
        # Freeze the pane's REAL identity NOW, while it is alive — see _replay.
        ident = m.chat.resolve_pane(pane_id)

        # ---- DOOR 1: the Observatory send box ------------------------------
        status = _send_via_route(m, pane_id, MARK_SB)
        _log(f"{cli}: route send -> HTTP {status}")
        f.add("the route accepted the send", status == 200, f"HTTP {status}")
        _poll(m, pane_id, settle_s, captures)

        # ---- DOOR 2: typed straight into the terminal ----------------------
        _type_directly(m, pane_id, MARK_TT)
        _log(f"{cli}: typed {MARK_TT} directly into the PTY")
        _poll(m, pane_id, settle_s, captures)

        # ---- a LONG streaming reply, polled while it grows -----------------
        _type_directly(m, pane_id, STORY_PROMPT)
        _log(f"{cli}: asked for a long story")
        _poll(m, pane_id, settle_s * 2, captures)

        if args.captures:
            # Keep the raw screens: a live run's verdict is only auditable if the bytes it was
            # computed from survive it, and a failing run's captures ARE the fixture for the fix.
            cdir = Path(args.captures) / cli
            cdir.mkdir(parents=True, exist_ok=True)
            for i, shot in enumerate(captures):
                (cdir / f"screen{i:03d}.txt").write_text(shot, encoding="utf-8")
            _log(f"{cli}: raw screens kept under {cdir}")
        _log(f"{cli}: captured {len(captures)} screens — replaying through the archive sweep")
        _replay(m, cli, pane_id, captures, ident)
    finally:
        if args.keep:
            _log(f"--keep: leaving pane {pane_id} / {workdir} / {scratch}")
        else:
            try:
                r = m.ptyd.kill(pane_id, force=True)      # ONLY the pane we made; never pkill
                _log(f"{cli}: closed pane {pane_id} -> {r}")
            except Exception as exc:                                    # noqa: BLE001
                _log(f"{cli}: pane close raised ({exc!r})")
            shutil.rmtree(workdir, ignore_errors=True)

    # ---- grade the durable stores + the API ---------------------------------
    cid = m.chat.lookup_chat_id(ident)
    rec = m.chat.read_chat(cid) if cid else None
    turns = (rec or {}).get("turns_detail") or []
    users = [t for t in turns if t["role"] == "user"]
    asst = [t for t in turns if t["role"] == "assistant"]
    md = (rec or {}).get("markdown", "")

    f.add("a chat file exists for the pane", bool(rec), cid or "no chat id")
    f.add(f"{MARK_SB} recorded exactly once, as observatory_sendbox",
          sum(1 for t in users if MARK_SB in t["text"]
              and t["source"] == m.ingress.SENDBOX) == 1,
          f"users={[(t['text'][:28], t['source']) for t in users]}")
    f.add(f"{MARK_SB} appears in no second user turn",
          sum(1 for t in users if MARK_SB in t["text"]) == 1)
    f.add(f"{MARK_TT} recorded exactly once, as direct_terminal",
          sum(1 for t in users if MARK_TT in t["text"]
              and t["source"] == m.ingress.DIRECT) == 1,
          f"count={sum(1 for t in users if MARK_TT in t['text'])}")
    prefixes = [(len(asst[i - 1]['text']), len(asst[i]['text'])) for i in range(1, len(asst))
                if asst[i]["text"].startswith(asst[i - 1]["text"])
                and asst[i]["text"] != asst[i - 1]["text"]]
    f.add("no growing-prefix duplicate assistant sections", not prefixes, f"pairs={prefixes}")
    # The check that makes the rest honest: EVERY user turn must be one of the three messages
    # this run actually sent. Without it a run can pass while the store also holds torn model
    # prose attributed to the operator — which is exactly what the first live claude run did.
    expected = (MARK_SB, MARK_TT, STORY_PROMPT[:24])
    strays = [t["text"][:48] for t in users
              if not any(e in t["text"] for e in expected)]
    f.add("no user turn this run did not send", not strays, f"strays={strays}")
    f.add("no assistant section repeats another verbatim",
          len({t["text"] for t in asst}) == len(asst),
          f"{len(asst)} sections, {len({t['text'] for t in asst})} distinct")
    f.add("the conversation carries no tool/result rows",
          "[tool:" not in md and "[result:" not in md)
    # The API + the rendered Conversation lane, from the same store.
    lines, tarr = m.chat.conversation_markers_with_turns(cid) if cid else ([], [])
    shown_user = [tarr[i] for i in range(len(tarr)) if tarr[i]["role"] == "user"]
    f.add("history API reports a source for every user turn",
          bool(shown_user) and all(t.get("source") in m.ingress.SOURCES for t in shown_user),
          f"sources={[t.get('source') for t in shown_user]}")
    blob = "\n".join(lines)
    f.add(f"the Conversation renders {MARK_SB} once and {MARK_TT} once",
          blob.count(MARK_SB) == 1 and blob.count(MARK_TT) == 1,
          f"sb={blob.count(MARK_SB)} tt={blob.count(MARK_TT)}")
    f.notes.append(f"pane={pane_id} geometry={geometry} captures={len(captures)} "
                   f"stores={scratch}")
    f.notes.append(f"user turns: {[(t['text'][:40], t['source']) for t in users]}")
    f.notes.append(f"assistant section lengths: {[len(t['text']) for t in asst]}")

    verdict = "VALIDATED" if f.ok else "NOT VALIDATED"
    print()
    for name, ok, detail in f.checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    for note in f.notes:
        print(f"  · {note}")
    print(f"\n=== {cli}: {verdict} ===")
    if args.report:
        Path(args.report).write_text(
            f"# live ingress validation — {cli} — {verdict}\n\n"
            + "\n".join(f"- [{'PASS' if ok else 'FAIL'}] {n}" + (f" — {d}" if d else "")
                        for n, ok, d in f.checks)
            + "\n\n" + "\n".join(f"- {n}" for n in f.notes) + "\n", encoding="utf-8")
    if not args.keep:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0 if f.ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cli", required=True, choices=sorted(PROFILES))
    ap.add_argument("--report")
    ap.add_argument("--captures", help="directory to keep every raw captured screen in")
    ap.add_argument("--cols", type=int, default=122,
                    help="pane width to pin (default: the production 122)")
    ap.add_argument("--rows", type=int, default=43,
                    help="pane height to pin (default: the production 43)")
    ap.add_argument("--keep", action="store_true",
                    help="leave the pane, workspace and scratch stores in place")
    args = ap.parse_args(argv)
    return run(args.cli, args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(2)
