#!/usr/bin/env python3
"""audit_chat_leaks.py — scan STORED chat histories for known leak classes, per pane.

Complements ``validate_pane_streams.py``. That harness proves ONE CLI end-to-end by spawning a
real pane and driving real probes — expensive, on demand, and only ever covers the CLI you point
it at. This one is the cheap sweep over what is ALREADY on disk: it reads every stored chat and
answers the question you actually ask when a panel looks wrong — *which panes have this, and how
many times?* No panes are spawned, nothing is written, and it never touches a live session.

Every detector below was written from a leak that reached a real transcript, and each reuses the
PARSER'S OWN predicate wherever one exists (`claude_transcript._is_status_or_summary`,
`choice_menu_flags`) rather than re-describing the shape. That coupling is deliberate: an audit
that restates the rule drifts away from the parser and starts lying — it must fail exactly when
the parser fails, not approximately.

Usage::

    python3 scripts/audit_chat_leaks.py                        # every stored chat
    python3 scripts/audit_chat_leaks.py --runtime claude       # one runtime
    python3 scripts/audit_chat_leaks.py --since 2026-07-20     # today's chats only
    python3 scripts/audit_chat_leaks.py --json                 # machine-readable
    python3 scripts/audit_chat_leaks.py --fail-on-leak         # exit 1 if anything is found

Exit 0 = clean (or report-only), 1 = leaks found with --fail-on-leak, 2 = setup error.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

try:
    from chat_history import store as ch
    from observatory import claude_transcript as ct
    from observatory.transcript_merge import (
        _norm_ws, _transcript_turns, _turn_body_key, _turn_marker,
    )
except Exception as exc:  # pragma: no cover - setup failure
    print(f"audit: cannot import the observatory package ({exc})", file=sys.stderr)
    raise SystemExit(2)


# --- detectors ----------------------------------------------------------------
#
# Each takes the chat's turns and yields (class, role, sample) for every offending turn. A turn is
# ``[marker, *body_lines]`` exactly as `_transcript_turns` produces it.

# A Python object repr, not code. Two `kwarg=` pairs inside one call is the discriminator: a torn
# CODE row fuses an assignment into a call (`Updat3(s_CODE_RE = re.compile(`) and shows only one,
# so requiring a second keeps this class from swallowing the torn_row class.
_OBJ_REPR_RE = re.compile(
    r'\b[A-Z]\w+\(\s*\w+\s*=[^=].*?,\s*\w+\s*='
    r'|<[\w.]+ object at 0x[0-9a-f]+>'
    r'|dtype=torch\.'
)
# A row fused out of two screen regions by a mid-repaint capture: a word ending flush against a
# new sentence with no separator (`...is None:ed PTY ring so the whole turn...`). Requires a
# lowercase run, then a `:`/`)` immediately followed by more lowercase prose — punctuation a
# real sentence puts a space after.
_TORN_RE = re.compile(r'[a-z]{3}[:)][a-z]{2}')
_MENU_BODY_RE = re.compile(r'^\d{1,2}[.)]\s+\S')
# A code-screen row: the CLI's diff/gutter line number, optionally with its +/- marker.
_GUTTER_ROW_RE = re.compile(r'^\s*\d{1,5}\s*[+-]?\s{1,6}\S')


def _detect_status_leak(turns, runtime):
    """Live status / tool-summary rows promoted to chat prose.

    claude-only: it is the runtime whose predicate we can reuse verbatim, so this stays honest
    instead of guessing at six CLIs' status grammars."""
    if runtime != "claude":
        return
    for turn in turns:
        for line in turn[1:]:
            s = line.strip()
            if not s:
                continue
            if ct._MCP_SPINNER_RE.match(s):
                continue          # owned by spinner_ladder — counting it twice inflates both
            if ct._is_status_or_summary(s):
                yield ("status_leak", _turn_marker(turn), s[:90])


def _detect_dialog_as_user(turns, runtime):
    """A choice-DIALOG option run archived as a typed user turn (worst class: misattributes words).

    Mirrors `choice_menu_flags`' rule exactly — a RUN of at least two numbered options and NOTHING
    else in the turn. A person legitimately writing "3. Class 1 is sweep-global…" inside a longer
    message is prose, not a menu, and an audit that flags it teaches everyone to ignore the audit.
    """
    for turn in turns:
        if _turn_marker(turn) != "❯ user":
            continue
        body = [l.strip() for l in turn[1:] if l.strip()]
        if len(body) < 2:
            continue
        if all(_MENU_BODY_RE.match(l.lstrip('❯＞> ')) for l in body):
            yield ("dialog_as_user", "❯ user", " / ".join(body)[:90])


