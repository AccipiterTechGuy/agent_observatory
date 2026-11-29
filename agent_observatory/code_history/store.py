"""code_history.store — the ONLY filesystem writer for the code-change log.

Persists a Markdown section per code change a CLI displayed:

    ## <ts> - <tool> <file_path>

    ```
    <the diff / preview the CLI showed>
    ```

into CODE_HISTORY_DIR/<chat_id>.md. Identity (chat_id) is SHARED with chat_history, so a pane's
chat / code / tool_calls all carry the same id. Dedup is a full-history hash set held in
chat_history's in-memory ``_DEDUP_CACHE`` (kind ``code``) and reseeded from THIS store's .md on
first touch after a restart — it is not persisted (it used to live in the pane registry, which made
every append rewrite that file). Hard size cap, atomic append.

Terminal-only: the per-CLI extractors hand it the change (filename + the diff/preview the CLI PRINTED
— claude/codex collapse full bodies, so this is preview-level, never the agent's private files).
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from chat_history import store as ch
from chat_history import timekeeper

_SIZE_CAP = 8 * 1024 * 1024     # the dedup set is bounded by this: no file growth, no set growth

#: A change heading EXACTLY as ``append_code_change`` writes it:
#: ``## <YYYY-MM-DD HH:MM:SS <zone>> - <tool> <file_path>`` (see timekeeper.now_local_label).
#: Anchored on that TIMESTAMP shape, not on a bare ``## … - … …``: a captured diff is arbitrary text
#: and routinely contains ordinary Markdown, so a loose pattern reads a plain H2 like
#: ``## Notes - detailed section`` as the next stored section — truncating the diff, rebuilding the
#: wrong digest, and re-appending the change on every restart. chat_history._SECTION_RE anchors the
#: same way, for the same reason.
_HEADING_RE = re.compile(
    r"^## \d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+\S+ - (\S+) (.+)$")
_FENCE = "```"


def _enabled() -> bool:
    from observatory import config
    return bool(getattr(config, "CODE_HISTORY_ENABLED", True))


def _dir() -> Path:
    from observatory import config
    return Path(config.CODE_HISTORY_DIR)


def _path(chat_id: str) -> Path:
    return _dir() / f"{chat_id}.md"


def _append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


def _digest(tool: str, file_path: str, diff: str) -> str:
    return hashlib.sha1(f"{tool}\x00{file_path}\x00{diff}".encode("utf-8", "replace")).hexdigest()


def _reseed_code_hashes(chat_id: str) -> set:
    """Rebuild this chat's code-change dedup set from its on-disk ``.md`` (empty set when there is
    no file). Runs once per chat per process — the first append after a restart — so a repaint that
    re-presents changes the file already holds is skipped instead of duplicated.

    Reads back exactly what ``append_code_change`` wrote: a ``## <ts> - <tool> <file>`` heading, then
    an optional ``` fenced diff (absent -> diff "").

    A captured diff is ARBITRARY text: it may contain a bare ``` line (a CLI printing a fenced block)
    and it may contain ordinary Markdown (``## Notes - detailed section``). So the section boundary is
    recognised strictly — ``_section_start``: the writer's TIMESTAMPED heading shape (_HEADING_RE),
    preceded by a blank line — and the closing fence is the LAST ``` before that boundary, not the
    first one after the opening fence. Anything else inside the diff is content, and the digest
    round-trips exactly. Worst case a section is missed and re-appended ONCE after a restart (bounded
    by _SIZE_CAP), never lost."""
    try:
        lines = _path(chat_id).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()

    def _section_start(k: int):
        """The match for a REAL stored section at line ``k``, else None: it must carry the writer's
        TIMESTAMPED heading shape AND open a section (the writer always emits a blank line before a
        heading), so neither a plain Markdown H2 nor a stray heading-ish line inside a captured diff
        can be mistaken for one."""
        if k and lines[k - 1].strip():
            return None
        return _HEADING_RE.match(lines[k])

    seen: set = set()
    i, n = 0, len(lines)
    while i < n:
        m = _section_start(i)
        if not m:
            i += 1
            continue
        tool, file_path = m.group(1), m.group(2).strip()
        j = i + 1
        while j < n and not lines[j].strip():       # the blank line between heading and fence
            j += 1
        diff = ""
        if j < n and lines[j].strip() == _FENCE:
            end, close = j + 1, -1                  # end = this section's boundary; close = last fence
            while end < n and not _section_start(end):
                if lines[end].strip() == _FENCE:
                    close = end
                end += 1
            if close == -1:                         # unterminated fence (truncated file) — take it all
                diff = "\n".join(lines[j + 1:end])
                i = end
            else:
                diff = "\n".join(lines[j + 1:close])
                i = close + 1
        else:
            i = j                                   # no fenced diff — resume at the next content line
        seen.add(_digest(tool, file_path, diff))
        if tool == "edit":
            # The heading writes 'edit' for an EMPTY tool (``{tool or 'edit'}``) but the digest hashed
            # the empty string — so a tool-less change is only recognised if we seed that form too.
            seen.add(_digest("", file_path, diff))
    return seen


def append_code_change(pane: dict, change: dict, *, now=None) -> dict:
    """Append ONE code change, deduped. ``change`` = {tool, file_path, diff} (``diff`` is the
    preview/diff text the CLI displayed). Returns {ok, appended, chat_id?, skipped?}."""
    if not _enabled():
        return {"ok": False, "appended": False, "skipped": "disabled"}
    tool = str((change or {}).get("tool") or "").strip()
    file_path = str((change or {}).get("file_path") or "").strip()
    diff = str((change or {}).get("diff") or "").rstrip("\n")
    if not file_path:
        return {"ok": False, "appended": False, "skipped": "empty"}
    with ch._LOCK:
        info = ch.chat_for_pane(pane, now=now)
        if not info.get("ok"):
            return {**info, "appended": False}
        chat_id = info["chat_id"]
        path = _path(chat_id)
        try:
            if path.exists() and path.stat().st_size >= _SIZE_CAP:
                return {"ok": True, "chat_id": chat_id, "appended": False, "skipped": "size_cap"}
        except OSError:
            pass
        digest = _digest(tool, file_path, diff)
        seen = ch.dedup_bucket(chat_id, "code", lambda: _reseed_code_hashes(chat_id))
        if digest in seen:
            return {"ok": True, "chat_id": chat_id, "appended": False, "skipped": "duplicate"}
        when = now or timekeeper.now_local()
        heading = f"## {timekeeper.now_local_label(when)} - {tool or 'edit'} {file_path}".rstrip()
        body = f"\n{heading}\n\n```\n{diff}\n```\n" if diff else f"\n{heading}\n"
        _append_text(path, body)
        seen.add(digest)
        return {"ok": True, "chat_id": chat_id, "appended": True}


def sync_code_changes(pane: dict, changes, *, now=None) -> dict:
    """Append every NEW code change from ``changes`` (a list of {tool,file_path,diff}). Idempotent.
    Returns {ok, appended, chat_id?}."""
    if not _enabled():
        return {"ok": False, "appended": 0, "skipped": "disabled"}
    appended = 0
    chat_id = None
    for change in changes or []:
        r = append_code_change(pane, change, now=now)
        if r.get("chat_id"):
            chat_id = r["chat_id"]
        if r.get("appended"):
            appended += 1
    return {"ok": True, "appended": appended, "chat_id": chat_id}


def delete_for_chat(chat_id: str) -> dict:
    """Unlink THIS chat_id's code-history file (``<chat_id>.md``). Idempotent.

    The delete half of the store, called by ``chat_history.store.delete_chat`` so a deleted
    chat never orphans its code log: the three stores SHARE the chat_id, and no future pane
    can inherit it (ids are never reused), so a leftover file would be unreachable forever.

    ONE exact path, derived from the id — never a glob/wildcard over ``CODE_HISTORY_DIR``.
    Invalid ids are refused before any filesystem access. Returns ``{ok, deleted}``
    (``deleted`` False when the file was already gone — still ``ok``); never raises.
    The per-chat dedup memory is evicted by the caller (``delete_chat``'s ``dedup_evict``,
    which clears every kind's bucket for the chat at once)."""
    if not ch.ids.is_valid_id(chat_id):
        return {"ok": False, "deleted": False, "error": "invalid chat id"}
    path = _path(chat_id)
    try:
        if not path.is_file():
            return {"ok": True, "deleted": False}
        path.unlink()
    except OSError as exc:
        return {"ok": False, "deleted": False, "error": str(exc)}
    return {"ok": True, "deleted": True}
