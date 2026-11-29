"""Tolerant SEARCH/REPLACE block scanner + filename recovery (HA-0.5).

Small models miscount the sentinel markers and decorate the filename, so the scan is forgiving:

  * sentinels match 5-9 of the marker char: ``^<{5,9} SEARCH``, ``^={5,9}``, ``^>{5,9} REPLACE``;
  * the filename is recovered from up to 3 lines *before* the SEARCH marker, skipping a code-fence
    line, and stripped of bold/quotes/backticks/leading ``#``/trailing ``:``;
  * the recovered name is matched against the known in-chat files (exact → basename → difflib 0.8)
    when that list is supplied.

The grammar (one block)::

    path/to/file.py
    <<<<<<< SEARCH
    old lines
    =======
    new lines
    >>>>>>> REPLACE
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import get_close_matches

_HEAD = re.compile(r"^<{5,9} SEARCH\s*$")
_DIV = re.compile(r"^={5,9}\s*$")
_TAIL = re.compile(r"^>{5,9} REPLACE\s*$")
_FENCE = re.compile(r"^\s*```")


@dataclass
class EditBlock:
    path: str | None
    search: str
    replace: str


def _clean_filename(line: str) -> str:
    name = line.strip()
    name = name.strip("`").strip()           # backticks
    name = name.strip("*").strip()           # bold/italic
    name = name.strip("'\"").strip()         # quotes
    name = name.lstrip("#").strip()          # markdown heading
    name = name.rstrip(":").strip()          # trailing colon
    return name


def _recover_filename(prelines: list[str], valid_files: list[str] | None) -> str | None:
    # Walk backwards over the up-to-3 lines before SEARCH, skipping blanks and a fence line.
    for raw in reversed(prelines[-3:]):
        if not raw.strip() or _FENCE.match(raw):
            continue
        name = _clean_filename(raw)
        if not name:
            continue
        if not valid_files:
            return name
        if name in valid_files:
            return name
        bases = {f.rsplit("/", 1)[-1]: f for f in valid_files}
        if name in bases:
            return bases[name]
        close = get_close_matches(name, valid_files, n=1, cutoff=0.8)
        if close:
            return close[0]
        return name  # keep the model's best guess; the applier/recovery will teach if wrong
    return None


def find_blocks(text: str, valid_files: list[str] | None = None) -> list[EditBlock]:
    lines = text.splitlines()
    blocks: list[EditBlock] = []
    i = 0
    while i < len(lines):
        if _HEAD.match(lines[i]):
            path = _recover_filename(lines[:i], valid_files)
            i += 1
            search: list[str] = []
            while i < len(lines) and not _DIV.match(lines[i]):
                if _TAIL.match(lines[i]):  # malformed: no divider — bail this block
                    break
                search.append(lines[i])
                i += 1
            if i >= len(lines) or not _DIV.match(lines[i]):
                break  # unterminated SEARCH
            i += 1
            replace: list[str] = []
            while i < len(lines) and not _TAIL.match(lines[i]):
                replace.append(lines[i])
                i += 1
            if i >= len(lines) or not _TAIL.match(lines[i]):
                break  # unterminated REPLACE
            i += 1
            sblob = "\n".join(search) + ("\n" if search else "")
            rblob = "\n".join(replace) + ("\n" if replace else "")
            blocks.append(EditBlock(path=path, search=sblob, replace=rblob))
        else:
            i += 1
    return blocks