def _detect_chrome_as_user(turns, runtime):
    """TUI chrome archived as a typed user turn — the composer's own keybind hint.

    Sibling of `dialog_as_user`, and the same two-part damage: it misattributes words to the
    person, and being a phantom turn it desynchronises the ordinal user-capture alignment, which
    re-appends the REAL turn next to it. Found live 2026-07-20 by inspecting a run this audit had
    just called clean — "Press up to edit queued messages" stored as a user turn, with the prompt
    before it consequently stored twice. Reuses the parser's own predicate so the two cannot drift.
    """
    for turn in turns:
        if _turn_marker(turn) != "❯ user":
            continue
        for line in turn[1:]:
            if ct._KEY_HINT_RE.match(line.strip()):
                yield ("chrome_as_user", "❯ user", line.strip()[:90])


def _detect_tool_header_as_prose(turns, runtime):
    """A tool HEADER stored as assistant prose — `Stop Task`, `Edit Notebook(/tmp/…)`.

    The audit called pane cbcd3ebb3614 clean while its chat held exactly these; the third time in
    one session that reading the turns beat the audit's verdict. Distinct from `status_leak`: that
    class is progress/summary ROWS, this one is the tool's own header, which belongs to tool_calls
    and to no other stream. Reuses the parser's predicate — the same allowlist, so the audit cannot
    drift from what the parser actually excludes.
    """
    if runtime != "claude":
        return
    for turn in turns:
        if _turn_marker(turn) != "● assistant":
            continue
        for line in turn[1:]:
            if line.strip() and ct._is_tool_header(line):
                yield ("tool_header_as_prose", "● assistant", line.strip()[:90])


def _detect_spinner_ladder(turns, runtime):
    """An MCP call spinner stored as prose — `Calling example-mcp-vault · 11s…`.

    The elapsed value ticks, so byte-equality dedup admits one copy per refresh (five on the live
    run). Called out separately from `status_leak` because it is the LADDER that matters: one of
    these is a leak, five of them is the dedup being defeated, and the count is the signal."""
    if runtime != "claude":
        return
    for turn in turns:
        for line in turn[1:]:
            if ct._MCP_SPINNER_RE.match(line.strip()):
                yield ("spinner_ladder", _turn_marker(turn), line.strip()[:90])


def _detect_torn_row(turns, runtime):
    """Mid-repaint interleaving — two screen regions fused into one stored line."""
    for turn in turns:
        for line in turn[1:]:
            s = line.strip()
            if len(s) > 20 and _TORN_RE.search(s):
                yield ("torn_row", _turn_marker(turn), s[:90])


def _detect_object_repr(turns, runtime):
    """A Python object repr stored as if someone said it (the /talk Hypothesis leak's shape).

    Code ROWS are excluded by their gutter line number: leaked source that happens to call a
    constructor (`769  V.Profile(runtime="grok", boot_s=0, …)`) is a code leak, and belongs to
    that class — double-counting it here would overstate this one and hide the real owner.
    """
    for turn in turns:
        for line in turn[1:]:
            if _GUTTER_ROW_RE.match(line):
                continue
            if _OBJ_REPR_RE.search(line):
                yield ("object_repr", _turn_marker(turn), line.strip()[:90])


def _detect_repeated_turn(turns, runtime):
    """The SAME turn stored twice in a row.

    For assistant turns this is a repaint the dedup missed. For USER turns it is the ordinal
    alignment desynchronising — the class that produced "hi" three times. Adjacent-only on
    purpose: a message legitimately re-sent later in a session is a real turn, and flagging that
    would make the audit cry wolf on normal traffic."""
    prev_marker = prev_body = None
    for turn in turns:
        marker, body = _turn_marker(turn), _norm_ws(_turn_body_key(turn))
        if body and marker == prev_marker and body == prev_body:
            yield ("repeated_turn", marker, body[:90])
        prev_marker, prev_body = marker, body


# How far ahead to look for the completion of a growing capture. The ladder is written within a
# few sweeps of the reply it belongs to, so a bounded window keeps this O(n) on a long chat.
_GROWTH_WINDOW = 50


def _detect_growing_prefix(turns, runtime):
    """An assistant turn that is a strict PREFIX of a later one — a capture of a reply still being
    written, stored as if it were its own turn.

    The store's dedup drops a reply that is a SUBSTRING of one already logged, which catches a
    re-read of a FINISHED reply. A reply captured while it GROWS is the opposite relation — each
    capture is a superset of the last — so every sweep appends another rung. Live 2026-07-20, one
    story on a fresh store: 14 assistant turns holding 5 distinct replies.

    Reported-not-fixed on the claude v2 card (it needs cross-sweep shared-store state). Counted
    here so the size of it is visible instead of inferred. Assistant-only: a USER turn that
    prefixes a later one is ordinary typing, not a capture artifact.
    """
    idx = [i for i, t in enumerate(turns) if _turn_marker(t) == "● assistant"]
    bodies = {i: _norm_ws(_turn_body_key(turns[i])) for i in idx}
    for pos, i in enumerate(idx):
        a = bodies[i]
        if len(a) < 40:            # a short reply prefixes longer ones by coincidence too easily
            continue
        for j in idx[pos + 1:pos + 1 + _GROWTH_WINDOW]:
            b = bodies[j]
            if len(b) > len(a) and b.startswith(a):
                yield ("growing_prefix", "● assistant", a[:90])
                break


