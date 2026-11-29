"""The current reply of a provider-bound pane, read from the provider's OWN records (read-only).

WHY /talk READS THE RECORDS AND NOT THE STORED CHAT. ``/api/session_log/{addr}/latest_reply`` used
to stitch every assistant section after the last user marker of the stored chat and call it
complete when the terminal stopped showing its busy pattern. Measured live on 2026-10-20 (codex
0.163.0, pane 50d8d505fad6, sidecar ``/speak_log``) that produced three wrong utterances:

  * 09:01:34.814 — the turn's FIRST commentary note was spoken 0.2 s after codex wrote the
    ``final_answer`` (09:01:34.615): the terminal had gone idle, the coordinator had not yet
    published the final (~3 s later), and the stored chat held only the note. Speaking it
    consumed the turn, so the final answer was never spoken.
  * 09:33:04.324 — the stored chat held the new prompt but no reply yet, so the endpoint fell back
    to parsing the live SCREEN and spoke "Failed (exit 1) /srv/…/.venv/bin…" — a tool-output dump
    from the previous turn — instead of "Test received. This is the quick voice reply."
  * the displayed reply joined every note, the final and codex's ``<oai-mem-citation>`` XML.

codex's rollout already says which message is the answer (``phase: final_answer``) and when the
turn ended (``task_complete``), and it says it the moment it is written. So for a codex pane the
coordinator has BOUND (``effective_source == "provider"`` + a ``transcript_path``) the reply is
read from that file's tail; ``adapters.codex.latest_turn_reply_codex`` decides what the reply
is. Nothing here writes, mints or binds — the registry and the coordinator stay the only writers,
and a pane the registry does not bind reads as ``None`` (the caller keeps its stored-chat path).
"""
from __future__ import annotations

import json
import logging
import os
import threading

log = logging.getLogger(__name__)

#: First tail window, and the ceiling a single read may grow to while looking for the prompt.
#: A codex turn is usually a few hundred KB of records; a tool-heavy one can be MBs, so the window
#: quadruples until it holds the last real prompt (or the whole file).
_TAIL_BYTES = 256 * 1024
_TAIL_CAP = 64 * 1024 * 1024

_LOCK = threading.Lock()
#: path -> {"key": (size, mtime_ns), "reply": dict|None, "anchor": byte offset of the prompt line}
_CACHE: dict = {}
_CACHE_MAX = 32


def _records_from(data: bytes, *, from_start: bool) -> tuple:
    """(records, byte offsets) of the COMPLETE lines in ``data``. A window that does not start at
    byte 0 begins mid-line, and a file being appended to ends mid-line: both partials are dropped,
    never parsed into a guess. A line that does not parse is skipped (a short read is a short
    read — the same rule as ``vendor_ingest.read_records``)."""
    start = 0
    if not from_start:
        nl = data.find(b"\n")
        start = nl + 1 if nl >= 0 else len(data)
    end = data.rfind(b"\n")
    records, offsets = [], []
    pos = start
    while pos <= end:
        nl = data.find(b"\n", pos)
        line = data[pos:nl]
        if line.strip():
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if isinstance(rec, dict):
                records.append(rec)
                offsets.append(pos)
        pos = nl + 1
    return records, offsets


def latest_codex_reply(path: str):
    """``latest_turn_reply_codex`` over the tail of the rollout at ``path`` — ``None`` when the file
    is unreadable or holds no real prompt. Cached on (size, mtime): an unchanged file is not
    re-read, and a grown one is re-read from the last prompt's line, not from the end of a
    fixed window, so a turn with MBs of tool output is parsed once per change, not regrown."""
    from chat_history.adapters.codex import latest_turn_reply_codex
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, st.st_mtime_ns)
    with _LOCK:
        cached = _CACHE.get(path)
    if cached is not None and cached["key"] == key:
        return cached["reply"]
    size = st.st_size
    anchor = cached.get("anchor") if cached is not None and cached["key"][0] <= size else None
    want = _TAIL_BYTES
    reply = None
    new_anchor = None
    try:
        with open(path, "rb") as fh:
            while True:
                start = max(0, size - want)
                if anchor is not None:
                    start = min(start, anchor)
                fh.seek(start)
                data = fh.read(size - start)
                records, offsets = _records_from(data, from_start=(start == 0 or start == anchor))
                reply = latest_turn_reply_codex(records)
                if reply is not None:
                    new_anchor = start + offsets[reply["prompt_index"]]
                    break
                if start == 0 or want >= _TAIL_CAP:
                    break
                want *= 4
                anchor = None
    except OSError as exc:
        log.warning("provider_reply: reading %s failed (%s)", path, exc)
        return None
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX and path not in _CACHE:
            _CACHE.clear()
        _CACHE[path] = {"key": key, "reply": reply, "anchor": new_anchor}
    return reply


