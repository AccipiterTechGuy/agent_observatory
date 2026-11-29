"""chat_history.cli — per-CLI store modules: the append/replace DECISION, one per divergent CLI.

The main store (``chat_history/store.py``) owns ALL shared mechanism — atomic file I/O, the
dedup cache and its primitives, the section writer/replacer — and runs the same normalise /
chat-resolve / size-cap / exact-hash / fragment gates for every source. What VARIES by CLI is
one policy bit at the fork that follows those gates: does this source full-reparse (kimi — a
grown reply is the SAME turn still streaming, so REPLACE it in place) or emit incremental turns
(claude — APPEND the new capture beside the partial)? That bit lives here, one module per
divergent CLI, dispatched by ``STORES.get(source, DEFAULT)`` — never by an ``if source == …``
in shared code, so a fix for one CLI is physically unable to touch another CLI's write path.

A module receives the shared mechanism as the ``CTX`` handle the main store passes into
``write_turn`` and calls back up into it; it never opens a file or recomputes a digest itself.
IMPORT RULE: modules here must NEVER ``import chat_history.store`` — the main store imports
THEM, so that import would be circular. Everything a module needs arrives via ``CTX``.
"""
from __future__ import annotations