_DETECTORS = (_detect_status_leak, _detect_dialog_as_user, _detect_chrome_as_user,
              _detect_tool_header_as_prose, _detect_spinner_ladder, _detect_torn_row,
              _detect_object_repr, _detect_repeated_turn, _detect_growing_prefix)

CLASSES = ("status_leak", "dialog_as_user", "chrome_as_user", "tool_header_as_prose",
           "spinner_ladder", "torn_row", "object_repr", "repeated_turn", "growing_prefix")


def audit_chat(chat_id: str, runtime: str) -> list:
    """Every finding for one chat as ``(class, role, sample)``. Never raises on a bad chat."""
    try:
        turns = _transcript_turns(ch.conversation_markers(chat_id, max_lines=20000))
    except Exception:
        return []
    out = []
    for det in _DETECTORS:
        try:
            out.extend(det(turns, runtime))
        except Exception:      # one detector must never sink the audit
            continue
    return out


def _front_matter(path: Path) -> dict:
    """runtime / pane_id / created_at from the chat's YAML-ish header (cheap, first ~15 lines)."""
    meta = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(15):
                line = fh.readline()
                if not line or line.startswith("# Chat "):
                    break
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip()] = v.strip()
    except OSError:
        pass
    return meta


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default=None, help="chat_history dir (default: the configured store)")
    ap.add_argument("--runtime", default=None, help="only chats from this runtime")
    ap.add_argument("--since", default=None, help="only chats created on/after YYYY-MM-DD")
    ap.add_argument("--limit", type=int, default=0, help="scan only the N newest chats")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--fail-on-leak", action="store_true", help="exit 1 when anything is found")
    args = ap.parse_args()

    from observatory import config
    configured = Path(getattr(config, "CHAT_HISTORY_DIR")).expanduser()
    base = Path(args.dir).expanduser() if args.dir else configured
    if not base.is_dir():
        print(f"audit: no chat_history dir at {base}", file=sys.stderr)
        return 2
    # --dir only ever chose which FILES to list; the turns themselves are read back through
    # `chat_history.store`, which always reads the CONFIGURED store. Point --dir at another store
    # and every chat came back empty — so the audit scanned 51 chats, found nothing in any of them,
    # and printed "CLEAN". A false clean on a leak audit is worse than no audit; this card's own
    # acceptance check was reported green off exactly that. Refuse loudly instead.
    if base.resolve() != configured.resolve():
        print(f"audit: --dir {base} is not the configured store ({configured}). The turns are read "
              f"through chat_history.store, so scanning another directory would report a FALSE "
              f"clean. Re-run with OBSERVATORY_CHAT_HISTORY_DIR={base} instead.", file=sys.stderr)
        return 2

    files = sorted(base.glob("chat_*.md"))
    if args.limit:
        files = files[-args.limit:]

    per_pane, per_class, per_runtime = defaultdict(Counter), Counter(), defaultdict(Counter)
    samples, scanned = {}, 0

    for path in files:
        meta = _front_matter(path)
        runtime = meta.get("runtime", "?")
        created = meta.get("created_at", "")
        if args.runtime and runtime != args.runtime:
            continue
        if args.since and created[:10] < args.since:
            continue
        scanned += 1
        key = f"{meta.get('pane_id', '?')} [{runtime}]"
        for cls, role, sample in audit_chat(path.stem, runtime):
            per_pane[key][cls] += 1
            per_class[cls] += 1
            per_runtime[runtime][cls] += 1
            samples.setdefault(cls, (key, role, sample))

    if args.json:
        print(json.dumps({
            "scanned": scanned,
            "totals": dict(per_class),
            "by_runtime": {r: dict(c) for r, c in per_runtime.items()},
            "by_pane": {p: dict(c) for p, c in per_pane.items()},
        }, indent=2))
    else:
        print(f"scanned {scanned} chats under {base}\n")
        if not per_class:
            print("  CLEAN — no known leak classes found.")
        else:
            width = max(len(c) for c in per_class)
            print("  totals")
            for cls, n in per_class.most_common():
                print(f"    {cls:<{width}}  {n}")
            print("\n  by runtime")
            for rt, counts in sorted(per_runtime.items()):
                print(f"    {rt:<12} " + ", ".join(f"{c}={n}" for c, n in counts.most_common()))
            print("\n  worst panes")
            worst = sorted(per_pane.items(), key=lambda kv: -sum(kv[1].values()))[:10]
            for pane, counts in worst:
                print(f"    {pane:<28} " + ", ".join(f"{c}={n}" for c, n in counts.most_common()))
            print("\n  one sample per class")
            for cls, (pane, role, sample) in samples.items():
                print(f"    [{cls}] {pane} {role}\n        {sample!r}")

    return 1 if (args.fail_on_leak and per_class) else 0


if __name__ == "__main__":
    raise SystemExit(main())