#: path -> {"key": (size, mtime_ns), "turn": dict} — see claude_latest_turn
_ABSORBED: dict = {}


def fold_text(text: str) -> str:
    """Whitespace-insensitive form a stored user turn and a claude queue record share."""
    return " ".join(str(text or "").split())


def _is_claude_prompt(rec: dict) -> bool:
    """A user record that OPENS a claude turn (not a tool result, not a meta injection)."""
    if rec.get("type") != "user" or rec.get("isMeta"):
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        kinds = {b.get("type") for b in content if isinstance(b, dict)}
        return "text" in kinds and "tool_result" not in kinds
    return False


def _is_wrapper_opener(rec: dict) -> bool:
    """Did a WRAPPER open this turn — a ``<task-notification>`` (or another of this system's own
    tags, ``vendor_binding._WRAPPER``) that no operator typed? Such a turn is not in the stored
    chat as a turn of its own; the coordinator writes it under the first message it absorbed."""
    from chat_history.vendor_binding import _WRAPPER
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "\n".join(b.get("text") or "" for b in content
                            if isinstance(b, dict) and b.get("type") == "text")
    return bool(_WRAPPER.match(content or "")) if isinstance(content, str) else False


def _latest_claude_turn(records):
    """``{"absorbed", "ended", "wrapper"}`` for the LATEST turn in ``records``, or None when the
    window holds no prompt. ``absorbed``: every ``queue-operation remove`` with ``reason:
    absorbed_mid_turn`` after the last prompt (an absorption before it belongs to an earlier
    turn and is never counted). ``ended``: claude wrote its ``system`` ``turn_duration`` close
    record after that prompt. ``wrapper``: that prompt is a wrapper (`_is_wrapper_opener`)."""
    folded, ended = set(), False
    for rec in reversed(records):
        if _is_claude_prompt(rec):
            return {"absorbed": frozenset(folded), "ended": ended,
                    "wrapper": _is_wrapper_opener(rec)}
        if (rec.get("type") == "queue-operation" and rec.get("operation") == "remove"
                and rec.get("reason") == "absorbed_mid_turn" and rec.get("content")):
            folded.add(fold_text(rec["content"]))
        elif rec.get("type") == "system" and rec.get("subtype") == "turn_duration":
            ended = True
    return None


