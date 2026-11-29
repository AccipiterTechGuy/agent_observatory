"""chat_history — observatory-owned clean Markdown transcripts, one per live chat.

A durable, human-readable transcript file is kept for every chat session sent through the
shared backend send route, with each user message stamped by local date/time + timezone.
This is SEPARATE from the raw pane recorder (terminal capture deltas) and the Hermes-only
parsed JSON cache.

All filesystem writes live in ``store.py`` / ``ids.py`` (this package is a sibling of the
read-only ``observatory/`` package, like ``recorder/`` and ``operator_settings/``), so the
app.py startup AST self-check that forbids observatory-side mutation stays intact. Per-CLI
append/replace DECISIONS live in ``cli/<cli>_store.py`` modules (dispatched by
``store.STORES.get(source, store.DEFAULT)``); they hold no I/O of their own — they call back
into the main store's mechanism via the ``CTX`` handle it passes down.

A human turn enters through exactly TWO doors, both named in ``ingress.py`` and both landing
in the same writer: the obs send route calls ``resolve_pane`` then
``append_user_message(source=ingress.SENDBOX)`` synchronously at send time, and the background
sweep calls ``sync_messages``, which reconciles the pane's own ``❯ user`` blocks against the
stored turn sequence BY POSITION and records what is genuinely new as
``ingress.DIRECT``. Every stored user section names its door in the heading, so the two can
never be confused after the fact.

Public API (re-exported from ``store``): ``chat_for_pane`` / ``append_assistant_message`` /
``sync_assistant_messages`` round out the surface from the handoff spec. ``sendbox_seen`` is
CHAT-level send-box metadata: True once the composer has driven this chat (per-TURN provenance
is the heading marker, not this flag).
"""
from __future__ import annotations

from . import ingress   # noqa: F401  (the ingestion contract: SENDBOX / DIRECT / is_human_turn)
from .store import (   # noqa: F401
    chat_for_pane,
    append_user_message,
    append_assistant_message,
    sync_assistant_messages,
    sync_messages,
    is_trusted_source,
    resolve_pane,
    sendbox_seen,
)

__all__ = [
    "ingress",
    "chat_for_pane",
    "append_user_message",
    "append_assistant_message",
    "sync_assistant_messages",
    "sync_messages",
    "is_trusted_source",
    "resolve_pane",
    "sendbox_seen",
]
