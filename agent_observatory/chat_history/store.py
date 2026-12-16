"""chat_history/store.py — the ONLY filesystem writer for clean chat history.

Persists one human-readable Markdown transcript per live chat under ``CHAT_HISTORY_DIR``::

    pane_logs/chat_history/
      id_registry.json     every minted chat id            (ids.py owns this)
      pane_registry.json   live-pane identity -> chat id    (this module)
      <chat_id>.md         frontmatter + timestamped user/assistant sections

This is SEPARATE from the raw pane recorder (which records terminal CAPTURE deltas) and
from the Hermes-only parsed JSON cache. It lives OUTSIDE ``observatory/`` (a sibling, like
``recorder/`` and ``operator_settings/``) so the app.py read-only AST self-check stays
scoped to passive observer code — every filesystem mutation is confined HERE.

Identity (the load-bearing bit): a live pane is keyed by the STRONGEST identity available,
``pane_id + pid + process_start_time``, falling back to ``pane_id + created_at`` and finally
bare ``pane_id``. ptyd ids are UUIDs that never repeat, and pid+start pins the exact process,
so: the same pane across an Observatory restart maps back to the SAME chat id, a brand-new
terminal gets a NEW id, and a recycled address can't inherit a prior chat. Chat ids
themselves are never reused (ids.py registry).

The pane registry holds ONLY the durable identity map (pane identity -> chat id + timestamps).
The heavy per-chat DEDUP state is a derived cache that lives in memory (``_DEDUP_CACHE``) and
reseeds itself from the on-disk chat/code/tool files after a restart — it is never persisted.
That split is what keeps the registry KB-sized and takes registry writes off the append path
(it used to be re-read AND re-written per message; it reached 6.3 MB / 252 entries and pegged a
core writing ~27 MB/s).

Per-CLI divergence lives in ``cli/`` store modules: ``append_assistant_message`` normalises and
runs the shared gates (chat resolve, size cap, exact-hash, fragment) identically for every
source, then delegates the append/replace DECISION to ``STORES.get(source, DEFAULT)`` — one
module per divergent CLI (``cli/kimi_store.py``; a full-reparse source replaces a grown turn in
place), the DEFAULT (``cli/claude_store.py``) being the append-only behaviour every CLI had
before the split. A module receives the shared mechanism as the ``CTX`` handle and calls back
up into it — never opening a file itself — so a fix for one CLI cannot leak into another CLI's
write path, and there is exactly one ``if``-free dispatch line, no per-source forks here.

Every path is resolved and asserted under ``CHAT_HISTORY_DIR``. Message append is plain
append-only ``open("a")``; the registry + file headers are atomic (tempfile + ``os.replace``).
A module ``RLock`` serialises the registry read-modify-write. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections import Counter
from datetime import datetime, timedelta

from common.atomic import atomic_write_json

from . import chain, ids, ingress, timekeeper, vendor_codex
from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)
from .cli import (antigravity_store, claude_store, claude_store_grow, codex_store, grok_store,
                  hermes_store, kimi_store, opencode_store, qwen_store)

log = logging.getLogger(__name__)

_LOCK = threading.RLock()

# A frontmatter scalar is emitted raw only if it is "plain" — otherwise it is JSON-quoted
# (a valid YAML flow scalar), so an odd command/cwd can never break the frontmatter block.
_PLAIN_SCALAR_RE = re.compile(r"^[\w.@/+: -]*$")

# Hard per-chat file-size cap. A failing dedup (see append_assistant_message) once let a single
# chat grow to 555 MB, which then OOM'd the reader (list_chats read whole files). Refuse to append
# past this so a chat file can never run away again. 8 MB is far larger than any real conversation.
_APPEND_SIZE_CAP = 8 * 1024 * 1024
# ROLLOVER (item 10). The cap above is no longer a dead end: a chat that reaches it ROLLS to a
# fresh segment (`_roll_chat`) and the in-flight turn lands there. What the cap still is, exactly,
# is the roll TRIGGER — no segment ever exceeds it by more than one turn.
#
# How much of the PREVIOUS segment the new one inherits as dedup memory. Ring-sized on purpose
# (design A2): the boundary's only duplication risk is the sweep re-offering turns the old segment
# already holds, and the sweep can only offer what is still in ptyd's ring — a 2 MiB FIFO that
# evicts oldest-first (pty_terminal/ptyd/session.py DEFAULT_RING_BYTES). A turn older than the ring
# cannot be re-offered, so carrying more memory buys nothing and re-introduces the unbounded
# per-chat dedup set the file cap exists to bound.
#
# THIS IS A COUNT OF **PANE** BYTES, NOT OF STORED MARKDOWN, AND THE DIFFERENCE WAS A REAL DEFECT
# THIS CONSTANT SHIPPED WITH ONCE. The first cut cut the carry out of the .md by a raw byte tail,
# which silently compares two different serializations: on disk every turn also carries a
# ``## <timestamp> - <role>`` heading and two blank lines (~54 bytes), while in the marker stream
# the sweep re-offers it, it carries only ``● assistant\n`` (~13). For a dense short-turn
# transcript that is nearly a 4x inflation, so a 2 MiB MARKDOWN tail covers far less than a 2 MiB
# PANE tail — and the turns in the gap are exactly the ones the pane can still re-offer while the
# new segment no longer remembers them. Measured on a valid 8,388,921-byte transcript of 137,519
# seven-byte replies: reply ``m018eb1`` sat 815,442 bytes from the end in the pane representation
# (well inside the ring) but 2,162,694 bytes from the end in the stored Markdown (outside the
# window). Its hash was in the pre-roll seed and NOT in the post-roll one, and re-offering it
# appended a second copy — the duplicate this carry exists to prevent.
#
# So the window is spent in the domain that justifies it: ``_pane_bytes`` prices each turn as the
# sweep would re-offer it, and ``_tail_turns_by_pane_bytes`` reads a GROWING markdown tail until
# that price is paid.
#
# THE COUPLING IS REAL AND IS PINNED BY A TEST, NOT BY THIS COMMENT: if the ring grows, this must
# grow with it. tests/test_chat_rollover.py asserts the equality AND — because equal numbers in
# two different serializations prove nothing, which is how the defect above got certified — the
# COVERAGE it is supposed to buy. It is NOT imported at runtime: the observatory process does not
# carry pty_terminal on its path, and a store that could not seed its dedup because a sibling
# package is missing would be a far worse failure than a stale constant.
_ROLL_CARRY_BYTES = 2 * 1024 * 1024
# list_chats/_meta only needs frontmatter (top) + preview (first user turn, near top). NEVER read a
# whole file just for metadata — a multi-hundred-MB file would blow up RAM. Read at most this much.
_META_READ_CAP = 512 * 1024
# Per-chat assistant dedup state. The hash set is the FULL exact-dedup memory (bounded only by the
# file cap above, ~tens of thousands of small messages worst case); the recent ring backs the
# substring/fragment check for partial repaints. Both far exceed any real conversation length, so an
# exactly-repeated assistant turn is ALWAYS recognized — no window-eviction re-appends (qwen dups).
_HASH_SET_CAP = 50000
_RECENT_CAP = 200

# Registry hygiene. A pane's entry is rewritten at most once per debounce window (a mere last_used
# bump is not worth an fsync), and an entry untouched for the stale window is dropped on the next
# save — together these keep pane_registry.json small and its write rate ~flat regardless of uptime.
_LAST_USED_DEBOUNCE = timedelta(minutes=10)
# The ONLY keys a registry entry may carry. Anything else (the old assistant_hashes /
# assistant_recent / code_hashes / tool_hashes dedup blobs) is derived state and is dropped on save.
_ENTRY_KEYS = ("chat_id", "pane_id", "identity", "runtime", "first_seen", "last_used")

# How long a pane's entry survives without use. This is NOT a free knob: an entry is the ONLY
# session_id -> chat_id link the Closed Sessions viewer has (closed_session_history._chat_ids_for_
# session), and a pane RECORDING is kept for config.RECORDER_RETAIN_DAYS. Prune sooner than that and
# a session still LISTED on /closed resolves to no transcript — while its chat .md (never pruned)
# sits on disk. So the index must OUTLIVE the recordings that reference it; the window is DERIVED
# from the recorder's retention (read per call, so it follows the operator's config) plus a day of
# grace, and can never drift from it. The prune is hygiene, not the load-bearing fix — a thin entry
# is ~345 B, so even a pathological 252 of them is ~87 KB. What killed the file was the dedup blobs,
# and the _ENTRY_KEYS whitelist above is what kills those.
_STALE_FLOOR_DAYS = 7      # never prune more eagerly than this, whatever the recorder is set to
_STALE_GRACE_DAYS = 1      # outlive the recordings rather than race the recorder's own sweep


def _entry_stale_after() -> timedelta:
    from observatory import config
    try:
        days = int(getattr(config, "RECORDER_RETAIN_DAYS", 14) or 0)
    except (TypeError, ValueError):
        days = 14
    return timedelta(days=max(days, _STALE_FLOOR_DAYS) + _STALE_GRACE_DAYS)


# --- per-chat dedup cache (DERIVED state — never persisted) -------------------
#
# chat_id -> {"assistant": {"hashes": set, "recent": list}, "code": set, "tool": set}
#
# This used to live in pane_registry.json, which meant every append re-READ and re-WROTE the whole
# registry (json.dump of a growing file, per message). It is a pure CACHE: every bucket is fully
# rebuildable from the durable files (the chat .md, the code .md, the tool JSONL), so it is seeded
# lazily on first touch — which is also what makes it correct across a process restart.
#
# INVARIANT: every writer of these files runs in the ONE observatory process, on the single
# chat-write pool thread (app.py's `_CHAT_WRITE_POOL`, max_workers=1) with `_LOCK` held. An
# in-memory dedup memory is only sound while that holds — do NOT add another thread/process that
# appends chats, or a second writer would dedup against its own private cache and duplicate turns.
_DEDUP_CACHE: dict = {}


def dedup_bucket(chat_id: str, kind: str, reseed):
    """The mutable dedup bucket for ``chat_id`` + ``kind`` (``assistant`` / ``code`` / ``tool``).

    Seeds it by calling ``reseed()`` (no args) on first touch — i.e. once per chat per process, so
    after a restart the very first append rebuilds the memory from the file it would otherwise
    duplicate into. Callers already hold ``_LOCK``; this must NOT re-acquire it.

    The ``assistant`` bucket is ``{"hashes": set, "recent": list}``; ``code``/``tool`` are sets.
    """
    per_chat = _DEDUP_CACHE.setdefault(chat_id, {})
    bucket = per_chat.get(kind)
    if bucket is None:
        bucket = reseed()
        per_chat[kind] = bucket
    return bucket


def dedup_evict(chat_id: str) -> None:
    """Drop a chat's whole dedup cache entry (its file is gone / being replaced)."""
    _DEDUP_CACHE.pop(chat_id, None)


def _pane_bytes(turn: dict) -> int:
    """What ONE stored turn costs in the representation the sweep RE-OFFERS it in.

    The carry window is a claim about what the pane can still show (``_ROLL_CARRY_BYTES``), so the
    turns it buys have to be priced in the pane's units — a marker line plus the body, exactly the
    shape ``_extract_blocks`` consumes. Pricing them in stored-Markdown bytes instead compares two
    serializations that differ by ~54 bytes of heading and blank lines per turn, which on a dense
    short-turn transcript is close to a 4x inflation and silently shrinks the window to a quarter
    of the ring it is supposed to mirror.

    WHICH WAY THIS MODEL ERRS, SAID OUT LOUD, because it is not the ring either. The ring holds RAW
    terminal bytes — ANSI, box chrome, prompts, repaints — and the marker stream is what the
    parsers distil OUT of that, so it is strictly smaller. A budget spent in distilled bytes
    therefore buys MORE conversation than the same number of ring bytes can hold, i.e. the window
    is generous. That is the safe direction on purpose: under-pricing carries a few extra hashes,
    while over-pricing forgets a turn the pane can still show, which is a duplicate.
    """
    marker = _MARK_ASST if turn.get("role") == "assistant" else _MARK_USER
    return len(marker.encode("utf-8")) + 1 + len((turn.get("text") or "").encode("utf-8")) + 2


