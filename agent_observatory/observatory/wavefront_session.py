"""A wavefront pane's OWN transcript (``sessions/<id>/transcript.jsonl``), read-only.

Wavefront (holo_army/wavefront) writes every turn to an append-only, fsync'd JSONL
(``transcript/store.py``): a ``user`` event the moment it reads the goal from stdin, the
``assistant`` messages, ``tool_call`` / ``tool_result``, and a closing ``finish`` or ``error``.
The screen says none of that reliably: the prompt row is ``◆ <model> › hi`` (no echo glyph the
submit check knows), nothing is printed while the model generates, and the screen parser filed a
``bash refused`` row as a second assistant block (a short "hi" was spoken twice, 2026-10-25). So
for a pane this module can bind, three questions are answered from the file instead:

  * did the session TAKE this message?  — a new ``user`` event with exactly this text;
  * is a turn RUNNING?                   — the last ``user`` event has no ``finish``/``error``;
  * what is the turn's REPLY?            — its assistant prose + finish message, once it closed;
  * WHO wrote its goal?                  — ``_joins``: the operator only when ptyd's numbered
    stream of every submitted line says so; otherwise a machine, or unknown — and a consumer
    speaks only the operator's.

BINDING. Wavefront writes under ``WAVEFRONT_SESSIONS_ROOT`` (default ``sessions`` in its cwd, the
operator's workspace). ``spawn_root()`` gives each spawn its own empty root under
``config.WAVEFRONT_SESSIONS_DIR``; the spawner passes it to wavefront in that env var AND to ptyd as
the session's ``transcript_path`` hint, which ptyd keeps for the session's life and reports in its
session list. So the binding is ptyd's own record (it survives an Observatory restart), and a root
holds exactly one session. A pane spawned without it (older spawns, a hand-run wavefront) is not
bound and keeps the screen path unchanged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

from . import config, ptyd_client
from .wavefront_transcript import _WAVEFRONT_FENCE_RE, _WAVEFRONT_TOOLECHO_RE

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
#: pane id -> sessions root (bound) — a binding never changes for a live ptyd session
_ROOTS: dict = {}
#: pane id -> monotonic time of the last miss (an unbound pane is re-asked at most this often)
_MISSES: dict = {}
_MISS_TTL_S = 2.0
#: transcript path -> {"key": (size, mtime_ns), "events": [...]}
_EVENTS: dict = {}
#: pane id -> newest user seq before a verified send (``arm`` / ``took_message``)
_ARMED: dict = {}
#: pane id -> {"done": {user seq: provenance}, "cursor": ptyd line} — settled decisions only
_JOINED: dict = {}
_CACHE_MAX = 64

_END_TYPES = ("finish", "error")


def spawn_root() -> str:
    """A fresh, empty sessions root for ONE wavefront spawn."""
    root = Path(config.WAVEFRONT_SESSIONS_DIR) / uuid.uuid4().hex
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def _bounded_put(cache: dict, key, value) -> None:
    if len(cache) >= _CACHE_MAX and key not in cache:
        cache.clear()
    cache[key] = value


def _root_for(pane_id) -> str | None:
    """The sessions root ptyd recorded for this wavefront session, or None (not bound)."""
    key = str(pane_id or "")
    if not key:
        return None
    with _LOCK:
        if key in _ROOTS:
            return _ROOTS[key]
        missed = _MISSES.get(key)
    if missed is not None and time.monotonic() - missed < _MISS_TTL_S:
        return None
    root = None
    try:
        for s in ptyd_client.list_sessions():
            if str(s.get("id") or "") != key:
                continue
            argv = s.get("argv") or []
            hint = str(s.get("transcript_path") or "")
            if argv and os.path.basename(str(argv[0])) == "wavefront" and hint \
                    and Path(hint).parent == Path(config.WAVEFRONT_SESSIONS_DIR) \
                    and os.path.isdir(hint):
                root = hint
            break
    except Exception as exc:  # noqa: BLE001 — unbound reads as "use the screen", never an error
        log.debug("wavefront_session: ptyd list failed (%s)", exc)
    with _LOCK:
        if root:
            _bounded_put(_ROOTS, key, root)
            _MISSES.pop(key, None)
        else:
            _bounded_put(_MISSES, key, time.monotonic())
    return root


def bound(pane_id) -> bool:
    return _root_for(pane_id) is not None


def _transcript_file(root: str) -> str | None:
    """The root's one ``<session id>/transcript.jsonl`` (newest if a restart made two)."""
    try:
        found = sorted(Path(root).glob("*/transcript.jsonl"), key=lambda p: p.stat().st_mtime_ns)
    except OSError:
        return None
    return str(found[-1]) if found else None


