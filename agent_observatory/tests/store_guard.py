"""Shared helpers for the pane_logs store ISOLATION pin (conftest + the pin tests).

The hazard this pins (train card 2026-07-25_0004): store-writing tests used to resolve the
chat/tool/code stores to the process default ``<repo>/pane_logs/``, so a suite run wrote
fixture chats (pane ids ``K0`` / ``%4`` / ``T2``, ``cwd: /tmp/ws``) into the LIVE store —
clobbering the live ``pane_registry.json`` and minting orphaned junk chats in production.

The stores (``chat_history/store.py``, ``code_history/store.py``, ``tool_calls/store.py``,
``recorder/store.py``, ``chat_history/ids.py``) all read ``observatory.config``'s
``RECORDER_DIR`` / ``CHAT_HISTORY_DIR`` / ``CODE_HISTORY_DIR`` / ``TOOL_CALLS_DIR`` FRESH PER
CALL, so monkeypatching those four attributes redirects every write — no production code
changes needed, and none made (the store is right; only the tests were pointing at the
live dir).

This module is import-clean (no pytest import) so both ``conftest.py`` and the pin tests
can share it. It lives in ``tests/`` next to ``route_introspect.py`` / ``calibration_sims.py``.
"""
from __future__ import annotations

import re
from pathlib import Path

#: The config attributes every pane_logs store root resolves from (read fresh per call by
#: the store modules), paired with the env var config.py reads them from at import time.
#: Both layers are redirected: the attributes cover in-process writers (including ones a
#: test submits to a write pool that fires AFTER the test's own fixture teardown), the env
#: vars cover any subprocess a test spawns (config.py resolves env at ITS import).
#: WAVEFRONT_SESSIONS_DIR (2026-10-26): a spawned wavefront pane's own transcript root.
STORE_ROOT_ATTRS = ("RECORDER_DIR", "CHAT_HISTORY_DIR", "CODE_HISTORY_DIR", "TOOL_CALLS_DIR",
                    "WAVEFRONT_SESSIONS_DIR")
STORE_ROOT_ENV_VARS = (
    "OBSERVATORY_RECORDER_DIR",
    "OBSERVATORY_CHAT_HISTORY_DIR",
    "OBSERVATORY_CODE_HISTORY_DIR",
    "OBSERVATORY_TOOL_CALLS_DIR",
    "OBSERVATORY_WAVEFRONT_SESSIONS_DIR",
)


#: Store-root files the live observatory rewrites continuously and that carry no id of their
#: own — they are indexes OVER the rest of the store, so their mtime moves whenever anything
#: else does. Excused on their own; an escape that touches them also lands id-bearing junk,
#: which is what actually trips the guard (the 2026-07-25_0004 incident clobbered the registry
#: AND minted ``K0``/``%4``/``T2`` chats).
SHARED_INDEX_FILES = frozenset({"registry.jsonl", "chat_history/provider_sessions.json",
                                "chat_history/provider_sessions_retired.jsonl"})

#: A pane id (12 hex) or a chat id (``chat_YYYYMMDD_HHMMSS_<hex>``) as it appears in a path.
_ENTITY_ID_RE = re.compile(r"chat_\d{8}_\d{6}_[0-9a-f]+|[0-9a-f]{12}")


def store_entity_ids(fingerprint):
    """Every pane/chat id the fingerprint's PATHS mention. ``set()`` for None."""
    ids = set()
    for rel, _size, _mtime in (fingerprint or []):
        ids.update(_ENTITY_ID_RE.findall(str(rel)))
    return ids