def claude_latest_turn(path: str):
    """What claude's own records say about its latest turn (2026-10-25, claude 2.1.306), or
    None when the file is unreadable or holds no prompt in the tail window. Read-only, cached on
    (size, mtime).

      * ``absorbed`` — a message sent while claude is working is queued and then ABSORBED into
        the running turn: it never gets a reply of its own, and the turn's one reply answers it
        too. The stored chat files that reply under the turn's first prompt, so the absorbed
        messages trail it with no reply after them — and HologramChat, waiting for a reply to
        the newest one, stayed silent.
      * ``ended`` — the turn's close record exists. The terminal's ``esc to interrupt`` is not
        that signal: claude's footer drops it while a background task runs, and a mid-turn
        progress note was then served as the complete reply and spoken, then the full reply
        again."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, st.st_mtime_ns)
    with _LOCK:
        cached = _ABSORBED.get(path)
    if cached is not None and cached["key"] == key:
        return cached["turn"]
    size, want, turn = st.st_size, _TAIL_BYTES, None
    try:
        with open(path, "rb") as fh:
            while True:
                start = max(0, size - want)
                fh.seek(start)
                records, _ = _records_from(fh.read(size - start), from_start=(start == 0))
                turn = _latest_claude_turn(records)
                if turn is not None or start == 0 or want >= _TAIL_CAP:
                    break
                want *= 4
    except OSError as exc:
        log.warning("provider_reply: reading %s failed (%s)", path, exc)
        return None
    with _LOCK:
        if len(_ABSORBED) >= _CACHE_MAX and path not in _ABSORBED:
            _ABSORBED.clear()
        _ABSORBED[path] = {"key": key, "turn": turn}
    return turn


def _registry_record(pane_id: str):
    """The provider registry row for ``pane_id`` (read-only), or None.

    ``provider_session_registry.lookup`` reuses its parse while the files are unchanged and reads
    the retired-row file too (capacity card 2: retired rows moved out of the active file), so this
    door no longer keeps a stat-keyed copy of its own — that copy saw only the active file."""
    from chat_history import provider_session_registry as psr
    try:
        rec = psr.lookup(pane_id)
    except Exception:  # noqa: BLE001 — a registry hiccup reads as "not bound"
        return None
    return dict(rec) if isinstance(rec, dict) else None


#: pane_id -> (monotonic time, discovered binding or None) — the read-only fd discovery below
_DISCOVERED: dict = {}
_DISCOVER_TTL_S = 0.5


def _discover_unbound_codex(pane_id: str, pid, rec: dict):
    """The rollout an UNBOUND codex pane's process tree holds open, by the coordinator's own
    deterministic fd discovery (``adapters.codex.discover_codex_binding``), or ``None``.

    Measured 2026-10-20 (AU pass 1): a fresh pane's first prompt was answered 4.0 s before the
    coordinator persisted its binding (bound 8.1 s after the commit), and for that whole window
    this door had no records to read — final → audible was 5.3 s. The fd evidence existed the
    moment codex wrote the prompt. This reads it WITHOUT writing: nothing is persisted, minted or
    marked (the coordinator stays the only binder and writes the same verdict on its own tick), and
    only the ``via == "fd"`` verdict counts — exactly one session held and the rollout's own
    session_meta agreeing with any held lock. A wait, an ambiguity or a ledger-based guess reads as
    "not yet". ~25 ms per walk, cached for ``_DISCOVER_TTL_S``."""
    import time
    now = time.monotonic()
    with _LOCK:
        hit = _DISCOVERED.get(pane_id)
    if hit is not None and now - hit[0] < _DISCOVER_TTL_S:
        return hit[1]
    found = None
    try:
        from chat_history.adapters.codex import discover_codex_binding
        outcome = discover_codex_binding({"pane_id": pane_id, "pid": pid}, dict(rec),
                                         age_s=0.0, timeout_s=float("inf"))
        bind = outcome.get("bind") if isinstance(outcome, dict) else None
        if isinstance(bind, dict) and bind.get("via") == "fd" and bind.get("transcript_path"):
            found = bind
    except Exception as exc:  # noqa: BLE001 — discovery is an optimisation; failing it is "not yet"
        log.warning("provider_reply: fd discovery for %s failed (%s)", pane_id, exc)
    with _LOCK:
        if len(_DISCOVERED) >= _CACHE_MAX and pane_id not in _DISCOVERED:
            _DISCOVERED.clear()
        _DISCOVERED[pane_id] = (now, found)
    return found


def pane_reply(pane_id: str, pid=None) -> dict:
    """What the provider records say about ``pane_id``'s current reply.

    ``{"mode": ...}`` is one of:

      * ``"screen"``  — the registry does not govern this pane (or it fell back to the screen
        parser): the caller keeps its existing stored-chat + screen path;
      * ``"pending"`` — a provider pane whose records this door cannot read (not bound yet, a
        health stop, a CLI without a record reader): the stored chat is still the source, but a
        SCREEN parse must not stand in for it — the screen is exactly what spoke tool output;
      * ``"codex"``   — read from the bound rollout; ``reply`` is ``latest_turn_reply_codex``'s
        dict, or ``None`` when the rollout holds no real prompt yet. ``bound_via`` is
        ``"registry"``, or ``"fd_discovery"`` for a codex pane the coordinator has not bound YET
        whose process (``pid``) holds exactly one session (``_discover_unbound_codex``).
    """
    rec = _registry_record(pane_id)
    if not rec or rec.get("effective_source") != "provider" or rec.get("retired_at"):
        return {"mode": "screen"}
    path = str(rec.get("transcript_path") or "")
    if rec.get("cli") != "codex" or (rec.get("health") or {}).get("stopped"):
        return {"mode": "pending", "cli": rec.get("cli") or ""}
    from chat_history.adapters._shared import _untilde
    via, sid = "registry", rec.get("session_uuid") or ""
    if not path:
        found = _discover_unbound_codex(str(pane_id), pid, rec) if pid else None
        if not found:
            return {"mode": "pending", "cli": "codex"}
        path, sid, via = found["transcript_path"], found.get("session_uuid") or "", "fd_discovery"
    return {"mode": "codex", "cli": "codex", "session_uuid": sid, "bound_via": via,
            "reply": latest_codex_reply(_untilde(path))}