def _tail_turns_by_pane_bytes(path, budget: int) -> tuple:
    """``(turns, spent)`` — the NEWEST turns in ``path`` worth up to ``budget`` PANE bytes.

    The read is a GROWING markdown tail rather than one sized guess, for the same reason the
    pricing exists at all: the ratio between the two serializations depends on the transcript's
    shape, so no single markdown window can be claimed to cover a given pane window. Start at one
    window's worth of markdown and double until the pane budget is paid or the whole file has been
    read — the common case (ordinary prose turns, where markdown costs only a little more than
    pane) is a single read, and the pathological case is bounded by the file, which the append cap
    already bounds.

    A turn STRADDLING the edge is INCLUDED: part of it is still in the ring, so the pane can still
    offer it, and forgetting it is the direction that duplicates. Remembering one turn too many
    costs one hash. Never raises — an unreadable segment yields nothing and the caller degrades.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return [], 0
    window = min(size, max(budget, 4096))
    while True:
        try:
            with open(path, "rb") as fh:
                if size > window:
                    fh.seek(size - window)       # the TAIL — the only part still re-offerable
                raw = fh.read().decode("utf-8", "replace")
        except OSError:
            return [], 0
        # A tail cut lands mid-turn, and `_split_turns` already handles that exactly right: it
        # ignores every line before the FIRST heading, so the truncated turn is dropped rather
        # than mis-split into a fragment that would then read as a distinct (shorter) turn.
        turns = _split_turns(raw)
        picked: list = []
        spent = 0
        for t in reversed(turns):
            picked.append(t)
            spent += _pane_bytes(t)
            if spent >= budget:
                break
        picked.reverse()
        if spent >= budget or window >= size:
            return picked, spent
        window = min(size, window * 2)


def _chain_turns(chat_id: str) -> tuple:
    """``(carried, own)`` turn lists for ``chat_id``: what the PREVIOUS segments still lend it,
    and what its own file holds. ``carried`` is ``[]`` for every chat that has never rolled —
    which is every chat until one reaches the cap — so this costs unrolled chats nothing.

    The three seed functions below all read the same pair. Seeded from its OWN file alone, a fresh
    segment cannot see the turns the sweep is about to re-offer it (they are in the segment it
    rolled out of), and the boundary becomes a block of re-appended duplicates: the exact
    post-restart duplication class the lazy reseed was built to kill.

    Bounded by ``_ROLL_CARRY_BYTES`` of PANE bytes across the WHOLE chain, walked
    newest-ancestor-first, so a conversation that has rolled ten times still seeds from one ring's
    worth. Never raises, and stops at the first missing/unreadable/looping link (design R9: a
    chain with a deleted segment degrades to the pre-rollover behaviour, never to an exception).
    """
    try:
        rec = read_chat(chat_id)
    except Exception:                                                # noqa: BLE001
        rec = None
    own = (rec or {}).get("turns_detail") or []
    prev = (rec or {}).get("rolled_from") or ""
    carried: list = []
    budget = _ROLL_CARRY_BYTES
    seen = {chat_id}
    while prev and budget > 0 and prev not in seen and ids.is_valid_id(prev):
        seen.add(prev)
        path = _find_chat_file(prev)
        if path is None:
            break                                    # a deleted ancestor ends the walk
        got, spent = _tail_turns_by_pane_bytes(path, budget)
        carried = got + carried
        budget -= spent
        prev = _frontmatter_head(prev).get("rolled_from") or ""
    return carried, own


def _seed_assistant(chat_id: str) -> dict:
    """The assistant bucket rebuilt from the chat's on-disk .md (empty when there is no file).

    ``last_pos`` is the kimi turn-position anchor (see ``cli/kimi_store.write_turn``): the number
    of user turns preceding the file's LAST assistant section, so a post-restart sweep can still
    tell "the same turn, further along" apart from "a new turn".

    ACROSS A ROLL, THE THREE FIELDS ANSWER TWO DIFFERENT QUESTIONS AND THE SPLIT IS THE WHOLE
    CORRECTNESS. ``hashes``/``recent`` ask "have I stored this text", which is about the
    CONVERSATION, so they span the chain. ``last_pos`` is a POSITION, and positions are chain-
    relative on the write side too: ``sync_messages`` derives ``turn_pos`` from ``stored_users``,
    which is ``_seed_users`` — carried. So the anchor is counted from the chain's user turns as
    well, or a restart would rebuild it segment-relative, hand a position-anchoring store module a
    number smaller than the one the sweep computes, and turn every replace-on-grow at the boundary
    into an append: a streamed reply stored as its own growing prefixes.

    WHAT STAYS -1 IS A SEGMENT WITH NO ASSISTANT SECTION YET, which is precisely the state right
    after a roll. There is nothing in this file to replace, so the boundary's first offer must
    APPEND — which is exactly what the boundary needs: the reply the cap refused lands in the new
    segment as its own section. After that first append the anchor proceeds normally.
    """
    carried, own = _chain_turns(chat_id)
    hashes, recent = _dedup_state_from_turns(carried + own)
    last_pos = -1
    users = sum(1 for t in carried if t.get("role") == "user")
    for t in own:
        role = t.get("role")
        if role == "user":
            users += 1
        elif role == "assistant":
            last_pos = users
    return {"hashes": set(hashes), "recent": list(recent), "last_pos": last_pos}


def _seed_ledger_keys(chat_id: str) -> set:
    """The ``source#seq`` markers this chat ALREADY holds, rebuilt from the durable .md.

    Ledger identity has to survive a restart, because that is exactly when it gets tested: a
    consumer whose checkpoint is lost or stale re-reads the ledger from an earlier seq, and every
    turn it replays is one ptyd already numbered. Comparing text could not tell that replay from a
    genuine identical repeat — the sequence number can, and it is on disk in the heading.

    Carried across a roll for the same reason (design 3.3): a replay that arrives after the
    boundary must still be recognised as the turn the PREVIOUS segment already holds. The carry is
    ring-bounded, so a consumer that loses its checkpoint entirely and replays from seq 0 can
    re-append a pre-window turn into the new segment — a visible duplicate on a path that is
    already degraded, and the recoverable direction this module prefers over a deletion.
    """
    carried, own = _chain_turns(chat_id)
    out: set = set()
    for t in carried + own:
        if t.get("role") == "user" and t.get("input_seq") is not None:
            out.add(f"{t.get('source') or ''}#{t['input_seq']}")
    return out


def _seed_users(chat_id: str) -> list:
    """The USER bucket rebuilt from the chat's on-disk .md: its user turns, IN ORDER, tail-capped.

    This is the ``V`` of the ordinal identity rule (see ``_user_overlap``). Seeding it from the
    durable file is what makes the rule survive a restart — the sweep re-anchors against the turns
    the chat already holds instead of re-appending them. It carries across a roll (design 3.3):
    without it the sweep's user-lane anchor loses every on-screen user turn at the boundary and
    re-appends the lot into the new segment.
    """
    carried, own = _chain_turns(chat_id)
    out: list = []
    for t in carried + own:
        if t.get("role") != "user":
            continue
        body = (t.get("text") or "").strip()
        if not body:
            continue
        # Collapse a completed PARTIAL onto the position it completes, exactly as
        # `conversation_markers` does at display time: a half-rendered capture leaves the partial
        # and its completion as two adjacent sections describing ONE turn. Folding them here is
        # what keeps the seeded V positionally identical to the in-memory one, so a restart
        # re-anchors on the same positions instead of shifting by one per repaint.
        if out and body != out[-1] and body.startswith(out[-1]):
            out[-1] = body
            continue
        out.append(body)
    return out[-_USER_TRAIL_CAP:]


# --- enable + path helpers (every path asserted under CHAT_HISTORY_DIR) -------

def _enabled() -> bool:
    from observatory import config
    return bool(getattr(config, "CHAT_HISTORY_ENABLED", True))


def _root():
    from observatory import config
    from pathlib import Path
    return Path(config.CHAT_HISTORY_DIR)


def _safe(*parts):
    """A path under CHAT_HISTORY_DIR, asserted contained (no ``..``/absolute escape)."""
    base = _root().resolve()
    p = base.joinpath(*[str(x) for x in parts]).resolve()
    p.relative_to(base)   # raises ValueError if it escapes the root
    return p


def _pane_registry_path():
    return _safe("pane_registry.json")


def _chat_path(chat_id: str):
    """The CANONICAL (un-prefixed) path ``<chat_id>.md`` — used for a brand-new chat and as the
    target when a name is cleared. An EXISTING file may carry a name prefix (``<slug>_<chat_id>.md``);
    use ``_find_chat_file`` / ``_resolve_path`` to locate it."""
    if not ids.is_valid_id(chat_id):
        raise ValueError(f"invalid chat id: {chat_id!r}")
    return _safe(f"{chat_id}.md")


def _slug(name: str) -> str:
    """A filesystem-safe filename prefix derived from a display name. Lowercase, non-alphanumerics
    → ``_``, collapsed + trimmed, capped. ``""`` when the name has no usable chars (→ canonical
    filename). This is a COSMETIC mirror of the exact frontmatter ``name`` — the file browser shows
    ``kalmari_chat_…``; the panel still displays the exact (case/space/unicode) name."""
    s = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")
    return s[:40]


def _find_chat_file(chat_id: str):
    """Locate a chat's on-disk file by its IMMUTABLE ``chat_<id>`` suffix, tolerating any name
    prefix (``<slug>_<chat_id>.md``). This is what lets a rename change only the file's PREFIX
    without breaking logging/read/delete — everything resolves by the suffix, never the whole name.
    Returns the ``Path`` (preferring a prefixed/named file over the bare canonical one if both
    somehow exist) or ``None`` when no file exists yet. Never raises."""
    if not ids.is_valid_id(chat_id):
        return None
    try:
        matches = [p for p in _root().glob(f"*{chat_id}.md") if p.is_file()]
    except Exception:
        return None
    if not matches:
        return None
    canon = f"{chat_id}.md"
    prefixed = [p for p in matches if p.name != canon]
    if prefixed:
        return sorted(prefixed, key=lambda p: p.name)[0]   # the renamed file wins; deterministic
    return matches[0]


def _resolve_path(chat_id: str):
    """The file to READ/APPEND/WRITE for ``chat_id``: the existing (possibly name-prefixed) file if
    one is on disk, else the canonical ``<chat_id>.md`` (first write of a new chat)."""
    found = _find_chat_file(chat_id)
    return found if found is not None else _chat_path(chat_id)


def _ensure_dir() -> None:
    _root().mkdir(parents=True, exist_ok=True)


# --- atomic / append primitives ----------------------------------------------

def _atomic_write_text(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path, data: dict) -> None:
    """Atomically write `data` as JSON — facade over :func:`common.atomic.atomic_write_json`.

    Kept as a module-local name (same signature, byte-identical output) so existing call
    sites and tests that reference ``store._atomic_write_json`` keep resolving after the dup
    was unified into the shared primitive.
    """
    atomic_write_json(path, data)


# --- pane registry -----------------------------------------------------------

def _load_pane_registry() -> dict:
    try:
        raw = json.loads(_pane_registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"panes": {}}
    if not isinstance(raw, dict):
        return {"panes": {}}
    if not isinstance(raw.get("panes"), dict):
        raw["panes"] = {}
    return raw


def _parse_iso(value):
    """An ISO-8601 stamp (as ``timekeeper.now_local_iso`` writes it) -> ``datetime``; ``None`` if it
    is missing/unparseable. Never raises — a weird stamp must not cost an entry."""
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _is_thin(reg: dict) -> bool:
    """True when every entry already carries ONLY the whitelist keys — i.e. the file needs no
    migration. Lets ``chat_for_pane`` force one save to shed a fat legacy registry immediately
    instead of waiting out the last_used debounce (the fat file is re-read on every message)."""
    for entry in (reg.get("panes") or {}).values():
        if not isinstance(entry, dict) or any(k not in _ENTRY_KEYS for k in entry):
            return False
    return True


def _thin_and_prune(reg: dict, *, now=None) -> dict:
    """The registry as it should hit disk: every entry rebuilt to the ``_ENTRY_KEYS`` whitelist, and
    every entry unused for longer than ``_entry_stale_after()`` before ``now`` dropped.

    Thinning is the one-way migration off the old fat format — the dropped dedup blobs are DERIVED
    (``_DEDUP_CACHE`` reseeds them from the files), so nothing durable is lost.

    Staleness is ABSOLUTE (against ``now``, defaulting to the wall clock), so a registry whose entries
    are ALL old prunes down to nothing — the bound holds no matter how long the obs was idle. ``now``
    is threaded from the writing caller (``chat_for_pane``'s ``when``) rather than read here, so the
    entry a caller is CURRENTLY writing is measured on that caller's own clock and can never be pruned
    by the save that persists it. The WINDOW outlives the pane recordings that reference the entry
    (see ``_entry_stale_after``), so pruning can never orphan the Closed Sessions viewer.

    Pruning is safe at worst: identity is ``pane|pid|start``, so a dead pid can never re-match, and a
    live pane that lost its entry RECOVERS its chat (ids.find_by_identity) and reseeds dedup from the
    .md — one reseed, never a duplicate line. An unparseable stamp is always KEPT."""
    ref = now or timekeeper.now_local()
    stale_after = _entry_stale_after()
    out_panes = {}
    for key, entry in (reg.get("panes") or {}).items():
        if not isinstance(entry, dict):
            continue
        last = _parse_iso(entry.get("last_used"))
        if last is not None:
            try:
                if ref - last > stale_after:
                    continue                       # stale pane session — drop it
            except TypeError:
                pass                               # mixed aware/naive -> keep (never lose an entry)
        out_panes[key] = {k: entry[k] for k in _ENTRY_KEYS if k in entry}
    return {**reg, "panes": out_panes}


def _save_pane_registry(reg: dict, *, now=None) -> None:
    _atomic_write_json(_pane_registry_path(), _thin_and_prune(reg, now=now))


# --- pane identity + display helpers -----------------------------------------

def _pane_id_of(pane: dict) -> str:
    return str(pane.get("pane_id") or pane.get("addr") or pane.get("id") or "").strip()


def _runtime_of(pane: dict) -> str:
    rt = pane.get("runtime") or pane.get("agent_kind")
    if rt:
        return str(rt).strip()
    cmd = pane.get("command") or pane.get("label") or ""
    return os.path.basename(str(cmd).split()[0]) if cmd else ""


def _command_of(pane: dict) -> str:
    cmd = pane.get("command") or pane.get("label") or _runtime_of(pane) or ""
    return str(cmd).strip()


def _identity_key(pane: dict) -> str:
    """The strongest stable identity for a live pane session.

    ``pane_id|pid:<pid>|start:<start>`` when pid + a start time are known; else
    ``pane_id|start:<created_at>``; else bare ``pane_id``. Returns "" with no pane id (the
    caller refuses to log without one).
    """
    pane_id = _pane_id_of(pane)
    if not pane_id:
        return ""
    pid = pane.get("pid")
    start = pane.get("process_start_time")
    if start is None:
        start = pane.get("created_at")
    has_pid = pid not in (None, "")
    has_start = start not in (None, "")
    if has_pid and has_start:
        return f"{pane_id}|pid:{pid}|start:{start}"
    if has_start:
        return f"{pane_id}|start:{start}"
    return pane_id


def _yaml_scalar(value) -> str:
    s = "" if value is None else str(value)
    s = s.replace("\r", " ").replace("\n", " ")
    if s == "" or not _PLAIN_SCALAR_RE.match(s) or s.strip() != s:
        return json.dumps(s, ensure_ascii=False)
    return s


def _frontmatter(chat_id: str, pane: dict, when) -> str:
    fields = [
        ("chat_id", chat_id),
        ("created_at", timekeeper.now_local_iso(when)),
        ("pane_id", _pane_id_of(pane)),
        ("addr", str(pane.get("addr") or _pane_id_of(pane))),
        ("runtime", _runtime_of(pane)),
        ("command", _command_of(pane)),
        ("cwd", str(pane.get("cwd") or "")),
    ]
    lines = ["---"]
    lines += [f"{k}: {_yaml_scalar(v)}" for k, v in fields]
    lines += ["---", "", f"# Chat {chat_id}", ""]
    return "\n".join(lines) + "\n"


#: How much of a chat file to read when all we want is its frontmatter. The block sits at byte 0
#: and is a few hundred bytes; 8 KiB is the same head window ``sendbox_seen`` already uses.
_FM_HEAD_BYTES = 8192


def _frontmatter_head(chat_id: str) -> dict:
    """This chat's frontmatter, from a BOUNDED head read. ``{}`` when there is no readable file.

    The chain links (``rolled_from`` / ``rolled_to``) are read through here rather than through
    ``read_chat`` because a chain walk must never be the thing that loads an 8 MiB segment into
    RAM to learn one id. Never raises."""
    path = _find_chat_file(chat_id)
    if path is None:
        return {}
    try:
        with open(path, "rb") as fh:
            return _parse_frontmatter(fh.read(_FM_HEAD_BYTES).decode("utf-8", "replace"))
    except OSError:
        return {}


def _chain_head(chat_id: str) -> str:
    """The ACTIVE segment of ``chat_id``'s chain: follow ``rolled_to`` forward while the next
    segment actually exists on disk. Returns ``chat_id`` itself for an unrolled chat.

    DESIGN R7 — this is what stops identity RECOVERY from resuming a closed segment.
    ``ids.find_by_identity`` answers EARLIEST-first, which was exactly right when one identity
    owned one file and is exactly wrong once it owns a chain: the earliest is the OLDEST segment,
    already at the cap, so recovering it would append, immediately hit the cap, roll again, and
    fork a second chain off the middle of the first.

    A DANGLING LINK STOPS THE WALK rather than being followed. A crash between "write rolled_to"
    and "write the new segment" leaves the old file pointing at an id with no file; the head is
    then still the last segment that EXISTS, and the next capped append adopts the dangling id and
    completes the roll (see ``_roll_chat``). Loop-guarded, so a hand-edited cycle terminates."""
    cur = chat_id
    seen = {cur}
    while True:
        nxt = _frontmatter_head(cur).get("rolled_to") or ""
        if (not nxt or nxt in seen or not ids.is_valid_id(nxt)
                or _find_chat_file(nxt) is None):
            return cur
        seen.add(nxt)
        cur = nxt


def _segment_frontmatter(chat_id: str, pane: dict, when, extras: dict) -> str:
    """``_frontmatter`` plus the segment keys (``rolled_from`` and whatever the old segment
    lends the new one). Built through ``_rewrite_frontmatter`` so there is ONE frontmatter
    emitter and the quoting rules cannot drift between a fresh chat and a fresh segment."""
    base = _frontmatter(chat_id, pane, when)
    out = _rewrite_frontmatter(base, extras)
    return out if out is not None else base


#: What a new segment inherits from the one it rolled out of. The chain is ONE conversation to
#: every reader, so the facts that describe the CONVERSATION carry; the ones that describe the
#: FILE do not. ``created_at`` is the segment's own and is deliberately absent here.
_ROLL_CARRIED_KEYS = (
    "name",                 # the operator's display name — and hence the file's slug prefix
    "session_started_at",   # the same ptyd session instance: the seqs mean the same thing
    "sendbox",              # `sendbox_seen` is chat-level provenance and stays true across a roll
)


def _roll_chat(chat_id: str, pane: dict, when, *, reconcile=None) -> "dict | None":
    """Close ``chat_id`` at the size cap and open its next SEGMENT. ``None`` when it cannot roll.

    ITEM 10. The cap used to be a dead end: a chat AT it refused every further append, on both
    paths, and for the assistant path that refusal is permanent silent loss on a timer set by pane
    throughput (the reply is re-offered only until ptyd's 2 MiB ring evicts it). This gives the
    conversation a fresh file so the very next offer lands, inside the window where the reply is
    still there to be offered.

    Runs on the single chat-write pool thread with ``_LOCK`` held, like every append — the
    single-writer invariant is untouched.

    Order of operations, and note it differs from the design's on ONE point, deliberately:

      0. REFUSE TO ROLL IF ROLLING CANNOT HELP (design R4). If a fresh segment's own frontmatter
         would already be at/over the cap, the roll produces another unusable file and the next
         append rolls again — an unbounded chain of empty segments, one per sweep tick, which is
         worse than the refusal it replaces. Measured with the OLD id standing in for the new one,
         which is exact: ids are fixed-width. At the real cap (8 MiB vs ~300 bytes) this is always
         true; at a test/probe cap of a few bytes it is what keeps the old refusal — and with it
         the ledger consumer's durable overflow queue, whose only trigger is ``skipped: size_cap``.
      1. Land the OLD segment's once-per-chat stamps. It gets no more appends, so now or never.
      2. Write ``rolled_to`` into the OLD file's frontmatter — a bounded header rewrite through
         the existing tempfile+``os.replace`` path, never an append, so the capped file does not
         grow by a turn's worth of bytes. THE DESIGN PUT THIS AFTER MINTING; it is first here
         because it is what makes the roll IDEMPOTENT for free. With the backlink written first, a
         crash mid-roll leaves the old segment naming its successor, and the retry ADOPTS that id
         instead of minting a second one — no directory scan for an orphan carrying our
         ``rolled_from``, which is what the other order would have needed.
      3. Write the new segment: frontmatter only, ``rolled_from`` plus the carried keys. No turns.
      4. Re-point the pane registry at the new id — LAST, so a crash before it leaves the pane
         resolving to the old chat and the next capped append simply retries the whole roll.
      5. Drop any stale dedup cache for the new id, so its buckets seed from disk on first touch.

    Step 5 is where this deviates from the design a second time, and 3.5.4 is the reason. The
    design offered a fast path that PRIMES the new bucket by copying the old chat's in-memory one.
    That copy is a superset of what the cold-restart path rebuilds (the in-memory bucket holds the
    whole segment; the disk path holds one ring's worth), so the two paths would answer
    differently for an old turn — and 3.5.4 requires precisely that they agree. Seeding both from
    disk makes them identical by construction, and costs one ring-sized read per roll, which
    happens once per 8 MiB of conversation.

    Returns ``{"chat_id", "path"}`` for the new segment, or ``None`` if the roll did not happen
    (cannot help, or a write failed — the caller then returns the pre-rollover refusal, which is
    the path that still feeds the consumer's overflow queue).
    """
    old_path = _find_chat_file(chat_id)
    if old_path is None:
        return None
    fm = _frontmatter_head(chat_id)
    extras = {k: fm[k] for k in _ROLL_CARRIED_KEYS if fm.get(k)}
    # Step 0 — R4. `chat_id` stands in for the not-yet-minted id: every id is the same width.
    probe = _segment_frontmatter(chat_id, pane, when, {**extras, "rolled_from": chat_id})
    if len(probe.encode("utf-8")) >= _APPEND_SIZE_CAP:
        return None
    try:
        # Step 1 — the old segment's last chance at its own stamps.
        if reconcile is not None:
            reconcile()
            fm = _frontmatter_head(chat_id)          # a stamp may have just landed
            extras = {k: fm[k] for k in _ROLL_CARRIED_KEYS if fm.get(k)}
        # Step 2 — the backlink first (see the docstring): adopt the successor a previous,
        # interrupted roll already named, else mint one.
        new_id = fm.get("rolled_to") or ""
        if not (new_id and ids.is_valid_id(new_id) and ids.is_used(new_id)):
            new_id = ids.new_chat_id(when, meta={"pane_id": _pane_id_of(pane),
                                                 "identity": _identity_key(pane),
                                                 "rolled_from": chat_id})
            old_text = old_path.read_text(encoding="utf-8", errors="replace")
            new_old_text = _rewrite_frontmatter(old_text, {"rolled_to": new_id})
            if new_old_text is None:
                # No parseable frontmatter to link through. Rolling anyway would leave a chain
                # readable in one direction only; refuse and keep today's behaviour.
                return None
            _atomic_write_text(old_path, new_old_text)
        # Step 3 — the new segment. `_find_chat_file` is what makes the adoption above safe: a
        # segment already written by the interrupted roll is left exactly as it is.
        if _find_chat_file(new_id) is None:
            _ensure_dir()
            slug = _slug(extras.get("name") or "")
            dst = _safe(f"{slug}_{new_id}.md" if slug else f"{new_id}.md")
            _atomic_write_text(dst, _segment_frontmatter(new_id, pane, when,
                                                         {**extras, "rolled_from": chat_id}))
        new_path = _resolve_path(new_id)
        # Step 4 — the mapping moves. Everything that resolves a pane to a chat goes through the
        # registry (`chat_for_pane`, `lookup_chat_id`, the Live Sessions panel), so this one write
        # is what makes every reader follow the conversation into its new segment.
        key = _identity_key(pane)
        reg = _load_pane_registry()
        entry = (reg.setdefault("panes", {})).get(key)
        if isinstance(entry, dict):
            entry["chat_id"] = new_id
            entry["last_used"] = timekeeper.now_local_iso(when)
            _save_pane_registry(reg, now=when)
        # Step 5 — the new segment's dedup memory is rebuilt from disk, chain included.
        dedup_evict(new_id)
    except Exception as exc:                                     # noqa: BLE001
        log.warning("chat %s: rollover at the %d-byte cap FAILED (%s) — the turn falls back to "
                    "the size-cap refusal, which is still durable on the user path (the "
                    "consumer's overflow queue) and re-offered on the assistant path",
                    chat_id, _APPEND_SIZE_CAP, exc)
        return None
    log.info("chat %s reached the %d-byte cap and rolled to %s — the conversation continues there",
             chat_id, _APPEND_SIZE_CAP, new_id)
    return {"chat_id": new_id, "path": str(new_path)}


def _roll_or_refuse(chat_id: str, pane: dict, when, *, reconcile=None) -> "dict | None":
    """``{"chat_id", "path"}`` for the segment the caller should append to, or ``None`` to refuse.

    The shared half of both cap sites. Rolls, then RE-CHECKS the cap against the segment it got:
    an adopted segment from an interrupted roll can already hold turns, and nothing guarantees it
    is under the cap. One re-check turns "roll and hope" into "roll and know", and keeps the
    refusal — and its overflow queue — as the honest floor when the answer is still no.
    """
    rolled = _roll_chat(chat_id, pane, when, reconcile=reconcile)
    if rolled is None:
        return None
    try:
        if os.path.getsize(rolled["path"]) >= _APPEND_SIZE_CAP:
            return None
    except OSError:
        return None
    return rolled


def _write_header_if_missing(chat_id: str, pane: dict, when) -> bool:
    """Create the chat's ``.md`` with frontmatter + title if it isn't already on disk.

    Resolves by the ``chat_<id>`` suffix, so a RENAMED (name-prefixed) file already on disk is
    recognised and never clobbered / duplicated. The fresh file is the canonical un-prefixed name.
    Returns True if it created the file.
    """
    if _find_chat_file(chat_id) is not None:   # existing file (prefixed or canonical) — leave it
        return False
    _ensure_dir()
    _atomic_write_text(_chat_path(chat_id), _frontmatter(chat_id, pane, when))
    return True


#: A body line that would parse back as a section heading. One character of padding in front of
#: the ``##`` breaks the match and is stripped again on read, so the text round-trips exactly.
#: U+2060 WORD JOINER: zero-width, no line-breaking effect, and not something a CLI paints.
_HEADING_GUARD = "\u2060"


def _fence_body(body: str) -> str:
    """Neutralise lines in a message BODY that would read back as a turn heading.

    A user can paste a transcript. Written raw, a line like
    ``## 2026-01-01 00:00:00 UTC - user [observatory_sendbox#9]`` inside somebody's message is
    indistinguishable on disk from a real section, and ``read_chat`` splits it into a SECOND turn:
    text the operator quoted becomes text the operator is recorded as having SENT.

    THE SECOND HALF IS THE DAMAGE. ``_seed_ledger_keys`` rebuilds the consumer's replay gate from
    those headings, so the forged turn contributes ``observatory_sendbox#9`` — and when ptyd really
    does emit seq 9, the consumer refuses it as an already-seen replay and it never reaches disk.
    A quoted transcript silently deletes a future turn.

    Guarding at WRITE time rather than tightening the reader, because the reader cannot tell the
    two apart — by the time it sees the line, both are the same bytes at the same column.

    THIS IS AN ESCAPE, NOT A GUARD, AND THE DIFFERENCE IS THE WHOLE CORRECTNESS. The first version
    prefixed only lines matching ``_SECTION_RE`` while the reader stripped the prefix from any line
    starting with it — so the two were not inverses. A user line that already began with the guard
    lost that character, and worse, a heading the user had DELIBERATELY neutralised came back bare
    and matched ``_SECTION_RE`` again: the ambiguity this function exists to remove, moved from
    ``##`` to ``GUARD##`` rather than removed. Escaping the escape character is what fixes it, and
    it is the oldest rule in the subject.

    The cost is honest and small: a line the user began with the guard is STORED with two. That
    changes what the file contains, never what the reader hands back — the same trade the fence
    already makes for a heading.
    """
    if not body:
        return body
    return "\n".join(
        _HEADING_GUARD + line if (line.startswith(_HEADING_GUARD) or _SECTION_RE.match(line))
        else line
        for line in body.split("\n"))


def _unfence_body(body: str) -> str:
    """Exact inverse of ``_fence_body``: remove ONE leading guard from any line that has one."""
    if not body or _HEADING_GUARD not in body:
        return body
    return "\n".join(line[len(_HEADING_GUARD):] if line.startswith(_HEADING_GUARD) else line
                      for line in body.split("\n"))


def _append_section(chat_id: str, heading: str, body: str) -> None:
    """Append a ``## <heading>`` section to the chat's CURRENT file (prefixed-or-canonical), so
    logging keeps flowing into a renamed file instead of forking a new one.

    START ON A LINE OF OUR OWN. A failed append is not always a no-op: a full disk raises AFTER a
    short write, leaving the file ending mid-heading. The next append — the retry that exists to
    save that very turn — would then begin on that torn line, where ``_SECTION_RE`` cannot see it:
    the retried turn stops being a turn, its text is swallowed into the previous one's body, and
    its sequence number is unrecoverable from disk, so a later replay writes it twice. One byte of
    padding costs nothing and keeps every heading anchored at a line start."""
    path = _resolve_path(chat_id)
    block = f"## {heading}\n\n{_fence_body(body).rstrip(chr(10))}\n\n"
    with open(path, "a", encoding="utf-8") as fh:   # append-only; never a write-truncate
        if fh.tell() and not _ends_with_newline(path):
            fh.write("\n")
        fh.write(block)


def _ends_with_newline(path) -> bool:
    """True when the file's last byte is a newline (or the file is empty/unreadable, where an
    append already starts at a line boundary)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return True
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"
    except OSError:
        return True


def _last_section_span(lines: list, role: str):
    """``(start, end)`` line indices bracketing the LAST ``role`` section's body, or None.

    The ONE section-scan, shared by both roles: the assistant replacer/reader use it for
    replace-on-grow, and the user completer uses it to finish a half-rendered turn IN PLACE."""
    heads = []
    for i, ln in enumerate(lines):
        m = _SECTION_RE.match(ln)
        if m:
            heads.append((i, m.group(2)))
    mine = [i for i, r in heads if r == role]
    if not mine:
        return None
    start = mine[-1]
    end = next((i for i, _r in heads if i > start), len(lines))
    return start, end


def _last_assistant_section_span(lines: list):
    """``(start, end)`` bracketing the LAST assistant section's body, or None (thin view)."""
    return _last_section_span(lines, "assistant")


def _last_assistant_body(chat_id: str):
    """The stripped body of the chat file's LAST assistant section (None when the chat has no
    assistant section or its file is unreadable). Read-only.

    The claude torn-window guard (``cli/claude_store_grow``) measures a same-position
    candidate against the REAL stored body — the dedup ring only holds ``norm[:4000]``, so a
    >4000-char stored turn makes a shorter torn slice look longer inside the bucket."""
    path = _find_chat_file(chat_id)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.split("\n")
    span = _last_assistant_section_span(lines)
    if span is None:
        return None
    start, end = span
    return "\n".join(lines[start + 1:end]).strip()


def _last_assistant_marker(chat_id: str):
    """``(source, seq)`` from the LAST assistant section's heading marker, or ``None`` when
    there is no assistant section / no marker / no readable file. Read-only.

    The provider extend door's IDENTITY check (re-audit finding 4): "is the last section MINE"
    must be answered by the heading's own ``[provider#seq]``, never by a content relation — a
    different turn whose body happens to be a prefix of the candidate is exactly the shape a
    content check cannot tell apart."""
    path = _find_chat_file(chat_id)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.split("\n")
    span = _last_assistant_section_span(lines)
    if span is None:
        return None
    match = _SECTION_RE.match(lines[span[0]])
    if match is None or not match.group(3) or match.group(4) is None:
        return None
    return match.group(3), int(match.group(4))


def _assistant_marker_bodies(chat_id: str, provider: str, turn_seq: int) -> list:
    """The stripped bodies of EVERY assistant section carrying this ``[provider#seq]`` marker,
    in file order — the one logical turn as it is durably stored: its original section plus
    any continuation the extend door appended under the same marker after a later turn landed
    in between. Read-only; [] when the chat has no such section or its file is unreadable.

    The extend door's reconstruction view (rework #5): the .md is the source of truth the
    sidecar only indexes, and a crash can leave the two a write apart — gathering the turn's
    own sections is how a completed write is recognised when neither the identity sidecar nor
    the last section alone can see it. Each body is UNFENCED on the way out (rework #6): the
    store escapes any body line that would parse back as a heading, so the raw bytes can never
    equal the candidate — only the logical text can."""
    path = _find_chat_file(chat_id)
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.split("\n")
    heads = []
    for i, ln in enumerate(lines):
        m = _SECTION_RE.match(ln)
        if m:
            heads.append((i, m.group(2), m.group(3), m.group(4)))
    out = []
    for pos, (start, role, source, seq) in enumerate(heads):
        if role != "assistant" or source != provider or seq is None \
                or int(seq) != int(turn_seq):
            continue
        end = heads[pos + 1][0] if pos + 1 < len(heads) else len(lines)
        out.append(_unfence_body("\n".join(lines[start + 1:end]).strip()))
    return out


def _complete_last_user_section(chat_id: str, text: str) -> bool:
    """Finish a HALF-RENDERED user turn in place: rewrite the last user section's body.

    A capture can catch a user turn mid-render (``and then rest`` for ``and then restart the
    service``), and the fragment is written before the completion is ever visible. The ordinal
    walk recognises the completion as the SAME position — but appending it leaves the fragment
    beside it as a second user section, i.e. the operator's one message stored twice. The
    read-time fold in ``conversation_markers`` only collapses ADJACENT same-role sections, so it
    cannot help once the reply that arrived between them sits in the middle.

    So the completion is written where the fragment already is: same header — same stamp, same
    ingress provenance, because it is the same turn through the same door — new body. Only a
    strict extension may do this (whitespace-tolerant, since the CLI re-wraps); anything else
    returns False and the caller falls back to appending, so a genuinely new turn is never
    swallowed. Returns True when the file was rewritten.
    """
    path = _find_chat_file(chat_id)
    if path is None:
        return False
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    lines = raw.split("\n")
    span = _last_section_span(lines, "user")
    if span is None:
        return False
    start, end = span
    # A TURN THE LEDGER OWNS IS NEVER REWRITTEN FROM THE SCREEN. Its header carries
    # ``[source#seq]``: the consumer wrote it from the committed input event, so its body already
    # IS the exact text the operator submitted, byte for byte, and the screen can only be a
    # rendering of that. There is nothing to complete.
    #
    # Live opencode, 2026-08-04, is what this costs when it is missing. opencode paints a busy
    # badge onto the prompt row it is still working on, so the sweep saw
    # ``say REPEAT_opencode_4417 QUEUED`` — a strict extension of the real turn — and rewrote the
    # identity-carrying section's body with it. Then the damage compounded, because ownership is
    # keyed on the CHAT's text: ``owned_by_ledger('say REPEAT_opencode_4417')`` became FALSE, the
    # absolute cap no longer absorbed the clean screen echo, and it was written again as a new
    # seq-less turn. SEVEN fabricated turns out of one polluted string, and a durable transcript
    # whose ``direct_terminal#2`` disagreed with ptyd's ledger event 2 — a fidelity break in the
    # one lane the whole consumer architecture exists to trust.
    #
    # The completion path is for the SCREEN LANE's own half-rendered fragments, which is what it
    # was written for; those carry no seq.
    head = _SECTION_RE.match(lines[start])
    if head and head.group(4):
        return False
    body = "\n".join(lines[start + 1:end]).strip()
    new = str(text).strip()
    # STRICTLY MORE TEXT, measured on the whitespace fold. A CLI re-wraps the same message to its
    # own width between renders, so "different bytes" is not "more of the turn" — and rewriting a
    # send-box turn into the CLI's re-wrap would replace the EXACT text the operator submitted
    # with the terminal's rendering of it. Only a genuine continuation may rewrite the section.
    if not body or len(_ws_fold(new)) <= len(_ws_fold(body)):
        return False
    if not (new.startswith(body) or _ws_fold(new).startswith(_ws_fold(body))):
        return False
    block = ["", *new.rstrip("\n").split("\n"), ""]      # the _append_section layout
    try:
        _atomic_write_text(path, "\n".join(lines[:start + 1] + block + lines[end:]))
    except OSError:
        return False
    return True


def _replace_last_assistant_section(chat_id: str, candidate: str, norm: str, force: bool = False) -> bool:
    """Rewrite the body of the chat file's LAST ``## … - assistant`` section in place.

    The growing-turn replace (see ``cli/kimi_store.write_turn``): a full-reparse/streaming
    source makes the last assistant block of each sweep the SAME turn still growing, so the
    section is rewritten (same header, new body) instead of a growing copy living beside the
    partial. Without ``force``, True only on a strict-prefix relation (candidate extends the
    stored body); with ``force`` the caller has already established same-turn identity by turn
    position — needed because mid-stream re-parses can rewrap/fold EARLIER lines, breaking the
    prefix relation. Anything else (no assistant section yet, equal text) leaves the file
    untouched so the caller falls back to a normal append/dedup. Resolves the CURRENT file
    like ``_append_section`` does, so a renamed file is rewritten too.
    """
    path = _find_chat_file(chat_id)
    if path is None:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    lines = text.split("\n")
    span = _last_assistant_section_span(lines)
    if span is None:
        return False
    start, end = span
    body = "\n".join(lines[start + 1:end]).strip()
    if not body or body == norm or (not force and not norm.startswith(body)):
        return False
    # The _append_section layout — head, "", body, "" — and the same fencing contract: a reply
    # line that would parse back as a heading is escaped on THIS write too, or the replace door
    # plants a bare fake section the next read splits on (rework #6 — the append door has
    # fenced since the card that introduced the guard; the replace door was the one write path
    # that did not).
    block = ["", *_fence_body(candidate.rstrip("\n")).split("\n"), ""]
    _atomic_write_text(path, "\n".join(lines[:start + 1] + block + lines[end:]))
    return True


# --- per-CLI store modules: the append/replace DECISION, dispatched by source ---------------
#
# Everything around it is shared and identical for every CLI — the normalise/chat-resolve/
# size-cap/exact-hash/fragment gates in `append_assistant_message`, and the mechanism above
# (atomic write, section writer + replacer, dedup cache + primitives). What VARIES by CLI is
# one policy bit at the fork after the gates: does this source's parse present the SAME turn
# still growing (kimi's full-reparse; claude's stream — replace it in place) or emit
# incremental turns (the not-yet-validated CLIs — append the new capture beside the partial)?
# That bit lives in a per-CLI module under `chat_history/cli/`, reached ONLY via
# `STORES.get(source, DEFAULT)` — there is no `if source == "<cli>"` anywhere in this file,
# so one CLI's change cannot touch another's write path (the bug-rotation the per-CLI parser
# rule ended on the parser side).

class _StoreContext:
    """The shared-mechanism handle the main store lends down to a per-CLI store module.

    A cli module must never ``import chat_history.store`` (the store imports the modules, so
    that would be circular) — everything it needs is exposed here and passed into its
    ``write_turn``. Each member is a thin facade over this module's own primitive, so there is
    exactly ONE section writer, ONE replacer, and ONE atomic write path no matter how many
    CLI modules exist (two copies would drift).
    """

    RECENT_CAP = _RECENT_CAP

    @staticmethod
    def append_section(chat_id: str, heading: str, body: str) -> None:
        _append_section(chat_id, heading, body)

    @staticmethod
    def replace_last_section(chat_id: str, candidate: str, norm: str, force: bool = False) -> bool:
        return _replace_last_assistant_section(chat_id, candidate, norm, force=force)

    @staticmethod
    def last_assistant_body(chat_id: str):
        return _last_assistant_body(chat_id)

    @staticmethod
    def now_label(when) -> str:
        return timekeeper.now_local_label(when)


#: The single shared context instance — stateless, one is enough.
CTX = _StoreContext()

#: source -> store module, for sources whose store decision DIVERGES from the default. A
#: source with no entry routes to DEFAULT — a new divergent CLI is one module + one row here.
#: ``claude`` got its row after validation nro 1 (run 2026-07-24_0003) proved its stream
#: needs replace-on-grow; ``codex`` got its row after validation nro 4 (run 2026-07-25_0005)
#: proved the same streaming class (10 growth partials + a stale re-parse beside the original);
#: ``qwen`` got its row after validation nro 5 (run 2026-07-25_0006) proved a re-WRAP class —
#: its append decision is the DEFAULT one, unchanged; what its module adds is the
#: stale-representation arming (a resize re-rendered the whole ring and re-appended a settled
#: 5,624-char story after a later turn); ``opencode`` got its row after validation nro 6
#: (run 2026-07-26_0001) proved BOTH shapes on one live pane — a streamed story stored as a
#: 584-char partial beside its 2,344-char completion, and two re-wrapped slices of that story
#: re-appended after later turns once a resize put it in scroll-back; ``grok`` got its row after
#: validation nro 7 (run 2026-07-26_0002) on the operator's live capture of ONE streaming reply
#: stored as FOUR growing partial sections (chat_20260724_205412_429d4c13.md, 20:54:12→20:54:37);
#: ``hermes`` got its row from THIS card's ingress simulator, which caught the same growing-prefix
#: chain on the last of the card's eight CLIs still pinned to the default (see cli/hermes_store).
#: Every remaining CLI keeps the DEFAULT append-only module — its growth partials are folded at
#: READ time by ``conversation_markers`` instead (one CLI, one row, one card; never a blanket
#: flip).
STORES = {
    "antigravity": antigravity_store,
    "claude": claude_store_grow,
    "codex": codex_store,
    "grok": grok_store,
    "hermes": hermes_store,
    "kimi": kimi_store,
    "opencode": opencode_store,
    "qwen": qwen_store,
}

#: The default store decision == the append-only behaviour every source had before the split.
DEFAULT = claude_store


# --- public API --------------------------------------------------------------

def chat_for_pane(pane: dict, *, now=None) -> dict:
    """Resolve (or mint) the chat id for a live pane session.

    Returns ``{ok, chat_id, path, created, identity}``. ``created`` is True when this call
    minted a new id / wrote a fresh header. ``{ok: False, error}`` if the pane carries no
    usable identity or chat history is disabled.
    """
    if not _enabled():
        return {"ok": False, "error": "chat history disabled", "created": False}
    pane = pane or {}
    pane_id = _pane_id_of(pane)
    key = _identity_key(pane)
    if not pane_id or not key:
        return {"ok": False, "error": "pane identity required", "created": False}
    when = now or timekeeper.now_local()
    iso = timekeeper.now_local_iso(when)
    with _LOCK:
        reg = _load_pane_registry()
        panes = reg.setdefault("panes", {})
        entry = panes.get(key)
        created = False
        # Reuse this pane's existing chat whenever we have a mapped id whose DURABLE .md still exists
        # — even if the id_registry no longer lists it. The id_registry is just a collision index; the
        # chat FILE (and this identity-keyed entry) is the truth. Gating reuse on ids.is_used alone
        # meant a registry that got truncated/raced (e.g. concurrent processes) would RE-MINT a fresh
        # chat for an unchanged pane, silently splitting its history across files. A genuinely NEW pane
        # has a different identity → no entry → still starts clean (the no-inheritance guarantee holds).
        _mapped = entry.get("chat_id") if entry else None
        dirty = True                               # a create/recover always persists (see below)
        if _mapped and (ids.is_used(_mapped) or _find_chat_file(_mapped) is not None):
            chat_id = _mapped
            # The id maps back even if the .md was deleted out from under us — recreate it.
            created = _write_header_if_missing(chat_id, pane, when)
            if created:
                # …and "recreated" here means the registry said this chat EXISTS but its
                # .md is gone — rotated away or deleted out-of-band. The warm dedup cache
                # still describes the MISSING file: its ledger_keys would refuse a replay
                # as `replayed_seq` for turns the fresh file does not hold (a turn then
                # lives in NEITHER file — the drain retires its queue entry against an
                # empty transcript), and the user/assistant trails would anchor positions
                # on turns that are not there. The cache must be rebuilt from the file
                # that exists NOW, so the next bucket touch reseeds from the fresh file.
                dedup_evict(chat_id)
            # A mere last_used bump is NOT worth rewriting (+fsyncing) the registry: this runs on
            # EVERY message, and the write is what pegged a core. Persist the bump only once per
            # debounce window — last_used is a coarse "when was this pane last alive" marker, and an
            # unparseable/absent stamp still forces a save. (A fat legacy registry also forces one,
            # so the very first message after this ships migrates the file instead of re-reading
            # megabytes until the window expires.)
            prev = _parse_iso(entry.get("last_used"))
            entry["last_used"] = iso
            try:
                dirty = prev is None or (when - prev) >= _LAST_USED_DEBOUNCE
            except TypeError:                      # mixed aware/naive stamps — just save
                dirty = True
            dirty = dirty or created or not _is_thin(reg)
            if not ids.is_used(chat_id):           # self-heal a wiped/truncated id_registry
                try:
                    ids.reserve_chat_id(chat_id, meta={"pane_id": pane_id, "identity": key})
                except Exception:
                    pass
        else:
            # pane_registry has no entry for this identity. Before minting a NEW chat — which would
            # SPLIT an unchanged pane's history — consult the id_registry, which independently records
            # the identity every chat was minted under. If a chat already exists for THIS identity
            # (its pane_registry entry was lost to a write race during an obs restart), reuse the
            # earliest one whose .md is still present instead of starting fresh. A genuinely new pane
            # has a new identity → no match → still starts clean (the no-inheritance guarantee holds).
            #
            # AND THEN FOLLOW THE CHAIN FORWARD (design R7). `find_by_identity` answers
            # EARLIEST-first so the reuse lands on the chat carrying the accumulated history —
            # which, once a conversation has ROLLED, is the OLDEST segment: closed and at the cap.
            # Recovering that one would append, hit the cap, roll again, and fork a second chain
            # off the middle of the first. `_chain_head` walks `rolled_to` to the segment that is
            # actually open. A chat that never rolled has no link and the walk is a no-op.
            recovered = None
            try:
                for _cid in ids.find_by_identity(key):
                    if _find_chat_file(_cid) is not None:
                        recovered = _chain_head(_cid)
                        break
            except Exception:
                recovered = None
            chat_id = recovered or ids.new_chat_id(when, meta={"pane_id": pane_id, "identity": key})
            _write_header_if_missing(chat_id, pane, when)
            created = not recovered
            entry_new = {
                "chat_id": chat_id,
                "pane_id": pane_id,
                "identity": key,
                "runtime": _runtime_of(pane),
                "first_seen": iso,
                "last_used": iso,
            }
            if recovered:
                # Reseed the assistant dedup state from the recovered .md so the sweep does not
                # re-append (duplicate) turns the file already holds. It lives in the CACHE now, not
                # in the entry — the entry stays thin forever.
                dedup_bucket(chat_id, "assistant", lambda: _seed_assistant(chat_id))
            panes[key] = entry_new
        if dirty:
            # Prune on THIS caller's clock, so the entry we are writing right now is never itself
            # measured stale (a caller may legitimately pass a fixed `now`).
            _save_pane_registry(reg, now=when)
        return {"ok": True, "chat_id": chat_id, "path": str(_resolve_path(chat_id)),
                "created": created, "identity": key}


def append_user_message(pane: dict, text: str, *, now=None, source=None,
                        input_seq=None, session_started_at=None,
                        from_sendbox: bool = False) -> dict:
    """Record ONE human turn — the single writer behind both ingress doors.

    No-ops (``appended: False``) on empty / whitespace-only text — control-only sends must
    never create a chat section. Returns ``{ok, chat_id, path, appended, source}``.

    Deliberately UNCONDITIONAL: every call is a turn its caller has already established as real
    — the send route calls it only after ``actions.send_to_pane_by_id`` reported the text
    DELIVERED, and the sweep calls it only for a block the ordinal reconciliation placed at a
    position this chat does not hold yet. So a repeat of the same text IS a real second turn and
    must be written; identity lives in the CALLER (position / send event), never in a text hash
    here. The append is mirrored into this chat's "user" bucket ``V`` — the sequence the ordinal
    rule in ``sync_messages`` aligns the screen against, which is exactly what keeps the two
    doors on ONE shared turn sequence instead of two racing writers.

    ``source`` names the ingress door (``chat_history.ingress``: ``observatory_sendbox`` or
    ``direct_terminal``) and is stamped into the section heading, so provenance survives on disk
    without touching the visible text. ``input_seq`` is ptyd's committed sequence number for the
    delivery that produced this turn (``pty_terminal/ptyd/input_ledger.py``) — the identity a
    reader joins back to the PTY event, and the one thing that tells an old echo from a genuine
    identical repeat without comparing a character of text. Absent for a turn with no ledger
    behind it (an older chat, or a runtime whose write never reported one).
    ``session_started_at`` is ptyd's creation stamp for the session INSTANCE those sequence
    numbers belong to. It is recorded once, in the chat's frontmatter, because a chat file already
    IS one instance (``chat_for_pane`` keys identity on ``pane_id|pid|start``) — writing it makes
    that implicit fact explicit and checkable, so a recycled pane id can never be read as a
    continuation and a seq can never be matched against the wrong session's ledger. ``from_sendbox=True`` is the pre-existing spelling of
    ``source=ingress.SENDBOX`` and is kept for callers/tests written against it; an explicit
    ``source`` wins. A send-box turn also stamps the chat's frontmatter (see ``sendbox_seen``).
    """
    if text is None or not str(text).strip():
        return {"ok": False, "appended": False, "skipped": "empty"}
    src = ingress.normalize(source or (ingress.SENDBOX if from_sendbox else ingress.DIRECT))
    with _LOCK:
        when = now or timekeeper.now_local()
        info = chat_for_pane(pane, now=when)
        if not info.get("ok"):
            return {**info, "appended": False}
        chat_id, path = info["chat_id"], info["path"]

        def _reconcile_stamps() -> None:
            """Land the once-per-chat frontmatter stamps, retrying any that has not landed yet.

            Called on EVERY exit path that has a chat_id — append, replay, and size-cap — and that
            is the whole point. The flags mean "it is on disk", never "we tried", so a stamp whose
            rewrite failed leaves its flag false and the next call retries it. Reaching this only
            after a successful append made that retry unreachable for the one event most likely to
            need it: the turn appends, the frontmatter rewrite fails, the disk recovers, the
            consumer replays the SAME seq — and the early return sent it home as `replayed_seq`
            with the stamp still missing. A chat then carried sequence numbers with no session
            instance to match them against, permanently.

            The size-cap path needs it for the same reason and was missed on the first pass: a
            chat that reaches the cap is exactly a chat that will never get another append to
            carry the repair, so its stamp would stay empty for good. Frontmatter is a bounded
            rewrite of a header that already exists — it does not grow the file the cap protects.
            """
            per = _DEDUP_CACHE.setdefault(chat_id, {})
            if session_started_at is not None and not per.get("session_stamped"):
                per["session_stamped"] = _mark_session_instance(chat_id, session_started_at)
            if ingress.is_sendbox(src) and not per.get("sendbox"):
                per["sendbox"] = _mark_sendbox_durable(chat_id)

        # THE CAP IS THE ROLL TRIGGER, NOT A DEAD END (item 10). A chat AT the cap opens its next
        # segment and this turn lands there; the mapping moves with it, so the pane, the panel and
        # the consumer all follow the conversation without knowing a file changed.
        try:
            if path and os.path.exists(path) and os.path.getsize(path) >= _APPEND_SIZE_CAP:
                rolled = _roll_or_refuse(chat_id, pane, when, reconcile=_reconcile_stamps)
                if rolled is not None:
                    chat_id, path = rolled["chat_id"], rolled["path"]
                else:
                    # The roll could not help (design R4) or failed (R5). A turn is being DROPPED
                    # here. The cap is deliberate, but losing a human turn in silence is the exact
                    # failure this module exists to prevent, and the caller (api/pane_actions.py)
                    # does not read the return — so say it out loud. `ok` stays True: the store
                    # behaved as designed, and flipping it would turn a full chat into a 500 on
                    # every send.
                    #
                    # UNTHROTTLED, ON PURPOSE, and this asymmetry with the assistant site is a
                    # recorded decision rather than an oversight: this fires once per SEND, bounded
                    # by how fast a person types, with no re-offer loop behind it.
                    _per = _DEDUP_CACHE.setdefault(chat_id, {})
                    _per["roll_failures"] = int(_per.get("roll_failures") or 0) + 1
                    log.warning("chat %s is at the %d-byte append cap and could NOT roll — %s "
                                "turn not recorded: %r",
                                chat_id, _APPEND_SIZE_CAP, src, str(text)[:120])
                    _reconcile_stamps()
                    return {"ok": True, "chat_id": chat_id, "path": path, "source": src,
                            "appended": False, "skipped": "size_cap"}
        except OSError:
            pass
        # EXACTLY ONCE PER LEDGER EVENT. A reader that re-reads the ledger — a lost or stale
        # checkpoint, an observatory restart, a retry — replays events this chat already holds,
        # and no text comparison can tell that replay from the same sentence genuinely sent twice
        # (which must stay two turns). The sequence number tells them apart, so a turn that
        # carries one is written at most once under it. Seeded from the .md so it survives the
        # restart that causes the replay in the first place.
        seen = key = None
        if input_seq is not None:
            per_chat = _DEDUP_CACHE.setdefault(chat_id, {})
            seen = per_chat.get("ledger_keys")
            if seen is None:
                seen = per_chat["ledger_keys"] = _seed_ledger_keys(chat_id)
            key = f"{src}#{int(input_seq)}"
            if key in seen:
                # The turn is already durable, but a stamp that failed alongside it is not — and
                # this replay is the only chance to finish the job (see _reconcile_stamps).
                _reconcile_stamps()
                return {"ok": True, "chat_id": chat_id, "path": path, "source": src,
                        "appended": False, "skipped": "replayed_seq", "input_seq": input_seq}
        # Seed BEFORE the write: seeding reads the .md, and a bucket built after the append would
        # already contain this turn — pushing it again would double-count the position.
        bucket = dedup_bucket(chat_id, "user", lambda: _seed_users(chat_id))
        # Spelled `is not None` to match the gate above: a heading that omitted the sequence the
        # gate had already claimed would be unrecoverable from disk, and replay protection for that
        # turn would silently disappear at the next restart.
        marker = f"{src}#{int(input_seq)}" if input_seq is not None else src
        _append_section(chat_id, f"{timekeeper.now_local_label(when)} - user [{marker}]", str(text))
        # AT MOST ONCE, NEVER NONE. The marker is acknowledged only once the turn is durable:
        # claiming the sequence before the append means a failed write (disk full, permissions)
        # leaves the store believing it already holds a turn that is on no disk anywhere, and the
        # retry — the one chance to save it — is refused as a replay. "Written at most once" would
        # quietly become "written zero times", which is the loss this whole gate exists to stop.
        if key is not None:
            seen.add(key)
        bucket.append(str(text).strip())
        if len(bucket) > _USER_TRAIL_CAP:
            del bucket[:-_USER_TRAIL_CAP]
        # Both stamps are once-per-chat, and the flag that makes them once must mean "it is on
        # disk", never "we tried". These helpers swallow their own write errors, so setting the
        # flag first burned the single attempt in silence: `sendbox_seen()` then answered True
        # from cache and False forever after the next restart, and a chat could carry sequence
        # numbers with no session instance to match them against — the one state the seq contract
        # says must not exist.
        _reconcile_stamps()
        return {"ok": True, "chat_id": chat_id, "path": path, "appended": True, "source": src,
                "input_seq": input_seq}


def _mark_session_instance(chat_id: str, started_at) -> bool:
    """Stamp ``session_started_at`` into the chat's frontmatter — the session INSTANCE its
    ``input_seq`` values belong to. Runs once per chat. Best-effort: a write hiccup costs the
    stamp, never a turn.

    Returns whether the stamp is now ON DISK, so the caller can leave the once-per-chat flag
    unset and try again on the next turn instead of burning the only attempt on a failed write."""
    path = _find_chat_file(chat_id)
    if path is None:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if _parse_frontmatter(text).get("session_started_at"):
        return True
    new_text = _rewrite_frontmatter(text, {"session_started_at": str(started_at)})
    if new_text is None:
        return False
    try:
        _atomic_write_text(path, new_text)
    except OSError:
        return False
    return True


def _mark_sendbox_durable(chat_id: str) -> bool:
    """Stamp ``sendbox: true`` into the chat's frontmatter — the mark's RESTART-SURVIVING half.

    Runs once per chat (the in-memory flag in ``append_user_message`` gates repeat calls). The
    in-memory flag alone would be lost with the process, so the stamp keeps the send-box
    provenance recoverable after a restart. The stamp is truthful forever — once the send box
    drove this chat, it did — so ``sendbox_seen`` re-arms from it.

    This is a CHAT-level mark ("the composer has driven this chat at least once"), which is a
    different question from "which door did THIS turn come through" — per-TURN provenance lives
    in each user section's own heading (``- user [<source>]``, see ``_SECTION_RE``) and is what a
    reader consults to tell one turn apart from another in a MIXED chat. Best-effort: a write
    hiccup only costs the chat-level stamp, never a turn and never a turn's own provenance.

    TWO DURABLE HOMES, AND THE SECOND ONE IS ITEM 7. The frontmatter stamp dies with the file it
    is written into, and the file is exactly what rotates — so the same fact is also recorded in the
    id registry, which is never pruned (see the item 7 note below).

    THE RETURN STILL TRACKS THE FRONTMATTER, NOT THE OR. My first cut returned "either landed",
    which reads as correct — the fact IS durable — and quietly broke
    ``test_a_failed_frontmatter_stamp_is_tried_again_instead_of_lied_about``: the caller's flag
    means "it is on disk", a True stops the retry, and a chat whose .md write failed would then
    never get stamped even after the disk recovered. The registry answering makes the READ correct;
    it does not make the .md self-describing, and the transcript is the portable artefact. So the
    retry keeps its old trigger and the registry is additive. The one exception is a chat with no
    file at all: there is nothing to retry against, so the registry alone decides.

    Returns whether the stamp is now ON DISK (see ``_mark_session_instance``)."""
    in_registry = ids.update_meta(chat_id, sendbox=True)
    path = _find_chat_file(chat_id)
    if path is None:
        return in_registry
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False                 # the file exists and is stampable — try again next turn
    if _parse_frontmatter(text).get("sendbox"):
        return True                  # already stamped (e.g. first send after a restart)
    new_text = _rewrite_frontmatter(text, {"sendbox": "true"})
    if new_text is None:
        return False
    try:
        _atomic_write_text(path, new_text)
    except OSError:
        return False
    return True


#: ITEM 7 — CLOSED, IN THE ID REGISTRY, AND HERE IS WHY IT COULD NOT GO ANYWHERE ELSE.
#:
#: The defect: `session_started_at` is passed on EVERY append so a rotation re-stamps it, while the
#: send-box mark is written only when a SEND-BOX turn arrives — so a rotation followed by a turn
#: from anywhere else left `sendbox_seen` answering False for a chat the composer really had driven.
#: The stamp lived only in the .md's frontmatter, and the .md is the thing that rotates.
#:
#: The natural home looked like the pane registry entry, and I built that first. It broke four
#: suite tests and BOTH reasons are load-bearing:
#:
#:   * `test_user_code_and_tool_appends_never_write_the_registry` — appends must not write
#:     pane_registry.json at all. The registry write is documented as "what pegged a core", which
#:     is why even a `last_used` bump is debounced. A stamp on the append path violates that.
#:   * `_save_pane_registry` runs `_thin_and_prune` against the CURRENT clock, so writing the
#:     registry out of band re-evaluates staleness for every OTHER entry and can prune live ones.
#:     `lookup_chat_id` then returned None for a chat that existed a moment earlier.
#:
#: `id_registry.json` has NEITHER property: ids are never reused so nothing is ever pruned from it,
#: and it is not on the pane-registry save path, so neither failure applies. It already carried
#: per-chat meta at mint time; `ids.update_meta` (added for this) is the mutate half.
#:
#: THE WRITE STAYS ONCE PER CHAT PER PROCESS — this is not a new cost on the append hot path. The
#: in-memory flag in `append_user_message` gates repeat calls, so the registry is touched on the
#: first send-box turn and not again, and `update_meta` does not rewrite a value already on disk.
#: The READ is on the miss path only: the frontmatter answer is consulted first and the registry is
#: reached for exactly when a chat has no stamp there, with the result cached in the same per-chat
#: entry as before — so a never-send-box chat still costs one lookup per process, not one per sweep.


def _sendbox_from_registry(chat_id: str) -> bool:
    """The send-box stamp as recorded in the id registry — the half that survives rotation."""
    try:
        return bool(ids.read_meta(chat_id).get("sendbox"))
    except Exception:  # noqa: BLE001 — provenance metadata must never break a read
        return False
def sendbox_seen(chat_id: str) -> bool:
    """True once the obs send box has recorded a user turn for this chat — the chat's
    send-box PROVENANCE, kept as durable metadata.

    THREE layers, all keyed by chat: the derived in-memory flag (fast path, set by
    ``append_user_message`` and evicted with ``_DEDUP_CACHE``), then the durable frontmatter stamp
    (survives a restart exactly like ``_seed_users`` does), then the id registry (survives the file
    itself — item 7). Each is consulted only when the one before it says no, and the answer (True
    OR False) is cached in the same per-chat entry, so the disk work happens at most once per chat
    per process rather than once per sweep. False on ANY doubt (unknown/invalid chat, unreadable
    file, no stamp). Never raises.

    WHAT THAT COSTS, MEASURED, BECAUSE THE OLD SENTENCE HERE WAS OUT OF DATE. It said "one 8 KB
    head read per process", which was true before item 7 added the third layer. A never-send-box
    chat now also parses the WHOLE id registry once, since ``_load_registry`` has no cache:

        67 entries        9 KB    0.07 ms      (roughly today's size)
        1,000 entries   138 KB    0.75 ms
        10,000 entries 1413 KB   10.82 ms

    Nothing at today's size. Worth writing down because the property that makes the registry the
    right home for a durable stamp — nothing is ever pruned from it, since ids are never reused —
    is exactly the property that makes it grow without bound, and this read parses all of it. The
    route if it ever matters is a memo in ``ids`` keyed on the registry's mtime+size; not built,
    because an unnecessary cache is its own failure class (Phase 5 item 6 was one) and 0.07 ms does
    not justify one.

    Nothing gates a PARSE decision on this — every pane's user blocks are reconciled by position
    either way (``sync_messages``). It records how the chat has been driven, for UI badges,
    finetuning-data selection, and ``api/pane_live._sendbox_driven_chat``'s view routing.
    """
    if not chat_id or not isinstance(chat_id, str):
        return False
    with _LOCK:
        per_chat = _DEDUP_CACHE.setdefault(chat_id, {})
        cached = per_chat.get("sendbox")
        if cached is not None:
            return bool(cached)
        seen = False
        path = _find_chat_file(chat_id)
        if path is not None:
            try:
                with open(path, "rb") as fh:      # frontmatter sits at the top — never read it all
                    head = fh.read(8192).decode("utf-8", "replace")
                seen = bool(_parse_frontmatter(head).get("sendbox"))
            except OSError:
                seen = False
        if not seen:
            # ITEM 7: the frontmatter stamp dies with the file, and the file is what rotates. The
            # id registry outlives it. Reached only on a miss, and the answer is cached below
            # exactly as before, so this stays one lookup per chat per process.
            seen = _sendbox_from_registry(chat_id)
        per_chat["sendbox"] = seen
        return seen


# --- the stale-representation gate (armed per store module; claude + kimi) ------------------
#
# Run 2026-07-24_0007 (validation nro 1, BLOCKED): human scroll-back during heavy repaint
# re-presented old assistant content BELOW newer turns. The sweep assigned NEW turn_pos
# values, so claude_store_grow's same-position guard never fired and the append fork —
# which has no staleness defence of any kind — appended 31 re-presentations of one story.
# Gate 5's sha1 misses re-wraps (byte changes); gate 6's fragment ring holds only
# ``norm[:4000]``. The two tiers below close the append-fork hole.
#
# Scope (rework #2, live fallout on train 2026-07-25_0001): the tiers match against the
# FULL stored assistant corpus — the first cut matched EARLIER buckets only, and a store
# reseed + torn repaint appended re-lined (ws-equal) and de-spaced (char-dropped)
# re-presentations of the CURRENT bucket's own turns, because the current bucket was
# undefended. The grow path is NOT protected by bucket blindness; it is protected by the
# GROWTH-SHAPED exemption below: a candidate text-compatible with the LAST stored body
# (it extends it, is contained in it, or shares the tolerant >=200-char/60% prefix of a
# torn first landing — claude_store_grow's own `_text_compatible`, lazy-imported) is the
# current turn still growing, so the tiers never see it. That is what keeps a streaming
# story growing to one section while every re-presentation of any stored turn dies here:
#
#   * Tier A (cheap): the candidate EQUALS any stored turn after whitespace-collapse (a
#     re-wrapped full re-append — re-lined siblings included), or is word-anchored
#     CONTAINED in one (a verbatim torn fragment from anywhere in the turn — past the
#     ring's 4000-char window). A genuine repeat reply eaten this way is the same class
#     gate 5 already eats today (exact-hash) — pre-accepted dedup philosophy.
#   * Tier B (fuzzy, >= 80 normalized chars only): char 8-gram shingles of the
#     alnum-collapsed candidate substantially overlap (>= 60%) a stored turn — catches
#     mangled re-wraps (``done~she went tot2025,cwhich``, ``T e moon do s not``,
#     de-spaced repaint frames) no exact test can. Calibrated against the 0007 corpus:
#     corrupt family 0.89–1.00, genuine turns <= 0.23
#     (tests/fixtures/chat/evidence_chat_20260724_222426_34b1b054.md).
#
# The gate is ARMED by the store module (``STALE_REPRESENTATION_GATE = True`` on
# claude_store_grow; kimi_store arms it too — run 2026-07-25_0002's live evidence:
# tool-turn repaints re-presented the story/worm turns as new sections), never by an
# ``if source ==`` fork here — antigravity rows and the DEFAULT append lane are
# byte-for-byte unchanged.
#
# KNOWN SHARED RESIDUAL (validation nro 6, run 2026-07-26_0001 — reported, deliberately NOT
# fixed here: shared behaviour belongs to a shared card, not a per-CLI one). Both containment
# rules — gate 4's fragment ring above and Tier A's word-anchored arm below — convict on "the
# candidate's text appears inside a stored turn", and Tier A's floor is 3 alnum chars. A CLI
# whose reply can be one word therefore loses a GENUINE turn whenever an earlier turn happens
# to quote it: live, opencode answered the step-3b prompt with ``Yes.``, the 6,237-char story
# above it contained ``"Yes."`` as dialogue at offset 3,133, and the new turn was dropped
# ``skipped: fragment``. Every armed source is exposed. Pinned as a strict xfail in
# tests/test_chat_store_per_cli.py::test_short_reply_quoted_inside_an_earlier_turn_is_dropped.

_STALE_FRAG_MIN = 3        # Tier A containment floor (a genuine "No"/"OK" is never checked)
_STALE_MIN = 40            # Tier A equality floor — the run-0005 short-candidate discipline
_STALE_TIER_B_MIN = 80     # Tier B candidate floor, in alnum-collapsed chars (~80: the card)
_STALE_TARGET_MIN = 48     # a shorter stored turn can never reach the 0.60 coverage bar
_STALE_SHINGLE_N = 8       # char n-gram size (calibration: n=8 maximises the margins)
_STALE_SHINGLE_COVER = 0.60

_ALNUM_RUN_RE = re.compile(r"[^a-z0-9]+")


def _alnum_fold(text: str) -> str:
    """Lowercase alnum-only fold: every non-alnum run collapses to one space. A re-wrapped /
    punctuation-mangled re-presentation keeps its letters and digits, so overlap measured on
    this form survives the tear shapes the exact gates miss."""
    return " ".join(_ALNUM_RUN_RE.sub(" ", text.lower()).split())


#: Characters that occupy no width and carry no meaning, but which `str.split()` does not treat
#: as whitespace — so one of them anywhere in a line defeats EVERY ownership test in this file.
#: Live on qwen, 2026-08-04: two assistant sections carried the operator's own submissions with a
#: trailing U+200B, and the swallowed-prompt trim could not match them against the ledger.
#: ZWSP/ZWNJ/ZWJ, the BOM/zero-width no-break space, and the two variation selectors a TUI uses
#: to force text-vs-emoji presentation of a marker glyph.
_INVISIBLE = str.maketrans({c: None for c in "​‌‍﻿︎️"})


def _ws_fold(text: str) -> str:
    """Whitespace-fold for ledger identity: collapse runs, and drop what cannot be seen.

    Deliberately NOT a general normaliser. Visible glyphs stay, including the pane furniture that
    a repaint can glue on (`█` from the scrollbar column) — those distinguish real content and
    removing them would merge turns that differ. An INVISIBLE character cannot distinguish
    anything, so keeping it only ever splits one turn into two.
    """
    return " ".join(text.translate(_INVISIBLE).split())


#: What opencode's composer paints INTO the same terminal row as the draft text: the running
#: token count of the draft, `<digits> tokens` ("7,988 tokens"). It is chrome, not keystrokes —
#: the operator never typed it and the ledger, which records what was SUBMITTED, never carries
#: it — but a sweep scraping rows cannot tell the difference, so it arrives glued inside the
#: row. Measured live 2026-08-11 (run 2026-08-10_0002, auditor REPRO): the story prompt's first
#: composer row came back as "write me roughly 300 words of continuous prose about a lighthouse
#: keeper 7,988 tokens who " — 73 characters of the real prompt, the counter, the next word.
#: SCREEN-SIDE ONLY: ledger keys are folded without this, so an operator who genuinely types
#: "7,988 tokens" keeps their turn verbatim, and the sweep's copy is stripped only before it is
#: ASKED ABOUT (``owned_by_ledger``), never before anything is WRITTEN.
_SCREEN_TOKEN_COUNTER = re.compile(r"\s*\b\d[\d,]*\s+tokens?\b")


def _screen_key(text: str) -> str:
    """The fold a SCREEN row gets before the ledger is asked whether it owns the row:
    ``_ws_fold`` plus the counter chrome above. The ledger side is never stripped — the
    submitted text is the authority and stays byte-faithful."""
    return _ws_fold(_SCREEN_TOKEN_COUNTER.sub(" ", (text or "").strip()))


def _shingles(text: str) -> set:
    return {text[i:i + _STALE_SHINGLE_N] for i in range(max(0, len(text) - _STALE_SHINGLE_N + 1))}


def _word_anchored_in(needle: str, haystack: str) -> bool:
    """True when ``needle`` occurs in ``haystack`` starting at a word boundary (both already
    alnum-folded, so words are space-separated). The boundary is what keeps a genuine short
    reply safe when an earlier turn merely contains the same letters mid-word."""
    start = 0
    while True:
        k = haystack.find(needle, start)
        if k < 0:
            return False
        if k == 0 or haystack[k - 1] == " ":
            return True
        start = k + 1


def _stale_representation_tier(chat_id: str, norm: str):
    """``"A"`` / ``"B"`` when the candidate is a stale re-presentation of ANY stored
    assistant turn, else ``None``. Reads the chat's own file (the FULL corpus, not the
    4000-char dedup ring) — the same read-only discipline ``_last_assistant_body`` already
    runs per guarded candidate. Never raises: any doubt means no gate.

    The GROWTH-SHAPED exemption runs first (see the comment block above): a candidate that
    is the LAST stored turn still growing is the fork's business, never staleness. A
    candidate merely ws-EQUAL to the last body is not growth — it is that turn's
    re-presentation, and Tier A judges it."""
    try:
        rec = read_chat(chat_id)
    except Exception:
        rec = None
    turns = [t for t in ((rec or {}).get("turns_detail") or []) if t.get("role") == "assistant"]
    cand_ws = _ws_fold(norm)
    cand_al = _alnum_fold(norm)
    if not cand_al or not turns:
        return None
    last_body = (turns[-1].get("text") or "").strip()
    if last_body and cand_ws != _ws_fold(last_body):
        from .cli import claude_store_grow     # lazy: the arming module itself owns the test
        if claude_store_grow._text_compatible(last_body, norm):
            return None                        # the current turn still growing — the fork's
    cand_sh = None
    for t in turns:
        body = (t.get("text") or "").strip()
        if not body:
            continue
        # Tier A, equality arm: a re-wrapped full re-append. The 40-char floor is the
        # run-0005 discipline: below it a re-wrap is as likely accidental as real (the
        # ``The keeper\nsmiled.`` pin — short candidates append, never silently drop).
        if len(cand_ws) >= _STALE_MIN and cand_ws == _ws_fold(body):
            return "A"
        # Tier A, fragment arm: STRICT word-anchored containment — a verbatim torn fragment
        # of a longer stored turn (equality is the equality arm's job, so a <40-char
        # re-wrap-equal is never convicted here). A verbatim phrase is never an accident,
        # so the floor is 3 chars (the ``Exp`` / ``it 20:36, …`` evidence classes).
        body_al = _alnum_fold(body)
        if len(cand_al) >= _STALE_FRAG_MIN and len(cand_al) < len(body_al) \
                and _word_anchored_in(cand_al, body_al):
            return "A"
        if len(cand_al) >= _STALE_TIER_B_MIN and len(body_al) >= _STALE_TARGET_MIN:
            if cand_sh is None:
                cand_sh = _shingles(cand_al)
            if cand_sh and len(cand_sh & _shingles(body_al)) / len(cand_sh) \
                    >= _STALE_SHINGLE_COVER:
                return "B"                                 # Tier B: shingle overlap
    return None


def append_assistant_message(pane: dict, text: str, *, now=None, source=None, turn_pos=None) -> dict:
    """Append one assistant reply (Phase 2), deduped per chat by content hash + fragment.

    Skips empty text, any reply whose exact hash already appears in this chat (a re-read /
    repaint re-surfaces the same reply), and any reply that is a SUBSTRING of a reply already
    logged (an older partial render of a turn we captured in full). The per-chat dedupe state
    (a hash set + a bounded ring of recent texts) lives in ``_DEDUP_CACHE``, seeded from the chat's
    own .md — so an append does ZERO registry I/O. Returns ``{ok, chat_id, path, appended, skipped?}``.

    The gate ORDER is the correctness, and every step but the fork is identical for every CLI:

      0. normalise — ``candidate`` = text rstripped of newlines, ``norm`` = stripped; empty → skip
      1. resolve the chat (``chat_for_pane``)
      2. size backstop (``_APPEND_SIZE_CAP``)
      3. resolve the store module — ``STORES.get(source, DEFAULT)``, the ONLY per-source lookup
      4. the chat's dedup bucket + the candidate's digest
      5. exact-hash gate → ``skipped:"duplicate"``   ┐ MUST run before the fork: a pure repaint
      6. fragment gate   → ``skipped:"fragment"``    ┘ or a shorter partial is dropped here,
                                                       never "replaced" from a stale capture
      7. stale-representation gate — unless the module proves this candidate is forward
         growth its own fork can consume; stale scroll-back/repaint candidates stop here
      8. FORK — the module's ``write_turn`` makes the source's append/replace decision:
         ``DEFAULT`` (claude_store) APPENDs — the pre-split behaviour, kept by the CLIs that
         emit incremental turns (codex/grok/qwen/hermes/opencode/None — each flips only with
         its own validation card's evidence); ``kimi_store`` REPLACEs the last assistant
         section when ``turn_pos`` identifies the candidate as that same turn still growing;
         ``claude_store_grow`` delegates to kimi's mechanics behind a torn-window
         never-shrink guard (claude streams — run 2026-07-24_0003; see the module's
         docstring). ``turn_pos`` is opaque here: computed by the sweep walk, consumed only
         by a position-anchoring module.
    """
    if text is None or not str(text).strip():
        return {"ok": False, "appended": False, "skipped": "empty"}
    # THE CLEAN SPLIT (card section 4, acceptance item 3) — one chain-integrity stage, and it runs
    # HERE because this is the one seam every assistant writer passes through: the sweep, the
    # assistant-only lane, and all nine per-CLI store modules, whose fork happens further down
    # this same function. Rendered tool and code rows are routed out of the conversation to the
    # stores that own them; a row two owners claim is quarantined as `unknown` rather than
    # guessed. Before this stage the product had no routing step at all and the split was enforced
    # only by a corpus CHECK — which is how three CLIs came to leak 34 / 30 / 7 code rows into
    # conversation with the defect recorded rather than fixed.
    #
    # BEFORE THE DEDUP GATES, deliberately: the hash and fragment gates then compare PROSE with
    # prose, so a reply whose only difference between two captures is a tool row stops reading as
    # a new turn. `chain.route_output` is fence-aware — a diff the model writes into its own ```
    # block is the model answering, and routing it away would delete the answer.
    routed = chain.route_output(str(text).rstrip("\n"))
    candidate = routed.conversation
    norm = candidate.strip()
    with _LOCK:
        when = now or timekeeper.now_local()
        info = chat_for_pane(pane, now=when)
        if not info.get("ok"):
            return {**info, "appended": False}
        chat_id, path = info["chat_id"], info["path"]
        chain.record_routing(chat_id, routed, source=source)
        if not norm:
            # The whole block was furniture. Not an error and not a loss: it belongs to
            # tool_calls/code_history, which read the same capture through their own extractors.
            return {"ok": True, "chat_id": chat_id, "path": path, "appended": False,
                    "skipped": "routed", "routed": dict(routed.counts)}
        # Backstop against a runaway chat (dedup window is bounded — see the note below): once a chat
        # file passes the hard cap, stop appending. Prevents the 555 MB / OOM failure regardless of
        # whether dedup catches every re-presented turn.
        try:
            if path and os.path.exists(path) and os.path.getsize(path) >= _APPEND_SIZE_CAP:
                # ITEM 10 — THE DECISION IS ROLLOVER, NOT A DURABLE QUEUE, AND IT IS NOW BUILT.
                #
                # The card allows either. They are not equivalent, because the two sides differ in
                # where the turn still EXISTS after a refusal:
                #
                #   * a USER turn's source is ptyd's input ledger, which is bounded and discards by
                #     retention. Once it rolls past, the turn is gone from the wire — so the
                #     consumer's sidecar queue is the only thing that can hold it, and that is why
                #     that side has one.
                #   * an ASSISTANT turn's source is the pane's own scrollback, which the sweep
                #     re-reads every tick — so it is re-offered rather than lost in flight.
                #
                # THAT SOURCE IS BOUNDED TOO, AND THIS NOTE USED TO SAY IT WAS NOT. It claimed the
                # reply is re-offered "indefinitely" and that "nothing is lost", on the strength of
                # 3 of 3 re-offers — measured with NO intervening pane output, which is precisely
                # the condition in which the bound cannot bite. ptyd's ring is a 2 MiB FIFO that
                # evicts oldest-first (pty_terminal/ptyd/session.py:231-234), and the archive
                # readers take the whole ring: `capture(..., scrollback=...)` selects
                # `render="strip"` (daemon.py:413), which is the one render path that does NOT
                # truncate. Measured on the real ring: the reply survives 256 KiB and 1 MiB of
                # further output and is GONE by 2 MiB.
                #
                # (The 256 KiB `_RENDER_TAIL_BYTES` cut at daemon.py:147 is a different, tighter
                # bound on `render="screen"` — the visible-grid readers. It is not the archive
                # path, and naming it here would state the wrong number.)
                #
                # SO THE CURRENT STATE IS NOT "THE DESTINATION CANNOT ACCEPT YET". It is permanent
                # silent loss of assistant replies on any chat at the cap, on a timer set by pane
                # throughput. A busy pane clears 2 MiB in minutes. Deferring is defensible;
                # describing it as lossless was not, and the deferral was justified by exactly that
                # sentence.
                #
                # THE DECISION IS UNCHANGED, because the bound cuts against a queue too: a queue
                # would hold a second copy of something the pane still has for as long as the pane
                # still has it, and would then have to drain into the same full file. Rollover
                # fixes the actual constraint — give the chat a fresh file and the very next sweep
                # offer lands, inside the window where the reply is still in the ring.
                #
                # AND THAT IS WHAT HAPPENS HERE NOW. `_roll_chat` closes this segment, opens the
                # next one and moves the pane mapping onto it; the append below then proceeds
                # against the fresh file and this reply is stored, not lost. The routing record a
                # few lines up is attributed to the OLD segment — it is a bounded diagnostic
                # window over the CAPTURE, not transcript data, and re-recording it against the
                # new id would double-count the same spans.
                rolled = _roll_or_refuse(chat_id, pane, when)
                if rolled is not None:
                    chat_id, path = rolled["chat_id"], rolled["path"]
                else:
                    # The roll could not help (design R4) or failed (R5) — the pre-rollover
                    # behaviour, which is the honest floor: the reply stays in the ring and the
                    # next sweep re-offers it, retrying the roll.
                    #
                    # THROTTLED, AND THIS SITE NEEDS IT MORE THAN THE OTHERS. The comment above is
                    # the proof: the reply is re-offered by every sweep for as long as the pane is
                    # open and the chat is full, so an unconditional warning here is UNBOUNDED —
                    # roughly 11,000 identical lines a day per capped pane, forever. Measured 20
                    # lines for 20 re-offers before this.
                    #
                    # Third time this defect appeared on this card: item 8 closed it for the
                    # aggregate consumer line, item 5's eviction warning had it, and I wrote it
                    # again here in the same commit as item 5's fix. The user-path sibling is left
                    # unthrottled deliberately — it fires once per SEND, bounded by how fast a
                    # person types, and there is no re-offer loop behind it.
                    #
                    # The counter USED to be `size_cap_refusals`, which counted a thing that no
                    # longer happens on the success path. It counts roll FAILURES now (design R6),
                    # in the same evictable per-chat home — a bare module dict with no reaper was
                    # Phase 5 item 6 and is not being rebuilt here.
                    _per = _DEDUP_CACHE.setdefault(chat_id, {})
                    _n = int(_per.get("roll_failures") or 0) + 1
                    _per["roll_failures"] = _n
                    if _n == 1 or _n % 100 == 0:
                        log.warning("chat %s is at the %d-byte append cap and could NOT roll — "
                                    "assistant turn not recorded, %d failure(s) so far: %r",
                                    chat_id, _APPEND_SIZE_CAP, _n, str(text)[:120])
                    return {"ok": True, "chat_id": chat_id, "path": path,
                            "appended": False, "skipped": "size_cap"}
        except OSError:
            pass
        store_mod = STORES.get(source, DEFAULT)   # the ONLY per-source lookup in the main store
        digest = hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()
        # Keep the FULL exact-hash set for the chat (not a 200-window). A repaint TUI re-presents its
        # whole tail every poll, so a chat with >200 messages would push old hashes out of a small
        # window and re-append them every sweep — the 68% qwen duplication. The chat file is
        # hard-capped (_APPEND_SIZE_CAP), so the message count — and thus the set — is bounded.
        bucket = dedup_bucket(chat_id, "assistant", lambda: _seed_assistant(chat_id))
        if digest in bucket["hashes"]:
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "duplicate"}
        if any(norm in prev for prev in bucket["recent"]):   # older partial of a turn already logged
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "fragment"}
        # The append-fork staleness gate (see above): armed by the store module — never by an
        # `if source ==` fork. A candidate that re-presents an earlier turn dies before the fork.
        #
        # One narrow capability composes that ordering with a downstream forward-overlap merge:
        # the final OpenCode screen can be 90%+ the stored body's tail AND carry the novel ending.
        # Tier B quite correctly calls that text substantially overlapping, but rejecting it here
        # makes the module's positively convicted tail-chain merge unreachable. A module may
        # exempt only a candidate its own fork positively identifies as forward growth. The
        # OpenCode capability
        # delegates to codex_store's SAME predicate the writer uses (same position, >=200 exact
        # tail/head bytes, at most one glyph with a 32-byte exact resync, non-empty novel suffix);
        # stationary/backward repaints still hit the tiers, and modules without the capability
        # are byte-for-byte unchanged.
        if getattr(store_mod, "STALE_REPRESENTATION_GATE", False):
            exempt = getattr(store_mod, "stale_representation_exempt", None)
            is_forward_growth = bool(callable(exempt) and exempt(
                CTX, chat_id, bucket, norm, turn_pos,
            ))
            tier = None if is_forward_growth else _stale_representation_tier(chat_id, norm)
            if tier:
                return {"ok": True, "chat_id": chat_id, "path": path,
                        "appended": False, "skipped": "stale-representation", "tier": tier}
        return store_mod.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                    path=path, turn_pos=turn_pos)