def _events(path: str) -> list:
    """The file's COMPLETE events. A torn last line (a write in progress) is not parsed into a
    guess — the store's own ``read_events`` rule. Cached on (size, mtime)."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_size, st.st_mtime_ns)
    with _LOCK:
        hit = _EVENTS.get(path)
    if hit is not None and hit["key"] == key:
        return hit["events"]
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.endswith("\n"):
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    break
                if isinstance(ev, dict):
                    out.append(ev)
    except OSError:
        return []
    with _LOCK:
        _bounded_put(_EVENTS, path, {"key": key, "events": out})
    return out


def _pane_events(pane_id):
    root = _root_for(pane_id)
    if root is None:
        return None
    path = _transcript_file(root)
    return _events(path) if path else []


def _flat(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _prose(text) -> str:
    """Assistant content as the operator reads it: the model's leaked tool-call echo (a fenced
    block, a bare ``finish`` / ``message:`` line) dropped by the screen parser's own rules."""
    keep, fenced = [], False
    for line in str(text or "").splitlines():
        if _WAVEFRONT_FENCE_RE.match(line):
            fenced = not fenced
            continue
        if fenced or _WAVEFRONT_TOOLECHO_RE.match(line.strip()):
            continue
        keep.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()


def _epoch(ts) -> float | None:
    try:
        return time.mktime(time.strptime(str(ts), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return None


def _read_at(ev) -> tuple:
    """``(epoch, exact)``: the event's ``at`` (epoch ms, written by wavefront since 2026-10-26)
    when present, else the START of its whole-second ``ts`` (an older wavefront)."""
    at = ev.get("at")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return float(at), True
    return _epoch(ev.get("ts")), False


def _seq(ev) -> int:
    seq = ev.get("seq")
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else 0


def latest_turn(pane_id) -> dict | None:
    """The pane's latest turn from its transcript, or None (unbound / no turn yet).

    ``{seq, prompt, at, ended, reason, reply, progress}`` — ``seq`` is the opening user event's
    seq (the turn's identity), ``at`` its write time (epoch seconds, second resolution), ``reply``
    the assistant prose + finish message once the turn closed ("" while it runs), ``progress``
    the latest prose while it runs (display only)."""
    events = _pane_events(pane_id)
    if not events:
        return None
    start = None
    for i in range(len(events) - 1, -1, -1):
        if events[i].get("type") == "user":
            start = i
            break
    if start is None:
        return None
    opener = events[start]
    texts, ended, reason = [], False, ""
    for ev in events[start + 1:]:
        kind = ev.get("type")
        if kind == "assistant":
            body = _prose((ev.get("message") or {}).get("content"))
            if body:
                texts.append(body)
        elif kind in _END_TYPES:
            ended, reason = True, str(ev.get("reason") or kind)
            closing = _prose(ev.get("finish_message") or ev.get("text") or "")
            # the finish tool's placeholder ("done", no message given) is not a reply of its own
            if closing and not (texts and (closing == texts[-1] or closing == "done")):
                texts.append(closing)
            break
    reply = "\n\n".join(texts)
    at, exact = _read_at(opener)
    return {"seq": _seq(opener), "prompt": str((opener.get("message") or {}).get("content") or ""),
            "at": at, "exact": exact, "ended": ended, "reason": reason,
            "reply": reply if ended else "", "progress": "" if ended else (texts[-1] if texts else "")}


def turn_open(pane_id) -> bool:
    """True while the bound transcript's latest turn has no closing event."""
    turn = latest_turn(pane_id)
    return bool(turn) and not turn["ended"]


def arm(pane_id) -> None:
    """Remember the newest user seq BEFORE a verified send writes its message."""
    events = _pane_events(pane_id)
    if events is None:
        return
    newest = max((_seq(ev) for ev in events if ev.get("type") == "user"), default=0)
    with _LOCK:
        _bounded_put(_ARMED, str(pane_id), newest)


def took_message(pane_id, text) -> bool | None:
    """Did wavefront take THIS message as a new turn since ``arm``? ``True`` on a new user event
    with exactly the text of its first non-blank physical line (wavefront reads, strips and
    takes each line as a goal of its own, so a multi-line message is several goals and the
    first is the proof it was submitted), ``None`` when it cannot say (unbound, not armed, or
    not written yet) — the caller keeps its other evidence."""
    with _LOCK:
        floor = _ARMED.get(str(pane_id))
    if floor is None:
        return None
    events = _pane_events(pane_id)
    if not events:
        return None
    lines = [x for x in _NEWLINE_RE.split(str(text or "")) if x.strip()]
    wanted = _flat(lines[0] if lines else "")
    for ev in events:
        if ev.get("type") == "user" and _seq(ev) > floor \
                and _flat((ev.get("message") or {}).get("content")) == wanted:
            return True
    return None


_HUMAN_DOORS = ("observatory_sendbox", "direct_terminal")
_UNKNOWN = {"attribution": "unknown"}


#: what a tty in canonical mode keeps in a line but ptyd's line model does not: an escape
#: sequence (an arrow key, a paste marker) and the other C0 controls it discards. A goal is
#: compared with these taken out, so a cursor key never breaks the pairing.
_GOAL_ESC_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
_GOAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _goal_text(text) -> str:
    return _flat(_GOAL_CTRL_RE.sub("", _GOAL_ESC_RE.sub("", str(text or ""))))


def _digest(text) -> str:
    """ptyd's ``line_digest`` (pty_terminal/ptyd/input_ledger.py) — a wire contract."""
    flat = " ".join(str(text or "").split())
    return hashlib.sha1(flat.encode("utf-8", "surrogatepass")).hexdigest()[:16]


_NEWLINE_RE = re.compile(r"\r\n|\r|\n")


def _stream(body) -> list | None:
    """What the child reads, in order, from ptyd's numbered ledger: a list of UNITS sorted by
    ``(line, part)``. None when this ptyd does not number lines (an older ptyd): the stream is
    then incomplete and no goal can be attributed.

    Every line is one unit per non-blank PHYSICAL line: ptyd keeps an atomic write's embedded
    newlines in one line, but the tty hands wavefront each physical line separately, and
    wavefront takes each as a goal or as a ``/`` command of its own. A human unit carries its
    text; a machine unit only ptyd's per-part fingerprint (``parts``: digest, command) — never
    its words. A machine line without ``parts`` (a ptyd build between the two) makes the stream
    unknown."""
    if not isinstance(body.get("line"), int) or not isinstance(body.get("machine"), list):
        return None
    out = []
    for ev in body.get("events") or ():
        if not isinstance(ev, dict):
            continue
        line, seq = ev.get("line"), ev.get("seq")
        if not isinstance(line, int) or not isinstance(seq, int):
            return None
        source = str(ev.get("source") or "")
        human = not ev.get("mixed") and source in _HUMAN_DOORS
        parts = [x for x in _NEWLINE_RE.split(str(ev.get("text") or "")) if x.strip()]
        for k, part in enumerate(parts or [""]):
            out.append({"line": line, "part": k, "text": _flat(part), "digest": None,
                        "command": part.lstrip().startswith("/"), "human": human,
                        "input_seq": seq, "input_source": source})
    for m in body["machine"]:
        if not isinstance(m, dict) or not isinstance(m.get("line"), int) \
                or not isinstance(m.get("parts"), list):
            return None
        for k, part in enumerate(m["parts"] or [{"digest": "", "command": False}]):
            if not isinstance(part, dict):
                return None
            out.append({"line": m["line"], "part": k, "text": None,
                        "digest": str(part.get("digest") or ""),
                        "command": bool(part.get("command")), "human": False})
    out.sort(key=lambda e: (e["line"], e["part"]))
    return out


def _joins(pane_id, events) -> dict | None:
    """Every user event's provenance: ``{user seq: {"attribution": "operator", input_seq,
    input_source} | {"attribution": "machine"} | {"attribution": "unknown"}}``, or None when
    ptyd's ledger cannot be read (then nothing is known).

    THE AUTHORITY IS ptyd, AND ONLY ITS ORDER. Every write to the pane passes its input ledger
    under one lock, which numbers each submitted line (``line``) before the next write can begin
    — so line N is numbered before any line after it, whenever its commit stamp lands. Wavefront
    reads what was submitted in that same order, one goal per non-blank physical line, except a
    ``/`` command it handles itself. So goals and the stream's units (``_stream``) PAIR IN ORDER:
    a goal is the next unit after the previous goal's (passing only command units), and its text
    must be exactly that unit's (a machine unit: the goal's text has the unit's per-part digest).
    No clock is consulted.

      * a clean human event's unit -> the operator's (its ``input_seq``; every physical line of
        a multi-line message is a goal of its own, each the operator's);
      * a ``mixed`` event's unit or a machine line -> a machine's;
      * the next unit is not committed yet (ptyd stamps after its write returns, so a fast read
        can be ahead of it) -> UNKNOWN for now and NOT settled: nothing after it is decided
        either, so no later goal can take a line that belongs to an earlier one;
      * anything that breaks the pairing -> UNKNOWN for that goal and every later one (a guess
        would be worse than silence): an ordinary unit whose text is not the goal's, a line
        number missing on the way (retention dropped it), or an older ptyd that does not number
        lines (not cached: it may restart on this code).

    Decided goals are kept (``_JOINED``) with the unit the next goal starts after; a restart
    rebuilds the same answer from the same stream."""
    key = str(pane_id)
    users = [ev for ev in events if ev.get("type") == "user" and _seq(ev)]
    with _LOCK:
        state = _JOINED.get(key) or {"done": {}, "cursor": (0, 0), "aligned": True}
    if all(_seq(u) in state["done"] for u in users):
        return dict(state["done"])
    try:
        body = ptyd_client.input_log(key, after=0)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(body, dict) or body.get("error") or body.get("ok") is False:
        return None
    stream = _stream(body)
    if stream is None:                         # an older ptyd: nothing known, nothing kept
        return {_seq(u): _UNKNOWN for u in users}
    done, cursor, aligned = dict(state["done"]), state["cursor"], state["aligned"]
    rest = [u for u in users if _seq(u) not in done]
    texts = [_goal_text((u.get("message") or {}).get("content")) for u in rest]
    pending_at, i = None, 0
    while i < len(rest):
        if pending_at is not None or not aligned:
            done[_seq(rest[i])] = _UNKNOWN     # after an undecided goal / the pairing is lost
            i += 1
            continue
        taken, line_at = None, cursor[0]
        for e in stream:
            if (e["line"], e["part"]) <= cursor:
                continue
            if e["line"] not in (line_at, line_at + 1):
                aligned = False                # a line we cannot see: the pairing is lost
                break
            line_at = e["line"]
            own = (e["text"] == texts[i]) if e["text"] is not None else (
                e["digest"] == _digest(texts[i]))
            if own:
                taken = e
                break
            if e["command"]:
                continue                       # a `/` command wavefront handled itself
            aligned = False                    # an ordinary line that is not this goal
            break
        if taken is None:
            if aligned:
                pending_at = i                 # this goal's line is not numbered (or whole) yet
            done[_seq(rest[i])] = _UNKNOWN
            i += 1
            continue
        e = taken
        cursor = (e["line"], e["part"])
        done[_seq(rest[i])] = ({"attribution": "operator", "input_seq": e["input_seq"],
                                "input_source": e["input_source"]} if e["human"]
                               else {"attribution": "machine"})
        i += 1
    # every decision before the first undecided goal is final; from it on, nothing is kept
    keep = dict(state["done"])
    for k, u in enumerate(rest):
        if k == pending_at:
            break
        keep[_seq(u)] = done[_seq(u)]
    with _LOCK:
        _bounded_put(_JOINED, key, {"done": keep, "cursor": cursor, "aligned": aligned})
    return done


def _ledger_join(pane_id, turn) -> dict:
    """One turn's provenance (``_joins``); ``unknown`` when the ledger cannot be read."""
    joins = _joins(pane_id, _pane_events(pane_id) or [])
    return (joins or {}).get(turn["seq"]) or _UNKNOWN


def reply(pane_id) -> dict | None:
    """The latest_reply fields for a bound pane, or None (unbound — the caller keeps its path).

    ``turn`` is ``wavefront:<user seq>``; ``input_seq`` / ``input_source`` name the ledger event
    the goal came from; ``attribution`` is ``operator`` / ``machine`` / ``unknown`` (``_joins``)
    and ``unattributed`` is anything but ``operator``.
    ``prompt`` / ``prompt_at`` are the goal and the end of the second it was read in, for a
    consumer whose send carries no ledger seq."""
    root = _root_for(pane_id)
    if root is None:
        return None
    turn = latest_turn(pane_id)
    if turn is None:
        return {"role": "none", "text": "", "complete": False, "final": False, "turn": "",
                "input_seq": None}
    joined = _ledger_join(pane_id, turn)
    return {"role": "assistant" if turn["reply"] else "none", "text": turn["reply"],
            "complete": turn["ended"], "final": turn["ended"] and bool(turn["reply"]),
            "turn": f"wavefront:{turn['seq']}", "input_seq": joined.get("input_seq"),
            "input_source": joined.get("input_source"),
            "attribution": joined["attribution"],
            # not verifiably the operator's (a machine goal, or provenance unknown): a consumer
            # waiting for the reply to its own send must never take it as that reply — it holds
            # until the turn is attributed, it never falls back to comparing text
            "unattributed": joined["attribution"] != "operator",
            "prompt": turn["prompt"],
            # when the goal was read (an older wavefront: the END of its whole second)
            "prompt_at": (None if turn["at"] is None
                          else turn["at"] if turn["exact"] else turn["at"] + 1.0),
            "progress": turn["progress"], "end_reason": turn["reason"]}


def status_observation(pane_id) -> dict | None:
    """The PaneState provider seam: ``{"recorded_turn": {input_seq, input_source}}`` once the
    latest turn closed and joins a ledger event; ``{"recorded_turn": None}`` while bound and not."""
    if _root_for(pane_id) is None:
        return None
    turn = latest_turn(pane_id)
    if not turn or not turn["ended"]:
        return {"recorded_turn": None}
    joined = _ledger_join(pane_id, turn)
    return {"recorded_turn": ({"input_seq": joined["input_seq"],
                               "input_source": joined["input_source"]}
                              if joined["attribution"] == "operator" else None)}
