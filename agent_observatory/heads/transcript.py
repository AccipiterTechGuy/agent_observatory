"""LaneTranscript — the conversation MODEL behind the Station transcript view.

Why this exists (train 2026-10-21_0001, card §1): at d71da0b the Station kept
its transcript state inside the widget (`LanePanel._reply_seen`) and deduped by
reply HASH ALONE, then updated that marker even when the hidden-window
`append_line()` dropped the write. Two reproducible losses followed:

  * two DIFFERENT committed turns that answered with the SAME text collapsed to
    one entry (hash alone is not a turn identity);
  * a reply that arrived while the Station was hidden never appeared again
    (the marker was advanced, the view skipped the insert).

The fix is the model, not a wider UI check. Entries are keyed by the real
identity triple — (session, lane, committed turn) — with the reply/progress
hash kept as the *content* identity inside that entry, so:

  * same turn, same content re-read by the 200 ms/1.6 s poller -> no new entry;
  * same turn, growing content (partial -> final) -> the SAME entry updates;
  * different turns with byte-identical answers -> one entry EACH;
  * hidden / never-opened Station -> the model still records everything, and the
    view replays it on open (StationWindow renders from here, never from a
    widget-local buffer that can silently drop lines);
  * session switch -> entries stay tagged with their session, so a reply from
    the old pane cannot leak into the new pane's view and cannot suppress the
    new pane's turns;
  * mute / voice-off -> display is independent of speech (the poller shows the
    reply before it decides whether TTS may speak it).

No GTK here on purpose: the model is unit-testable and reusable by the floaters
and any future view.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

# Entry kinds. 'reply' entries are the ones with turn/hash identity; the rest
# are operator-visible context lines.
YOU = "you"
REPLY = "reply"
SPOKEN = "spoken"
SYSTEM = "system"
ERROR = "error"

_MAX_TEXT = 2000            # per-entry cap (the old behaviour, kept)
DEFAULT_CAPACITY = 300      # entries kept per lane (all sessions)

_WS_RE = re.compile(r"\s+")
_MAX_RAW = 12000            # display copy with its line structure (markdown)


def _norm(text) -> str:
    return _WS_RE.sub(" ", str(text or "")).strip()


def _raw(text) -> str:
    """The reply as written (newlines kept) for the Station's rich chat view.
    `Entry.text` stays whitespace-normalised: identity, dedupe and speech use it."""
    lines = [ln.rstrip() for ln in str(text or "").replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:_MAX_RAW]


def turn_identity(d: dict) -> str:
    """The committed turn a reply answers — the strongest identity we get from
    /api/session_log/<pane>/latest_reply.

    `turn` is the server's own per-turn id (`codex:<prompt message id>` or
    `<stamp>#<input_seq>`), `input_seq` is the stored-chat ledger sequence and
    prompt+prompt_at is the provider-record identity; the hash alone is NOT a
    turn id (two questions can legitimately get the same answer)."""
    t = d.get("turn")
    if t not in (None, ""):
        return f"t:{t}"
    seq = d.get("input_seq")
    if seq not in (None, ""):
        return f"seq:{seq}"
    prompt, at = d.get("prompt"), d.get("prompt_at")
    if prompt:
        return f"p:{_norm(prompt)[:200]}@{int(float(at or 0))}"
    return ""


def content_identity(d: dict) -> str:
    """What the entry currently SHOWS: the reply hash, or a progress-note hash
    while no final text exists yet (progress is display-only, never spoken)."""
    if d.get("text"):
        return f"h:{d.get('hash') or ''}"
    if d.get("progress"):
        return f"prog:{abs(hash(_norm(d['progress']))) & 0xFFFFFFFF:x}"
    return f"h:{d.get('hash') or ''}"


@dataclass
class Entry:
    key: str
    kind: str
    lane_id: str
    session_id: str
    text: str = ""
    turn: str = ""
    identity: str = ""
    state: str = ""            # 'partial' | 'complete' | 'progress' | 'working'
    source: str = ""           # codex / claude / provider truth when known
    reply_source: str = ""     # provider_record | stored_chat | screen
    at: float = 0.0
    updated_at: float = 0.0
    spoken: bool = False
    meta: dict = field(default_factory=dict)

    def label(self) -> str:
        if self.kind == REPLY:
            bits = [b for b in (self.source, self.state) if b]
            return "reply(" + ",".join(bits) + ")" if bits else "reply"
        return {YOU: "you said", SPOKEN: "spoken",
                ERROR: "error", SYSTEM: "station"}.get(self.kind, self.kind)

    def line(self) -> str:
        return f"[{self.label()}] {self.text}"


class LaneTranscript:
    """Ordered conversation entries for ONE lane, keyed by turn identity."""

    def __init__(self, lane_id: str, capacity: int = DEFAULT_CAPACITY):
        self.lane_id = lane_id
        self.capacity = int(capacity)
        self.entries: list[Entry] = []
        self._by_key: dict[str, Entry] = {}
        self.revision = 0            # bumped on every recorded change
        self.session_id = ""         # last session the view/model was told about

    # ------------------------------------------------------------------ keys
    def _key(self, session_id: str, kind: str, d: dict) -> str:
        turn = turn_identity(d)
        if not turn:
            # No turn identity at all (e.g. a bare provider ping): fall back to
            # the content hash, which is still per-answer unique. Two entries
            # are then only collapsed when they are literally the same reply of
            # the same session — never across sessions.
            turn = f"anon:{content_identity(d)}"
        return f"{kind}|{session_id}|{self.lane_id}|{turn}"

    def _touch(self):
        self.revision += 1

    def _push(self, e: Entry):
        self.entries.append(e)
        self._by_key[e.key] = e
        if len(self.entries) > self.capacity:
            drop = self.entries[: len(self.entries) - self.capacity]
            self.entries = self.entries[-self.capacity:]
            for d in drop:
                if self._by_key.get(d.key) is d:
                    self._by_key.pop(d.key, None)
        self._touch()

    # --------------------------------------------------------------- replies
    def note_reply(self, session_id: str, d: dict) -> bool:
        """Record one `latest_reply` read. Returns True when anything changed
        (so a view knows to re-render). Poll-driven re-reads of the same state
        return False; a genuinely new turn returns True even when its text is
        identical to an older turn's."""
        if not isinstance(d, dict):
            return False
        text = d.get("text") or ""
        progress = d.get("progress") or ""
        if not text and not progress:
            # Nothing to show yet (a provider record with a turn but no answer
            # text). Creating an entry here produced a phantom empty
            # "[reply(codex,working)]" line in the Station — never record what
            # there is nothing to display; the later read that carries text
            # creates the entry.
            return False
        key = self._key(session_id, REPLY, d)
        now = time.time()
        state = ("complete" if d.get("complete") else
                 ("partial" if text else
                  ("progress" if progress else "working")))
        new_text = _norm(text if text else progress)[:_MAX_TEXT]
        e = self._by_key.get(key)
        if e is None:
            e = Entry(key=key, kind=REPLY, lane_id=self.lane_id,
                      session_id=session_id, text=new_text,
                      turn=turn_identity(d), identity=content_identity(d),
                      state=state, source=str(d.get("source") or ""),
                      reply_source=str(d.get("reply_source") or ""),
                      at=now, updated_at=now,
                      meta={"hash": d.get("hash") or "",
                            "final": bool(d.get("final")),
                            "has_reply": bool(text),
                            "raw": _raw(text if text else progress)})
            self._push(e)
            return True
        changed = False
        if text:
            # A final/partial reply always wins over a commentary note.
            capped = _norm(text)[:_MAX_TEXT]
            if capped != e.text:
                e.text, changed = capped, True
            raw = _raw(text)
            if raw != e.meta.get("raw"):
                e.meta["raw"], changed = raw, True
            if e.identity != content_identity(d):
                e.identity, changed = content_identity(d), True
            if state != e.state:
                e.state, changed = state, True
        elif progress and not e.meta.get("has_reply"):
            # progress-only read while no reply text exists yet: display it, but
            # never let a note overwrite a real answer (and never speak it).
            capped = _norm(progress)[:_MAX_TEXT]
            if capped != e.text:
                e.text, e.state, changed = capped, "progress", True
                e.meta["raw"] = _raw(progress)
        if e.meta.get("hash") != (d.get("hash") or "") and text:
            e.meta["hash"] = d.get("hash") or ""
        if d.get("final") and not e.meta.get("final"):
            e.meta["final"] = True
            e.state = "complete"
            changed = True
        if text:
            e.meta["has_reply"] = True
        if d.get("source") and str(d["source"]) != e.source:
            e.source, changed = str(d["source"]), True
        if changed:
            e.updated_at = now
            self._touch()
        return changed

    def latest_reply(self, session_id: str | None = None) -> Entry | None:
        """The most recent reply entry — independent of any window's
        visibility (this is what a reopened Station must show)."""
        for e in reversed(self.entries):
            if e.kind == REPLY and (session_id is None or e.session_id == session_id):
                return e
        return None

    def note_spoken(self, session_id: str, text: str) -> bool:
        """Mark that the newest matching reply was actually spoken. The spoken
        echo of a reply already on screen is NOT a second entry (once shown +
        once spoken would duplicate)."""
        t = _norm(text)[:_MAX_TEXT]
        if not t:
            return False
        e = self.latest_reply(session_id)
        if e is not None and _norm(e.text)[:200] == t[:200]:
            if not e.spoken:
                e.spoken = True
                self._touch()
            return False
        self._push(Entry(key=f"{SPOKEN}|{session_id}|{self.lane_id}|{abs(hash(t)) & 0xFFFFFFFF:x}",
                         kind=SPOKEN, lane_id=self.lane_id, session_id=session_id,
                         text=t, at=time.time(), updated_at=time.time()))
        return True

    # ------------------------------------------------------- other line kinds
    def note_input(self, session_id: str, text: str) -> Entry | None:
        return self.note_line(session_id, YOU, text)

    def note_system(self, session_id: str, text: str, kind: str = SYSTEM) -> Entry | None:
        return self.note_line(session_id, kind, text)

    def note_error(self, session_id: str, text: str) -> Entry | None:
        return self.note_line(session_id, ERROR, text)

    def note_line(self, session_id: str, kind: str, text: str,
                  dedupe_key: str = "") -> Entry | None:
        t = _norm(text)[:_MAX_TEXT]
        if not t:
            return None
        if dedupe_key:
            key = f"{kind}|{session_id}|{self.lane_id}|{dedupe_key}"
            e = self._by_key.get(key)
            if e is not None:
                if e.text != t:
                    e.text, e.updated_at = t, time.time()
                    self._touch()
                return e
        else:
            key = (f"{kind}|{session_id}|{self.lane_id}"
                   f"|{len(self.entries)}|{abs(hash(t)) & 0xFFFFFFFF:x}|{time.time_ns()}")
        e = Entry(key=key, kind=kind, lane_id=self.lane_id, session_id=session_id,
                  text=t, at=time.time(), updated_at=time.time())
        self._push(e)
        return e

    # ------------------------------------------------------------- sessions
    def set_session(self, session_id: str) -> bool:
        """Note the lane's current session. Returns True when it changed (the
        caller re-renders; old-session entries stay in the model but are not
        shown under a different session — no cross-session leak)."""
        if session_id == self.session_id:
            return False
        self.session_id = session_id
        self._touch()
        return True

    # ------------------------------------------------------------------ view
    def visible_entries(self, session_id: str | None = "current") -> list[Entry]:
        sid = self.session_id if session_id == "current" else session_id
        if sid is None:
            return list(self.entries)
        return [e for e in self.entries if e.session_id == sid]

    def lines(self, session_id: str | None = "current") -> list[str]:
        return [e.line() for e in self.visible_entries(session_id)]

    def render(self, session_id: str | None = "current") -> str:
        return "".join(ln + "\n" for ln in self.lines(session_id))

    def signature(self, session_id: str | None = "current") -> tuple:
        """Cheap change-detection for a view: only re-render when this moves."""
        sid = self.session_id if session_id == "current" else session_id
        return (self.revision, self.capacity, sid or "",
                self.visible_entries(sid)[-1].key if self.visible_entries(sid) else "")
