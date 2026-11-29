#!/usr/bin/env python3
"""repro_growing_prefix.py — minimal proof that the growing-prefix duplication is SWEEP-GLOBAL.

Leak class 1 of the claude coder-traffic stream-validation card (2026-07-20_0003): one model reply
is stored two, three, or more times, each stored copy a longer PREFIX of the growing screen. The
card asks for a verdict — is the root cause the claude parser, or the cross-sweep shared store the
codex validation run named? This script answers it, and it answers it without a live pane.

    $ python3 scripts/repro_growing_prefix.py

It shows three things, in order:

  1. **The parser is not at fault.** Given two captures of one streaming reply, ``claude_transcript``
     emits exactly what each capture SAYS: a short block, then a longer one. There is no third
     option — capture 1 does not contain the rest of the reply, and a pure function of one screen
     cannot know that a later screen will show more. Any parser, for any CLI, behaves this way.

  2. **The store is.** ``chat_history.store.append_assistant_message`` dedups a new reply against
     what it already holds in TWO ways — exact hash, and "the new text is a SUBSTRING of a stored
     one" (its ``fragment`` rule). It has no rule for the REVERSE: a new text that CONTAINS a stored
     one. So the prefix that arrived first is kept forever and the completion is appended beside it.

  3. **The asymmetry, which is the proof.** Feed the two captures in the order they happen
     (prefix → completion) and the store keeps BOTH. Feed the exact same two texts in the opposite
     order (completion → prefix) and it keeps ONE. Identical information, different arrival order,
     different stored result. Nothing about claude, its parser, or its screen changed between those
     two runs — only the store's state did. That is what makes this defect sweep-global.

Why it is NOT fixed in the claude parser: the same missing rule is in the path all nine archive
kinds share, so a claude-local patch would leave the other eight duplicating and would put two
different dedup policies in one store. The card's standing rule is per-CLI fixes in that CLI's
parser — this defect is not per-CLI.

Why the obvious claude-local workaround is worse: claude does print a turn-complete footer
(``✻ Worked for 15s``), so the parser COULD refuse to emit any block not yet followed by one. On
the live coder probe's 63 captures, 31 showed a completed final block and 32 did not — so the gate
would indeed suppress the prefixes. But it converts duplication into DATA LOSS: a reply whose
footer scrolls off the viewport before any sweep sees it would then be stored never instead of
twice. Dropping real replies is the failure this series has already shipped four times, and it is
strictly worse than storing one twice.

The fix belongs where the state lives — see the follow-up card spec in the run log.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent.parent


#: Two captures of ONE streaming reply — the prefix the sweep sees first, then the completion.
#: Trimmed from the live coder probe (pane 990bf88d6c4c, 2026-07-20, captures 41 and 47).
CAPTURE_PREFIX = [
    "❯ read util.py back and explain what you changed",
    "● I read it back, and the edit you asked for is already done — every function has a docstring:",
    "  - chunk (line 5) — \"Split a sequence into consecutive lists of at most size items.\"",
]
CAPTURE_COMPLETE = CAPTURE_PREFIX + [
    "  - dedupe (line 12) — \"Return items with duplicates removed, preserving first-seen order.\"",
    "  - human_bytes (line 23) — \"Format a byte count as a short human-readable string.\"",
    "✻ Worked for 15s",
]


def _rule(title: str) -> None:
    print(f"\n{'─' * 78}\n{title}\n{'─' * 78}")


def main() -> int:
    scratch = Path(tempfile.mkdtemp(prefix="repro_growing_prefix_"))
    # Point the store at scratch BEFORE observatory.config is imported (import-time read).
    os.environ["OBSERVATORY_CHAT_HISTORY_DIR"] = str(scratch / "chat_history")
    sys.path.insert(0, str(_PKG_DIR))

    from observatory import claude_transcript          # noqa: E402
    from observatory import config                     # noqa: E402
    from chat_history import store                     # noqa: E402

    if str(config.CHAT_HISTORY_DIR) != str(scratch / "chat_history"):
        print(f"FATAL: store did not pick up the scratch dir (got {config.CHAT_HISTORY_DIR})")
        return 2

    _rule("1. THE PARSER — each capture is parsed to exactly what it shows")
    blocks = []
    for name, cap in (("capture 1 (mid-stream)", CAPTURE_PREFIX),
                      ("capture 2 (complete)", CAPTURE_COMPLETE)):
        lines = claude_transcript.parse(cap, include_tools=False)
        body = "\n".join(_assistant_body(lines))
        blocks.append(body)
        print(f"\n{name} → assistant block of {len(body)} chars:")
        for ln in body.splitlines():
            print(f"    | {ln[:96]}")
    prefix_of = blocks[1].startswith(blocks[0])
    print(f"\n  block 1 is a strict PREFIX of block 2: {prefix_of}")
    print("  Both are FAITHFUL renderings of their own capture. The parser has no defect to fix "
          "here:\n  a pure function of one screen cannot know a later screen will show more.")

    _rule("2. THE STORE — arrival order prefix → completion (what the sweep really does)")
    forward = _store_both(store, scratch, "forward", blocks[0], blocks[1])
    print(f"\n  stored entries: {len(forward)}")
    for i, b in enumerate(forward, 1):
        print(f"    entry {i}: {len(b):4} chars | {b.splitlines()[0][:80]}")

    _rule("3. THE PROOF — the SAME two texts, arriving in the opposite order")
    reverse = _store_both(store, scratch, "reverse", blocks[1], blocks[0])
    print(f"\n  stored entries: {len(reverse)}")
    for i, b in enumerate(reverse, 1):
        print(f"    entry {i}: {len(b):4} chars | {b.splitlines()[0][:80]}")

    _rule("VERDICT")
    ok = len(forward) == 2 and len(reverse) == 1
    print(f"""
  prefix → completion : {len(forward)} stored entries   (the completion is appended beside the prefix)
  completion → prefix : {len(reverse)} stored entries   (the prefix is skipped by the `fragment` rule)

  Identical information. Different arrival order. Different stored result — so the deciding state
  is the STORE's, not the parser's, and not claude's.

  `append_assistant_message` implements only one direction of the containment test:

      if any(norm in prev for prev in bucket["recent"]):   # new ⊂ stored  → skipped as a fragment
          ...
      # new ⊃ stored → no rule at all, so it is appended

  The USER path in the same module ALREADY has the missing direction — `sync_messages` detects
  `now_.startswith(was)` and rewrites the stored turn in place. Assistant turns never got it.

  ROOT CAUSE: SWEEP-GLOBAL (shared chat_history store), not claude-parser-local.
  Repro is {'CONFIRMED' if ok else 'INCONCLUSIVE — expected 2 then 1'}.
""")
    print(f"  scratch store: {scratch}")
    return 0 if ok else 1


def _assistant_body(lines) -> list:
    """The content lines of the first `● assistant` block in a parsed marker stream."""
    out, on = [], False
    for ln in lines:
        if ln == "● assistant":
            on = True
            continue
        if ln == "❯ user":
            on = False
            continue
        if on and ln.strip():
            out.append(ln)
    return out


def _store_both(store, scratch: Path, tag: str, first: str, second: str) -> list:
    """Append two texts to a FRESH chat and return the assistant bodies actually stored."""
    pane = {"pane_id": f"repro_{tag}", "addr": f"repro_{tag}", "runtime": "claude"}
    for text in (first, second):
        store.append_assistant_message(pane, text)
    import re
    sec = re.compile(r"^##\s+.*?-\s+assistant\s*$", re.M)
    bodies = []
    for p in sorted((scratch / "chat_history").glob("*.md")):
        text = p.read_text(encoding="utf-8", errors="replace")
        if f"repro_{tag}" not in text:
            continue
        parts = sec.split(text)
        bodies += [b.strip() for b in parts[1:] if b.strip()]
    return bodies


if __name__ == "__main__":
    sys.exit(main())
