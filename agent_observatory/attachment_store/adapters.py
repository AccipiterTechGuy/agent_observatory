"""Which CLI may receive an image turn, and the exact line the server types for it.

The table is ``image_adapters.json`` beside this file: one row per CLI, written from the Phase-0
pixel challenge (evidence under ``docs/evidence/image_turns_phase0/``). A row is ``enabled`` only
when its CLI read a random code that existed only in the pixels, through the ordinary ``/send``
door, in a disposable pane — and the pane stayed bound to its provider transcript. Every other row
carries the ``reason`` the UI shows.

There is no per-agent image count. One server-side ceiling (``store.MAX_PER_TURN``, 20) applies to
every agent; a row carries ``max_images`` only when that CLI failed the 20-image test, and the
number is the largest count that passed.

The server builds the line; a client only names attachment ids. Two shapes were qualified:

  * ``paths_then_caption`` — ``/abs/a.png /abs/b.png caption`` (claude, qwen, codex, …)
  * ``caption_then_paths`` — ``caption /abs/a.png`` (hermes: a LEADING path is auto-attached and
    the CLI rewrites the user message, so its reply can no longer be bound to the operator's turn;
    a trailing path is read by its tools and the turn binds).

``qualified_os`` lists the OSes the challenge ran on. Elsewhere every CLI is refused with a reason:
a Windows path (``C:\\…\\x.png``) typed through ConPTY, or a macOS store under
``Application Support``, is a different line than the one that was proven.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

TABLE_PATH = Path(__file__).with_name("image_adapters.json")

#: The pane's agent_kind (holo_terminal._agent_kind_of) → the table's CLI key.
_KIND_TO_CLI = {"antigravity": "agy"}
_OS_LABEL = {"linux": "Linux", "darwin": "macOS", "windows": "Windows"}


@lru_cache(maxsize=1)
def table() -> dict:
    with open(TABLE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def cli_for(agent_kind: str) -> str:
    kind = str(agent_kind or "").strip().lower()
    return _KIND_TO_CLI.get(kind, kind)


def os_reason(os_name: str | None = None) -> str:
    """Why image paste is off on this OS, or ``""`` when the table was qualified on it."""
    if os_name is None:
        from observatory.platform import current_os
        os_name = current_os()
    proven = [str(x) for x in table().get("qualified_os") or []]
    if os_name in proven:
        return ""
    where = ", ".join(_OS_LABEL.get(x, x) for x in proven) or "no OS"
    return (f"image paste is not qualified on {_OS_LABEL.get(os_name, os_name)} yet — it was "
            f"proven on {where} only; run the image check "
            "(scripts/image_phase0_challenge.py) on this OS first")


def support(row: dict | None, os_name: str | None = None) -> dict:
    """Can this pane (an ``/api/terminals`` row) take an image turn?

    Returns ``{enabled, cli, reason, delivery, max_images, image_only, caption_required}``.
    ``max_images`` is ``None`` — no per-agent count — unless that CLI's row records one: only a CLI
    that FAILED the 20-image test carries a limit (with its evidence); the one ceiling for everyone
    else is ``store.MAX_PER_TURN``.
    A pane whose label is not its CLI's own name (a claude harness driving a LOCAL model, a
    renamed spawn) is refused: the qualification covered the CLI's own model only. So is every
    pane on an OS outside ``qualified_os``."""
    row = row or {}
    cli = cli_for(row.get("agent_kind") or row.get("command") or "")
    clis = table().get("clis") or {}
    entry = clis.get(cli)
    out = {"enabled": False, "cli": cli or "this terminal", "reason": "", "delivery": "",
           "max_images": None, "image_only": False, "caption_required": False}
    off_here = os_reason(os_name)
    if off_here:
        out["reason"] = off_here
        return out
    if not cli or entry is None:
        out["reason"] = f"image paste not supported for {cli or 'this terminal'} yet"
        return out
    if not entry.get("enabled"):
        out["reason"] = (f"image paste not supported for {cli} yet"
                         + (f" — {entry['reason']}" if entry.get("reason") else ""))
        return out
    label = str(row.get("session") or row.get("title") or "").strip().lower()
    labels = [str(x).lower() for x in entry.get("labels") or [cli]]
    if label and label not in labels:
        out["reason"] = (f"image paste not supported for this {cli} terminal yet — it runs "
                         f"“{row.get('session') or row.get('title')}”, and only {cli}'s own "
                         "model was qualified")
        return out
    out.update(enabled=True, delivery=str(entry.get("delivery") or ""),
               max_images=int(entry["max_images"]) if entry.get("max_images") else None,
               image_only=bool(entry.get("image_only")),
               caption_required=not bool(entry.get("image_only")))
    return out


def build_line(cli: str, paths: list[str], caption: str) -> str:
    """The exact text typed into the pane for an image turn (validated by ``check``)."""
    entry = (table().get("clis") or {}).get(cli) or {}
    joined = " ".join(paths)
    caption = (caption or "").strip()
    if entry.get("line") == "caption_then_paths":
        return f"{caption} {joined}" if caption else joined
    return f"{joined} {caption}" if caption else joined


def check(sup: dict, paths: list[str], caption: str) -> str:
    """A refusal reason for this image turn, or ``""`` when it may be typed."""
    if not sup.get("enabled"):
        return sup.get("reason") or "image paste not supported for this terminal yet"
    cli = sup.get("cli")
    n = sup.get("max_images")
    if n and len(paths) > int(n):
        n = int(n)
        return (f"{cli} reads at most {n} image{'s' if n != 1 else ''} per message — "
                "remove some and send the rest separately")
    if not (caption or "").strip() and sup.get("caption_required"):
        return (f"{cli} needs a few words with the image (an image-only message was not "
                "qualified for it) — type what you want to know about it")
    entry = (table().get("clis") or {}).get(cli) or {}
    for p in paths:
        if not os.path.isabs(p) or any(ord(ch) < 32 for ch in p):
            return "an attachment path is not a plain absolute path"
        if any(ch.isspace() for ch in p) and not entry.get("path_whitespace_ok"):
            return (f"the attachment store path contains a space, which {cli} was not "
                    "qualified with — set OBSERVATORY_ATTACHMENTS_DIR to a path without spaces")
    return ""
