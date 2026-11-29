"""tool_calls.store — the ONLY filesystem writer for the tool-call log.

Persists one JSONL record per tool invocation a CLI displayed:
    {"ts", "tool", "target", "status", "chat_id"}
into TOOL_CALLS_DIR/<chat_id>.jsonl.

Identity (chat_id) is SHARED with chat_history (chat_history.store.chat_for_pane), so a pane's
chat / code / tool_calls all carry the same id. Dedup is a full-history hash set (no window
eviction — repaint TUIs re-present the same calls every sweep) held in chat_history's in-memory
``_DEDUP_CACHE`` (kind ``tool``) and reseeded from THIS store's JSONL on first touch after a restart
— it is not persisted (it used to live in the pane registry, which made every append rewrite that
file). Hard size cap + atomic append. Terminal-only: this module never reads any CLI's private
storage — the per-CLI extractors hand it parsed calls.

SETTLE-REPLACE SOURCES (``_SETTLE_SOURCES`` — kimi, antigravity): a settled row (non-empty
status) whose signature matches an earlier still-running row (same tool, empty status, equal or
screen-truncated-prefix target — or an EMPTY running target, which matches on the tool alone)
REPLACES that row in place instead of appending — these TUIs re-render a call's row when the
result lands, so the two renders are one invocation, not two. Gated to those sources; every
other CLI keeps plain append-dedup semantics.

STATUS-GROWTH SOURCES (``_STATUS_GROWTH_SOURCES`` — opencode): the same idea one step later in
the call's life — a row that ALREADY settled keeps repainting as more of the command's output
arrives. A later non-empty status for the same tool and the EXACT same target rewrites the
stored row rather than appending its repaint.

OCCURRENCE ORDINALS (opt-in, DEFAULT OFF — validation nro 8, run 2026-07-26_0005 F2): the
full-history hash set cannot tell a GENUINE repeat invocation from a repaint of one — three
``echo probe`` shells the pane rendered identically are one digest, so two of the three were
dropped as duplicates (live 2026-07-26, hermes pane 7b84503383db; run 2026-07-26_0003 saw the
same with three ``skill python-curses-tui`` calls). An extractor that can count the repeats it
saw IN ONE PARSE may therefore attach ``occurrence: 2|3|…`` to the 2nd, 3rd, … identical call —
``_digest`` folds it in, so genuine repeats get their own rows while a repaint that re-presents
the same occurrences produces the same digests and is still skipped. The field is OPTIONAL and
only ``hermes_tool_call_history`` emits it: absent (and occurrence 1) hashes exactly what this
store always hashed, so every other CLI's dedup is byte-identical. It is a dedup key only — it is
never written into the JSONL record, and ``_reseed_tool_hashes`` recovers it after a restart by
counting identical rows in file order.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from common import atomic as _atomic

from chat_history import store as ch
from chat_history import timekeeper

_SIZE_CAP = 8 * 1024 * 1024     # mirror chat_history: a tool log can never run away
                                # (and it is what bounds the dedup set — no file growth, no set growth)


def _enabled() -> bool:
    from observatory import config
    return bool(getattr(config, "TOOL_CALLS_ENABLED", True))


def _dir() -> Path:
    from observatory import config
    return Path(config.TOOL_CALLS_DIR)


def _path(chat_id: str) -> Path:
    return _dir() / f"{chat_id}.jsonl"


def _append_jsonl(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")


def _digest(tool: str, target: str, status: str, occurrence: int | None = None) -> str:
    """The dedup key of one rendered call. ``occurrence`` is the OPTIONAL ordinal (see
    ``OCCURRENCE ORDINALS`` in the module docstring): absent — or 1, the first occurrence —
    hashes exactly the string this function has always hashed, so every extractor that does not
    emit the field keeps byte-identical digests."""
    base = f"{tool}\x00{target}\x00{status}"
    if occurrence and int(occurrence) > 1:
        base = f"{base}\x00#{int(occurrence)}"
    return hashlib.sha1(base.encode("utf-8", "replace")).hexdigest()


def _reseed_tool_hashes(chat_id: str) -> set:
    """Rebuild this chat's tool-call dedup set from its on-disk JSONL (empty set when there is no
    file). Runs once per chat per process — the first append after a restart — so a repaint that
    re-presents calls the file already holds is skipped instead of duplicated.

    This file IS the source of the hashed fields (``append_tool_call`` writes the same stripped
    tool/target/status it hashed), so the rebuild is exact. A malformed line is skipped.

    OCCURRENCE ORDINALS survive the restart without being persisted: rows are appended in
    occurrence order, so the k-th IDENTICAL row on disk is occurrence k and gets that digest. A
    file with no repeated row (every CLI that does not emit the ordinal) reseeds the exact same
    set as before — every row is occurrence 1, whose digest is the plain one."""
    try:
        text = _path(chat_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    seen: set = set()
    counts: dict = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        key = (str(rec.get("tool") or "").strip(),
               str(rec.get("target") or "").strip(),
               str(rec.get("status") or "").strip())
        counts[key] = counts.get(key, 0) + 1
        seen.add(_digest(*key, counts[key]))
    return seen


#: Sources whose TUI re-renders a tool row IN PLACE when the call settles (kimi: the row gains
#: its "· <result>"; antigravity: the hollow ○ becomes a filled ●; codex: the `• Ran`/`• Calling`/
#: `• Searching` row is repainted as the same row with its `└` result / `Called` / `Searched`
#: verb — validation nro 4, run 2026-07-25_0005, live pane c93fb1a82d63; qwen: the ``⊶`` running
#: glyph flips to ``✓`` on the SAME row, and its two renders cut a long Shell command at different
#: screen columns — validation nro 5, run 2026-07-25_0006, live pane 9905c8d73f39, where 12 calls
#: had landed as 18 rows). For these, a settled row (non-empty status) matching an earlier
#: still-running row REPLACES it instead of appending.
#: Codex's is the collapsible EMPTY-status class — kimi-R1/AU-F2 (a running render that ALREADY
#: carries a status) stays parked for the dedicated shared settle/feed card, untouched here.
#: opencode joined for validation nro 6 (run 2026-07-26_0001) with the operator's live evidence
#: from 2026-07-24 (`pane_logs/tool_calls/chat_20260724_204114_5b595909.jsonl`): the SAME `rm`
#: command stored TWICE because its STATUS grew between sweeps — the `ls` in the command
#: repainted `"deleted"` into `"deleted"  … 1`, and `_digest` hashes tool+target+**status**, so
#: the repaint appended a second row. That is a STATUS-GROWTH shape, not a running→settled one:
#: both rows carry a status, so `_settle_replace` (which only ever rewrites an EMPTY-status row)
#: cannot see it — see `_STATUS_GROWTH_SOURCES` below.
_SETTLE_SOURCES = {"kimi", "antigravity", "codex", "qwen", "opencode"}

#: Sources whose settled row's STATUS text keeps changing across sweeps (a repaint appends the
#: command's later output to the same rendered row). For these, a later non-empty status for the
#: SAME (tool, target) REPLACES the stored row instead of appending a second one.
#: opencode only: its `$ <cmd>` header is rendered in full (never screen-truncated the way kimi's
#: running render is), so the match is keyed on an EXACT equal target — two genuinely different
#: commands that merely share a prefix (`rm a` vs `rm ab`) stay two rows.
_STATUS_GROWTH_SOURCES = {"opencode"}

#: Tools whose status is the mutable field for the sources above. A shell command's status is its
#: OUTPUT, which arrives progressively; a Write/Edit/Read row's status is not that kind of field.
_STATUS_GROWTH_TOOLS = {"Bash"}


def _grows_status(pane: dict, source: str | None = None) -> bool:
    if source is not None:
        return str(source).lower() in _STATUS_GROWTH_SOURCES
    return str((pane or {}).get("runtime") or (pane or {}).get("agent_kind") or "").lower() \
        in _STATUS_GROWTH_SOURCES


def _settles_in_place(pane: dict, source: str | None = None) -> bool:
    # ``source`` is the loop's authoritative agent kind (same as chat_history.sync_messages gets);
    # the pane dict's runtime/agent_kind is only a fallback — a registry entry can carry an empty
    # runtime, which would silently disable the settle-replace (observed live 2026-07-22).
    if source is not None:
        return str(source).lower() in _SETTLE_SOURCES
    return str((pane or {}).get("runtime") or (pane or {}).get("agent_kind") or "").lower() \
        in _SETTLE_SOURCES


def _targets_match(old_target: str, target: str, *, exact: bool = False) -> bool:
    """The reverse guard's target rule — the same SHAPE as ``_settle_replace``'s inline rule
    (kept separate on purpose: _settle_replace is byte-frozen kimi/antigravity behaviour).
    Equal, or either a prefix of the other (a running render is screen-truncated), or the
    relaxed mid-paint match — and an EMPTY candidate target matches on the tool name alone
    (the running render can hide the args entirely; the stale-running leak's degraded
    WebSearch row, run 2026-07-25_0005).

    ``exact`` (the status-growth sources) demands EQUAL non-empty targets: opencode renders its
    `$ <cmd>` header in full, so a prefix relation there means two DIFFERENT commands."""
    if exact:
        return bool(old_target) and old_target == target
    if not target:
        return True
    if not old_target:
        return False
    if old_target == target or target.startswith(old_target) or old_target.startswith(target):
        return True
    lcp = len(os.path.commonprefix([old_target, target]))
    return lcp >= max(8, len(old_target) - 2)


def _has_settled_row(path: Path, tool: str, target: str, *, exact: bool = False) -> bool:
    """True when the store already holds a SETTLED row (non-empty status) for this call —
    the reverse guard's read (run 2026-07-25_0005 rework #1): a stale RUNNING re-presentation
    arriving after the call settled. Same target rule as ``_settle_replace`` so the two
    directions judge one invocation identically. Never raises: any doubt means no guard."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if str(rec.get("tool") or "").strip() != tool:
            continue
        if not str(rec.get("status") or "").strip():
            continue                     # still running — not the settled row this looks for
        if _targets_match(str(rec.get("target") or "").strip(), target, exact=exact):
            return True
    return False


