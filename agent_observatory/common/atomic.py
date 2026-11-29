"""common/atomic.py — the ONE atomic-file-write primitive for the observatory.

Write to a same-directory tempfile, fsync the file, ``os.replace`` it over the
target, then fsync the PARENT DIRECTORY so the rename itself is durable. A
reader therefore only ever sees the old file or the fully-written new one —
never a half-written or truncated target, even across a crash.

The parent-directory fsync is the canonical shape, lifted from
``gallery_store/manifest.py`` (the most durable of the ~8 hand-rolled copies this
module unifies). It is best-effort: a filesystem that rejects a directory fsync
(``OSError``) must never fail an otherwise-successful write. On any error the
tempfile is removed and the original exception propagates unchanged.

Stdlib only (so is the platform seam it delegates to), and deliberately lock-free:
callers that do read-modify-write hold their own lock (e.g. ``chat_history.ids._LOCK``)
around the whole cycle.

Serialisation defaults for :func:`atomic_write_json` (``ensure_ascii=False``,
``indent=2``, ``sort_keys=True``, no trailing newline) reproduce the
chat-history registry writer BYTE-FOR-BYTE, so migrating those call sites onto
this primitive changes durability, never on-disk content.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def replace(src, dst) -> None:
    """Rename ``src`` over ``dst`` atomically: ``os.replace`` on POSIX, where a file other
    processes hold open is swapped freely. Windows refuses to replace a file any reader holds
    open, so ``common.platform.make_file_replacer`` gives it a POSIX-semantics rename and a
    short retry there; nothing else changes."""
    from .platform import make_file_replacer
    make_file_replacer().replace(src, dst)


def _fsync_parent(path: Path) -> None:
    """Best-effort fsync of ``path``'s directory so a rename into it survives a crash."""
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def atomic_write_text(path, text: str) -> None:
    """Atomically replace ``path`` with ``text`` (UTF-8).

    Same-directory tempfile + fsync + ``os.replace`` + best-effort parent-dir fsync.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace(tmp, path)
        _fsync_parent(path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, data, *, ensure_ascii: bool = False, indent: int = 2,
                      sort_keys: bool = True, trailing_newline: bool = False) -> None:
    """Atomically write ``data`` as JSON via :func:`atomic_write_text`.

    Defaults reproduce the chat-history registry writer byte-for-byte. The
    keyword knobs exist so other copies (e.g. gallery's ``ensure_ascii=True``,
    ``sort_keys=False`` + trailing newline) can migrate here later without
    changing their on-disk bytes.
    """
    text = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent, sort_keys=sort_keys)
    if trailing_newline:
        text += "\n"
    atomic_write_text(path, text)