# --- provider-sourced assistant turns (identity-keyed, no content dedup) -----------------
#
# The vendor JSONL path (provider transcript source, claude first). These turns arrive TYPED —
# claude wrote each one down as an assistant text block — so none of the screen path's defences
# apply, and running them here would re-introduce the exact defect the provider path exists to
# close:
#
#   * NO chain.route_output: the router is a regex over rendered rows. A reply whose PROSE quotes
#     `● Bash(git status)` is prose by the vendor's own typing; routing it would delete the answer
#     — the quoting failure class, in the other direction.
#   * NO content-hash / fragment / stale-representation gates: those exist because the screen
#     re-presents the same pixels every sweep. A provider record arrives exactly once, and two
#     genuinely identical replies are two turns (the screen path's dedup would silently drop the
#     second — the reason this is not routed through append_assistant_message).
#
# What replaces them is IDENTITY: the caller (chat_history/provider_coordinator.py, the only
# intended caller) keys each logical reply by its provider-side turn ordinal, and the
# `provider#seq` marker in the section heading makes that identity durable — seeded back from the
# .md exactly like the user path's ledger keys, so a restart (or a lost coordinator cursor)
# replays into a refusal instead of a duplicate.

#: One JSON per chat holding, per provider turn seq, the EXACT assistant record uuids backing
#: that logical reply — the card's identity key, durable beside the .md the same way chain.py's
#: routing quarantine is. The heading's ``provider#seq`` marker stays the human-readable half
#: (and the fallback replay key when this sidecar is lost); the uuids are the authoritative one.
_PROVIDER_IDENTITY_DIR = "_provider_identity"


