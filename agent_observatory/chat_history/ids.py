"""chat_history/ids.py — collision-proof chat-id minting + the id registry.

A chat id looks like ``chat_20260616_101530_8f3a9c2d`` (``chat_<date>_<time>_<8 hex>``).
Every minted id is recorded in ``id_registry.json`` (atomic tempfile + ``os.replace``) and
``new_chat_id`` REFUSES to return an id already present, retrying with fresh entropy. Ids
are never reused, so a recycled pane/address can never resurrect a prior chat.

Stdlib only. The registry write is the same atomic primitive the pane recorder uses for its
meta files; a module ``RLock`` serialises the read-modify-write so two concurrent sends
can't both think they minted a fresh id.
"""
from __future__ import annotations

import json
import re
import secrets
import threading
from datetime import datetime

from common.atomic import atomic_write_json

from . import timekeeper

_LOCK = threading.RLock()
_MAX_RETRIES = 1000

# Strict shape, used to validate ids before they ever touch a filesystem path (defence in
# depth — the generator already only emits this form, but reserve_chat_id is public).
ID_RE = re.compile(r"^chat_\d{8}_\d{6}_[0-9a-f]{8}$")


def _dir():
    from observatory import config
    return config.CHAT_HISTORY_DIR


def registry_path():
    return _dir() / "id_registry.json"


def is_valid_id(chat_id: str) -> bool:
    return bool(ID_RE.match(str(chat_id or "")))


def _random_token() -> str:
    """8 hex chars of entropy. A seam so a test can force a collision deterministically."""
    return secrets.token_hex(4)


def _format_id(now: datetime, token: str) -> str:
    return f"chat_{now.strftime('%Y%m%d_%H%M%S')}_{token}"


def _load_registry() -> dict:
    p = registry_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ids": {}}
    if not isinstance(raw, dict):
        return {"ids": {}}
    if not isinstance(raw.get("ids"), dict):
        raw["ids"] = {}
    return raw


def _atomic_write_json(path, data: dict) -> None:
    """Atomically write `data` as JSON — facade over :func:`common.atomic.atomic_write_json`.

    Kept as a module-local name (same signature, byte-identical output) so existing call
    sites and tests that reference ``ids._atomic_write_json`` keep resolving after the dup
    was unified into the shared primitive.
    """
    atomic_write_json(path, data)


def is_used(chat_id: str) -> bool:
    """True if `chat_id` is already recorded in the registry."""
    if not chat_id:
        return False
    with _LOCK:
        return chat_id in _load_registry().get("ids", {})


def find_by_identity(identity: str) -> list:
    """All chat ids reserved under `identity`, EARLIEST-first (by reserved_at).

    The registry records, for every chat, the pane identity it was minted under. That makes this
    the BACKUP source of the identity→chat mapping when ``pane_registry.json`` loses an entry — a
    concurrent-write race during an observatory restart wiped the entry, so the reuse path saw none
    and would otherwise MINT a fresh chat, splitting an unchanged pane's history across two files.
    Earliest-first so the caller reuses the ORIGINAL chat (the one carrying the accumulated history).
    """
    if not identity:
        return []
    with _LOCK:
        ids_map = _load_registry().get("ids", {})
    matches = [(cid, m.get("reserved_at", "")) for cid, m in ids_map.items()
               if isinstance(m, dict) and m.get("identity") == identity]
    matches.sort(key=lambda x: (x[1], x[0]))   # earliest reserved_at first; id breaks ties stably
    return [cid for cid, _ in matches]


def reserve_chat_id(chat_id: str, *, meta: dict | None = None) -> str:
    """Record `chat_id` in the registry (atomic, idempotent). Returns the id.

    Raises ``ValueError`` for an id that doesn't match :data:`ID_RE` (never let a crafted
    id reach a ``<chat_id>.md`` path).
    """
    if not is_valid_id(chat_id):
        raise ValueError(f"invalid chat id: {chat_id!r}")
    with _LOCK:
        reg = _load_registry()
        ids = reg.setdefault("ids", {})
        if chat_id not in ids:
            entry = {"reserved_at": timekeeper.now_local_iso()}
            if meta:
                entry.update(meta)
            ids[chat_id] = entry
            _atomic_write_json(registry_path(), reg)
        return chat_id


def update_meta(chat_id: str, **fields) -> bool:
    """Merge `fields` into an EXISTING entry. True when the registry holds them on disk.

    The mutate half ``reserve_chat_id`` never had. Per-chat meta could only be written at mint
    time, so a fact learned LATER had nowhere durable to go that outlives the chat's ``.md`` —
    which is Phase 5 item 7: the send-box stamp lives in that file's frontmatter and is lost when
    the file rotates, while the chat id, and everything the operator joins to it, survives.

    THIS REGISTRY AND NOT ``pane_registry.json``. The first attempt at item 7 wrote the pane
    registry from an append and broke four tests: that file is re-thinned against the current clock
    on every save (``store._save_pane_registry``), so an out-of-band write re-evaluates staleness
    for OTHER entries and can prune live ones. ``id_registry.json`` has no pruning at all — ids are
    never reused, so nothing may ever leave it — which is exactly the lifetime a durable stamp
    needs.

    IT NEVER CREATES. Minting is ``reserve_chat_id``'s job alone, and an id that appeared here
    without being minted would be treated as used forever by ``new_chat_id`` — a typo could burn an
    id, and a caller could reserve one while skipping the validation the mint path performs. An
    unknown id is a False, not a new row.
    """
    if not fields or not is_valid_id(chat_id):
        return False
    with _LOCK:
        reg = _load_registry()
        entry = reg.get("ids", {}).get(chat_id)
        if not isinstance(entry, dict):
            return False
        if all(entry.get(k) == v for k, v in fields.items()):
            return True                      # already on disk — do not rewrite to say so
        entry.update(fields)
        try:
            _atomic_write_json(registry_path(), reg)
        except OSError:
            return False
        return True


def read_meta(chat_id: str) -> dict:
    """This chat's registry entry, or ``{}``. Never raises."""
    if not is_valid_id(chat_id):
        return {}
    with _LOCK:
        entry = _load_registry().get("ids", {}).get(chat_id)
    return dict(entry) if isinstance(entry, dict) else {}


def new_chat_id(now=None, *, meta: dict | None = None) -> str:
    """Mint a fresh, never-before-used chat id and record it. `now` is injectable for tests."""
    when = now or timekeeper.now_local()
    with _LOCK:
        for _ in range(_MAX_RETRIES):
            cid = _format_id(when, _random_token())
            if not is_used(cid):
                return reserve_chat_id(cid, meta=meta)
        # 16^8 ids per second-stamp — exhausting this means entropy is broken, not bad luck.
        raise RuntimeError("could not mint a unique chat id after retries")