def _status_growth_replace(path: Path, tool: str, target: str, status: str, chat_id: str,
                           when_iso: str) -> dict | None:
    """Status-growth sources only (opencode): a row that ALREADY settled gains more status text
    on a later sweep — the shell command's output finished painting, or the repaint appended the
    next line of it to the same rendered row. Same tool, EXACTLY the same command: one
    invocation, so the LATEST such row is rewritten with the newer status instead of a second row
    being appended (live evidence in ``_STATUS_GROWTH_SOURCES``' comment: one `rm …` stored twice
    because `"deleted"` repainted into `"deleted" … 1`).

    Exact-target on purpose — `rm a.txt` and `rm b.txt` are two calls and stay two rows. Returns
    the replaced record, or None when there is nothing to replace."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if str(rec.get("tool") or "").strip() != tool:
            continue
        if str(rec.get("target") or "").strip() != target or not target:
            continue
        lines[i] = json.dumps({"ts": rec.get("ts") or when_iso, "tool": tool, "target": target,
                               "status": status, "chat_id": chat_id},
                              ensure_ascii=False, sort_keys=True)
        tmp = path.with_name(path.name + ".tmp")
        try:
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            _atomic.replace(tmp, path)
        except OSError:
            return None
        return rec
    return None


def _settle_replace(path: Path, tool: str, target: str, status: str, chat_id: str,
                    when_iso: str, *, exact: bool = False) -> dict | None:
    """Settle-replace sources only (kimi, antigravity): a call's RUNNING render (``Using Write`` / ``Running a command`` — stored with an
    empty status) is re-rendered by kimi in place once the result lands, and the running ``$ cmd``
    line is TRUNCATED at the screen edge while the settled render shows the full command (observed
    live 2026-07-22: running ``printf 'q`` -> settled ``printf 'q' | timeout 15 script …``). The
    within-sweep fold in kimi_tool_call_history can't see across sweeps, so the settled row would
    be appended as a second record. Instead replace the LATEST empty-status row of the same tool
    whose target equals the incoming target or is a non-empty PREFIX of it — the call keeps its
    chronological position and gains its result. A row that already settled (non-empty status) is
    never replaced: two genuinely distinct calls sharing a prefix stay distinct. Returns the
    replaced record, or None when no running row matches."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if str(rec.get("tool") or "").strip() != tool:
            continue
        old_target = str(rec.get("target") or "").strip()
        if str(rec.get("status") or "").strip():
            continue                     # already settled — a different call, keep looking
        # A running ``$ cmd`` fragment is screen-truncated (prefix match) OR carries a mid-paint
        # trailing artifact — observed live: running ``python3 - <<'EOF"`` vs settled
        # ``python3 - <<'EOF'`` (2026-07-22). The relaxed rule allows up to two wrong trailing
        # chars on an 8+ char common prefix. An EMPTY running target (antigravity's running
        # render can hide the args entirely — ○ ListPermissions() → ● ListPermissions(<result>))
        # matches on the tool name alone: it is the only running row of that tool it can be.
        lcp = len(os.path.commonprefix([old_target, target])) if old_target else 0
        matched = (bool(old_target) and old_target == target) if exact else (
            not old_target or old_target == target or target.startswith(old_target)
            or lcp >= max(8, len(old_target) - 2))
        if matched:
            lines[i] = json.dumps({"ts": when_iso, "tool": tool, "target": target,
                                   "status": status, "chat_id": chat_id},
                                  ensure_ascii=False, sort_keys=True)
            tmp = path.with_name(path.name + ".tmp")
            try:
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                _atomic.replace(tmp, path)
            except OSError:
                return None
            return rec
    return None


def append_tool_call(pane: dict, call: dict, *, now=None, source: str | None = None) -> dict:
    """Append ONE tool call, deduped. ``call`` = {tool, target?, status?, occurrence?}.
    ``source`` = the loop's agent kind; the settle-replace sources (kimi, antigravity, codex)
    enable the running→settled replace AND the reverse guard (a stale running re-presentation
    after settle never appends). ``occurrence`` is the OPTIONAL ordinal an extractor may attach to
    the 2nd, 3rd, … identical call it saw in ONE parse (see the module docstring); it is a dedup
    key only and is never written to the record. Returns {ok, appended, chat_id?, skipped?}."""
    if not _enabled():
        return {"ok": False, "appended": False, "skipped": "disabled"}
    tool = str((call or {}).get("tool") or "").strip()
    if not tool:
        return {"ok": False, "appended": False, "skipped": "empty"}
    target = str((call or {}).get("target") or "").strip()
    status = str((call or {}).get("status") or "").strip()
    try:
        raw_occ = (call or {}).get("occurrence")
        occurrence = int(raw_occ) if raw_occ is not None else None
    except (TypeError, ValueError):
        occurrence = None            # a malformed ordinal is simply no ordinal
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
        digest = _digest(tool, target, status, occurrence)
        seen = ch.dedup_bucket(chat_id, "tool", lambda: _reseed_tool_hashes(chat_id))
        if digest in seen:
            return {"ok": True, "chat_id": chat_id, "appended": False, "skipped": "duplicate"}
        when = now or timekeeper.now_local()
        when_iso = timekeeper.now_local_iso(when)
        if not status and _settles_in_place(pane, source):
            # The reverse of the settle-replace (run 2026-07-25_0005 rework #1, live): a stale
            # RUNNING re-presentation arriving AFTER the call already settled — a sweep
            # re-parsing a mid-repaint frame re-appended four running rows beside their settled
            # rows 13 min after the protocol. The call already has its record: never append.
            # A genuinely NEW invocation's settled render still lands (its running row skips,
            # then the settled row appends — one row per invocation either way).
            if _has_settled_row(path, tool, target, exact=_grows_status(pane, source)):
                return {"ok": True, "chat_id": chat_id, "appended": False,
                        "skipped": "settled-already"}
        if status and _settles_in_place(pane, source):
            exact = _grows_status(pane, source)
            replaced = _settle_replace(path, tool, target, status, chat_id, when_iso, exact=exact)
            if replaced is None and exact and tool in _STATUS_GROWTH_TOOLS:
                # No RUNNING row to settle — but this source repaints a SETTLED row's status as
                # the command's output finishes arriving. Same tool + same command = the same
                # invocation, so grow the stored row instead of appending its repaint.
                replaced = _status_growth_replace(path, tool, target, status, chat_id, when_iso)
            if replaced is not None:
                # keep BOTH digests: the settled row's (blocks its repaint repeats) and the old
                # running row's (a stale running re-present after a restart must not re-append).
                seen.add(_digest(str(replaced.get("tool") or "").strip(),
                                 str(replaced.get("target") or "").strip(),
                                 str(replaced.get("status") or "").strip()))
                seen.add(digest)
                return {"ok": True, "chat_id": chat_id, "appended": True, "settled": True}
        _append_jsonl(path, {"ts": when_iso, "tool": tool,
                             "target": target, "status": status, "chat_id": chat_id})
        seen.add(digest)
        return {"ok": True, "chat_id": chat_id, "appended": True}


def sync_tool_calls(pane: dict, calls, *, now=None, source: str | None = None) -> dict:
    """Append every NEW tool call from ``calls`` (a list of {tool,target?,status?}). Idempotent —
    re-syncing the same screen appends nothing. ``source`` = the loop's agent kind (kimi gates the
    running→settled replace). Returns {ok, appended, chat_id?}."""
    if not _enabled():
        return {"ok": False, "appended": 0, "skipped": "disabled"}
    appended = 0
    chat_id = None
    for call in calls or []:
        r = append_tool_call(pane, call, now=now, source=source)
        if r.get("chat_id"):
            chat_id = r["chat_id"]
        if r.get("appended"):
            appended += 1
    return {"ok": True, "appended": appended, "chat_id": chat_id}


def delete_for_chat(chat_id: str) -> dict:
    """Unlink THIS chat_id's tool-calls file (``<chat_id>.jsonl``). Idempotent.

    The delete half of the store, called by ``chat_history.store.delete_chat`` so a deleted
    chat never orphans its tool log: the three stores SHARE the chat_id, and no future pane
    can inherit it (ids are never reused), so a leftover file would be unreachable forever.

    ONE exact path, derived from the id — never a glob/wildcard over ``TOOL_CALLS_DIR``.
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