def unexplained_changes(before, after, *, known_ids):
    """Changed paths that CANNOT be the live observatory working on what it already had.

    The guard this backs cannot ask the filesystem WHO wrote a file, so it asks WHAT was
    written about. A live observatory sweeping while the suite runs appends to a live pane's
    log, rewrites its coordinator record (sometimes byte-identical, mtime only), retires a
    pane from ``open/`` to ``closed/`` — all of it about ids the store ALREADY held, because
    those are the panes it is serving. It cannot invent an id it has never seen.

    A test that escapes isolation is the opposite shape. The incident this pins
    (2026-07-25_0004) wrote fixture chats under pane ids ``K0``, ``%4`` and ``T2`` — ids the
    live store had never held, and which do not even parse as pane ids. So: a change whose
    ids were all present BEFORE the run is the service; anything introducing a new id, or
    carrying no recognisable id at all, is not excused and fails the run.

    The residue is a live pane OPENED mid-run: a genuinely new id, reported as unexplained.
    That is the honest direction to err — it names the file and the operator can see at once
    that it is theirs, whereas the reverse (excusing new ids) would have let the incident
    through.
    """
    b = {rel: (size, mt) for rel, size, mt in (before or [])}
    a = {rel: (size, mt) for rel, size, mt in (after or [])}
    if (before is None) != (after is None):
        return ["the live store itself appeared or vanished during the run"]
    out = []
    for rel in sorted((a.keys() | b.keys())):
        if a.get(rel) == b.get(rel):
            continue
        if str(rel) in SHARED_INDEX_FILES:
            continue
        ids = _ENTITY_ID_RE.findall(str(rel))
        if ids and all(i in known_ids for i in ids):
            continue
        verb = "ADDED" if rel not in b else ("REMOVED" if rel not in a else "CHANGED")
        why = ("carries no pane/chat id at all" if not ids
               else "names id(s) the live store never held: "
                    + ", ".join(sorted(i for i in ids if i not in known_ids)))
        out.append(f"{verb} {rel} — {why}")
    return out


def store_root_values(root):
    """The store roots for a redirected store at ``root`` (attr -> Path)."""
    root = Path(root)
    return {
        "RECORDER_DIR": root,
        "CHAT_HISTORY_DIR": root / "chat_history",
        "CODE_HISTORY_DIR": root / "code_history",
        "TOOL_CALLS_DIR": root / "tool_calls",
        "WAVEFRONT_SESSIONS_DIR": root / "wavefront_sessions",
    }


def redirect_store_roots(mp, root):
    """Point every pane_logs store root at ``root`` via a MonkeyPatch-like handle ``mp``.

    ``mp`` is anything with ``setattr(obj, name, value)`` and ``setenv(name, value)`` —
    a test's function-scoped ``monkeypatch`` or a manual ``pytest.MonkeyPatch()`` for the
    session-scoped layer. Returns the resolved root Path.
    """
    from observatory import config

    values = store_root_values(root)
    for attr in STORE_ROOT_ATTRS:
        mp.setattr(config, attr, values[attr])
    for var, attr in zip(STORE_ROOT_ENV_VARS, STORE_ROOT_ATTRS):
        mp.setenv(var, str(values[attr]))
    return Path(root)


def live_store_root():
    """The store root a NON-redirected process would use: ``<SUITE_ROOT>/pane_logs``.

    Derived from ``config.SUITE_ROOT`` (not from the possibly-redirected ``RECORDER_DIR``)
    so the guard keeps watching the LIVE dir even while the redirect is active.
    """
    from observatory import config

    return Path(config.SUITE_ROOT).resolve() / "pane_logs"


def store_fingerprint(root):
    """Sorted ``(relpath, size, mtime_ns)`` for every FILE under ``root``; ``None`` if absent.

    Reads never move an mtime, so an unchanged fingerprint across a window proves no write
    landed — and a created-then-deleted tree still shows up (``None`` vs ``[]``). This is
    the comparison the live-store guard pins on.
    """
    root = Path(root)
    if not root.exists():
        return None
    return sorted(
        (str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    )


def fingerprint_diff(before, after):
    """Human-readable diff of two fingerprints (added / removed / changed), capped."""
    if before == after:
        return ""
    b = {rel: (size, mt) for rel, size, mt in (before or [])}
    a = {rel: (size, mt) for rel, size, mt in (after or [])}
    lines = []
    for rel in sorted(a.keys() - b.keys()):
        lines.append(f"  ADDED   {rel}")
    for rel in sorted(b.keys() - a.keys()):
        lines.append(f"  REMOVED {rel}")
    for rel in sorted(a.keys() & b.keys()):
        if a[rel] != b[rel]:
            lines.append(f"  CHANGED {rel}")
    cap = 40
    if len(lines) > cap:
        lines = lines[:cap] + [f"  ... and {len(lines) - cap} more"]
    return "\n".join(lines)