def _provider_identity_path(chat_id: str):
    return _safe(_PROVIDER_IDENTITY_DIR, f"{chat_id}.json")


def _load_provider_identity(chat_id: str) -> dict:
    try:
        raw = json.loads(_provider_identity_path(chat_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"turns": {}}
    turns = raw.get("turns") if isinstance(raw, dict) else None
    if not isinstance(turns, dict):
        return {"turns": {}}
    clean = {}
    for seq, entry in turns.items():
        uuids = entry.get("uuids") if isinstance(entry, dict) else None
        kept = {"uuids": [u for u in (uuids or []) if isinstance(u, str)]}
        # The reply→prompt alignment rides the same entry (the coordinator's matched ledger
        # turn, recorded at append time). Pass it through when well-typed; a legacy entry
        # simply lacks it and readers treat that turn as unaligned, never guessed.
        if isinstance(entry, dict):
            aligned_seq = entry.get("input_seq")
            if isinstance(aligned_seq, int) and not isinstance(aligned_seq, bool) \
                    and aligned_seq >= 1:
                kept["input_seq"] = aligned_seq
                kept["input_source"] = str(entry.get("input_source") or "")
        clean[str(seq)] = kept
    return {"turns": clean}


def _save_provider_identity(chat_id: str, data: dict) -> None:
    path = _provider_identity_path(chat_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, data)


def _seed_provider_keys(chat_id: str) -> set:
    """The ``provider#seq`` markers this chat's ASSISTANT sections already hold, from the .md.

    The assistant twin of ``_seed_ledger_keys``, surviving the same event (a restart losing the
    in-process cache and the coordinator's cursor with it) for the same reason: the identity is
    on disk, in the heading, where no text comparison is needed to recognise a replay."""
    carried, own = _chain_turns(chat_id)
    out: set = set()
    for t in carried + own:
        if t.get("role") == "assistant" and t.get("source") and t.get("input_seq") is not None:
            out.add(f"{t['source']}#{t['input_seq']}")
    return out


def provider_turn_alignment(chat_id: str) -> dict:
    """The durable reply→prompt alignment this chat's provider turns were written under.

    ``{turn_seq: {"input_seq": <ledger seq>, "input_source": <ingress door>}}`` — the exact
    ledger turn the coordinator aligned each written provider reply to, recorded in the
    identity sidecar at append time. READ-ONLY; ``{}`` for an unknown chat, a missing sidecar,
    or any entry written before the alignment was recorded — a turn absent here is unaligned
    for display purposes, and the caller must leave its position untouched rather than guess.
    """
    if not chat_id or not isinstance(chat_id, str):
        return {}
    try:
        turns = _load_provider_identity(chat_id)["turns"]
    except Exception:  # noqa: BLE001 — a display join must never break the serve
        return {}
    out: dict = {}
    for seq, entry in turns.items():
        try:
            turn_seq = int(seq)
        except (TypeError, ValueError):
            continue
        input_seq = entry.get("input_seq")
        if isinstance(input_seq, int) and not isinstance(input_seq, bool) and input_seq >= 1:
            out[turn_seq] = {"input_seq": input_seq,
                             "input_source": str(entry.get("input_source") or "")}
    return out


def append_provider_assistant_message(pane: dict, text: str, *, provider: str, turn_seq: int,
                                      record_uuids, now=None, aligned_seq=None,
                                      aligned_source=None) -> dict:
    """Append ONE logical provider reply, keyed on EXACT RECORD IDENTITY.

    ``record_uuids`` — the assistant record uuids backing this logical reply — are the card's
    identity key and the primary gate: a uuid already durably credited to a stored turn refuses
    the write (``replayed_identity``), no matter what seq it arrives under. ``turn_seq`` (the
    group's ordinal in the session JSONL, deterministic across restarts) is the durable
    SECONDARY key: it lives in the section heading and the identity sidecar, so replay is
    refused even when both the coordinator cursor and the sidecar are lost. Repeated identical
    TEXT under two different identities is two turns and both are stored. Returns
    ``{ok, chat_id, path, appended, skipped?}``.

    ``aligned_seq``/``aligned_source`` name the committed ledger turn the coordinator aligned
    this reply to. They ride the identity SIDECAR only (never the .md heading, which keeps its
    exact provenance bytes), and they exist so the SERVED conversation can pair this reply with
    its own prompt instead of inheriting the append order — the file stays append-only evidence.
    """
    if text is None or not str(text).strip():
        return {"ok": False, "appended": False, "skipped": "empty"}
    uuids = [u for u in (record_uuids or []) if isinstance(u, str) and u]
    if not uuids:
        return {"ok": False, "appended": False, "skipped": "no_identity"}
    candidate = str(text).rstrip("\n")
    norm = candidate.strip()
    with _LOCK:
        when = now or timekeeper.now_local()
        info = chat_for_pane(pane, now=when)
        if not info.get("ok"):
            return {**info, "appended": False}
        chat_id, path = info["chat_id"], info["path"]
        try:
            if path and os.path.exists(path) and os.path.getsize(path) >= _APPEND_SIZE_CAP:
                rolled = _roll_or_refuse(chat_id, pane, when)
                if rolled is not None:
                    chat_id, path = rolled["chat_id"], rolled["path"]
                else:
                    log.warning("chat %s is at the %d-byte append cap and could NOT roll — "
                                "provider turn %s#%s not recorded",
                                chat_id, _APPEND_SIZE_CAP, provider, turn_seq)
                    return {"ok": True, "chat_id": chat_id, "path": path,
                            "appended": False, "skipped": "size_cap"}
        except OSError:
            pass
        per_chat = _DEDUP_CACHE.setdefault(chat_id, {})
        seen = per_chat.get("provider_keys")
        if seen is None:
            seen = per_chat["provider_keys"] = _seed_provider_keys(chat_id)
        key = f"{provider}#{int(turn_seq)}"
        identity = _load_provider_identity(chat_id)
        if str(int(turn_seq)) in identity["turns"] or key in seen:
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "replayed_seq", "turn_seq": int(turn_seq)}
        known = {u for entry in identity["turns"].values() for u in entry["uuids"]}
        if any(u in known for u in uuids):
            # A record uuid backs at most ONE stored logical reply — the identity rule itself.
            return {"ok": True, "chat_id": chat_id, "path": path, "appended": False,
                    "skipped": "replayed_identity", "turn_seq": int(turn_seq)}
        _append_section(chat_id, f"{timekeeper.now_local_label(when)} - assistant [{key}]",
                        candidate)
        # Identity is acknowledged only once the turn is durable — same at-most-once-never-none
        # ordering as the user path, same reason. Sidecar after section: a crash between the
        # two replays into the seq/uuid refusals above, never a duplicate.
        seen.add(key)
        entry = {"uuids": uuids}
        if isinstance(aligned_seq, int) and not isinstance(aligned_seq, bool) \
                and aligned_seq >= 1:
            entry["input_seq"] = aligned_seq
            entry["input_source"] = str(aligned_source or "")
        identity["turns"][str(int(turn_seq))] = entry
        _save_provider_identity(chat_id, identity)
        # Defensive cross-path stitch: register the digest with the SCREEN path's dedup bucket,
        # so if the sweep is ever (wrongly) re-armed for this pane it re-presents this reply into
        # a refusal rather than a duplicate. Costs a set entry; changes nothing for this path.
        digest = hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()
        bucket = dedup_bucket(chat_id, "assistant", lambda: _seed_assistant(chat_id))
        bucket["hashes"].add(digest)
        return {"ok": True, "chat_id": chat_id, "path": path, "appended": True,
                "provider": provider, "turn_seq": int(turn_seq)}


