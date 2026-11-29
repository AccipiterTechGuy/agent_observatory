"""Chat session persistence: one jsonl file per session in llm_lab/runs/.

Storage layout per session ``<id>``:

``<id>.jsonl``         — slim conversation record, one line per turn:
                         ``{"ts": <float>, "role": "user"|"assistant",
                            "content": <str|list>}``
                         Old files (pre-slim format) may also contain
                         ``event``/``sampling``/``usage`` keys — readers
                         tolerate both shapes.

``<id>.meta.jsonl``    — metadata sidecar (mirrors ``.thinking.jsonl``):
                         ``{"ts": <float>, "role": "user"|"assistant",
                            "sampling": {...}}``  — for user turns
                         ``{"ts": <float>, "role": "assistant",
                            "usage": {...}}``     — for assistant turns

``<id>.md``            — human-readable transcript (role + content only,
                         no metadata). Regenerated from ``.jsonl`` on
                         every ``append_event`` — never drifts.

The JSONL is the source of truth for session replay.  Metadata is in the
sidecar and is not required for replay or stats display (stats come from
the live SSE stream, not stored data).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from uuid import uuid4

from common import atomic as _atomic


# Keys that carry per-turn metadata — stripped from the slim JSONL and
# written to the .meta.jsonl sidecar instead.
_META_KEYS = frozenset({"sampling", "usage"})

# Role values that identify a displayable conversation turn.
_TURN_ROLES = frozenset({"user", "assistant"})

# Legacy: old files used an `event` key rather than `role` as discriminator.
_TRANSCRIPT_EVENTS = frozenset({"user_message", "assistant_message"})


def new_session_id() -> str:
    return time.strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8]


_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def check_session_id(session_id) -> str:
    """Return ``session_id`` if it is a safe file stem, else raise ValueError.

    Every file in runs_dir is named from a session id, and the id can come from the client
    (/api/lab/runs/append, /api/lab/chat, /api/holy/chat) — so a "../x" or absolute id must
    never reach a path join."""
    sid = session_id if isinstance(session_id, str) else ""
    if not _SESSION_ID_RE.fullmatch(sid) or ".." in sid:
        raise ValueError(f"invalid session_id: {session_id!r}")
    return sid


def append_event(runs_dir: Path, session_id: str, event: dict) -> None:
    """Persist one conversation turn to ``<id>.jsonl`` (slim) and metadata to
    ``<id>.meta.jsonl`` (sidecar).

    The main JSONL receives only ``{"ts", "role", "content"}`` — the clean
    conversation.  Any ``sampling`` or ``usage`` keys in *event* are diverted
    to the ``.meta.jsonl`` sidecar so they don't clutter the main file.
    Other unexpected keys (e.g. legacy ``event``, ``messages``) are silently
    dropped from the main JSONL; callers that need them can write directly.
    """
    check_session_id(session_id)
    runs_dir.mkdir(parents=True, exist_ok=True)
    ts = time.time()

    # ---- slim record for the main JSONL ----
    slim: dict = {"ts": ts}
    if "role" in event:
        slim["role"] = event["role"]
    if "content" in event:
        slim["content"] = event["content"]

    path = runs_dir / f"{session_id}.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(slim, ensure_ascii=False) + "\n")

    # ---- metadata sidecar ----
    meta_payload = {k: event[k] for k in _META_KEYS if k in event}
    if meta_payload:
        meta_record: dict = {"ts": ts}
        if "role" in event:
            meta_record["role"] = event["role"]
        meta_record.update(meta_payload)
        meta_path = runs_dir / f"{session_id}.meta.jsonl"
        with meta_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(meta_record, ensure_ascii=False) + "\n")

    # Keep the human-readable transcript in sync. Best-effort: if the
    # derived .md fails to write the .jsonl is still authoritative and a
    # future append (or ``write_transcript`` call) will heal it.
    try:
        write_transcript(runs_dir, session_id)
    except OSError:
        pass


def list_sessions(runs_dir: Path) -> list[dict]:
    if not runs_dir.exists():
        return []
    sessions = []
    for p in sorted(runs_dir.glob("*.jsonl"), reverse=True):
        # Skip side-car files like <id>.thinking.jsonl (extra dot in stem).
        if "." in p.stem:
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        sessions.append({"id": p.stem, "size_bytes": st.st_size, "mtime": st.st_mtime})
    return sessions


def read_session(runs_dir: Path, session_id: str) -> list[dict]:
    check_session_id(session_id)
    path = runs_dir / f"{session_id}.jsonl"
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _content_to_str(content) -> str:
    """Coerce persisted content into a single string for the transcript."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # Multimodal: [{type: text, text: ...}, ...] — join the text parts.
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                t = part.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return str(content)


def write_transcript(runs_dir: Path, session_id: str) -> Path | None:
    """Regenerate ``<id>.md`` from ``<id>.jsonl`` — role label + content only.

    Handles both the slim format (``role`` key, no ``event`` key) and the
    legacy format (``event`` key; ``role`` may be absent).  Non-message rows
    (system, bookkeeping) are filtered out.

    Returns the path if written, or ``None`` if there's nothing to render
    (no .jsonl, or no user/assistant events in it). Best-effort: errors
    surface; callers that want to keep going should wrap in ``try/except``.
    """
    check_session_id(session_id)
    jsonl = runs_dir / f"{session_id}.jsonl"
    if not jsonl.exists():
        return None
    blocks: list[str] = []
    for line in jsonl.read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue

        ev_role = ev.get("role")
        ev_event = ev.get("event")

        # NEW slim shape: ``role`` in {"user","assistant"} is the discriminator.
        # LEGACY shape:   ``event`` in _TRANSCRIPT_EVENTS is the discriminator
        #                 (``role`` may be missing in very old records).
        if ev_role in _TURN_ROLES:
            role = ev_role
        elif ev_event in _TRANSCRIPT_EVENTS:
            role = "user" if ev_event == "user_message" else "assistant"
        else:
            continue  # non-message row (session_start, system, bookkeeping…)

        text = _content_to_str(ev.get("content"))
        blocks.append(f"**{role}:** {text}" if text else f"**{role}:**")
    if not blocks:
        return None
    md = runs_dir / f"{session_id}.md"
    # Atomic write — write to a sibling temp file, then rename. Avoids
    # leaving a half-rendered transcript if the process is killed mid-write.
    tmp = runs_dir / f"{session_id}.md.tmp"
    tmp.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    _atomic.replace(tmp, md)
    return md


def delete_session(runs_dir: Path, session_id: str) -> bool:
    """Delete a session's jsonl and its sidecars (.md, .meta.jsonl).

    True on delete, False if the .jsonl is missing. Refuses path-traversal
    and verifies every resolved path is inside runs_dir.
    """
    check_session_id(session_id)
    target = (runs_dir / f"{session_id}.jsonl").resolve()
    try:
        target.relative_to(runs_dir.resolve())
    except ValueError as e:
        raise ValueError(f"session_id resolves outside runs_dir: {session_id!r}") from e
    if not target.exists():
        return False
    target.unlink()
    # Best-effort: drop the sidecars. Same path-traversal guard for each so a
    # crafted session_id can't reach outside runs_dir.
    for suffix in (".md", ".meta.jsonl"):
        sidecar = (runs_dir / f"{session_id}{suffix}").resolve()
        try:
            sidecar.relative_to(runs_dir.resolve())
        except ValueError as e:
            raise ValueError(
                f"session_id resolves outside runs_dir: {session_id!r}"
            ) from e
        try:
            if sidecar.exists():
                sidecar.unlink()
        except OSError:
            pass
    return True
