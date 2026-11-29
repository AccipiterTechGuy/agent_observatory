"""common/stdio.py — a CLI's own output is UTF-8 on every OS, piped or not.

Python encodes ``sys.stdout``/``sys.stderr`` with the console's encoding on a terminal and the
locale's when piped: UTF-8 on Linux and macOS, but the ANSI code page (cp1252) on a stock Windows
install until Python 3.15 (PEP 686). The train/crew CLIs print card and status lines with emoji
and arrows, so an agent running ``trainctl move …`` through its shell — stdout a pipe — got a
UnicodeEncodeError and exit 1 AFTER the server had already changed the card. A CLI entry point
calls :func:`utf8_stdio` first; where the streams are already UTF-8 it changes nothing.
"""
from __future__ import annotations

import sys


def utf8_stdio() -> None:
    """Re-encode this process's stdout and stderr as UTF-8 (a stream that cannot is left be)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