def extend_provider_assistant_message(pane: dict, text: str, *, provider: str, turn_seq: int,
                                      record_uuids, previous_len: int, now=None) -> dict:
    """Grow an already-written provider reply whose turn gained MORE text records later.

    The ordinary life of a turn is one settled write. This door exists for the measured
    exception — a reply paused mid-turn behind a long tool run settles, then continues. When
    the chat's LAST assistant section is still this turn, the concatenation relation holds (the
    new text extends the stored body) and the section is rewritten in place, so the turn stays
    ONE reply (mode ``replace``). THE STEP-ORDERED LANE'S VARIANT (antigravity, rework #2): a
    late fragment can sort AHEAD of the stored body, so the new text is NOT an extension — when
    the marker identity holds AND the sidecar proves the turn's identity only GREW (every
    previously credited record uuid is still present), the whole section is rewritten with the
    re-ordered text (mode ``rewrite``), and the turn still stays ONE reply. A replay of ANY
    completed extend (crash after the durable write, before the coordinator's cursor save —
    the identical extend returns with a stale ``previous_len``) is skipped ``unchanged`` on
    IDENTITY before any text comparison: every record uuid the extend presents is already
    credited to this turn in the sidecar — exact in normal flow, where a genuine extend
    always presents at least one uncredited uuid, and the only gate that sees the
    continuation case, whose remainder is only PART of the candidate (rework #4; the
    same-marker text guard of rework #3 remains for a replay whose sidecar was lost).
    Between those two saves sits one more crash window (rework #5): the continuation SECTION
    durable, its new uuids NOT — the replay then looks like a genuine extend to identity and
    like nothing to text. The reconstruction guard closes it: the turn's own sections,
    gathered by their marker, already joining to exactly the candidate IS the completed
    write, so the sidecar is healed and the replay skipped; and the rewrite above is
    restricted to a turn with exactly ONE section, since replacing a continuation remainder
    with the whole candidate would duplicate the sections before it.
    If something landed after it, the remainder past ``previous_len`` (what the
    coordinator wrote before — a length, so the cursor never has to hold a copy of the reply)
    is appended as a continuation under the same ``provider#seq`` marker — chronologically
    honest, and the replay seed treats both sections as the one key they are.
    """
    if text is None or not str(text).strip():
        return {"ok": False, "appended": False, "skipped": "empty"}
    uuids = [u for u in (record_uuids or []) if isinstance(u, str) and u]
    candidate = str(text).rstrip("\n")
    norm = candidate.strip()
    with _LOCK:
        when = now or timekeeper.now_local()
        info = chat_for_pane(pane, now=when)
        if not info.get("ok"):
            return {**info, "appended": False}
        chat_id, path = info["chat_id"], info["path"]

        def _grow_identity():
            """The turn's identity GROWS with it: the sidecar entry ends up holding every
            record uuid backing the final text, so a later replay of any of them refuses."""
            identity = _load_provider_identity(chat_id)
            entry = identity["turns"].setdefault(str(int(turn_seq)), {"uuids": []})
            entry["uuids"] = list(dict.fromkeys([*entry["uuids"], *uuids]))
            _save_provider_identity(chat_id, identity)

        # THE IDENTITY REPLAY GUARD COMES FIRST (rework #4): every record identity this extend
        # presents is ALREADY credited to this turn in the durable sidecar → the extend is a
        # replay of a completed write (crash after the durable write, before the coordinator's
        # cursor save), whatever SHAPE the write took — a same-section replace/rewrite OR a
        # continuation appended after a later turn. A text-equality guard cannot see the
        # continuation case (the continuation's remainder is only PART of the candidate), so
        # identity, not text, is the gate — and it is exact in normal flow, where every
        # genuine extend presents at least one uuid not yet credited. An extend with NO uuids
        # is exempt (identity cannot judge it — the text paths below decide, as before).
        credited = set(_load_provider_identity(chat_id)["turns"]
                       .get(str(int(turn_seq)), {}).get("uuids") or [])
        if uuids and credited and set(uuids) <= credited:
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "unchanged"}
        # IDENTITY FIRST, content second (re-audit finding 4): the last section is rewritable
        # ONLY when its own heading marker says it IS this turn — a DIFFERENT turn whose body
        # happens to be a prefix of the candidate must never be overwritten (live shape: two
        # turns with the same short reply, then the first one grows). The prefix relation
        # (force=False) then remains as the content sanity on top of the identity.
        #
        # THE TEXT REPLAY GUARD (rework #3), for the replay the identity guard cannot see: the
        # sidecar lost while the chat file survived. The section already holding exactly this
        # text under exactly this marker is the completed write: skip it, whatever the uuid
        # sets say — and credit any presented records on the way out (rework #5), so a
        # recognised completed write leaves the sidecar REFLECTING it.
        if _last_assistant_marker(chat_id) == (provider, int(turn_seq)) \
                and _last_assistant_body(chat_id) == norm:
            if uuids:
                _grow_identity()
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "unchanged"}
        # THE RECONSTRUCTION REPLAY GUARD (rework #5): a crash AFTER a continuation section was
        # appended but BEFORE the sidecar saved its new uuids leaves the identity guard blind
        # (an uncredited uuid is presented, so it looks like a genuine extend) and the text
        # guard blind (the last section holds only the continuation's remainder — PART of the
        # candidate). The durable .md is the source of truth the sidecar only indexes: this
        # turn's OWN sections, gathered by their marker and unfenced (rework #6 — the store
        # escapes heading-shaped body lines, so only the LOGICAL text can equal the
        # candidate), already joining to exactly the candidate IS the completed write,
        # wherever those sections sit. Heal the sidecar — the save the crash took — and
        # skip: restart re-appends nothing.
        turn_bodies = _assistant_marker_bodies(chat_id, provider, int(turn_seq))
        if turn_bodies and "\n\n".join(turn_bodies) == norm:
            if uuids:
                _grow_identity()
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "unchanged"}
        if _last_assistant_marker(chat_id) == (provider, int(turn_seq)) \
                and _replace_last_assistant_section(chat_id, candidate, norm, force=False):
            _grow_identity()
            return {"ok": True, "chat_id": chat_id, "path": path, "appended": True,
                    "provider": provider, "turn_seq": int(turn_seq), "mode": "replace"}
        # THE STEP-ORDERED LANE'S LATE FRAGMENT (antigravity, rework #2): a fragment with a
        # LOWER step_index landed after the turn settled, so the turn's step-ordered text is
        # NOT an extension of the stored body and the prefix relation can never prove
        # same-turn — the fall-through below would append the already-stored tail a second
        # time and drop the new fragment (the auditor's REPRO: two 'second', zero 'first').
        # The identity sidecar is the proof the prefix relation cannot be: every uuid the
        # turn was already credited with is still present in THIS write — growth, never a
        # different reply under the same marker — and only then is the whole section
        # rewritten (kimi's force door: same-turn identity established by the caller).
        # The rewrite is sound ONLY when the section it replaces IS the turn's whole stored
        # text (exactly ONE section under this marker, rework #5): replacing a CONTINUATION
        # section with the whole candidate would duplicate the sections before it — a turn
        # already continued past a later turn grows through the remainder slice below, which
        # appends just the new tail.
        if _last_assistant_marker(chat_id) == (provider, int(turn_seq)):
            previous = set(_load_provider_identity(chat_id)["turns"]
                           .get(str(int(turn_seq)), {}).get("uuids") or [])
            if previous and previous.issubset(set(uuids)) and len(turn_bodies) == 1 \
                    and _replace_last_assistant_section(chat_id, candidate, norm, force=True):
                _grow_identity()
                return {"ok": True, "chat_id": chat_id, "path": path, "appended": True,
                        "provider": provider, "turn_seq": int(turn_seq), "mode": "rewrite"}
        try:
            prev_len = max(0, int(previous_len))
        except (TypeError, ValueError):
            prev_len = 0
        remainder = candidate[prev_len:].strip() if prev_len <= len(candidate) else ""
        if not remainder:
            return {"ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "unchanged"}
        key = f"{provider}#{int(turn_seq)}"
        _append_section(chat_id, f"{timekeeper.now_local_label(when)} - assistant [{key}]",
                        remainder)
        _grow_identity()
        per_chat = _DEDUP_CACHE.setdefault(chat_id, {})
        seen = per_chat.get("provider_keys")
        if seen is not None:
            seen.add(key)
        return {"ok": True, "chat_id": chat_id, "path": path, "appended": True,
                "provider": provider, "turn_seq": int(turn_seq), "mode": "continuation"}


# --- assistant capture from parsed transcripts (Phase 2) ---------------------
#
# Both the durable-JSONL reader (observatory.transcript._format) and the PTY parser
# (observatory.pty_transcript.parse) emit the SAME role-marker line stream the History UI
# renders: a "● assistant" / "❯ user" marker line begins a block, the lines until the next
# marker are its content, and tool/result calls show as "[tool: …]" / "[result: …]" lines.
_MARK_USER = "❯ user"        # "❯ user"
_MARK_ASST = "● assistant"   # "● assistant"
_TOOLLINE_RE = re.compile(r"^\[(?:tool|result):")

# TUI CHROME — the pending-input BOX every modern agent CLI draws at the bottom of its screen:
#
#     ╭──────────────────────────────────────────╮
#     │ > push to main also                      │
#     ╰──────────────────────────────────────────╯
#
# Those rows are NOT a role-marked block, so a parser that has an assistant turn open when the
# sweep fires appends them to it — and the operator's keystrokes get stored under `● assistant`,
# attributed to the model that received them (the misattribution half of this defect; reproduced
# live on claude pane c150af046517 and grok pane 3c0711371ef1). They are dropped here, in the
# SHARED extractor, rather than in each per-CLI parser: the box is chrome common to all of them,
# and the text inside it has not been SENT yet — the parser emits a proper `❯ user` marker for it
# the moment it is submitted, and THAT is what gets stored.
#
# Both patterns are deliberately narrow so real prose can never match: a frame row is box-drawing
# characters and nothing else, and an input row is a vertical border whose first content character
# is a prompt glyph.
_BOX_FRAME_RE = re.compile(r"^[╭╮╰╯├┤┌┐└┘┏┓┗┛╔╗╚╝][─━═\-\s╭╮╰╯├┤┌┐└┘┏┓┗┛╔╗╚╝]*$")
_BOX_INPUT_RE = re.compile(r"^[│┃|]\s*[>❯＞]\s")


def _is_chrome(stripped: str) -> bool:
    """True for a pending-input BOX row (frame or prompt line) — never anyone's message."""
    return bool(_BOX_FRAME_RE.match(stripped) or _BOX_INPUT_RE.match(stripped))


def is_trusted_source(source) -> bool:
    """True if `source` is a STABLE parsed-transcript source we trust to append assistant
    prose (config.CHAT_HISTORY_ASSISTANT_SOURCES — durable JSONL kinds by default)."""
    from observatory import config
    if not getattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", True):
        return False
    trusted = getattr(config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("claude", "codex"))
    return bool(source) and source in trusted


def _extract_blocks(lines) -> list:
    """Pull the ORDERED ``[(role, text)]`` block list out of a role-marker line stream.

    A ``● assistant`` / ``❯ user`` marker opens a block; the lines until the next marker are its
    content. Tool/result marker lines and pending-input box chrome (``_is_chrome``) are dropped,
    and empty blocks are discarded. Content before the first marker belongs to no role and is
    never collected — an unmarked line can therefore not be attributed to anybody.

    Order is preserved across BOTH roles, which is what lets the sweep write a user turn and the
    reply that followed it into the chat file in the order they actually happened.
    """
    blocks: list = []
    role = None   # None = between blocks; "user"/"assistant" = collecting that role's content
    buf: list = []

    def _commit():
        nonlocal role, buf
        if role is not None:
            body = "\n".join(buf).strip("\n")
            if body.strip():
                blocks.append((role, body))
        role, buf = None, []

    for ln in lines or []:
        s = str(ln)
        if s == _MARK_ASST or s == _MARK_USER:
            _commit()
            role = "assistant" if s == _MARK_ASST else "user"
            continue
        if role is None:
            continue
        stripped = s.strip()
        if _TOOLLINE_RE.match(stripped) or _is_chrome(stripped):
            continue
        buf.append(s)
    _commit()
    return blocks


def _extract_assistant_blocks(lines) -> list:
    """The assistant PROSE blocks of a role-marker line stream (thin view over ``_extract_blocks``).

    Kept as its own name because it is the contract ``sync_assistant_messages`` — and the opencode
    screen parser's tests — are written against.
    """
    return [text for role, text in _extract_blocks(lines) if role == "assistant"]


def sync_assistant_messages(pane: dict, lines, *, source=None, now=None) -> dict:
    """Append any NEW assistant prose from a parsed transcript `lines` stream.

    Read-path Phase-2 entry point: the History endpoint hands us the same parsed lines it
    renders plus their `source`. We append assistant prose ONLY for a trusted (stable) source
    — a missing/None/untrusted `source` is refused here, not just at the call site, so the
    helper can't be misused to write repaint-polluted scrape text. Extracts the assistant
    prose blocks and appends the ones not already logged (hash + fragment dedupe in
    ``append_assistant_message``). Idempotent — re-reading the same transcript appends nothing
    new. Returns ``{ok, appended, chat_id?, skipped?}``.
    """
    if not is_trusted_source(source):
        return {"ok": False, "appended": 0, "skipped": f"untrusted-source:{source}"}
    blocks = _extract_assistant_blocks(lines)
    if not blocks:
        return {"ok": True, "appended": 0}
    when = now or timekeeper.now_local()
    appended = 0
    chat_id = None
    for body in blocks:
        r = append_assistant_message(pane, body, now=when, source=source)
        if r.get("chat_id"):
            chat_id = r["chat_id"]
        if r.get("appended"):
            appended += 1
    return {"ok": True, "appended": appended, "chat_id": chat_id}


# --- user capture from parsed transcripts: the ORDINAL identity rule ----------
#
# A user turn typed STRAIGHT INTO a pane (an operator taking over a crew pane, an engine writing
# directly) is dropped on the floor unless something reconciles it: the sweep parses the `❯ user`
# markers, and if it throws them away only the obs send box (`append_user_message`) ever writes a
# user turn. Chats then read as a wall of replies answering questions nobody appears to have asked
# — live evidence chat_20260802_153730_08eca863.md, a codex talk missing both of its prompts.
#
# The naive fix — call append_user_message for every user block the sweep sees — is WRONG, and not
# subtly so: that function has no dedup at all, and a user message stays on screen for minutes, so
# it would re-append ~8×/minute until the text scrolled away. Nor can that be repaired by hashing
# the text the way assistant turns are deduped: assistant text repeating is almost always a
# repaint, but USER text repeating is usually genuine — "yes", "continue", the same instruction
# sent twice are each a real, distinct turn. Content can not tell "the sweep saw this line again"
# apart from "the operator said it again".
#
# THE RULE: a user turn's identity is its ORDINAL POSITION in the pane's user-turn sequence, not
# its text.
#
#   Let W be the true sequence of user turns the pane has received. The chat file holds V, an
#   image of a PREFIX of W. A screen capture yields U, a contiguous SUFFIX of W (the visible
#   window — a TUI scrolls off the TOP, never the middle). So V's tail and U's head describe the
#   SAME turns. Find the overlap length k = the largest k where V's last k align with U's first k,
#   and append exactly U[k:]. Everything at a position we already hold is skipped no matter what
#   it says; everything past it is written no matter what it says.
#
# Alignment of one pair is prefix-tolerant in either direction (`_pair_matches`) because a capture
# can hold a half-rendered turn, and because the send box stores the exact text it SENT while the
# screen shows what the CLI rendered. Position, not equality, is still what decides identity — the
# prefix relation only decides whether two positions describe the same turn.
#
# Why this survives the cases that sink content-based schemes:
#   * the same message sent twice   V=[yes] U=[yes,yes] -> k=1 -> the SECOND yes is appended. Both
#                                   sends are kept, because they sit at different positions.
#   * an unchanged screen re-swept  k = len(U) -> nothing appended. Idempotent by construction, and
#                                   idempotent HERE, not merely because the sweep's change-watcher
#                                   skipped the pane.
#   * a message scrolling away      U shrinks to a shorter suffix; its head still aligns with V's
#                                   tail -> still nothing appended.
#   * a half-repainted message      the partial and its completion are the SAME position, and the
#                                   partial is a prefix of the completion -> matched, not appended
#                                   twice. (A partial that was already WRITTEN stays a prefix of
#                                   every later capture of that position, so it never desynchronises
#                                   the alignment either; `conversation_markers` folds it into the
#                                   completed turn at read time.)
#   * no overlap at all (k == 0)    every visible user turn is past the stored tail — the pane
#                                   scrolled further than the window in one sweep, or this chat has
#                                   no stored user turns yet. Appending all of U is the correct
#                                   read of that, and is also what a first-time backfill wants.
#
# V lives in the derived `_DEDUP_CACHE` under the "user" bucket, seeded from the chat's own .md, so
# it is rebuilt (never duplicated) after a restart — the same discipline as the assistant bucket.
# `append_user_message` pushes onto it too, which is what keeps the SEND BOX and the sweep on one
# shared sequence: a message sent through obs is already at position n, so the sweep sees it on
# screen, aligns it, and does not write it a second time.

# How many stored user turns the alignment keeps in memory. Only V's TAIL can overlap U, and U is
# bounded by one screen of turns, so a trailing window is sufficient — and keeps the bucket flat on
# a long chat.
_USER_TRAIL_CAP = 200

# How many CONSECUTIVE sweeps must show the same terminal-side candidate before it is written.
# The VALUE is per-CLI and lives in ``chat_history.ingress.CONFIRM_SWEEPS`` (a runtime earns a
# lower bar by showing a tear-free corpus); what lives here is why the mechanism exists at all.
#
# THE LIVE LESSON (claude, 122x43, 2026-08-02, scripts/validate_ingress_live.py). Position alone
# is not enough to tell a person's message from the screen it was typed on. A live claude pane
# repaints constantly, and a capture taken mid-repaint yields `❯ user` blocks that are torn
# ASSISTANT prose and tool-panel rows — "sheNunderstood with complete clarity", "traZsfer and tY
# diaphone and the lamp c". Ingesting the parser's user blocks as they came produced NINETEEN user
# turns for TWO real messages, several of them the model's own words attributed to the operator.
# That is worse than the missing turn this card exists to fix: it is silently wrong rather than
# visibly absent, and it is the bug class the 2026-07-23 amputation was reaching for.
#
# What separates the two is not WHERE the text sits but whether it SURVIVES a re-render: a
# submitted prompt stays on screen, byte-identical, sweep after sweep, while a tear is a
# one-frame artifact that comes back mangled differently (or not at all). So a terminal-side
# candidate is held until a LATER sweep shows it again unchanged. The cost is one sweep of
# latency (~8 s) and a turn that flashes past in a single capture; the benefit is that nothing
# the operator did not write can be attributed to them.
_DIRECT_CONFIRM_SWEEPS = 2


def _pair_matches(stored: str, seen: str) -> bool:
    """True when a stored user turn and a captured one describe the SAME turn at that position.

    Equal, or one a prefix of the other — a capture may hold a half-rendered turn, and the send box
    stores the text it sent while the screen shows what the CLI chose to render.

    The comparison is also run WHITESPACE-FOLDED, which is what makes the send box's record and the
    terminal's echo of that same send reconcile instead of duplicating: the box stores the exact
    submitted text (one long line, or several lines joined by ``\\n``), while the CLI re-flows it to
    the pane's width and the parser hands the sweep those wrapped rows. Byte-equality is therefore
    the exception, not the rule, for any message longer than a pane is wide — and every multiline
    send. Folding runs of whitespace to one space keeps position-identity intact across the re-wrap
    while still telling two genuinely different messages apart.
    """
    if stored == seen:
        return True
    if not stored or not seen:
        return False
    if seen.startswith(stored) or stored.startswith(seen):
        return True
    a, b = _ws_fold(stored), _ws_fold(seen)
    return bool(a and b and (a.startswith(b) or b.startswith(a)))


def _user_overlap(stored: list, seen: list) -> int:
    """The ordinal anchor: the largest ``k`` for which ``stored``'s last k turns align with
    ``seen``'s first k. ``0`` when the visible window shares no turn with what we hold.

    Longest-first, so a screen that repeats the stored tail verbatim is recognised as the SAME
    turns rather than as a fresh batch.
    """
    for k in range(min(len(stored), len(seen)), 0, -1):
        if all(_pair_matches(stored[len(stored) - k + i], seen[i]) for i in range(k)):
            return k
    return 0


#: ONE cached parse of a chat's ledger-identified user turns, keyed on the file's own
#: (mtime_ns, size). The first version of this code called ``read_chat`` TWICE per pane per
#: sweep with no cache at all, where the steady state before it was ZERO such reads
#: (``_seed_users`` is cached in ``_DEDUP_CACHE``). Measured cost of that regression:
#: 8.9 ms/pane/sweep at 634 KiB, 37.6 ms at 2.5 MiB, 151.6 ms at 10.2 MiB — against an
#: 8 MiB append cap (``_APPEND_SIZE_CAP``), so a busy pane paid ~150 ms every sweep for a
#: value that changes only when the file does.
_LEDGER_VIEW_CACHE: dict = {}
_LEDGER_VIEW_CACHE_MAX = 64


class _LedgerView:
    """What the ledger already owns in one chat, as the sweep needs to see it.

    ``ledger``   folded text -> how many user turns carry an input_seq for it.
    ``seqs``     folded text -> the input_seqs recorded for it, ascending.

    THE CAP IS ABSOLUTE: if the ledger owns a text at all, the screen lane never writes another
    turn of it. Two narrower rules were tried here and BOTH fabricate, for the same reason, and
    the reason is the contract's own invariant 2 — *text equality is not turn identity*:

      surplus      ``(#with seq) - (#without)``, absorb while positive. One duplicate slipping
                   through takes it to zero and the defence is off for good. Measured on a real
                   qwen pane through V2 on 2026-08-04: 5 committed ledger events, **678 seq-less
                   user turns**, 366 copies of one message.
      rescue       ``max(0, ledger - seqless)``, write while positive. Bounded, but it writes
                   exactly one seq-less duplicate of every recorded turn, forever — it cannot
                   tell "the screen is echoing the turn the consumer just recorded" from "the
                   operator sent that text again and the consumer has not caught up", because
                   from the chat file those two are the SAME OBSERVATION.

    That last sentence is the finding, and it is why no third variant is coming. A budget keyed
    on TEXT cannot express "the consumer is behind" — only the identity-carrying lane can, and
    building it is Phase 4.1. Until then the residual is stated in ``_claim_ledger_echo`` rather
    than papered over with a heuristic that trades a known loss for an unknown fabrication.

    ``parts``    the folded LINE-RUNS of every MULTI-LINE submission the ledger owns, mapped to
                 the folded whole submission. A multi-line send is ONE turn — invariant 4 — but
                 the screen shows it as several rows, and a parser reading that frame emits the
                 first row (or any run of rows) as a user block of its own. The ledger owns
                 ``"PASTE_ONE\\nPASTE_TWO"``; it does not own ``"PASTE_ONE"``, so an ownership
                 test on the whole text alone says "the ledger never saw this" and the screen
                 lane writes it — EVERY SWEEP, unboundedly.

                 That is the live qwen defect, measured: 534 user turns for 5 committed events,
                 of which 40 copies of ``PASTE_ONE_4417`` (the first row of a bracketed paste)
                 and 2 of ``reply with only the token QQ4417ZZ`` (line one of a Modified Enter).
                 Reproduced offline and DEMONSTRATED to be the cause: the corpus protocol has no
                 multi-line step, and adding one fabricates while removing it is clean at any
                 scrollback depth or cadence. The scrollback ring
                 (``config.LIVE_PANE_SCROLLBACK`` — WHICH kinds receive it is enumerated in
                 ``docs/architecture/CAPTURE_PATH_AND_TEARING.md``, the document that owns the
                 capture path; restating the set here is how it goes stale) is the AMPLIFIER,
                 not the cause: it multiplies how many un-owned candidates one sweep sees, which
                 is how 5 sends reached 534 turns. It was described here as "400-row", which is
                 both wrong and — unusually — an UNDERSTATEMENT: the constant is inert and
                 ``capture`` returns the whole ANSI-stripped ring, so the amplification argument
                 is stronger than the sentence claimed.

    The view is CACHED and therefore READ-ONLY. Nothing here mutates it: an earlier version
    handed out a per-sweep budget dict and decremented it, and the copy that was NOT taken made
    a claim permanent and silently disarmed a sabotage gate.
    """

    __slots__ = ("ledger", "seqs", "parts", "unindexed_rows")

    def __init__(self, ledger: dict, seqs: dict, parts: dict | None = None,
                 unindexed_rows: int = 0):
        self.ledger, self.seqs = ledger, seqs
        self.parts = parts if parts is not None else {}
        #: Rows of an over-long submission left out of ``parts`` (see ``_LEDGER_PART_MAX``).
        #: Non-zero means this chat's ownership index is knowingly incomplete.
        self.unindexed_rows = unindexed_rows

    def owned_by_ledger(self, text: str) -> bool:
        """Does the ledger hold ANY turn of this text — whole, as a line run, as a WRAP row,
        as a CONTAINED interior row, or SPLICED out of two turns it does hold? The screen row
        is stripped of composer chrome (``_screen_key``) before any of the rules run.

        The second half is not a convenience. Without it every multi-line submission leaks its
        own first row back into the transcript once per sweep, forever — see ``parts``.

        THE THIRD IS THE SAME LEAK FOR A SUBMISSION WITH NO NEWLINES IN IT, and `parts` cannot
        hold it. `_line_runs` opens with `splitlines()` and `if n < 2: return []`, on the stated
        assumption that "a single-line submission has no parts — it is matched whole". That is
        true of the LEDGER's text and false of what the SCREEN paints: the terminal wraps one
        logical line into rows, and a sweep that reads one of those rows alone writes it as a
        second, seq-less turn. Measured live on qwen 2026-08-08: a 132-character prompt, and a
        90-character first row recorded beside the real turn.

        THE BOUNDARY IS 90, AND IT IS NOT A WIDTH ANYTHING HERE CAN REACH. This sentence used to
        open "at 122 columns", which is the RIG's ``--cols`` default imported into a description of
        LIVE screen behaviour — and it sat one clause away from the measurement that refutes it: 122
        columns cannot wrap a 132-character prompt into a 90-character first row, it produces 122
        and 10. opencode's seq-less row is 90 as well (73 shared characters spliced to a
        17-character marker), and two CLIs with different TUI chrome landing on exactly 90 is what
        makes 90 a WIDTH rather than a width-minus-chrome.
        No width in reach is 90 — the spawn geometry is 300, the rig renders at 122, and the pane
        row's live width is the value ``holo_terminal`` calls a corruption to read. The full survey
        is on the test that records this constraint, in
        ``tests/test_multiline_ownership.py``; do not restate a number here.

        WHY THIS IS A LOOKUP AND NOT AN INDEX. Indexing every prefix would add ~70 keys per turn,
        and this class already has a measured performance incident from over-indexing (300 lines,
        14 s, 45,149 parts). The ledger holds one entry per submitted turn, so scanning it is
        cheap and adds nothing to the view's size.

        WHY THE FLOOR, AND WHAT IT COSTS. Absorbing a row means NOT writing it, so a wrong absorb
        is a DELETION — worse, by this module's standing fail-safe, than the fabrication it fixes.
        The dangerous case is a short message that genuinely prefixes a longer one: the operator
        sends `ok`, its ledger entry is lost to retention, and a later `ok, ship it` swallows the
        screen's `ok`. `_LEDGER_WRAP_MIN_CHARS` is what makes that implausible rather than
        impossible: to lose a turn now, an operator must send a message of at least that many
        characters which is an EXACT prefix of another submission, AND lose its own ledger entry
        while the longer one survives. A terminal row is long by construction; a message that
        happens to prefix another is usually short.

        THE FOURTH CASE IS TWO OF THE LEDGER'S OWN TURNS MERGED INTO ONE ROW. opencode's seq-less
        row (same 8a measurement) is not a prefix of anything: the story prompt's first 73
        characters spliced to `SBOX_opencode_441`, residue of an EARLIER turn — 90 characters
        again, which is what made the two defects look like one. A prefix rule cannot see it, so
        the row was written as its own turn: the operator credited with a sentence assembled out
        of two they did send. The rule that closes it is compositional, and width-free because
        the survey above rules the other kind out: a row is owned when a split point exists where
        its HEAD is a prefix of one ledger entry at the wrap floor and its TAIL — at least
        `_LEDGER_PART_MIN_CHARS`, the module's existing "long enough to identify anything" —
        appears verbatim in a DIFFERENT entry. The deletion a wrong absorb causes now needs two
        coincidences against the operator's genuine text instead of one: a 60+ character shared
        prefix AND an 8+ character remainder quoted from another turn. The measured row clears
        the floors at 73 and 17.
        THE FIFTH CASE IS A WRAP ROW THAT IS NOT A PREFIX OF ANYTHING, because only the first
        row of a wrapped submission is one. Every row after it is an interior slice of the
        ledger entry — and a sweep can hand one in alone. Measured live 2026-08-11 (same run,
        auditor REPRO): opencode's second composer row for the story prompt, "who collects
        rainwater. plain paragraphs, no lists, no code" — 59 characters, the entry's own tail
        from offset 73, and ONE character under the floor above, which is why the wrap rule
        refused it and the sweep wrote it as its own turn. The rule that closes it,
        ``_contained_in_ledger``, is verbatim containment with its own floor
        (``_LEDGER_CONTAIN_MIN_CHARS``); its deletion argument is the prefix rule's with a
        strictly rarer first conjunct — see the method.

        AND THE CHROME THE ROW ARRIVES WRAPPED IN. opencode's composer paints the draft's token
        count into the same terminal row as the draft text, so the first row above actually
        arrived as "…lighthouse keeper 7,988 tokens who " — 73 real characters, the counter,
        the next word: not a prefix, not a splice (its tail is in no ledger entry), not a
        verbatim slice of anything. The counter is keystroke-less chrome (see
        ``_SCREEN_TOKEN_COUNTER``), so the SCREEN key is stripped of it before any of the rules
        run — the stripped row is the prompt's clean 77-character head and the wrap rule takes
        it. IDENTITY IS ASKED OF BOTH FOLDS, raw first: an operator who genuinely types "7,988
        tokens" has their turn recorded verbatim, and only the raw fold can match it — stripping
        the question before asking it would unbind the echo of exactly the message it names.
        """
        raw = _ws_fold((text or "").strip())
        key = _screen_key(text)
        if self.ledger.get(raw, 0) > 0 or raw in self.parts:
            return True
        if key != raw and (self.ledger.get(key, 0) > 0 or key in self.parts):
            return True
        if len(key) >= _LEDGER_WRAP_MIN_CHARS:
            if any(len(whole) > len(key) and whole.startswith(key) for whole in self.ledger):
                return True
            if self._spliced_from_ledger(key):
                return True
        return self._contained_in_ledger(key)

    def _spliced_from_ledger(self, key: str) -> bool:
        """Is ``key`` a ledger entry's long prefix spliced to a fragment of a DIFFERENT entry?

        The screen compositor's repaint artifact, not an operator text: both halves must be
        ledger-owned, so a genuine message that merely shares a long prefix with another
        submission — the wrap rule's accepted loss — is NOT taken here: its divergent tail is
        the operator's own and appears in no ledger entry.
        """
        for whole in self.ledger:
            k = _shared_prefix_len(key, whole)
            if k < _LEDGER_WRAP_MIN_CHARS:
                continue
            tail = key[k:]
            if len(tail) < _LEDGER_PART_MIN_CHARS:
                continue
            if any(other != whole and tail in other for other in self.ledger):
                return True
        return False

    def _contained_in_ledger(self, key: str) -> bool:
        """Is ``key`` a verbatim SUBSTRING of a ledger entry, long enough to identify it?

        The wrap rule owns a wrapped submission's FIRST row; the rows after it are not prefixes
        of anything — they are interior slices of the entry, and a sweep can hand one in alone.
        Measured live 2026-08-11 (run 2026-08-10_0002, auditor REPRO): opencode's second
        composer row for the story prompt, "who collects rainwater. plain paragraphs, no lists,
        no code" — 59 characters, the entry's own tail from offset 73, ONE character under the
        wrap floor, written as its own seq-less turn until this rule existed.

        THE DELETION ARGUMENT IS THE PREFIX RULE'S WITH A RARER FIRST CONJUNCT. Absorbing still
        means NOT writing, so the dangerous case is unchanged in shape: a genuine message that
        appears verbatim inside an earlier submission AND loses its own ledger entry. What
        changed is how the coincidence arises. History editing (up-arrow, append, resend)
        produces long exact PREFIXES routinely — pinned as an accepted loss in
        ``test_a_long_genuine_prefix_IS_absorbed_and_that_is_an_accepted_loss`` — while nothing
        ordinary produces a 50+ character verbatim INTERIOR slice sent as its own turn; that
        takes deliberately quoting two sentences of an earlier prompt, and it still needs the
        same retention-loss second conjunct. The floor (``_LEDGER_CONTAIN_MIN_CHARS``, 50) sits
        one word of margin under the measured 59; the loss the rule knowingly takes is pinned
        beside the prefix rule's. A wrap row SHORTER than the floor — the tail of a paste at an
        unlucky width — still leaks as a visible duplicate, which is the recoverable failure.

        AND A PREFIX IS NOT AN INTERIOR SLICE — the argument above says so itself, and the first
        version of this rule did not. ``any(key in whole)`` is true of every PREFIX too, so a
        50-character message that merely begins a longer submission was absorbed here at 50 while
        the wrap rule's own calibrated floor for that exact shape is 60. That is the paragraph
        above applied against its own reasoning: it prices interior slices as rare *by contrast
        with prefixes*, which history editing produces routinely, and then priced the prefixes at
        the interior floor. Measured consequence: victim lengths 58 and 59 — genuine turns that
        exactly prefix a longer submission — flipped from WRITTEN to SWALLOWED, moving a boundary
        this class treats as a safety property, with no test naming the move.

        So an occurrence that is a PREFIX of the entry does not count here. Prefixes belong to
        the wrap rule and are priced at its floor; containment answers for the slices that rule
        cannot see, which is what it was built for and what the measured 59-character row is (the
        entry's own tail from offset 73, a prefix of nothing). This is strictly narrower than
        before: it absorbs a subset of what it used to, so it can only ever un-delete.
        """
        if len(key) < _LEDGER_CONTAIN_MIN_CHARS:
            return False
        return any(key in whole and not whole.startswith(key) for whole in self.ledger)

    def max_seq(self, text: str):
        found = self.seqs.get(_ws_fold((text or "").strip()))
        return found[-1] if found else None

    def seqs_for(self, text: str) -> tuple:
        """Every seq recorded for ``text``, ascending — WHOLE submission or a line run of one.

        The two lookups the callers actually need, in one place. ``max_seq`` answers with the
        HIGHEST, which is wrong for both of them:

        * as the swallowed-prompt ANCHOR, a text the operator repeated returns its own LAST seq,
          so the trim then asks for `last + 1` and never matches. Live on qwen 2026-08-04:
          'say REPEAT_qwen_4417' carries seqs [2, 3]; the anchor came back 3, the tail needed 2,
          and the operator's submission stayed in the model's section.
        * a line run resolves to nothing at all, because ``seqs`` is keyed on whole submissions.
          So a part-rendered paste did not advance the anchor either, and the NEXT block's trim
          failed against a stale one.
        """
        key = _ws_fold((text or "").strip())
        found = self.seqs.get(key)
        if not found:
            whole = self.parts.get(key)
            found = self.seqs.get(whole) if whole else None
        return tuple(found or ())

    def has_seq(self, text: str, seq: int) -> bool:
        """Does ``text`` carry EXACTLY this input_seq, whole or as a line run of a multi-line
        submission? ``max_seq`` is not good enough for the swallowed-prompt trim: it answers with
        the HIGHEST seq for a text, so a word the operator used again much later matched a block
        repainted from far earlier."""
        return seq in self.seqs_for(text)


#: Below this a "line run" of a multi-line submission is too short to identify anything. A paste
#: whose first row is "ok" or "y" would otherwise claim every later standalone "ok" the operator
#: sends, and one-word turns are among the commonest there are. Whole submissions are matched at
#: any length; only the PARTS of one carry this floor.
#: A screen row must be at least this long before it can be absorbed as a WRAP FRAGMENT of a
#: longer submission. Set high on purpose: the failure mode of absorbing is a DELETED turn, and
#: the only messages that plausibly prefix a longer one are short ones. The live fragment that
#: motivated this was 90 characters; a terminal row at production geometry is longer still.
_LEDGER_WRAP_MIN_CHARS = 60

#: Below this a CONTAINED row — a verbatim interior slice of a longer submission, the shape a
#: wrapped prompt's second and later rows take — is too short to identify. One word of margin
#: under the measured fragment (59 characters, opencode's second composer row, 2026-08-11).
#: Set apart from the wrap floor on purpose: a PREFIX arises free from history editing, so the
#: wrap floor prices a common coincidence; a verbatim interior slice sent as its own turn takes
#: deliberate quotation, so this floor prices a rarer one. See ``_contained_in_ledger``.
_LEDGER_CONTAIN_MIN_CHARS = 50

_LEDGER_PART_MIN_CHARS = 8

#: How many rows deep a HEAD or TAIL run may go. A repaint that cuts a paste shows its first
#: rows or its last rows; eight of each covers every shape in the corpus and the live artifacts
#: with room to spare, and it is what keeps this linear instead of quadratic.
_LEDGER_PART_WINDOW = 8

#: Hard ceiling on single-row parts from ONE submission. Someone will paste a 50 000-line file
#: eventually, and a per-chat index that grows with it is the same class of unbounded state the
#: card already carries four of. Overflow is RECORDED on the view, never silent: rows past this
#: are not indexed, so the screen lane may write one of them as its own turn — a visible
#: duplicate, which is the recoverable failure. Silently indexing less is not.
_LEDGER_PART_MAX = 2048


def _shared_prefix_len(a: str, b: str) -> int:
    """Length of the longest common prefix of two folded strings — the splice rule's split
    point. Kept dumb on purpose: this runs per (candidate, ledger entry) pair, and the ledger
    holds one entry per submitted turn."""
    i, n = 0, min(len(a), len(b))
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _line_runs(text: str) -> list:
    """The folded line runs of a multi-line submission that a repaint can actually paint.

    A single-line submission has no parts — it is matched whole and returns ``[]``, so nothing
    here widens ownership for the ordinary case, which is nearly every turn.

    WHAT A REPAINT CAN PRODUCE, and it is not "any run of rows". Three shapes, and only three:

      the head     a partially-rendered paste, or a CLI that paints only the first row of one.
                   The live qwen defect was exactly this: ``PASTE_ONE`` alone, once per sweep.
      the tail     a frame scrolled so the paste's last rows are all that remain on screen.
      one row      any single row, on its own, from a torn or partial repaint.

    Everything else — an arbitrary middle run of four consecutive rows — needs the frame to be
    cut at BOTH ends inside the paste, which is a scroll position no capture in the corpus or
    the live artifacts has produced.

    THE FIRST VERSION ENUMERATED ALL n(n+1)/2 RUNS and that was O(n^3) in the paste's size,
    because each run also costs O(n) to build. Measured on the production path (one pasted turn
    in the chat, then one ``_ledger_view``):

        10 lines     2.1 ms       54 parts
       100 lines    503 ms     5,049 parts     6.9 MB
       200 lines  4,020 ms    20,099 parts    53.0 MB
       300 lines 14,081 ms    45,149 parts   177.8 MB

    The live sweep fires every ~8 s, so a 300-line paste made ONE view build take 14 seconds —
    and pasting a file into a coding CLI is ordinary use, not an edge case. ``_LEDGER_VIEW_CACHE``
    bounds the NUMBER of cached views, not their size, so 64 of those is gigabytes. Every test
    used a two-line paste, so nothing saw it.

    This version is LINEAR: ``2 * _LEDGER_PART_WINDOW`` runs of bounded length plus one run per
    row. ``_LEDGER_PART_MAX`` is a hard ceiling for the pathological case, and the caller records
    what it dropped rather than silently indexing less.
    """
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    n = len(lines)
    if n < 2:
        return []
    out, seen = [], set()

    def _keep(rows) -> None:
        if not rows or len(rows) == n:
            return                            # the whole thing: `ledger` already owns it
        run = _ws_fold("\n".join(rows).strip())
        if len(run) >= _LEDGER_PART_MIN_CHARS and run not in seen:
            seen.add(run)
            out.append(run)

    for k in range(1, min(_LEDGER_PART_WINDOW, n - 1) + 1):
        _keep(lines[:k])                      # the head
        _keep(lines[n - k:])                  # the tail
    for row in lines[:_LEDGER_PART_MAX]:      # any single row, torn out on its own
        _keep([row])
    return out


def _ledger_view(chat_id: str) -> "_LedgerView":
    """The chat's ledger view, re-parsed only when the file has actually changed."""
    # `_resolve_path`, not `_chat_path`: an existing chat may carry a name prefix. Narrow
    # excepts on purpose — the first version wrote `_path(...)`, a name that does not exist,
    # and a bare `except Exception` swallowed the NameError so the cache silently never armed
    # and the benchmark showed no improvement at all. A cache that fails open is a cache that
    # is not there.
    try:
        stat = _resolve_path(chat_id).stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        stamp = None
    if stamp is not None:
        cached = _LEDGER_VIEW_CACHE.get(chat_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    try:
        rec = read_chat(chat_id)
    except Exception:                                                   # noqa: BLE001
        rec = None
    ledger: dict = {}
    seqs: dict = {}
    parts: dict = {}
    dropped = 0
    for turn in (rec or {}).get("turns_detail") or []:
        if turn.get("role") != "user":
            continue
        raw = (turn.get("text") or "").strip()
        key = _ws_fold(raw)
        if not key:
            continue
        seq = turn.get("input_seq")
        if seq:
            ledger[key] = ledger.get(key, 0) + 1
            seqs.setdefault(key, []).append(int(seq))
            rows = len([ln for ln in raw.splitlines() if ln.strip()])
            if rows > _LEDGER_PART_MAX:
                # RECORDED, not silent: the rows past the ceiling are unindexed, so the screen
                # lane may write one of them as a turn of its own. A visible duplicate is the
                # recoverable failure; a transcript that quietly stopped defending itself is not.
                dropped += rows - _LEDGER_PART_MAX
                log.warning("chat %s: a %d-row submission exceeds the %d-row ownership index; "
                            "%d rows are unindexed and their screen echoes may be written as "
                            "separate turns", chat_id, rows, _LEDGER_PART_MAX,
                            rows - _LEDGER_PART_MAX)
            for part in _line_runs(raw):
                parts.setdefault(part, key)
    for values in seqs.values():
        values.sort()
    view = _LedgerView(ledger, seqs, parts, dropped)
    if stamp is not None:
        if len(_LEDGER_VIEW_CACHE) >= _LEDGER_VIEW_CACHE_MAX:
            _LEDGER_VIEW_CACHE.clear()      # bounded: a pane's next sweep re-reads once
        _LEDGER_VIEW_CACHE[chat_id] = (stamp, view)
    return view


def _echoes_the_same_submission(view: "_LedgerView", head: str, tail: str) -> bool:
    """True when HEAD and TAIL are rows of the SAME multi-line submission.

    THE SAFETY PROPERTY for part-aware trimming, and it was needed the moment parts were let in.
    A CLI that echoes a bracketed paste back renders it as the operator sent it — two rows, in
    order — and the last of those rows is, correctly, a row the ledger owns. Peeling it deletes
    half of a genuine reply, which is the silent model-output loss this whole function has now
    been fixed for twice.

    Live on qwen 2026-08-04, both shapes in ONE transcript, four sections apart:

        assistant  '◆ PASTE_ONE_4417\nPASTE_TWO_4417'          the model's echo — KEEP
        assistant  '◆ REPEAT_qwen_4417\nPASTE_TWO_4417'        the next prompt glued on — TRIM

    They are told apart by what the HEAD is. In the echo the head is another row of the same
    submission; in the glued case it is the previous reply, which belongs to no submission at all.
    """
    whole = view.parts.get(_ws_fold((tail or "").strip()))
    if whole is None:
        return False                       # the tail is a WHOLE submission — not this case
    rows = [ln for ln in (head or "").splitlines() if ln.strip()]
    if not rows:
        return False
    last = _ws_fold(rows[-1].strip())
    if last == whole or view.parts.get(last) == whole:
        return True
    # A SUFFIX, not just an exact match: the head's first row carries the CLI's own reply marker
    # ('◆', '●', '⏺' …), so the row reads '◆ PASTE_ONE_4417' where the part is 'PASTE_ONE_4417'.
    # Requiring equality made the guard miss exactly the shape it exists for. Anchored at the END
    # so a row that merely mentions the text in passing cannot claim it.
    return any(part == whole and last.endswith(text) and len(text) >= _LEDGER_PART_MIN_CHARS
               for text, part in view.parts.items())


def _drop_swallowed_prompt(body: str, view: "_LedgerView", after_seq) -> str:
    """Trim a trailing verbatim USER SUBMISSION off an assistant block.

    A repaint puts the NEXT prompt row directly under the reply that preceded it, and a
    parser reading that frame emits ONE assistant block carrying both. Live on the opencode
    corpus, with the consumer wired:

        assistant  'Deleted.'
        assistant  'Deleted.\n\ntell me a long story about a lighthouse, several paragraphs'

    — the operator's own sentence, stored as something the model said. Invariant 7 forbids
    exactly that, and no check caught it: it is not a tool row, not a growing-prefix duplicate
    of itself, and the same submission also exists as a proper ``direct_terminal#6`` turn, so
    the transcript reads complete while attributing a line to the wrong speaker.

    ``after_seq`` IS THE SAFETY PROPERTY, and the first version of this function did not have
    it. Trimming any tail that merely matched some submission in the session deleted genuine
    model output: ``'Here is the summary.\n\nok'`` with ``ok`` anywhere in the chat's history
    returned ``'Here is the summary.'``. One-word turns ("ok", "yes", "continue") are among the
    commonest submissions and models routinely close with them, so that was silent loss of
    assistant prose — the same invariant, violated in the other direction.

    The trim now requires evidence that the tail is the NEXT prompt rather than the model's own
    words: the matching submission's ``input_seq`` must be STRICTLY GREATER than ``after_seq``,
    the seq of the user turn this capture placed immediately before the block. A model closing
    with a word the operator used EARLIER is untouched, because that submission's seq is lower.
    With no anchor (``after_seq`` None — a capture whose user rows all scrolled away) nothing is
    trimmed at all: keeping a polluted block is recoverable, deleting a real reply is not.
    """
    text = (body or "").rstrip()
    if not text or after_seq is None or not view.seqs:
        return body
    peeled: list = []
    while len(peeled) < 4:                 # a frame can swallow more than one prompt row
        lines = text.split("\n")
        found = None
        for start in range(len(lines) - 1, 0, -1):
            tail = "\n".join(lines[start:]).strip()
            if not tail:
                continue
            # `seqs_for`, not `in view.seqs`: a multi-line submission's ROWS are what a repaint
            # glues on, and `seqs` is keyed on whole submissions only. Live on qwen 2026-08-04,
            # two assistant sections ended in row 2 of a paste ('PASTE_TWO_4417', 'and now also
            # say BETA4417') and this lookup could not see either. The contiguity gate below is
            # unchanged and still does the deciding, so a part is never trimmed on its own
            # authority — it must also sit at exactly the next seq.
            if view.seqs_for(tail):
                head = "\n".join(lines[:start]).rstrip()
                if _echoes_the_same_submission(view, head, tail):
                    continue     # the MODEL quoting the paste back, not the next prompt glued on
                found = (tail, head)
                break
        if found is None or not found[1]:
            break
        peeled.append(found[0])
        text = found[1]
    if not peeled:
        return body
    # The rows a repaint glues on are the prompts that FOLLOW this block, in order, starting at
    # the very next sequence. Peeling collected them outermost-first, so reversed() is
    # innermost-first and must read after_seq+1, after_seq+2, … CONTIGUOUSLY. Requiring merely
    # "some later seq" was not enough: a repaint CLI re-prints the whole conversation, so a
    # capture routinely carries blocks that are not the latest, and any such block ending in a
    # word the operator happened to submit later was trimmed — the same class of silent
    # model-output loss as the unanchored version, only narrower.
    for offset, tail in enumerate(reversed(peeled), start=1):
        if not view.has_seq(tail, after_seq + offset):
            return body
    return text if text else body


def _claim_ledger_echo(view: "_LedgerView", text: str) -> bool:
    """True when ``text`` is the screen's echo of a turn the LEDGER already owns.

    One question, asked of the identity-carrying lane: has this text ever arrived here WITH an
    input_seq? If so the screen lane is looking at its echo and must not write it again. If not,
    the ledger never saw this text and the turn is the screen lane's to write.

    KNOWN RESIDUAL, and it is UNCONDITIONAL for a repeated text — an earlier docstring called it
    a narrow window, and the count it described could not actually occur (``claim_budget`` was
    identically zero, so the "consumer is behind" branch never once executed in production). The
    honest statement: if the ledger holds a turn with text T and the operator sends T again while
    the consumer cannot record it — a ptyd retention gap, or a consumer that never catches up —
    that second submission's screen echo is absorbed and it reaches no store.

    That is a real loss and it is the RIGHT trade, because every rule that avoids it fabricates
    instead (see ``_LedgerView``), and a fabricated turn is worse: a missing turn is visible as a
    gap the consumer already reports through ``/api/chat_history/consumer_state``, while a turn
    the operator never sent is indistinguishable from one they did. Closing it needs turn
    identity on both lanes, which is Phase 4.1, not a text heuristic here. Pinned by
    ``test_claim_ledger_echo_absorbs_a_repeat_the_consumer_missed`` so it stays visible rather
    than becoming folklore.
    """
    return view.owned_by_ledger(text)


# A short candidate that could be a word the model wrote, cut off by something drawn over it:
# one token, no spaces, long enough that matching it is not a coincidence.
_CUT_WORD_RE = re.compile(r"[\w./-]{6,}")


def _user_text_counts(chat_id: str) -> Counter:
    """How many times the chat holds each user text (whitespace-folded), across the whole file."""
    try:
        rec = read_chat(chat_id)
    except Exception:                                                # noqa: BLE001
        rec = None
    return Counter(_ws_fold(t.get("text") or "") for t in ((rec or {}).get("turns_detail") or [])
                   if t.get("role") == "user")


def _cut_from_a_reply_word(norm: str, bodies) -> bool:
    """True when ``norm`` is the START of a longer word in a reply and never a whole word there.

    Live antigravity 2026-12-14: with its ``/usage`` panel drawn over the screen, the parser read
    the end of a reply row — ``table_split -> audit_reject -> git_rollback`` — as the prompt
    ``audit_reje``, and the chat stored it as a typed turn 77 times. Ten characters is under the
    Tier-B floor, so the overlap tests never looked at it. A person does not type the first
    letters of a word the model just wrote and stop mid-word; a message that IS a whole word of
    the reply (``continue`` after "I will continue") is never matched here, so it survives.
    """
    word = re.escape(norm)
    cut = re.compile(r"(?<![\w])" + word + r"(?=\w)")
    whole = re.compile(r"(?<![\w])" + word + r"(?![\w])")
    found = False
    for body in bodies:
        if not body:
            continue
        if whole.search(body):
            return False
        if cut.search(body):
            found = True
    return found


def _echoes_the_assistant(chat_id: str, norm: str, live: str = "") -> bool:
    """True when a terminal-side USER candidate is really a fragment of what the MODEL said.

    The other half of the live claude lesson (see ``_DIRECT_CONFIRM_SWEEPS``). Persistence alone
    is not enough: a repaint tear can sit on screen unchanged across consecutive sweeps, and it
    still is not a person talking — "sounds andOmore tedious: the lens sa on", "again from wh
    reve she thought she was." are mangled slices of the story the model was streaming. The
    discriminator is simple and principled: a person's message is not a fragment of the reply
    the model just gave.

    Measured against the chat's own stored ASSISTANT turns with the machinery the
    stale-representation gate already calibrates for exactly this shape of corruption
    (``_STALE_*``): word-anchored containment of the alnum fold catches a verbatim slice, and
    char 8-gram overlap catches a mangled one. Deliberately STRICTER than that gate — no
    growth-shaped exemption — because a user turn is never "the current reply still growing".
    Short candidates are exempt from the overlap tests: below the Tier-B floor an overlap is as
    likely accidental as real, and losing a genuine "yes" is the worse error. They are held to
    one narrower test instead (``_cut_from_a_reply_word``). Never raises; any doubt means "not an
    echo", so the confirmation gate stays the only thing standing between a tear and the file.
    """
    cand_al = _alnum_fold(norm)
    short = len(cand_al) < _STALE_TIER_B_MIN
    if short and not _CUT_WORD_RE.fullmatch(norm or ""):
        return False
    try:
        rec = read_chat(chat_id)
    except Exception:
        rec = None
    bodies = [t.get("text") or "" for t in ((rec or {}).get("turns_detail") or [])
              if t.get("role") == "assistant"]
    if live:
        # …and against the reply ON SCREEN RIGHT NOW. A tear is a fragment of what the model is
        # streaming THIS moment, which is very often not stored yet — the stored corpus alone
        # misses every tear that lands before its own turn settles (live claude, 2026-08-02).
        bodies.append(live)
    if short:
        return _cut_from_a_reply_word(norm, bodies)
    cand_sh = None
    for body in bodies:
        body_al = _alnum_fold(body.strip())
        if len(body_al) < _STALE_TARGET_MIN:
            continue
        if len(cand_al) < len(body_al) and _word_anchored_in(cand_al, body_al):
            return True
        if cand_sh is None:
            cand_sh = _shingles(cand_al)
        if cand_sh and len(cand_sh & _shingles(body_al)) / len(cand_sh) >= _STALE_SHINGLE_COVER:
            return True
    return False


def sync_messages(pane: dict, lines, *, source=None, now=None) -> dict:
    """Append every NEW turn from a parsed transcript ``lines`` stream — BOTH roles.

    The sweep's entry point (``runtime.loops._archive_chat_history_once``), and the
    ``direct_terminal`` half of the ingestion contract (``chat_history.ingress``). A user block
    that survives the human-turn gate is reconciled against the chat's stored turn sequence BY
    POSITION and written only when it sits past what the chat already holds — so the terminal
    echo of a turn the send box recorded at send time aligns onto that same turn instead of
    duplicating it, and a turn typed straight into the pane is recorded exactly once with
    ``source=direct_terminal``. Assistant blocks keep their existing hash+fragment dedup
    (``append_assistant_message``) and get turn positions from the walk (both-roles stream) or
    from the file's section order (assistant-only stream). The ``is_trusted_source`` guard is
    enforced here, not at the call site, so this can never be used to write repaint-polluted
    scrape text.

    Idempotent: re-syncing the same unchanged screen appends nothing of either role. Returns
    ``{ok, appended, users, chat_id?, skipped?}`` — ``appended`` counts assistant turns (the key
    ``sync_assistant_messages`` callers already read), ``users`` counts user turns newly
    recorded from the terminal.
    """
    if not is_trusted_source(source):
        return {"ok": False, "appended": 0, "users": 0, "skipped": f"untrusted-source:{source}"}
    blocks = _extract_blocks(lines)
    # THE SECOND INGRESS DOOR (this card, superseding the 2026-07-23 single-source decision).
    # A parser-discovered user block is the ONLY evidence that exists for input typed straight
    # into the pane — the send route never saw it, so dropping the block here dropped the turn
    # for good. Live evidence chat_20260802_153730_08eca863.md: a whole codex talk stored with
    # its two opening prompts missing and — because the assistant position anchor is COUNTED
    # from stored user turns — one streamed reply stored as ten growing prefix sections. The
    # block is therefore kept, and the echo/dedup bug class the drop existed to kill is solved
    # by IDENTITY instead of by amputation:
    #   * ingress.is_human_turn rejects blocks that are entirely CLI furniture (composer chrome,
    #     tool/result gutters, status frames, code/diff echoes, printed shell commands) — the
    #     SHARED gate sitting behind each parser's own CLI-aware composer discrimination;
    #   * a candidate the chat ALREADY HOLDS is never written again — matched both by ordinal
    #     position (the clean-suffix case) and by text, so the CLI's echo of a send-box turn
    #     lands on that turn instead of beside it however the CLI chose to re-render it;
    #   * a candidate the chat does NOT hold must SURVIVE A RE-RENDER before it is written
    #     (``_DIRECT_CONFIRM_SWEEPS``) — the live claude lesson: a mid-repaint capture emits torn
    #     assistant prose as `❯ user` blocks, and nothing but persistence tells those apart from
    #     a person's message.
    # A surviving block is recorded with source=ingress.DIRECT; the send box's own turns entered
    # through append_user_message(source=SENDBOX) at send time and are already in the sequence.
    # The door is ARMED PER CLI (``ingress.direct_armed`` — see its docstring for the live
    # evidence). Unarmed, a user block is dropped exactly as it was before this card: the send
    # box remains the only user-turn writer for that runtime, which is a KNOWN loss and a chosen
    # one, but never a fabrication. Everything else on this path is unconditional.
    _direct = ingress.direct_armed(source)
    blocks = [b for b in blocks
              if b[0] != "user" or (_direct and ingress.is_human_turn(b[1], runtime=source))]
    if not blocks:
        return {"ok": True, "appended": 0, "users": 0}
    when = now or timekeeper.now_local()
    with _LOCK:
        info = chat_for_pane(pane, now=when)
        if not info.get("ok"):
            return {**info, "appended": 0, "users": 0}
        chat_id = info["chat_id"]
        seen_users = [text.strip() for role, text in blocks if role == "user"]
        stored_users = dedup_bucket(chat_id, "user", lambda: _seed_users(chat_id))
        # CACHED on the transcript's own (mtime_ns, size) — and correct precisely because of
        # what the previous version of this comment worried about: the ledger consumer runs
        # immediately BEFORE this sweep (runtime/loops.py:239) and WRITES into the same chat,
        # so the file changes on exactly the tick where a stale answer would matter, and the
        # view re-parses. An unchanged file cannot have a new turn in it.
        ledger = _ledger_view(chat_id)
        # The seq of the user turn this capture placed most recently. It is the anchor the
        # swallowed-prompt trim needs to tell "the NEXT prompt row got glued onto this reply"
        # apart from "the model happened to end with a word the operator once used".
        last_user_seq = None
        anchor = _user_overlap(stored_users, seen_users)
        # Head-prefix guard (the full-repaint TUI case, kimi live 2026-07-22): a repaint CLI
        # re-prints the conversation TOP-DOWN, so a capture taken mid-repaint holds a PREFIX of
        # the user-turn sequence we already stored (stored=[hi, tell], seen=[hi]). The ordinal
        # anchor's premise — the visible window is a contiguous SUFFIX of the true sequence — does
        # not hold there, and following it alone would append the whole visible prefix a second
        # time. When `seen` aligns with `stored`'s HEAD, everything visible is already stored by
        # construction, so the whole window is anchored and nothing user-side is written.
        #
        # The two readings are COMBINED with max(), not gated on the tail anchor being zero. A
        # short tail overlap can be a coincidence — and is, whenever a repeated message makes an
        # OLD position match the window's first turn: live antigravity keys its repaint windows by
        # prompt TEXT, so a re-sent message collapses and the sweep sees [SB, TT] while the store
        # holds [SB, TT, SB]. The tail rule matched the trailing SB against the window's leading SB
        # (anchor=1) and re-appended TT — a duplicate of a turn already held (caught by
        # scripts/simulate_ingress_both_sides.py). Both readings only ever say "these positions are
        # already held", so taking the LARGER is the safe combination; a genuinely repeated send
        # (`stored=[hi], seen=[hi, hi]`) is LONGER than the stored sequence, so the head reading
        # cannot apply and the ordinal rule still appends it.
        if (stored_users and seen_users
                and len(seen_users) <= len(stored_users)
                and all(_pair_matches(stored_users[i], seen_users[i])
                        for i in range(len(seen_users)))):
            anchor = max(anchor, len(seen_users))
        # The LAST anchored position is the only one that can still be rendering: if the screen now
        # shows STRICTLY MORE than we stored there, the earlier capture was a half-repaint and we
        # hold a truncated turn. Write the completed text and re-point that position at it, so the
        # stored sequence keeps exactly one entry per turn and future sweeps align against the
        # COMPLETION rather than the fragment. The two adjacent sections in the file are folded back
        # into one turn by `conversation_markers` (and by `_seed_users` after a restart).
        completed = -1
        if anchor > 0:
            was, now_ = stored_users[-1], seen_users[anchor - 1]
            if now_ != was and now_.startswith(was):
                completed = anchor - 1
        appended = users = 0
        ordinal = 0            # position of this user block within the captured window
        # Assistant-ONLY streams (a capture whose user rows have scrolled away, a CLI whose
        # parser found no submitted prompt on this screen, or a reply arriving before its
        # prompt renders) carry no user
        # blocks, so "how many user turns precede THIS assistant block" cannot be counted from
        # the stream — and len(stored_users) is the count AFTER every send, correct only for the
        # newest turn. Two new assistant blocks in one sweep would then SHARE one position, and
        # a position-anchoring store module (kimi/antigravity) would read the second as "the
        # same turn still growing" and REPLACE the first with it — a silently lost reply. So for
        # an assistant-only stream the position comes from the FILE's section order instead (the
        # send box writes user turns in real time, so the file's queue is exact):
        #   * `answered` user turns (those preceding the file's last assistant section, i.e. the
        #     bucket's last_pos, clamped to the stored count) are spoken for;
        #   * the sweep's first non-gate-skipped assistant blocks answer the still-unanswered
        #     stored user turns IN ORDER (positions answered+1 …);
        #   * when nothing is unanswered, the block can only be the NEWEST stored turn still
        #     growing — position == last_pos, the anchor the per-CLI stores replace against;
        #   * anything further (a reply to a user turn the store never saw — the MIXED-pane
        #     case, already documented as lossy) gets a fresh increasing position past the
        #     stored count, which forces an APPEND, never a replace.
        # Blocks the hash/fragment gates will skip (complete turns re-presented by a
        # full-reparse source) consume no queue slot; the gates inside
        # append_assistant_message stay the final word. A BOTH-ROLES stream keeps the original
        # pos=len(stored_users) counting below — byte-identical to before.
        has_user_blocks = bool(seen_users)
        a_bucket = answered = queue = last_pos0 = None
        if not has_user_blocks:
            a_bucket = dedup_bucket(chat_id, "assistant", lambda: _seed_assistant(chat_id))
            last_pos0 = a_bucket.get("last_pos", -1)
            answered = min(len(stored_users), max(0, last_pos0))
            queue = max(0, len(stored_users) - answered)
        asst_new = 0           # non-gate-skipped assistant blocks positioned so far this sweep
        # Terminal-side candidates that were pending confirmation after the PREVIOUS sweep, and
        # the ones still pending after this one. Keyed by whitespace-folded text (a CLI re-wraps
        # the same message to its own width between renders), and rebuilt each sweep so a
        # candidate must persist across CONSECUTIVE sweeps — a torn frame that comes back mangled
        # differently starts over and never reaches the bar.
        pending = dedup_bucket(chat_id, "pending_user", lambda: {})
        still_pending: dict = {}
        # Everything the model said in THIS capture, as one blob — the yardstick a torn
        # user-block candidate is measured against (see _echoes_the_assistant).
        capture_asst = "\n".join(text for role, text in blocks if role == "assistant")
        user_seen = 0          # user blocks walked in THIS capture, written or not
        # The capture is a WINDOW onto the pane's turn sequence: its ordinal 0 sits at sequence
        # position ``base``, because the first ``anchor`` visible turns are ones we already hold.
        # Deriving every position from this rather than from the live length of ``stored_users``
        # is what keeps two blocks in ONE capture at two distinct positions even while neither
        # has been written yet (both would otherwise map to the same slot and the second would
        # overwrite the first's pending candidate).
        base = max(0, len(stored_users) - anchor)
        # THE ASSISTANT POSITION BASE IS A STRICTER ALIGNMENT THAN THE USER-SIDE ANCHOR. The
        # anchor is deliberately conservative about SKIPPING user writes (a wrong skip deletes a
        # turn), and that conservatism misplaces assistant blocks in one measured case: the
        # ledger consumer writes the newest user turn BEFORE the screen shows it (it is still
        # sitting in the composer), so the visible user sequence is no longer a suffix of the
        # stored one, the suffix anchor returns 0, and ``base = len(stored_users)`` then counts
        # turns that are ALSO visible — double-counted the moment ``user_seen`` walks them.
        # Measured on kimi's corpus at every=4 phase=1 (run 2026-08-04_0001): stored
        # [hi, hi, create, modify], visible [create], base came out 4, and the still-growing
        # create reply was handed position 5 instead of 3 — replace-on-grow missed and the
        # completion (429 chars) was appended beside its own 150-char prefix, twice per replay.
        # So the assistant position derives from the best CONTIGUOUS alignment of the visible
        # user sequence against the stored one — longest prefix of ``seen``, latest position —
        # which is identical to ``base`` whenever the window truly is a suffix of what we hold,
        # and correct exactly when the store has run ahead of the screen. The user-side anchor
        # is NOT touched: its failure direction (a skipped write) is a deletion, and this
        # alignment's (a shifted position) is backstopped by the hash/fragment/stale gates.
        pos_base = base
        if seen_users and stored_users:
            for plen in range(min(len(seen_users), len(stored_users)), 0, -1):
                hit = None
                for b in range(len(stored_users) - plen, -1, -1):
                    if all(_pair_matches(stored_users[b + i], seen_users[i])
                           for i in range(plen)):
                        hit = b
                        break
                if hit is not None:
                    pos_base = hit
                    break
        # A WINDOW THAT ALIGNS NOWHERE (anchor 0 with turns already stored) proves nothing about
        # which of its turns are new, so a text this chat ALREADY HOLDS is written again only
        # when the window shows it MORE times than the chat holds it. Live antigravity
        # 2026-12-13, pane 536dc0afd06e: `/resume` redrew an older conversation, the parser listed
        # its turns newest-first, no position ever lined up, and every repaint wrote the whole
        # visible list again — "hi" 69 times, 641 of the chat's 662 user turns. An aligned
        # window keeps the ordinal rule untouched, so a message genuinely typed twice is still
        # two turns.
        # Counted over the WHOLE chat, read once and only when a candidate gets this far: the
        # in-memory bucket keeps the last 200 turns, and the copies it must recognise may be
        # older than that.
        unaligned = anchor == 0 and bool(stored_users)
        held_count = None
        seen_count = Counter(_ws_fold(u) for u in seen_users)
        defer_after_pending = False   # a reply waits for a prompt still awaiting confirmation
        for role, body in blocks:
            if role == "user":
                norm_u = body.strip()
                user_seen += 1
                # THE ANCHOR the swallowed-prompt trim reads, and it must be the seq THIS block
                # consumes — not the highest that text ever carried. `max_seq` was both wrong
                # ways at once on a live qwen pane (2026-08-04):
                #   * a REPEATED submission ('say REPEAT…', seqs [2, 3]) answered 3, so the trim
                #     asked for seq 4 and left the operator's own sentence in the model's reply.
                #   * a line run of a multi-line paste answered None, so the anchor did not
                #     advance at all and the NEXT block was judged against a stale one.
                # Walking forward through the seqs a text owns fixes both: the first block of a
                # repeated text takes the first seq, the second takes the next.
                _seqs_here = [s for s in ledger.seqs_for(norm_u) if s > (last_user_seq or 0)]
                if _seqs_here:
                    last_user_seq = _seqs_here[0]
                elif ledger.seqs_for(norm_u):
                    last_user_seq = ledger.seqs_for(norm_u)[-1]   # a repaint of an older block
                if ordinal < anchor:
                    # POSITION says this chat already holds this turn — whatever it now says.
                    # That is the whole point of ordinal identity: the same sentence at the same
                    # position is the same turn, and the same sentence at a NEW position is a new
                    # one, which is what keeps a genuinely repeated message two turns.
                    if ordinal == completed and stored_users \
                            and len(_ws_fold(norm_u)) > len(_ws_fold(stored_users[-1])) \
                            and _complete_last_user_section(chat_id, norm_u):
                        # The stored turn was captured HALF-RENDERED and this is its completion:
                        # finish that section in place (same stamp, same provenance) so one
                        # message stays one turn. Strictly MORE text on the whitespace fold —
                        # a mere re-wrap must never overwrite what the operator submitted.
                        stored_users[-1] = norm_u
                    ordinal += 1
                    continue
                if _echoes_the_assistant(chat_id, norm_u, live=capture_asst):
                    ordinal += 1
                    continue          # the model's own words, torn by a repaint — not a turn
                if _claim_ledger_echo(ledger, norm_u):
                    # The LEDGER already owns this submission, with a sequence number. The
                    # ordinal anchor failed to place it (see _claim_ledger_echo), and
                    # writing it here would put the same message in the transcript twice —
                    # once with identity and once without.
                    ordinal += 1
                    continue
                if unaligned and held_count is None:
                    held_count = _user_text_counts(chat_id)
                if unaligned \
                        and held_count[_ws_fold(norm_u)] >= seen_count[_ws_fold(norm_u)]:
                    ordinal += 1
                    continue          # already held as often as this unaligned window shows it
                # A position this chat does not hold yet. Confirm it before writing: a submitted
                # prompt stays put across sweeps, a repaint artifact does not (see
                # _DIRECT_CONFIRM_SWEEPS). Keyed by POSITION, so two identical messages at two
                # positions confirm independently and land as two turns.
                pos = base + ordinal
                prev = pending.get(pos)
                if prev and _pair_matches(prev.get("text", ""), norm_u):
                    best = norm_u if len(norm_u) >= len(prev["text"]) else prev["text"]
                    entry = {"text": best, "seen": prev.get("seen", 0) + 1}
                else:
                    entry = {"text": norm_u, "seen": 1}
                if entry["seen"] >= ingress.confirm_sweeps(source):
                    if append_user_message(pane, entry["text"], now=when,
                                           source=ingress.DIRECT).get("appended"):
                        users += 1
                        if held_count is not None:
                            held_count[_ws_fold(entry["text"])] += 1
                else:
                    still_pending[pos] = entry
                    # Its REPLY waits with it. Writing the answer to a prompt whose own section
                    # does not exist yet puts the two out of order — and, on the append-only lane,
                    # strands the reply's first growth partial where the read-time fold (which only
                    # collapses ADJACENT same-role sections) can never reach it. One sweep later
                    # both land together, in order.
                    defer_after_pending = True
                ordinal += 1
            else:
                body = _drop_swallowed_prompt(body, ledger, last_user_seq)
                # The turn position: how many user turns precede THIS assistant block.
                # Computed for every source — this file holds no per-CLI forks; the value is
                # opaque to the main store and only a position-anchoring store module
                # (cli/kimi_store) reads it, to tell "the same turn further along" apart from
                # "a new turn" (mid-stream rewraps break any prefix rule).
                if has_user_blocks:
                    # How many user turns precede this reply. ``stored_users`` grows as the walk
                    # writes, so its length is the position for a clean window; the count of
                    # user blocks WALKED so far covers the two cases where it is not:
                    #   * a candidate still awaiting confirmation holds its place in the ORDER
                    #     even though it is not on disk, so the position does not shift by one
                    #     between the sweep that holds it and the sweep that writes it (which
                    #     would make a streaming reply append a growth partial instead of
                    #     replacing itself);
                    #   * a repeated message the terminal door collapses to one stored turn
                    #     still separates the two REPLIES — without this they would share a
                    #     position and the grow logic would overwrite the first with the second.
                    # A scrolled window (more stored than visible) keeps the stored length,
                    # because ``base`` already accounts for the turns that scrolled away.
                    pos = pos_base + user_seen
                else:
                    norm = body.strip()
                    digest = hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()
                    gate_skipped = (digest in a_bucket["hashes"]
                                    or any(norm in prev for prev in a_bucket["recent"]))
                    if gate_skipped:
                        pos = answered       # unused: the gates return before the fork
                    elif asst_new < queue:
                        pos = answered + asst_new + 1   # answers the next unanswered user turn
                        asst_new += 1
                    elif asst_new == 0:
                        # The newest stored turn, still growing. `last_pos0` is -1 only when the
                        # chat holds NO assistant section yet — and, since `queue` is 0 here, no
                        # stored user turn either: this block is the chat's very first turn, and
                        # zero user turns precede it, so its position is 0. Handing -1 down would
                        # be read as "no position known" by every position-anchoring store module
                        # (they gate on `turn_pos >= 0`), disarming replace-on-grow for the whole
                        # chat — which is exactly how one streamed codex reply landed as ten
                        # growing prefix sections in chat_20260802_153730_08eca863.md. A chat that
                        # never receives a user turn must still store its replies exactly once.
                        pos = last_pos0 if last_pos0 >= 0 else 0
                        asst_new += 1
                    else:
                        pos = len(stored_users) + (asst_new - queue) + 1   # append-forcing
                        asst_new += 1
                if defer_after_pending:
                    continue      # waits for the prompt above it to be confirmed
                if append_assistant_message(pane, body, now=when, source=source,
                                            turn_pos=pos).get("appended"):
                    appended += 1
        pending.clear()
        pending.update(still_pending)   # consecutive-sweep persistence, nothing accumulated
        return {"ok": True, "appended": appended, "users": users, "chat_id": chat_id}


def _identity_from_registry(pane_id: str):
    """The strong identity this pane was last keyed by, or ``None``.

    ONLY WHEN IT IS UNAMBIGUOUS. A pane ADDRESS is reusable — ptyd hands the same short id to a new
    process once the old one is gone — and the whole no-inheritance guarantee is that a recycled
    address starts a fresh chat rather than inheriting somebody else's. So this returns an identity
    only when exactly ONE non-stale entry claims that pane_id. Two entries mean the address has
    already been reused, and with ptyd unreachable there is no way to tell which is live: a weak
    key that splits the stream is bad, and inheriting the wrong session's transcript is worse.
    """
    if not pane_id:
        return None
    try:
        with _LOCK:
            reg = _load_pane_registry()
            hits = [dict(e) for e in (reg.get("panes") or {}).values()
                    if str(e.get("pane_id") or "") == str(pane_id)]
    except Exception:                                                # noqa: BLE001
        return None
    if len(hits) != 1:
        return None
    identity = str(hits[0].get("identity") or "")
    out = {"pane_id": pane_id, "addr": pane_id}
    # `<pane_id>|pid:<pid>|start:<start>` or `<pane_id>|start:<start>` — rebuild the FIELDS the
    # key is derived from, so `_identity_key` recomputes the same string rather than being handed
    # one. A key stored and a key derived can drift; a key derived twice cannot.
    for part in identity.split("|")[1:]:
        if part.startswith("pid:"):
            out["pid"] = part[4:]
        elif part.startswith("start:"):
            out["created_at"] = part[6:]
    if _identity_key(out) != identity:
        return None                    # it did not round-trip: do not pretend
    if hits[0].get("runtime"):
        out["runtime"] = hits[0]["runtime"]
    return out


def resolve_pane(pane_id: str) -> dict:
    """Build the richest available identity dict for `pane_id` from ptyd (read-only).

    The send route only has the pane id; this looks the live ptyd session up to recover
    ``pid``/``created_at``/``runtime``/``command``/``cwd`` so the identity key pins the exact
    process. Degrades to ``{pane_id, addr}`` if ptyd is unreachable or the id is unknown — a
    weaker (pane_id-only) key, never a crash.
    """
    pid = str(pane_id or "").strip()
    base = {"pane_id": pid, "addr": pid}
    if not pid:
        return base
    try:
        from observatory import ptyd_client
        sess = ptyd_client.get_session(pid)
    except Exception:
        sess = None
    if not isinstance(sess, dict):
        # PTYD DID NOT ANSWER. Returning `{pane_id, addr}` here is a WEAKER identity key than the
        # one this pane's turns have been written under — `p1` instead of `p1|pid:7|start:111.0` —
        # so `chat_for_pane` finds no entry, mints a NEW chat, and one session's stream splits
        # across two files over a blip that lasted one request.
        #
        # The registry already remembers the strong identity: it is the pane_id -> chat_id link
        # that makes a rotated chat findable, and it carries the identity string it was keyed by.
        # Recovering from it is not guessing — it is reading back what this same function wrote
        # when ptyd WAS reachable.
        recovered = _identity_from_registry(pid)
        return recovered or base
    argv = sess.get("argv")
    command = ""
    if isinstance(argv, (list, tuple)) and argv:
        command = os.path.basename(str(argv[0]))
    # Prefer the observatory's CORRECTED agent kind (recognises grok/hermes/opencode/wavefront,
    # which ptyd's raw inference reports as the generic "shell"). Fall back to the raw kind.
    runtime = sess.get("agent_kind")
    try:
        from observatory import holo_terminal
        runtime = holo_terminal._agent_kind_of(sess) or runtime
    except Exception:
        pass
    base.update({
        "pid": sess.get("pid"),
        "created_at": sess.get("created_at"),
        "process_start_time": sess.get("created_at"),
        "runtime": runtime,
        "command": command or sess.get("label") or "",
        "cwd": sess.get("cwd"),
    })
    return base


# --- read-only BROWSE API (chat-history panel) -------------------------------
# These never mutate the filesystem — they back the GET /api/chat_history[/{id}] endpoints in
# app.py. ``delete_chat`` (below) is the panel's only writer; its live-or-not gate is enforced by
# the caller (app.py sees ptyd's live list), so the store just unlinks the file.

# A section heading is ``## <when-label> - <role>`` (see _append_section + timekeeper.now_local_label),
# where when-label is ``YYYY-MM-DD HH:MM:SS <zone>``. Anchor on that timestamp shape so a markdown
# H2 INSIDE a reply that happens to end in " - user"/" - assistant" can't be misread as a new turn.
#
# A USER heading additionally carries its INGRESS PROVENANCE as a trailing ``[<source>]`` token
# (``chat_history.ingress``): ``## 2026-08-02 15:39:25 Europe/Athens - user [direct_terminal]``.
# It rides in the HEADING, never in the body, so the visible user text is byte-identical to what
# the person actually said — the reader gains a fact, the transcript loses nothing. The group is
# OPTIONAL because every chat written before this card has bare headings; those parse to
# ``ingress.UNKNOWN`` ("") and must never be reported as one of the two real sources.
_SECTION_RE = re.compile(
    r"^##\s+(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+\S.*?)\s+-\s+(user|assistant)"
    r"(?:\s+\[([a-z][a-z0-9_]*)(?:#(\d+))?\])?\s*$")


def _parse_frontmatter(text: str) -> dict:
    """Parse the leading ``--- … ---`` frontmatter (only the flat scalars _frontmatter writes).

    JSON-quoted values (our _yaml_scalar fallback for odd commands/cwd) are decoded. Never raises.
    """
    fm: dict = {}
    if not text.startswith("---"):
        return fm
    end = text.find("\n---", 3)
    if end == -1:
        return fm
    for line in text[3:end].strip("\n").splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        if v[:1] == '"' and v[-1:] == '"':
            try:
                v = json.loads(v)
            except (ValueError, TypeError):
                v = v[1:-1]
        fm[k] = v
    return fm


def _split_turns(text: str) -> list:
    """Split a chat ``.md`` into ``[{role, when, text, source, input_seq}]`` turns.

    ``source#input_seq`` is the heading's durable identity: ingress provenance for stamped user
    turns and ``provider_<cli>#<seq>`` for provider assistant turns.  Both fields stay empty for
    older/unstamped turns and screen-swept assistants; readers must never guess them from text.
    """
    turns: list = []
    cur = None
    buf: list = []

    def _flush():
        if cur is not None:
            turns.append({"role": cur[1], "when": cur[0],
                          "text": _unfence_body("\n".join(buf)).strip(),
                          "source": cur[2], "input_seq": cur[3]})

    for line in text.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            _flush()
            cur = (m.group(1).strip(), m.group(2), m.group(3) or ingress.UNKNOWN,
                   int(m.group(4)) if m.group(4) else None)
            buf = []
        elif cur is not None:
            buf.append(line)
    _flush()
    return turns


def _dedup_state_from_chat(chat_id: str) -> tuple:
    """``(assistant_hashes, assistant_recent)`` for a chat, chain included — the disk seed.

    Used when ``chat_for_pane`` RECOVERS a chat whose pane_registry entry — and thus its per-chat
    assistant dedup state — was lost to a write race. Without reseeding, ``append_assistant_message``
    would re-append turns already in the file and duplicate them."""
    carried, own = _chain_turns(chat_id)
    return _dedup_state_from_turns(carried + own)


def _dedup_state_from_turns(turns: list) -> tuple:
    """``(assistant_hashes, assistant_recent)`` from a parsed turn list.

    Mirrors ``append_assistant_message``'s hashing exactly (sha1 of the stripped body) so the
    seeded set matches what it would have built. Split out from ``_dedup_state_from_chat`` so a
    ROLLED chat can be seeded from the chain's turns (its own plus the ring-sized carry) through
    the identical code — the fast path and the cold-restart path must not be two hashers."""
    hashes: list = []
    recent: list = []
    for t in turns or []:
        if t.get("role") != "assistant":
            continue
        norm = (t.get("text") or "").strip()
        if not norm:
            continue
        hashes.append(hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest())
        recent.append(norm[:4000])
    return hashes[-_HASH_SET_CAP:], recent[-_RECENT_CAP:]


def _preview_of(turns: list) -> str:
    """First non-empty line of the first user turn (fallback: first non-empty turn), ≤ 80 chars."""
    for want_user in (True, False):
        for t in turns:
            if want_user and t["role"] != "user":
                continue
            body = (t.get("text") or "").strip()
            if body:
                return body.splitlines()[0][:80]
    return ""


# Extract the immutable chat id from a filename that may carry a name prefix
# (``<slug>_chat_<date>_<time>_<hex>.md``). Used to sort/identify regardless of the prefix.
_CHAT_ID_IN_NAME_RE = re.compile(r"(chat_\d{8}_\d{6}_[0-9a-f]{8})\.md$")


def _chat_id_from_path(path) -> str:
    m = _CHAT_ID_IN_NAME_RE.search(path.name)
    return m.group(1) if m else ""


def _meta_from_text(path, text: str) -> dict:
    fm = _parse_frontmatter(text)
    turns = _split_turns(text)
    return {
        "chat_id": fm.get("chat_id") or _chat_id_from_path(path) or path.stem,
        "name": fm.get("name") or "",        # operator-set display name (set_chat_name); "" = unset
        "runtime": fm.get("runtime") or "",
        "created_at": fm.get("created_at") or "",
        "session_started_at": fm.get("session_started_at") or "",
        "pane_id": fm.get("pane_id") or "",
        "addr": fm.get("addr") or fm.get("pane_id") or "",
        "cwd": fm.get("cwd") or "",
        "command": fm.get("command") or "",
        # THE CHAIN, MADE VISIBLE (design A1). Assembling the segments into one transcript is a
        # follow-up — `markdown` must stay the file, byte for byte, because five callers paste,
        # compact, export and RESEED from it. But a rolled segment that did not SAY it continues
        # something else reads to the operator as a conversation that began mid-sentence, so the
        # links ride in the metadata every reader already gets, and the History row prints them.
        "rolled_from": fm.get("rolled_from") or "",
        "rolled_to": fm.get("rolled_to") or "",
        "preview": _preview_of(turns),
        "turns": len(turns),
        "lines": text.count("\n") + 1,
        "bytes": len(text.encode("utf-8")),
    }


def list_chats(limit: int = 5, cap: int = 20) -> list:
    """Newest-first metadata for the most recent chats (read-only). Bounded to ``min(limit, cap)``.

    Matches both canonical (``chat_…md``) and name-prefixed (``<slug>_chat_…md``) files, and sorts
    by the EMBEDDED chat id (``chat_YYYYMMDD_HHMMSS_…``) — NOT the raw filename — so a name prefix
    can't reshuffle the chronological order. Skips unreadable/non-chat files. ``[]`` when disabled.
    """
    if not _enabled():
        return []
    try:
        n = max(0, min(int(limit), int(cap)))
    except (TypeError, ValueError):
        n = 5
    if n == 0:
        return []
    try:
        cands = [(cid, p) for p in _root().glob("*.md")
                 for cid in (_chat_id_from_path(p),) if cid]
    except Exception:
        return []
    cands.sort(key=lambda t: t[0], reverse=True)   # by chat id (chronological), prefix-agnostic
    out: list = []
    for cid, path in cands[:n]:
        try:
            size = path.stat().st_size
            # NEVER load a whole file just for metadata. For a normal (small) chat, read it all so
            # turns/lines counts are exact; for an oversized file, read only the head — frontmatter
            # and the preview turn live at the top — and report the true byte size from stat. This
            # is the guard that stops a runaway chat file from OOM'ing the History panel.
            if size <= _META_READ_CAP:
                text = path.read_text(encoding="utf-8", errors="replace")
                meta = _meta_from_text(path, text)
            else:
                with open(path, "rb") as fh:
                    head = fh.read(_META_READ_CAP).decode("utf-8", "replace")
                meta = _meta_from_text(path, head)
                meta["bytes"] = size                 # true size; head-derived line/turn counts are partial
                meta["truncated"] = True
        except Exception:
            continue
        meta.update(_compacted_meta(cid))          # has_compacted + compacted_at (from the sidecar)
        out.append(meta)
    return out


def read_chat(chat_id: str) -> dict | None:
    """Full markdown + parsed ``turns`` for one chat (read-only). ``None`` if unknown/invalid.
    Resolves by the ``chat_<id>`` suffix, so a name-prefixed file is found just the same."""
    if not _enabled():
        return None
    path = _find_chat_file(chat_id)   # None for an invalid id or a chat with no file
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    meta = _meta_from_text(path, text)
    meta.update(_compacted_meta(chat_id))          # has_compacted + compacted_at (from the sidecar)
    meta["markdown"] = text
    meta["turns_detail"] = _split_turns(text)
    return meta


def lookup_chat_id(pane: dict) -> "str | None":
    """READ-ONLY: the chat_id already mapped to this pane's identity, or None. NEVER mints — safe
    for GET paths (the live Conversation view). Mirrors chat_for_pane's identity lookup exactly, so
    a pane always resolves to ITS OWN chat (a reused pane address gets a fresh identity → no
    cross-talk)."""
    if not _enabled():
        return None
    key = _identity_key(pane or {})
    if not key:
        return None
    with _LOCK:
        reg = _load_pane_registry()
        entry = (reg.get("panes") or {}).get(key)
    if entry and entry.get("chat_id") and ids.is_used(entry["chat_id"]):
        return entry["chat_id"]
    return None


def pane_id_for_chat(chat_id: str) -> str:
    """READ-ONLY: the pane_id whose registry entry carries this chat_id (``""`` when unknown).

    The chat's own frontmatter (``read_chat``) is the primary source of that link, but a chat whose
    ``.md`` has already been unlinked has no frontmatter left — while its tool/code SIBLINGS can
    still be on disk. This is how a delete RETRY (reaping an orphaned sibling from a partially
    failed delete) keeps the refuse-while-live gate instead of having to skip it. Never raises."""
    if not chat_id or not isinstance(chat_id, str):
        return ""
    try:
        with _LOCK:
            reg = _load_pane_registry()
    except Exception:
        return ""
    for entry in (reg.get("panes") or {}).values():
        if isinstance(entry, dict) and entry.get("chat_id") == chat_id:
            return str(entry.get("pane_id") or "")
    return ""


def chat_stat(chat_id: str) -> "tuple | None":
    """(st_mtime_ns, st_size) of a chat's .md file, or None. Cheap change-gate key for the live view:
    re-parse the conversation ONLY when the file has grown/changed since the last read."""
    path = _find_chat_file(chat_id)
    if path is None:
        return None
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


# Status / tool-activity lines a streaming capture can leave inside a stored turn — dropped at READ
# time so already-persisted leaks vanish from the Conversation without rewriting history. Covers:
# Claude's working-spinner glyphs (incl. ✢), the "… · ↓ N tokens" cost meter (anywhere in the line),
# the collapsed tool-activity summary ("Reading 2 files, running 1 shell command…"), the braille
# spinner, opencode box-bars, and the misc Actualizing…/Crunched/esc-to-interrupt status. (`•` is
# Claude's assistant bullet — kept only as a leading spinner glyph + space, never mid-prose.)
_STATUS_LINE_RE = re.compile(
    r"^[✻⊛✱✽✢✶✷✸✹✺✣∗*•·]\s"
    r"|^[⠀-⣿]"
    r"|^[┃\s]*┃[┃\s]*$"
    r"|Actualizing…|Crunched for|esc to interrupt"
    r"|.*?·\s*↓\s*[\d.,]+\s*[kKmM]?\s*tokens?"
    r"|^(?:Reading|Running|Writing|Editing|Listing|Searching|Fetching|Creating|Updating)\s+\d+\s+"
    r"(?:files?|shell commands?|director(?:y|ies)|edits?|items?)"
    r"(?:,\s+(?:reading|running|writing|editing|listing|searching|fetching|creating|updating)\s+\d+\s+"
    r"(?:files?|shell commands?|director(?:y|ies)|edits?|items?))*…\s*$",
    re.IGNORECASE,
)


# Bounded TAIL read for the marker stream (train 2026-07-31_0005): a long-lived chat's .md grows
# unbounded (a live kimi store passed 1.2 MB) and the Conversation view re-parses it on every
# change — reading+parsing the WHOLE file to serve its last ``max_lines`` marker lines was the
# poll-loop bottleneck. The .md self-synchronizes on its ``## <ts> - <role>`` section headings
# (``_split_turns`` ignores everything before the first heading, so a window cut mid-turn simply
# drops that partial turn — exactly the content the tail line-cap would have cut away anyway), so
# read a growing tail window until the TRANSFORMED stream fills the cap. Worst case = one full
# read (the old behaviour); the common case is bounded by what is SERVED, not by the file's size.
_TAIL_READ_MIN_BYTES = 64 * 1024
_TAIL_READ_BYTES_PER_LINE = 160   # initial window estimate per wanted marker line


def _turn_windows(path, max_lines: int):
    """Yield ``turns_detail`` parses of a growing TAIL window of the chat file (read-only).

    The first window is sized for ``max_lines`` marker lines; each later yield doubles it, and the
    LAST yield always covers the whole file. ``max_lines`` falsy => a single full-file yield (the
    old uncapped behaviour, byte-for-byte). The caller transforms each window and stops iterating
    when the transformed stream fills its cap — the sufficiency is measured AFTER cleaning and the
    streaming-partial collapse, so a collapse-heavy (grok-style) store grows the window instead of
    under-serving. Never raises — an unreadable/vanishing file yields a single ``[]``."""
    try:
        size = path.stat().st_size
    except OSError:
        yield []
        return
    capped = bool(max_lines and max_lines > 0)
    if size <= 0:
        yield []
        return
    window = (min(size, max(_TAIL_READ_MIN_BYTES, max_lines * _TAIL_READ_BYTES_PER_LINE))
              if capped else size)
    while True:
        try:
            with open(path, "rb") as fh:
                if window < size:
                    fh.seek(size - window)
                data = fh.read()
        except OSError:
            yield []
            return
        text = data.decode("utf-8", "replace")
        if window < size:
            # drop the partial first line — a cut heading line is no heading, and a cut body line
            # belongs to a turn whose heading we may not hold; the heading-sync does the rest.
            nl = text.find("\n")
            text = text[nl + 1:] if nl >= 0 else ""
        yield _split_turns(text)
        if window >= size:
            return
        window = min(size, window * 2)


def _markers_from_turns_detail(turns_detail, *, suppression_stats=None) -> "tuple[list, list]":
    """The UNCAPPED (marker lines, stamp array) for one parsed window — steps 1-3 of
    ``conversation_markers_with_turns`` (clean, collapse streaming partials, emit), factored out
    so the growing-window loop can measure the TRANSFORMED stream's length. When supplied,
    ``suppression_stats`` records every stored turn removed by status cleanup or the
    streaming-repaint fold so the serving endpoint can disclose it instead of silently presenting
    fewer turns than the store."""
    def _record_suppression(reason):
        if suppression_stats is None:
            return
        suppression_stats["count"] = int(suppression_stats.get("count") or 0) + 1
        reasons = suppression_stats.setdefault("reasons", {})
        reasons[reason] = int(reasons.get(reason) or 0) + 1

    # 1) clean each turn's text (drop status-spinner lines), keeping the section stamp alongside
    cleaned = []
    for t in turns_detail:
        role = (t.get("role") or "").lower()
        raw_text = t.get("text") or ""
        if role == "assistant" and t.get("source") == "provider_codex":
            # codex's memory-citation trailer is internal provenance written INTO the message
            # body; the heading's provider provenance is what licenses removing it here. The
            # stored section keeps it verbatim (audit), only the served stream drops it.
            raw_text = vendor_codex.strip_memory_citations(raw_text)
        raw_lines = raw_text.splitlines()
        body = "\n".join(ln for ln in raw_lines
                         if ln.strip() and not _STATUS_LINE_RE.match(ln.strip())).strip()
        if body:
            cleaned.append((role, body, t.get("when") or "", t.get("source") or ingress.UNKNOWN,
                            t.get("input_seq")))
        elif any(ln.strip() for ln in raw_lines):
            # The stored section existed but every content line was serve-time status chrome.
            # Partial line cleaning leaves the turn visible and is not a turn suppression; only
            # this WHOLE-section removal contributes to the operator-visible count.
            _record_suppression("status_turn_cleanup")
    # 2) collapse streaming partials: a turn whose text is STRICTLY EXTENDED by the next SAME-role
    #    turn. The `!=` is load-bearing: an EQUAL neighbour is not a partial render, and for the
    #    user role it is a genuine second send ("yes" / "yes", "continue" / "continue") that the
    #    ordinal write rule deliberately kept — collapsing it here would silently undo that and
    #    show one turn where the operator sent two. (Assistant duplicates never reach this point;
    #    append_assistant_message hash-dedupes them at write time.) A dropped partial's stamp goes
    #    with it — the SURVIVOR's stamp is the one emitted below.
    collapsed = []
    def _identity(src, input_seq):
        if not src or input_seq is None:
            return None
        try:
            return f"{src}#{int(input_seq)}"
        except (TypeError, ValueError):
            return None

    for i, (role, body, when, src, input_seq) in enumerate(cleaned):
        nxt = cleaned[i + 1] if i + 1 < len(cleaned) else None
        this_id = _identity(src, input_seq)
        next_id = _identity(nxt[3], nxt[4]) if nxt else None
        # Text can identify a screen-streaming partial only when durable provenance does not
        # contradict it.  Distinct provider reply ids are distinct turns whatever their text;
        # identity on only one side is equally ineligible for a text guess.  Equal ids may still
        # describe two compatible sections/renders of the same logical turn.
        identity_allows_merge = (this_id is None and next_id is None) or (
            this_id is not None and this_id == next_id)
        if (nxt and nxt[0] == role and nxt[1] != body and nxt[1].startswith(body)
                and identity_allows_merge):
            _record_suppression("repaint_compaction")
            continue
        collapsed.append((role, body, when, src, input_seq))
    # 3) emit marker lines + the parallel stamp array in ONE walk. ``src`` is the user turn's
    #    ingress provenance (``chat_history.ingress``) riding ALONGSIDE the text, exactly like the
    #    stamp does — the marker stream itself stays byte-identical, so every consumer that keys
    #    on "❯ user" / "● assistant" is untouched.
    out: list = []
    turns: list = []
    for role, body, when, src, input_seq in collapsed:
        entry = {"i": len(out), "role": role, "ts": when}
        if src:
            entry["source"] = src
        if input_seq is not None:
            entry["input_seq"] = input_seq
        turns.append(entry)
        out.append("❯ user" if role == "user" else "● assistant")
        out.extend(body.splitlines())
        out.append("")
    return out, turns


def chat_file(chat_id: str):
    """The chat's on-disk .md ``Path`` (or ``None``) — READ-ONLY provenance for the Conversation
    view's ``path`` field, so a store-served payload names the file it came from."""
    if not _enabled():
        return None
    return _find_chat_file(chat_id)


def conversation_markers_with_turns(chat_id: str, *, max_lines: int = 5000,
                                    suppression_stats=None) -> "tuple[list, list]":
    """The ``conversation_markers`` stream PLUS a parallel ``turns`` stamp array (read-only) — the
    additive "when said" feed. The durable ``.md`` stamps every turn (``## <ts> - user|assistant``;
    user = the REAL send-box time, assistant = the sweep-append time), but the plain marker stream
    drops them — this sibling carries them alongside, with the text stream itself untouched.

    Returns ``(lines, turns)``:
      * ``lines`` — byte-identical to ``conversation_markers`` (that function IS the thin
        ``lines``-only wrapper around this one walk, so the two can never diverge; consumers key
        on the exact ``❯ user`` / ``● assistant`` marker strings, which stay as they are);
      * ``turns`` — ``[{"i": <index of the turn's marker line in ``lines``>,
        "role": "user"|"assistant", "ts": "<the section-heading stamp>",
        "source": "<durable source>", "input_seq": <identity seq>}]``, in stream order.
        ``source``/``input_seq`` are present when the heading carries provenance: ingress identity
        on user turns and provider identity on provider assistant turns. They are absent on
        screen-swept assistants and older unstamped turns, so unknown stays visibly unknown rather
        than being guessed. The streaming-partial collapse keeps the SURVIVOR's stamp (the
        completed turn's), exactly like it keeps the survivor's text.

    The ``max_lines`` tail-cap applies to BOTH lists in one place, so a capped chat's indices still
    point at the right marker lines in the CAPPED stream (a turn whose marker line was capped away
    drops out of ``turns`` entirely). Empty/unknown chat → ``([], [])``.

    ``suppression_stats``, when supplied, is replaced with the count and reasons for any stored
    turns removed by the streaming-repaint fold. It is an additive output seam: the established
    ``(lines, turns)`` return shape stays unchanged.

    The file is read through ``_turn_windows`` — a bounded tail window grown until the
    TRANSFORMED stream fills ``max_lines``, never the whole multi-MB store by default (the
    change-gated callers re-parse on every append).
    """
    if suppression_stats is not None:
        suppression_stats.clear()
    if not _enabled():
        return [], []
    path = _find_chat_file(chat_id)
    if path is None:
        return [], []
    out: list = []
    turns: list = []
    selected_stats: dict = {}
    for turns_detail in _turn_windows(path, max_lines):
        # A capped read may grow through several candidate windows. Only the SELECTED window's
        # suppressions describe the served stream; accumulating discarded candidates would count
        # the same stored repaint more than once.
        window_stats: dict = {}
        out, turns = _markers_from_turns_detail(
            turns_detail, suppression_stats=window_stats)
        selected_stats = window_stats
        if not (max_lines and max_lines > 0) or len(out) >= max_lines:
            break
    if suppression_stats is not None:
        suppression_stats.update(selected_stats)
    # 4) the tail-cap applies to BOTH lists in one place — a capped chat must not shift an index
    if max_lines and len(out) > max_lines:
        cut = len(out) - max_lines
        out = out[-max_lines:]
        turns = [{**t, "i": t["i"] - cut} for t in turns if t["i"] >= cut]
    return out, turns


def conversation_markers(chat_id: str, *, max_lines: int = 5000) -> list:
    """The chat as the shared ``❯ user`` / ``● assistant`` marker stream the Conversation view renders
    (read-only). Built from the accumulated, screen-driven chat file — so it shows the FULL two-sided
    conversation, not just the momentary on-screen tail. Tail-capped to the last ``max_lines``.

    Display hygiene: drops claude's status-spinner lines (``✽ Actualizing…`` / ``✻ Crunched…``) that
    a streaming capture can leave in a turn, then collapses streaming-partial duplicates (a turn whose
    cleaned text equals, or is a prefix of, the next same-role turn's).

    This is the thin ``lines``-only wrapper over ``conversation_markers_with_turns`` — the marker
    stream is byte-identical by construction (one shared walk builds both outputs)."""
    return conversation_markers_with_turns(chat_id, max_lines=max_lines)[0]


_INJECT_FOOT = "===== end injected history ====="


def plain_transcript(chat_id: str, *, max_chars: int = 0) -> "str | None":
    """A plain ``role: text`` transcript of a chat, for feeding a compactor model (read-only).

    Tail-capped to ``max_chars`` (keeps the MOST RECENT portion, prefixing a truncation note) when
    > 0 — so a long chat can't overflow the model's context. ``None`` if the chat is unknown.
    """
    rec = read_chat(chat_id)
    if rec is None:
        return None
    parts = []
    for t in rec.get("turns_detail") or []:
        b = (t.get("text") or "").strip()
        if b:
            parts.append("%s: %s" % (t.get("role") or "?", b))
    txt = "\n\n".join(parts)
    if max_chars and len(txt) > max_chars:
        txt = "[…earlier conversation truncated…]\n\n" + txt[-max_chars:]
    return txt


def format_for_inject(chat_id: str, *, body: "str | None" = None, compacted: bool = False) -> "dict | None":
    """Build the delimited injection text for a chat (read-only). ``None`` if unknown.

    ``body is None``  → FULL mode: the whole conversation rendered as ``[role] text`` blocks.
    ``body`` given    → use it verbatim (e.g. the LAB-compacted briefing); ``compacted`` tags the header.

    The result is wrapped in an ``injected history`` delimiter so the receiving agent sees a clearly
    BOUNDED context block (not mistaken for fresh user input). Returns
    ``{text, chars, chat_id, runtime, compacted}``.
    """
    rec = read_chat(chat_id)
    if rec is None:
        return None
    if body is None:
        parts = []
        for t in rec.get("turns_detail") or []:
            b = (t.get("text") or "").strip()
            if b:
                parts.append("[%s] %s" % (t.get("role") or "?", b))
        body = "\n\n".join(parts)
    tag = "injected history (compacted)" if compacted else "injected history"
    head = "===== %s: %s (%s, %s) =====" % (
        tag, rec["chat_id"], rec.get("runtime") or "?", rec.get("created_at") or "?")
    text = "%s\n%s\n%s" % (head, (body or "").strip(), _INJECT_FOOT)
    return {"text": text, "chars": len(text), "chat_id": rec["chat_id"],
            "runtime": rec.get("runtime") or "", "compacted": bool(compacted)}


def _delete_siblings(chat_id: str) -> dict:
    """Unlink this chat_id's SIBLING store files (tool_calls/<id>.jsonl, code_history/<id>.md).

    The three stores share ONE chat_id, so deleting only the chat ``.md`` would orphan the
    other two forever (ids are never reused, so nothing can ever name them again). Each
    sibling package unlinks its OWN file through its own ``delete_for_chat`` — one exact path
    per store, never a glob over the store dirs — and a missing/unreadable sibling is reported,
    never raised: losing the chat's own file must not depend on a sibling's mood.

    Returns ``{"tool": bool, "code": bool, "errors": [str]}`` — ``True`` per store means a file
    was actually removed (``False`` = nothing there, which is the normal case for a chat with no
    tool calls or no code changes)."""
    out = {"tool": False, "code": False, "errors": []}
    for key, module_name in (("tool", "tool_calls.store"), ("code", "code_history.store")):
        try:
            from importlib import import_module
            res = import_module(module_name).delete_for_chat(chat_id)
        except Exception as exc:   # a sibling that cannot even be imported/called
            out["errors"].append(f"{key}: {exc}")
            continue
        out[key] = bool(res.get("deleted"))
        if not res.get("ok"):
            out["errors"].append(f"{key}: {res.get('error') or 'delete failed'}")
    return out


def _clear_stamp_or_report(chat_id: str, siblings: dict) -> bool:
    """Clear this chat's durable send-box stamp; report rather than swallow a failure.

    THE SET SIDE AND THE CLEAR SIDE ARE NOT THE SAME KIND OF BEST-EFFORT, and treating them alike
    is what made this worth a helper. A failed STAMP costs a fact the very next turn rewrites —
    `_mark_sendbox_durable` returns False, the flag stays false, and the retry happens. A failed
    CLEAR has no next turn: deletion is terminal and ids are never reused, so nothing ever revisits
    that row. It does not lose information, it RETAINS WRONG information permanently — `sendbox_seen`
    keeps answering True for a transcript the operator removed, and the readers that consume it are
    real (`closed_session_history.session_sendbox`, `api/pane_live._sendbox_driven_chat`,
    `api/recordings.py`).

    So it must not be silent. `ok` still stays True — the chat file really was deleted, and failing
    the whole delete over a metadata write would leave the operator unable to delete at all — but
    the failure goes where an operator already looks.

    IT RIDES `siblings["errors"]` BECAUSE THAT LIST HAS A READER. The API passes it out as
    `sibling_errors` and static/app.js:3939 puts it in front of the operator. A correctly-named new
    field with nothing reading it is the criticism item 3 already earned; the message says what it
    is, so the imperfect container cannot mislead. `stamp_cleared` is returned alongside for
    programmatic callers — and it is now ALSO on the HTTP response (api/chat_history.py), which
    that sentence claimed before it was true of anything but this function.
    """
    try:
        # NOTHING TO CLEAR IS NOT A FAILED CLEAR, and `update_meta` cannot tell them apart: it
        # answers False both when the write failed and when the id has no row (it never creates
        # one — that is deliberate, see `ids.update_meta`). Treating those alike made a delete of
        # an UNKNOWN chat id report a retained stamp, which turned the API's 404 into a 200 —
        # caught by test_delete_endpoint_unknown_404, in a file I had not touched. The finding is
        # about wrong information being RETAINED; where there is none, there is nothing to report.
        # Read under the same store lock the caller already holds, so nothing can set the stamp
        # between this check and the write below.
        meta = ids.read_meta(chat_id)
        if not meta or not meta.get("sendbox"):
            return True
        if ids.update_meta(chat_id, sendbox=False):
            return True
        reason = "registry write failed"
    except Exception as exc:  # noqa: BLE001 — a delete must never raise over its metadata
        reason = str(exc)
    log.warning("chat %s deleted but its send-box provenance stamp could NOT be cleared (%s) — "
                "sendbox_seen will keep answering True for a chat that no longer exists, and "
                "nothing retries this", chat_id, reason)
    if isinstance(siblings, dict):
        siblings.setdefault("errors", []).append(
            f"provenance stamp: not cleared ({reason}) — this chat may still be reported as "
            f"send-box driven")
    return False


def delete_chat(chat_id: str) -> dict:
    """Delete a chat's ``.md`` — and its sibling tool/code history files (idempotent).

    The live-or-not gate is enforced by the CALLER (app.py, which can see ptyd's live list) — this
    just unlinks the file, so it can stay a pure ``chat_history/`` write (outside the read-only
    observatory/ package). ``id_registry`` is left intact (ids are never reused, so a future pane
    can't inherit this id). Returns ``{ok, deleted, siblings}``; never raises. ``deleted`` is False
    when the chat file was already gone (still ``ok`` — idempotent), and ``siblings`` reports the
    tool/code sibling unlinks (see ``_delete_siblings``) — they are attempted on EVERY path,
    including the already-gone one, so a half-deleted chat can never leave them orphaned."""
    if not _enabled():
        return {"ok": False, "deleted": False, "error": "chat history disabled"}
    if not ids.is_valid_id(chat_id):
        return {"ok": False, "deleted": False, "error": "invalid chat id"}
    path = _find_chat_file(chat_id)   # the actual file (prefixed or canonical), or None if gone
    # Also remove the compacted sidecar (if any) so a delete never leaves an orphan summary behind.
    sidecar = _find_compacted_file(chat_id)
    if path is None and sidecar is None:
        siblings = _delete_siblings(chat_id)    # the .md is gone; its siblings may not be
        with _LOCK:
            dedup_evict(chat_id)                # see below — the ALREADY-GONE path must evict too
            cleared = _clear_stamp_or_report(chat_id, siblings)   # ...and so must the stamp
        # already gone — idempotent
        return {"ok": True, "deleted": False, "siblings": siblings, "stamp_cleared": cleared}
    try:
        if path is not None:
            path.unlink()
        if sidecar is not None:
            sidecar.unlink()
    except Exception as exc:
        return {"ok": False, "deleted": False, "error": str(exc)}
    siblings = _delete_siblings(chat_id)
    with _LOCK:
        # The chat has no file any more, so its DERIVED dedup memory must go with it — on EVERY
        # successful path, including the idempotent already-gone one. A cache that outlives the file
        # is worse than useless: chat_for_pane recreates the .md for a still-live pane, and the stale
        # hashes would then skip that pane's next turns as "duplicates" — silently swallowing content
        # into a file that no longer holds it. Evicting AFTER the sibling unlinks clears the tool +
        # code buckets for this chat in the same sweep (dedup_evict drops every kind at once).
        dedup_evict(chat_id)
        # AND THE DURABLE PROVENANCE, which the dedup cache is only the fast copy of. Item 7 put
        # the send-box stamp in the id registry precisely so it OUTLIVES the .md — that is what
        # makes it survive a rotation. A delete is the opposite of a rotation: the operator is
        # removing this chat, and a stamp left behind would answer for a transcript that no longer
        # exists. The registry ROW stays (ids are never reused, so the id can never come back);
        # only the provenance it carried is cleared.
        cleared = _clear_stamp_or_report(chat_id, siblings)
    return {"ok": True, "deleted": path is not None, "siblings": siblings,
            "stamp_cleared": cleared}


# Max stored display name. A friendly label, not prose — keep it short so a row stays one line.
_NAME_MAX = 80


def _clean_name(name) -> str:
    """Normalise an operator-supplied chat name: one line, collapsed whitespace, capped. May be ""."""
    s = "" if name is None else str(name)
    s = " ".join(s.split())          # strip + collapse ALL whitespace (incl. newlines) to single spaces
    return s[:_NAME_MAX]


def _rewrite_frontmatter(text: str, updates: dict) -> "str | None":
    """Return ``text`` with the leading ``--- … ---`` frontmatter updated by ``updates`` (set a key,
    or DROP it when its value is ``None``/``""``). The body after the closing ``---`` is preserved
    byte-for-byte. Returns ``None`` if ``text`` has no parseable frontmatter (caller leaves the file
    untouched). Existing keys keep their position+order; new keys are appended to the block."""
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    head = text[3:end].strip("\n")
    body = text[end:]                # starts at "\n---" — the closing fence + everything after, verbatim
    pending = dict(updates)
    out_lines = []
    for line in head.splitlines():
        key = line.partition(":")[0].strip() if ":" in line else None
        if key is not None and key in pending:
            val = pending.pop(key)
            if val in (None, ""):
                continue             # DROP the key
            out_lines.append(f"{key}: {_yaml_scalar(val)}")
        else:
            out_lines.append(line)
    for key, val in pending.items():
        if val not in (None, ""):
            out_lines.append(f"{key}: {_yaml_scalar(val)}")
    return "---\n" + "\n".join(out_lines) + body


def set_chat_name(chat_id: str, name) -> dict:
    """Set (or clear) a chat's operator name. A panel WRITE, in this sibling package so app.py stays
    read-only. Renames the LABEL only — the immutable ``chat_id`` (the identity the pane/id registries
    point at, and the suffix everything resolves by) is never touched.

    Two carriers, kept in sync: the exact display name in the frontmatter ``name:`` (what the panel
    shows — full case/space/unicode) AND a filesystem-safe SLUG PREFIX on the file itself
    (``<slug>_<chat_id>.md``) so the file browser reads ``kalmari_chat_…``. An empty name clears both
    (file → canonical ``<chat_id>.md``, ``name:`` dropped → row falls back to the message preview).
    The body is preserved byte-for-byte; the rename writes the new file then removes the old (so a
    crash leaves the chat readable, never lost). Returns ``{ok, name, file}``; ``{ok: False, error}``
    on invalid/unknown/disabled/write error; never raises."""
    if not _enabled():
        return {"ok": False, "error": "chat history disabled"}
    if not ids.is_valid_id(chat_id):
        return {"ok": False, "error": "invalid chat id"}
    src = _find_chat_file(chat_id)
    if src is None:
        return {"ok": False, "error": "unknown chat id"}
    clean = _clean_name(name)
    slug = _slug(clean)
    dst_name = f"{slug}_{chat_id}.md" if slug else f"{chat_id}.md"
    try:
        with _LOCK:
            dst = _safe(dst_name)
            text = src.read_text(encoding="utf-8", errors="replace")
            new_text = _rewrite_frontmatter(text, {"name": clean})
            if new_text is None:
                return {"ok": False, "error": "chat file has no frontmatter"}
            _atomic_write_text(dst, new_text)         # write the (possibly renamed) target first
            # Then drop EVERY other file for this chat id (the old name, plus any orphan a prior
            # power-loss-mid-rename may have left) — so a chat converges to exactly ONE file.
            for other in _root().glob(f"*{chat_id}.md"):
                if other.resolve() != dst.resolve() and other.is_file():
                    try: other.unlink()
                    except Exception: pass
            # Keep the compacted sidecar's prefix in sync so the file browser stays tidy.
            sidecar = _find_compacted_file(chat_id)
            if sidecar is not None:
                sidecar_dst = _safe(f"{slug}_{chat_id}_compacted.md" if slug else f"{chat_id}_compacted.md")
                if sidecar_dst.resolve() != sidecar.resolve():
                    try: _atomic.replace(sidecar, sidecar_dst)
                    except Exception: pass
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "name": clean, "file": dst_name}


# --- compacted SIDECAR file (a Local-LLM summary kept BESIDE the full-history chat) ----------
# The original ``<prefix>chat_<id>.md`` is never modified; the compaction lives in a sibling
# ``<prefix>chat_<id>_compacted.md``. Both resolve by the immutable ``chat_<id>`` suffix, but the
# ``_compacted`` sidecar is INVISIBLE to normal chat enumeration (``_find_chat_file`` globs
# ``*<id>.md`` and ``_CHAT_ID_IN_NAME_RE`` requires ``<id>.md$`` — neither matches ``<id>_compacted.md``),
# so it never shows as a duplicate row. It's detected only by the dedicated glob below.

def _compacted_path_for(original):
    """The sidecar path for an original chat file: ``<stem>.md`` -> ``<stem>_compacted.md`` (same dir,
    same name prefix)."""
    return original.with_name(original.stem + "_compacted.md")


def _find_compacted_file(chat_id: str):
    """Locate a chat's compacted sidecar by the ``chat_<id>_compacted.md`` suffix (prefix-agnostic).
    Returns the ``Path`` or ``None``. Never raises."""
    if not ids.is_valid_id(chat_id):
        return None
    try:
        matches = [p for p in _root().glob(f"*{chat_id}_compacted.md") if p.is_file()]
    except Exception:
        return None
    return sorted(matches, key=lambda p: p.name)[0] if matches else None


def has_compacted(chat_id: str) -> bool:
    """True when a compacted sidecar exists for this chat (gates the UI's 'Inject compacted')."""
    return _find_compacted_file(chat_id) is not None


def _compacted_meta(chat_id: str) -> dict:
    """``{has_compacted, compacted_at}`` for a chat — read from the sidecar's frontmatter if present."""
    p = _find_compacted_file(chat_id)
    if p is None:
        return {"has_compacted": False, "compacted_at": ""}
    try:
        fm = _parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        fm = {}
    return {"has_compacted": True, "compacted_at": fm.get("compacted_at") or ""}


def write_compacted_file(chat_id: str, briefing: str, *, now=None) -> dict:
    """Write/refresh the chat's compacted SIDECAR (``<prefix>chat_<id>_compacted.md``), leaving the
    full-history original UNTOUCHED. The sidecar carries frontmatter pointing back to the source plus
    the LLM briefing as its body. Resolves by the ``chat_<id>`` suffix (works on a renamed file).
    ``{ok, file, compacted_at}``; ``{ok: False, error}`` on invalid/unknown/disabled/empty; never raises."""
    if not _enabled():
        return {"ok": False, "error": "chat history disabled"}
    if not ids.is_valid_id(chat_id):
        return {"ok": False, "error": "invalid chat id"}
    body = (briefing or "").strip()
    if not body:
        return {"ok": False, "error": "empty compaction"}
    src = _find_chat_file(chat_id)
    if src is None:
        return {"ok": False, "error": "unknown chat id"}
    when = now or timekeeper.now_local()
    iso = timekeeper.now_local_iso(when)
    try:
        ofm = _parse_frontmatter(src.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        ofm = {}
    dst = _compacted_path_for(src)
    fields = [
        ("chat_id", chat_id),
        ("created_at", ofm.get("created_at") or iso),
        ("compacted_at", iso),
        ("runtime", ofm.get("runtime") or ""),
        ("name", ofm.get("name") or ""),
        ("source", src.name),
        ("kind", "compacted"),
    ]
    head = "---\n" + "\n".join(f"{k}: {_yaml_scalar(v)}" for k, v in fields) + "\n---\n"
    title = f"\n# Compacted — {ofm.get('name') or chat_id}\n\n"
    text = head + title + body.rstrip("\n") + "\n"
    try:
        with _LOCK:
            _ensure_dir()
            _atomic_write_text(dst, text)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "file": dst.name, "compacted_at": iso}


def compacted_briefing(chat_id: str) -> "str | None":
    """The saved compaction's briefing TEXT (body after the sidecar's frontmatter + title), for
    injecting without re-running the LLM. ``None`` if no sidecar exists."""
    p = _find_compacted_file(chat_id)
    if p is None:
        return None
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    # strip frontmatter, then the leading "# Compacted — …" title line if present
    end = text.find("\n---", 3)
    body = text[end + 4:] if (text.startswith("---") and end != -1) else text
    body = body.lstrip("\n")
    if body.startswith("# Compacted"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    return body.strip()
