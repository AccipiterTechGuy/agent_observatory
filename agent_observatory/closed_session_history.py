"""closed_session_history — READ-ONLY sibling for browsing a closed SESSION's per-CLI
parsed HISTORY FILES (chat / code / tool), the Closed Sessions tab's per-row viewer.

# TRAIN-MODULE: 🗄 CLOSED SESSION HISTORY — lives beside train_history.py (same read-only
# sibling family, T3a's pattern), giving a closed Closed-Sessions row a history ▸ viewer
# next to 🚂 Train History.

A pane's chat / code / tool history lives under ``pane_logs/{chat_history,code_history,
tool_calls}/<chat_id>.{md,md,jsonl}`` (see docs/archive/HISTORY_SPLIT_PLAN.md), keyed by a
``chat_id`` shared across the three stores. A SESSION (the ptyd pane id) maps to its
chat_id(s) via ``chat_history``'s pane registry — this module resolves that mapping and
reads ONLY those three sibling stores, never any CLI's private storage.

⚖ SEPARATION CONTRACT: this module only READS ``chat_history.store`` (the pane-registry ->
chat_id lookup + the chat reader) and the sibling ``code_history``/``tool_calls`` directories
it locates via ``observatory.config``. It performs NO writes and never imports ``crew`` or
``conveyor_engine``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from chat_history import store as chat_store
from chat_history import delivery_status

#: ptyd pane ids are ``secrets.token_hex(6)`` — 12 lowercase hex chars, never reused.
#: Validated BEFORE any filesystem access — no traversal, mirrors train_history.py's
#: run_id gate.
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{12}$")

#: A big history file is tail-limited to its last N entries, with an honest "showing last
#: N" note left for the caller (``truncated``) rather than ever loading the whole thing.
TAIL_LIMIT = 500

#: The row TOPIC is a ONE-LINE snippet, never prose: the Closed Sessions row shows it after
#: the date and the agent chip, so it is collapsed to one line and ellipsised here.
TOPIC_MAX = 60

#: Never read a whole chat ``.md`` just to find its FIRST user turn — the frontmatter and the
#: opening turns live at the top, so a HEAD read is enough (mirrors ``chat_history.store``'s
#: own ``_META_READ_CAP`` discipline for list metadata).
_TOPIC_READ_CAP = 64 * 1024

#: A topics batch is BOUNDED: the list feed asks for the page of rows it just rendered
#: (~50), never for the whole 4,600-row archive.
TOPIC_BATCH_MAX = 100

_KINDS = ("chat", "code", "tool")

#: A store file is offered for DOWNLOAD as-is (⬇ on the right panel). The three kinds map to the
#: three sibling dirs + their extensions — the ONLY paths this module will ever hand out, and each
#: one is re-checked to live INSIDE its dir before it is returned (see ``store_file``).
_STORE_FILE_EXT = {"chat": ".md", "code": ".md", "tool": ".jsonl"}


class InvalidSessionId(Exception):
    """``session_id`` failed the strict ptyd id pattern — never touch the filesystem for it."""


def _validate_session_id(session_id: str) -> str:
    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.match(sid):
        raise InvalidSessionId(f"invalid session_id: {session_id!r}")
    return sid


def _chat_ids_index() -> dict:
    """``{pane_id: [chat_id, …]}`` (newest chat first) from ONE pane-registry read.

    The single place this module turns the registry into the session -> chat_id mapping, so a
    BATCH (the list feed's page of rows) costs one registry read instead of one per session.
    Read-only — never mints/writes (mirrors ``chat_store.lookup_chat_id``'s read-only
    contract, just fanned over every entry instead of one identity key)."""
    try:
        reg = chat_store._load_pane_registry()  # noqa: SLF001 (same codebase, train_history.py precedent)
    except Exception:
        return {}
    index: dict = {}
    for entry in (reg.get("panes") or {}).values():
        if not isinstance(entry, dict):
            continue
        pane_id = str(entry.get("pane_id") or "")
        cid = entry.get("chat_id")
        if not pane_id or not cid:
            continue
        bucket = index.setdefault(pane_id, [])
        if cid not in bucket:
            bucket.append(cid)
    for bucket in index.values():
        bucket.sort(reverse=True)   # chat ids are chat_YYYYMMDD_HHMMSS_hex — newest-first
    return index


def _chat_ids_for_session(session_id: str, index: Optional[dict] = None) -> list:
    """Every chat_id whose pane-registry entry carries this session's pane_id, newest
    chat_id first. ``index`` reuses a ``_chat_ids_index()`` built by the caller (a batch
    reads the registry once); omitted, one is built for this session alone."""
    if index is None:
        index = _chat_ids_index()
    return list(index.get(session_id) or [])


def _tool_calls_path(chat_id: str) -> Path:
    from observatory import config
    return Path(config.TOOL_CALLS_DIR) / f"{chat_id}.jsonl"


def _code_history_path(chat_id: str) -> Path:
    from observatory import config
    return Path(config.CODE_HISTORY_DIR) / f"{chat_id}.md"


def _has_chat(chat_id: str) -> bool:
    return chat_store._find_chat_file(chat_id) is not None  # noqa: SLF001 (same precedent as above)


def _read_tool_entries(chat_id: str) -> list:
    """Parsed ``{ts, tool, target, status}`` rows from ``<chat_id>.jsonl`` — a malformed or
    missing file yields ``[]``, never an error (a read-only browsing view can't crash on it)."""
    try:
        lines = _tool_calls_path(chat_id).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _code_section_start(lines: list, k: int) -> bool:
    """Is line ``k`` the start of a REAL stored code section?

    This is the WRITER's own definition, imported rather than re-approximated:
    ``code_history.store._HEADING_RE`` (``## <YYYY-MM-DD HH:MM:SS Zone> - <tool> <file>``) PLUS the
    blank line the writer always emits before a heading. Both halves matter — a captured diff is
    arbitrary text, so a timestamp-SHAPED markdown H2 inside it (``## 2026-07-27 12:00:00 UTC
    Release notes``) satisfies a loose timestamp anchor and would open a phantom section, splitting
    one change into several in the 📝 view AND inflating its badge. That is exactly the drift a
    second, looser copy of this rule caused here (auditor rework #2), which is why this reads the
    writer's regex instead of restating it: the store that WRITES the heading owns its shape, and
    ``_reseed_code_hashes`` recognises sections by these same two conditions."""
    if k and lines[k - 1].strip():
        return False
    from code_history.store import _HEADING_RE   # noqa: SLF001 (the writer owns this contract)
    return bool(_HEADING_RE.match(lines[k]))


def _read_code_sections(chat_id: str) -> list:
    """Split ``<chat_id>.md`` into ``[{heading, body}]`` by its writer-written section headings
    (mirrors ``chat_history.store._split_turns``'s heading-anchored split)."""
    try:
        text = _code_history_path(chat_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    sections: list = []
    heading = None
    buf: list = []

    def _flush():
        if heading is not None:
            sections.append({"heading": heading, "body": "\n".join(buf).strip("\n")})

    for k, line in enumerate(lines):
        if _code_section_start(lines, k):
            _flush()
            heading = line.lstrip("#").strip()
            buf = []
        elif heading is not None:
            buf.append(line)
    _flush()
    return sections


def _read_chat_entries(chat_id: str) -> list:
    rec = chat_store.read_chat(chat_id)
    if not rec:
        return []
    verdicts = {(row.get("source"), row.get("input_seq")): row
                for row in delivery_status.rows_for_chat(chat_id)}
    out = []
    for turn in rec.get("turns_detail") or []:
        entry = {"when": turn.get("when"), "role": turn.get("role"),
                 "text": turn.get("text")}
        verdict = verdicts.get((turn.get("source"), turn.get("input_seq")))
        if verdict and verdict.get("state") != "accepted":
            entry["delivery"] = verdict
        out.append(entry)
    return out


_READERS = {"chat": _read_chat_entries, "code": _read_code_sections, "tool": _read_tool_entries}


def _chat_head_text(chat_id: str) -> str:
    """The first ``_TOPIC_READ_CAP`` bytes of a chat's ``.md``; ``""`` when there is no file.

    Head-only on purpose: the frontmatter (name, cwd) and the opening user turn are at the
    top, and a runaway chat file must never be loaded whole just to label a row."""
    path = chat_store._find_chat_file(chat_id)   # noqa: SLF001 (same precedent as above)
    if path is None:
        return ""
    try:
        with open(path, "rb") as fh:
            return fh.read(_TOPIC_READ_CAP).decode("utf-8", "replace")
    except OSError:
        return ""


def _snippet(text: str) -> str:
    """One whitespace-collapsed line, ellipsised at ``TOPIC_MAX`` — a row stays ONE line."""
    line = " ".join(str(text or "").split())
    if len(line) <= TOPIC_MAX:
        return line
    return line[:TOPIC_MAX - 1].rstrip() + "…"


def _first_user_text(head: str) -> str:
    """The first non-empty ``user`` section body of a chat ``.md`` head.

    Under the SINGLE-SOURCE user-turns rule (chat_history.store, operator decision
    2026-07-23) the send box is the ONLY writer of user sections — the screen sweep stores
    assistant blocks only — so the first user section IS the session's first send-box
    message."""
    for turn in chat_store._split_turns(head):   # noqa: SLF001 (same precedent as above)
        if (turn.get("role") or "") != "user":
            continue
        body = (turn.get("text") or "").strip()
        if body:
            return body
    return ""


def _cwd_tail(cwd: str) -> str:
    parts = [p for p in str(cwd or "").split("/") if p]
    return parts[-1] if parts else ""


def session_topic(session_id: str, index: Optional[dict] = None) -> dict:
    """The row's AUTOMATIC topic plus the operator NAME, for one closed session (read-only).

    ``{session_id, chat_ids, primary_chat_id, name, topic, topic_source}``:

      * ``topic`` — the first send-box user message of the session's PRIMARY chat, collapsed
        to one line and capped at ``TOPIC_MAX`` (``topic_source="message"``); a chat with no
        user turn falls back to its frontmatter cwd tail (``"cwd"``); a session with no chat
        at all yields ``""`` / ``"none"`` and the CALLER supplies the recordings-registry
        label/cwd fallback (this module only reads the chat stores — see the contract above).
      * ``name`` — the operator's saved display name (``set_chat_name``), raw (never
        ellipsised: it also prefills the rename editor). A set name WINS over ``topic`` at
        display time; cleared, the row falls back to the automatic topic.
      * ``primary_chat_id`` — ``chat_ids[0]``, the session's first listed (newest) chat. It is
        the ONE chat both the topic and the ✎ rename act on, so a rename always overrides the
        topic the row shows. Nearly every session has exactly one chat_id.
      * ``has_store`` — is there actually a chat/tool/code FILE left under any of those chat_ids?
        A chat_id is a pane-REGISTRY link and the registry is deliberately never pruned on delete
        (ids are never reused), so ``chat_ids`` outlives the files. The Closed Sessions row's ✕
        and 🧹 both need "is there anything left to delete?", and only this answers it. It stays
        True while ANY of the three files survives, so a partially-failed delete is still
        retryable from the row (the retryable-sibling contract).

    Raises ``InvalidSessionId`` on a malformed id (checked before any I/O)."""
    sid = _validate_session_id(session_id)
    chat_ids = _chat_ids_for_session(sid, index)
    row = {"session_id": sid, "chat_ids": chat_ids,
           "primary_chat_id": chat_ids[0] if chat_ids else "",
           "name": "", "topic": "", "topic_source": "none",
           "has_store": any(_has_chat(cid) or _tool_calls_path(cid).is_file()
                            or _code_history_path(cid).is_file() for cid in chat_ids)}
    if not chat_ids:
        return row
    head = _chat_head_text(chat_ids[0])
    if not head:
        return row
    fm = chat_store._parse_frontmatter(head)   # noqa: SLF001 (same precedent as above)
    row["name"] = " ".join(str(fm.get("name") or "").split())
    first_user = _first_user_text(head)
    if first_user:
        row["topic"] = _snippet(first_user)
        row["topic_source"] = "message"
    else:
        tail = _cwd_tail(fm.get("cwd"))
        if tail:
            row["topic"] = _snippet(tail)
            row["topic_source"] = "cwd"
    return row


def sessions_topics(session_ids) -> dict:
    """``{sid: session_topic(sid)}`` for a BOUNDED batch (``TOPIC_BATCH_MAX``), from ONE
    pane-registry read. Malformed / duplicate ids are SKIPPED rather than raising — a batch
    labels a page of rows, so one bad id must not cost the whole page."""
    index = _chat_ids_index()
    out: dict = {}
    for raw in list(session_ids or [])[:TOPIC_BATCH_MAX]:
        try:
            sid = _validate_session_id(raw)
        except InvalidSessionId:
            continue
        if sid in out:
            continue
        out[sid] = session_topic(sid, index)
    return out


# --------------------------------------------------------------------------- store BADGES
# `💬 N · 🔧 N · 📝 N` per row. Counting is a byte-level LINE SCAN, never a parse: a live chat
# ``.md`` reaches ~8 MB and a page of 50 rows must not cost 400 MB of decoded text + turn dicts
# (the 50 biggest chats in the live archive — 70 MB — count in ~0.55 s this way). Nothing here
# is cached: the caller batches per rendered page and the client caches per sid.
_COUNT_CHUNK = 1 << 20

#: bytes form of ``chat_store._SECTION_RE`` — a chat turn heading
#: (``## <stamp> - user|assistant`` with a user turn's optional ``[<ingress source>]`` marker).
#: The optional group is NOT cosmetic here: without it every provenance-stamped user turn stops
#: matching and the 💬 badge silently under-counts the conversation it is labelling. Kept beside
#: the pin in ``tests/test_closed_p3_backend.py`` that counts the two forms against each other.
_CHAT_SECTION_BYTES_RE = re.compile(
    rb"^##\s+\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+\S.*?\s+-\s+(?:user|assistant)"
    rb"(?:\s+\[[a-z][a-z0-9_]*(?:\#\d+)?\])?\s*$", re.M)
#: a tool_calls record — one non-blank JSONL line.
_TOOL_LINE_BYTES_RE = re.compile(rb"^\S.*$", re.M)


def _count_matches(path: Path, pattern) -> int:
    """How many lines of ``path`` match ``pattern`` (a bytes regex anchored with ``re.M``).

    Streamed in ``_COUNT_CHUNK`` blocks split on the last newline, so a match can never be
    missed across a chunk boundary and the whole file is never held in memory. A missing or
    unreadable file counts 0 — a badge can't fail a row."""
    total = 0
    tail = b""
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_COUNT_CHUNK)
                if not chunk:
                    break
                buf = tail + chunk
                cut = buf.rfind(b"\n")
                if cut < 0:
                    tail = buf
                    continue
                total += len(pattern.findall(buf[:cut + 1]))
                tail = buf[cut + 1:]
    except OSError:
        return 0
    if tail:
        total += len(pattern.findall(tail + b"\n"))
    return total


def _count_code_sections(chat_id: str) -> int:
    """How many REAL stored code changes ``<chat_id>.md`` holds — counted through the very same
    ``_code_section_start`` the 📝 VIEW splits on.

    Deliberately NOT a bytes regex like the other two kinds. The code rule needs the previous
    line (the writer's blank line before a heading), and a chunked ``findall`` cannot see it — a
    separate approximation is exactly how the badge came to disagree with the view (auditor
    rework #2). Line iteration is affordable here: code_history files are small (~65 KB average
    against a chat's megabytes), and a badge that lies is worse than one that costs a read."""
    try:
        lines = _code_history_path(chat_id).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    return sum(1 for k in range(len(lines)) if _code_section_start(lines, k))


def session_counts(session_id: str, index: Optional[dict] = None) -> dict:
    """``{chat, tool, code}`` entry counts for one closed session, summed over its chat_ids
    (a pane whose identity rolled has several). A missing store counts 0. Read-only; raises
    ``InvalidSessionId`` on a malformed id (checked before any I/O)."""
    sid = _validate_session_id(session_id)
    counts = {"chat": 0, "tool": 0, "code": 0}
    for cid in _chat_ids_for_session(sid, index):
        chat_path = chat_store._find_chat_file(cid)   # noqa: SLF001 (same precedent as above)
        if chat_path is not None:
            counts["chat"] += _count_matches(chat_path, _CHAT_SECTION_BYTES_RE)
        counts["tool"] += _count_matches(_tool_calls_path(cid), _TOOL_LINE_BYTES_RE)
        counts["code"] += _count_code_sections(cid)
    return counts


def sessions_counts(session_ids) -> dict:
    """``{sid: session_counts(sid)}`` for a BOUNDED batch (``TOPIC_BATCH_MAX``), from ONE
    pane-registry read — the row badges for the page of rows the list just drew. Malformed /
    duplicate ids are SKIPPED (a batch labels a page; one bad id must not cost it)."""
    index = _chat_ids_index()
    out: dict = {}
    for raw in list(session_ids or [])[:TOPIC_BATCH_MAX]:
        try:
            sid = _validate_session_id(raw)
        except InvalidSessionId:
            continue
        if sid in out:
            continue
        out[sid] = session_counts(sid, index)
    return out


# --------------------------------------------------------------------------- ⬇ store DOWNLOAD
def _validated_store_path(chat_id: str, want: str) -> Optional[Path]:
    """The one guarded chat_id -> path resolution the ⬇ download is allowed to make. ``None``
    unless EVERY gate holds:

      * the chat_id (which always comes from the pane REGISTRY, never from a request) passes
        ``chat_history.ids.is_valid_id``;
      * the resolved path lives INSIDE its configured store dir (``Path.resolve()`` +
        ``relative_to``), so neither a traversal nor a symlinked store entry can escape;
      * the resolved file carries that kind's own extension (``_STORE_FILE_EXT``);
      * and it is a real file."""
    ext = _STORE_FILE_EXT.get(want)
    if ext is None:
        return None
    from chat_history import ids as chat_ids_mod
    if not chat_ids_mod.is_valid_id(chat_id):
        return None
    from observatory import config
    if want == "chat":
        path = chat_store._find_chat_file(chat_id)   # noqa: SLF001 (same precedent as above)
        if path is None:
            return None
        root = Path(config.CHAT_HISTORY_DIR)
    elif want == "tool":
        path = _tool_calls_path(chat_id)
        root = Path(config.TOOL_CALLS_DIR)
    else:
        path = _code_history_path(chat_id)
        root = Path(config.CODE_HISTORY_DIR)
    try:
        resolved = path.resolve()
        resolved.relative_to(root.resolve())          # CONTAINMENT — outside the dir = refuse
    except (OSError, ValueError):
        return None
    if resolved.suffix != ext:                        # …and it must be that kind's own file type
        return None
    if not resolved.is_file():
        return None
    return resolved


def store_files(session_id: str, kind: str) -> list:
    """EVERY ``kind`` store file this session actually has, as ``[(chat_id, Path), …]``, newest
    chat_id first.

    A session is a PANE, and a pane whose process identity rolled owns several chat_ids — which
    is why ``session_meta``'s ``kinds`` and ``read_session_history``'s entries are both aggregated
    across all of them. The download has to agree with that: resolving only ``chat_ids[0]`` made
    the UI offer ⬇ for a kind that lives on an OLDER sibling and then 404 (auditor finding 4).

    The REGISTRY chat_id is returned ALONGSIDE each path, never re-derived from the filename: a
    named chat is stored as ``<slug>_chat_<id>.md``, so ``Path.stem`` yields something the
    ``?chat_id=`` parameter does not accept (auditor rework #2). The id the caller is handed is
    the id that works.

    Each path goes through ``_validated_store_path``, so the containment/extension gates apply to
    every one. Read-only; raises ``InvalidSessionId`` on a malformed id, before any I/O."""
    sid = _validate_session_id(session_id)
    want = (kind or "").strip().lower()
    if want not in _STORE_FILE_EXT:
        return []
    out = []
    for chat_id in _chat_ids_for_session(sid):
        path = _validated_store_path(chat_id, want)
        if path is not None:
            out.append((chat_id, path))
    return out


def store_file(session_id: str, kind: str, chat_id: str = "") -> Optional[Path]:
    """The on-disk store file the ⬇ download serves for ``kind`` — or ``None`` when there is none.

    Without ``chat_id``: the NEWEST of this session's chats that actually has a file of that kind
    (see ``store_files``). With ``chat_id``: that specific chat's file — but ONLY if the id is one
    this session owns, so the parameter can never widen what is reachable; an id the session does
    not own resolves to ``None`` exactly like a missing file.

    Read-only — this hands back a path, it never opens or writes anything."""
    sid = _validate_session_id(session_id)
    want = (kind or "").strip().lower()
    if want not in _STORE_FILE_EXT:
        return None
    wanted_chat = str(chat_id or "").strip()
    if wanted_chat:
        # the requested chat must be one of THIS session's — checked against the registry, never
        # trusted from the request
        if wanted_chat not in _chat_ids_for_session(sid):
            return None
        return _validated_store_path(wanted_chat, want)
    files = store_files(sid, want)
    return files[0][1] if files else None


def session_sendbox(session_id: str, index: Optional[dict] = None) -> bool:
    """Was ANY of this session's chats driven by the observatory SEND BOX?

    The read-only half of ``chat_history.store.sendbox_seen`` — the durable provenance stamp
    that tells a human-typed chat from an ENGINE-driven one (a crew/train role pane, whose
    prompts arrive as keystrokes and which therefore has no send-box user turns). The Closed
    Sessions viewer routes 💬 on exactly this distinction: a send-box session keeps the
    transcript lane it has always had, an engine-driven one is served its VALIDATED chat store
    instead of the raw recording replay. Never raises — False on any doubt (which keeps the
    existing lane, the safe default)."""
    sid = _validate_session_id(session_id)
    for cid in _chat_ids_for_session(sid, index):
        try:
            if chat_store.sendbox_seen(cid):
                return True
        except Exception:
            continue
    return False


def session_meta(session_id: str) -> dict:
    """Row-level check: does this session have ANY history files, and which kinds — plus the
    row's ``topic``/``name``/``primary_chat_id`` (see ``session_topic``) and ``sendbox`` (see
    ``session_sendbox``). Never ``None`` — a session with nothing to show is a normal (not
    error) result, so the Closed Sessions row can render a muted "no history files" state
    instead of an expander. Raises ``InvalidSessionId`` on a malformed id (checked before any
    I/O)."""
    sid = _validate_session_id(session_id)
    index = _chat_ids_index()          # ONE registry read for both halves below
    chat_ids = _chat_ids_for_session(sid, index)
    # ``kind_files`` counts HOW MANY of the session's chats hold each kind, from the same stats
    # ``kinds`` is derived from. A rolled pane owns several chat_ids and the views aggregate over
    # all of them, but ⬇ streams ONE file — so the UI needs the count to say which it is getting
    # (auditor finding 4). ``kinds[k]`` is exactly ``kind_files[k] > 0``.
    kind_files = {"chat": 0, "code": 0, "tool": 0}
    for cid in chat_ids:
        kind_files["chat"] += 1 if _has_chat(cid) else 0
        kind_files["code"] += 1 if _code_history_path(cid).is_file() else 0
        kind_files["tool"] += 1 if _tool_calls_path(cid).is_file() else 0
    kinds = {k: v > 0 for k, v in kind_files.items()}
    topic = session_topic(sid, index)
    return {"session_id": sid, "chat_ids": chat_ids, "kinds": kinds, "kind_files": kind_files,
            "has_history": any(kinds.values()),
            "primary_chat_id": topic["primary_chat_id"], "name": topic["name"],
            "topic": topic["topic"], "topic_source": topic["topic_source"],
            "sendbox": session_sendbox(sid, index),
            "has_compacted": _has_compacted(topic["primary_chat_id"])}


def _has_compacted(chat_id: str) -> bool:
    """Does the session's PRIMARY chat carry a ``_compacted`` sidecar? (gates the ⎘ compacted
    sub-view, exactly as ``has_compacted`` gates the live page's "Inject compacted"). Read-only;
    False on any doubt."""
    if not chat_id:
        return False
    try:
        return bool(chat_store.has_compacted(chat_id))
    except Exception:
        return False


def read_session_history(session_id: str, kind: str) -> Optional[dict]:
    """Read-only rendered entries for one ``kind`` (chat/code/tool) of a session, tail-capped
    to ``TAIL_LIMIT``. Returns ``None`` for an unknown session, an unknown kind, or a kind with
    no entries — a missing session/kind is never an error, just nothing to show. Raises
    ``InvalidSessionId`` on a malformed session id (checked before any I/O)."""
    sid = _validate_session_id(session_id)
    want = (kind or "").strip().lower()
    reader = _READERS.get(want)
    if reader is None:
        return None
    chat_ids = _chat_ids_for_session(sid)
    if not chat_ids:
        return None
    entries: list = []
    # Oldest chat first: chat_ids come newest-first (the index's order, which primary_chat_id and
    # the ⬇ download rely on), and concatenating in that order showed a rolled pane's history
    # out of time order — and the TAIL cut below then kept the OLDEST chat's entries.
    for cid in reversed(chat_ids):
        entries.extend(reader(cid))
    if not entries:
        return None
    truncated = len(entries) > TAIL_LIMIT
    if truncated:
        entries = entries[-TAIL_LIMIT:]
    return {"session_id": sid, "kind": want, "entries": entries,
            "truncated": truncated, "tail_limit": TAIL_LIMIT}
