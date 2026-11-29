#!/usr/bin/env python3
"""The step-3 CONTROL, measured: one claude session, derived twice, the two derivations diffed.

Step 3 of the operator's order (``docs/todo/CHAT_HISTORY_INGRESS_CHAIN_CURRENT_GOAL.md``):
"CLAUDE end to end — history, tool calls and code from the JSONL, with the screen path kept
running beside it as a CONTROL and the two diffed." The JSONL side landed with
``chat_history/vendor_claude.py``; the diff existed only as an argument in docstrings ("the vendor
file does not guess… The screen path infers ownership from pixels"). This harness turns the
argument into a number.

TWO DERIVATIONS OF THE SAME SESSION:

  * VENDOR side — the session's own JSONL (``~/.claude/projects/<cwd-slug>/<uuid>.jsonl``) read
    through ``vendor_ingest.read_records`` and parsed by ``vendor_claude.turns`` into the shared
    ``vendor_turns.Turn`` vocabulary: owners user / assistant / tool / code, hidden kinds marked.
    Ownership is claude's own record — a ``tool_use`` is a tool call because claude wrote it down
    as one.
  * SCREEN side — the pane's durable screen-derived stores, which infer everything from pixels:
    the conversation ``chat_history/<chat_id>.md`` (read through the REAL
    ``chat_history.store.read_chat`` → ``turns_detail``), the tool axis ``tool_calls/<chat_id>.jsonl``
    (``{ts, tool, target, status}`` rows), and the code axis ``code_history/<chat_id>.md``
    (``## <ts> - <tool> <path>`` sections with fenced diff previews). The sibling stores have no
    public read API, so they are parsed here directly — read-only — and that is stated, not hidden.

READ-ONLY, AND THAT IS A DESIGN CONSTRAINT NOT A PHASE. Nothing here writes, appends, deletes,
ticks, or POSTs. Two GETs against ptyd (``/sessions``, ``/sessions/<id>/input_log``), file reads
under the vendor tree and a pane_logs root, and one process-local config attribute assignment so
``read_chat`` resolves the RIGHT pane_logs root. The only output is the report: stdout, plus a
copy when ``--out`` is given. Both input sides are being appended to by live programs WHILE we
read them — ``read_records`` tolerates a half-written final line, and the report stamps the moment
it was taken.

WHAT THE REPORT IS NUMBERED INTO:

  1. SUBJECT     the pane, the chat, the vendor file, the moment, the sizes.
  2. BINDING     the PRESCRIBED binding path attempted first: ptyd's committed input ledger
                 (``GET /sessions/<id>/input_log``) into ``vendor_binding.bind``. When the ledger
                 cannot answer — and on V1's ptyd build it CANNOT, the route does not exist — the
                 section says so and says what that makes impossible. No substitute key is passed
                 to ``bind``: inventing one is the failure this module family is built to refuse.
  3. PAIRING     the evidence that this chat and this vendor file ARE the same session, when the
                 ledger could not bind them: a content-correspondence count (how many of the
                 chat's assistant turns appear, folded, as record text in EACH candidate vendor
                 file). Overwhelming and unique, or the run refuses to diff and says why.
  4-5. THE TWO SIDES, counted in their own vocabularies (vendor census; screen buckets, with the
                 session window the screen side was scoped to and what the scoping excluded).
  6-9. THE FOUR AXES — user, assistant, tool, code — each with counts per side and the
                 agreement/disagreement classes below, every non-empty class carrying a quoted
                 example.
  10. LIMITS     what this run cannot establish, named.

THE CLASSES (the vocabulary a disagreement is reported in):

  * ``identical``        folded text equal, multiset 1:1. MULTISET, not set: two identical real
                         messages are two turns on both sides, and a set match would call that
                         agreement when one side dropped the repeat — the exact defect the ledger
                         card retired.
  * ``screen_truncated`` the screen text is a PREFIX of the vendor text (the screen cuts a long
                         reply, or stores a sweep-partial).
  * ``screen_merged``    the VENDOR text is a prefix of the screen text (the screen glued several
                         logical turns into one stored section).
  * ``screen_garbled``   the two sides share a >= PREFIX_MIN head and then diverge mid-text:
                         pixel noise, interleaved rows, box chrome. The largest disagreement class
                         on the live screen, named so it cannot read as "the screen invented N
                         turns" — it garbled the turns it had.
  * ``vendor_only``      on the vendor side, absent from the screen. For the USER axis a subclass
                         is measured: ``filed_as_assistant`` — the user text found folded INSIDE a
                         screen ASSISTANT turn. That is the screen path's worst ownership error:
                         the human's words attributed to the model.
  * ``screen_only``      on the screen, matched by nothing the vendor recorded. Pixel noise,
                         chrome, OCR-garbled rows ("f2les", "s…rectory"), and duplicates all land
                         here — the class the CONTROL exists to make visible.

The fold is WHITESPACE + CASE ONLY (``fold``). It exists because the screen reflows logical lines
into terminal rows. It deliberately does NOT erase pixel noise — a fold that repaired "f2les"
would fold the measurement away with the mismatch.

WHY THE PURE CORE IS SEPARATE. Everything below ``main`` is a pure function over already-read
data (``vendor_axes``, ``screen_axes``, ``match_axis``, ``classify``, ``correspondence``,
``scope_label`` …) so the test-suite can drive the classification without the live box — the same
seam ``vendor_binding``/``vendor_claude`` keep. The I/O shell is the only part that cannot be
tested here, and it is thin on purpose.

Usage:
    vendor_control_diff.py --pane-id <ptyd id> --chat-id <chat_...> --vendor-file <path>
        [--ptyd-base http://127.0.0.1:8132] [--pane-logs-root <dir>]
        [--since "<local label>"] [--until "<local label>"] [--grace-minutes N] [--out FILE]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chat_history import chain, vendor_binding, vendor_claude, vendor_ingest  # noqa: E402
from chat_history.vendor_turns import census as vendor_census  # noqa: E402
from chat_history.vendor_turns import conversation as vendor_conversation  # noqa: E402

#: The fold both sides are compared through. Whitespace and case ONLY — see the module docstring.
def fold(text) -> str:
    """``" ".join(text.split()).lower()`` — the whole fold, and deliberately no more.

    The screen reflows one logical reply into terminal rows and the vendor file keeps the logical
    text, so whitespace must collapse before anything compares equal. Case folds because the
    screen's own transforms (heading guards, box chrome) occasionally restyle a letter. Anything
    beyond that — OCR noise, truncation ellipses, interleave garbage — is the measurement, and a
    fold that repaired it would report agreement where the CONTROL's whole job is to report the
    mismatch.
    """
    return " ".join(str(text or "").split()).lower()


#: Minimum folded length of the SHORTER side before a prefix relation counts as a match. Below
#: this, "x" is a prefix of half the corpus and the class would be noise. 24 is the same order as
#: the screen's own truncation units (its tool rows cut commands at screen width ~40-80 chars);
#: the value is a parameter of the measurement, stated here so the report can name it.
PREFIX_MIN = 24

#: Head length for the two EVIDENCE-by-head passes (``correspondence``, and the head_only half of
#: ``filed_as_assistant``). Longer than PREFIX_MIN because these passes claim sameness on the head
#: ALONE — 60 chars clears a stock opener's first line; 24 does not ("your turn on coding se…" is
#: still generic at 24 and carries the session id by 40).
HEAD = 60

#: One quoted example per class, truncated to this many chars. Enough to recognise the turn,
#: short enough that the report stays a report.
QUOTE = 110


def quote(text, limit: int = QUOTE) -> str:
    """One line of evidence: folded, single-lined, truncated with an explicit marker."""
    body = fold(text)
    return body[:limit] + ("…" if len(body) > limit else "")


# ----------------------------------------------------------------------------------------------
# The two vocabularies, mapped into the four shared axes.
# ----------------------------------------------------------------------------------------------

#: The four axes the report diffs. ``unknown`` vendor turns are counted in the census but have no
#: axis: the screen has no vocabulary for them either, so there is nothing to diff them AGAINST.
AXES = ("user", "assistant", "tool", "code")


def vendor_axes(turns) -> dict:
    """``{axis: [Turn]}`` from a vendor turn stream — the axes as the vendor modules define them.

    user/assistant come through ``vendor_turns.conversation`` semantics (hidden kinds — thinking,
    wrappers — are assistant/user output that never reaches a screen, so they are counted in the
    census but excluded from the axis the screen could possibly show). The tool axis is the CALLS
    (``kind == "tool_use"``) because the screen's tool store records one row per INVOCATION; a
    ``tool_result`` has no screen-side counterpart beyond that row's status field, so results are
    not an axis — their count is reported as a vendor-side note in the census section.
    """
    conv = vendor_conversation(turns)
    return {
        "user": [t for t in conv if t.owner == chain.USER],
        "assistant": [t for t in conv if t.owner == chain.ASSISTANT],
        "tool": [t for t in turns if t.owner == chain.TOOL and t.kind == "tool_use"],
        "code": [t for t in turns if t.owner == chain.CODE],
    }


def screen_axes(turns_detail, tool_rows, code_sections) -> dict:
    """``{axis: [dict]}`` from the screen side's three stores, in the same four axis names.

    ``turns_detail`` is exactly what ``chat_history.store.read_chat`` returns (``role`` is only
    ever ``user``/``assistant`` there — the screen has no tool/code rows in the conversation
    stream, those live in the sibling stores). Each item keeps its source fields so a quoted
    example can be traced back. Anything malformed (no dict, no text) is SKIPPED AND COUNTED by
    the caller — a diff that silently drops a shape it did not expect is the failure this module
    family exists to refuse, one layer down.
    """
    def _convo(role):
        return [{"text": str(t.get("text") or ""), "when": str(t.get("when") or ""),
                 "source": str(t.get("source") or "")}
                for t in turns_detail if isinstance(t, dict) and t.get("role") == role
                and str(t.get("text") or "").strip()]

    return {
        "user": _convo("user"),
        "assistant": _convo("assistant"),
        "tool": [{"text": " ".join(str(r.get(k) or "") for k in ("tool", "target", "status")).strip(),
                  "tool": str(r.get("tool") or ""), "target": str(r.get("target") or ""),
                  "status": str(r.get("status") or ""), "when": str(r.get("ts") or "")}
                 for r in tool_rows if isinstance(r, dict)],
        "code": [{"text": str(s.get("text") or ""), "path": str(s.get("path") or ""),
                  "tool": str(s.get("tool") or ""), "when": str(s.get("when") or "")}
                 for s in code_sections if isinstance(s, dict)],
    }


# ----------------------------------------------------------------------------------------------
# The match. Multiset semantics throughout — see the module docstring's ``identical``.
# ----------------------------------------------------------------------------------------------

def _match_texts(vendor_texts, screen_texts):
    """Classify two text streams against each other.

    Returns ``{"identical": [(v, s)], "screen_truncated": [(v, s)], "screen_merged": [(v, s)],
    "screen_garbled": [(v, s)], "vendor_only": [v], "screen_only": [s]}`` — pairs for the matched
    classes, lone texts for the rest. Deterministic: vendor order is stream order, and each vendor
    text takes the FIRST still-unmatched screen text that satisfies the predicate.

    Both sides are folded ONCE up front: the identical pass is a dict pool and the prefix/garbled
    passes are bucketed by head, so the whole match is near O(n). The first version recomputed
    ``fold`` inside an unbucketed scan — the coder chat's 18,182 screen sections against 1,761
    vendor assistant turns, tens of millions of folds, 3m43s for the full closed-session run;
    this version runs the same input end to end in 3.6s (both numbers measured, 2026-08-09).
    """
    fv_all = [fold(v) for v in vendor_texts]
    fs_all = [fold(s) for s in screen_texts]
    used = [False] * len(screen_texts)

    # IDENTICAL, multiset-exact: a fold maps to a STACK of screen indices, and two identical real
    # messages consume two of them. A set match would call a dropped repeat agreement.
    pool = {}
    for i, fs in enumerate(fs_all):
        if fs:
            pool.setdefault(fs, []).append(i)
    identical, rest, rest_fv = [], [], []
    for v, fv in zip(vendor_texts, fv_all):
        cand = pool.get(fv) if fv else None
        hit = next((i for i in cand if not used[i]), None) if cand else None
        if hit is None:
            rest.append(v)
            rest_fv.append(fv)
        else:
            used[hit] = True
            identical.append((v, screen_texts[hit]))

    # The prefix pass, bucketed by the first PREFIX_MIN folded chars: a prefix relation with the
    # shorter side >= PREFIX_MIN implies an EQUAL head of that length, so only one bucket can hold
    # the partner. Texts shorter than PREFIX_MIN never prefix-match at all (the shorter side is
    # the evidence, and below the floor it is noise) — they fall to the only-classes.
    truncated, merged, garbled = [], [], []
    vendor_only = []
    by_head = {}
    for i, fs in enumerate(fs_all):
        if not used[i] and len(fs) >= PREFIX_MIN:
            by_head.setdefault(fs[:PREFIX_MIN], []).append(i)
    for v, fv in zip(rest, rest_fv):
        if len(fv) < PREFIX_MIN:
            vendor_only.append(v)
            continue
        hit = None
        for i in by_head.get(fv[:PREFIX_MIN], []):
            if used[i]:
                continue
            fs = fs_all[i]
            # equality is already claimed by the identical pass, so a startswith here is a PROPER
            # prefix on whichever side is shorter.
            if len(fs) < len(fv) and fv.startswith(fs):
                hit = ("truncated", i)   # the screen kept the head of the reply and cut the rest
                break
            if len(fv) < len(fs) and fs.startswith(fv):
                hit = ("merged", i)      # the screen glued this turn into a larger stored section
                break
        if hit is None:
            # THE GARBLED CLASS. Same >= PREFIX_MIN head (the bucket guarantees it), neither side
            # a prefix of the other: the two derivations agree on how the turn OPENS and diverge
            # mid-text — pixel noise, interleaved rows from another region, box chrome ("the───
            # s'│claims"). Named, because on the live screen this is the LARGEST disagreement
            # class and lumping it into screen_only would read as "the screen invented 900 turns"
            # when the truth is "the screen garbled the turns it had".
            for i in by_head.get(fv[:PREFIX_MIN], []):
                if not used[i]:
                    hit = ("garbled", i)
                    break
        if hit is None:
            vendor_only.append(v)
        else:
            kind, i = hit
            used[i] = True
            {"truncated": truncated, "merged": merged,
             "garbled": garbled}[kind].append((v, screen_texts[i]))
    screen_only = [s for i, s in enumerate(screen_texts) if not used[i] and fs_all[i]]
    return {"identical": identical, "screen_truncated": truncated, "screen_merged": merged,
            "screen_garbled": garbled, "vendor_only": vendor_only, "screen_only": screen_only}


def _class_bearing(count, pairs_or_texts, render):
    """``{"count": n, "example": quote}`` — a class with its one quoted example, or None.

    None rather than a zero-count dict with an empty example: a class that did not occur must not
    quote anything, and a report that prints `example: ""` for an empty class is implying evidence
    it does not have.
    """
    if not count:
        return None
    return {"count": count, "example": quote(render(pairs_or_texts[0]))}


def match_axis(vendor_items, screen_items, *, text_of=lambda x: x["text"]) -> dict:
    """One axis of the diff. ``vendor_items``/``screen_items`` carry ``text`` (Turn or dict)."""
    vendor_texts = [getattr(t, "text", None) if not isinstance(t, dict) else t.get("text") or ""
                    for t in vendor_items]
    screen_texts = [text_of(s) for s in screen_items]
    matched = _match_texts(vendor_texts, screen_texts)
    duplicate = _screen_duplicates(matched)
    return {
        "vendor": len(vendor_texts),
        "screen": len(screen_texts),
        "identical": _class_bearing(len(matched["identical"]), matched["identical"],
                                    lambda p: p[0]),
        "screen_truncated": _class_bearing(len(matched["screen_truncated"]),
                                           matched["screen_truncated"], lambda p: p[0]),
        "screen_merged": _class_bearing(len(matched["screen_merged"]),
                                        matched["screen_merged"], lambda p: p[0]),
        "screen_garbled": _class_bearing(
            len(matched["screen_garbled"]), matched["screen_garbled"],
            lambda p: f"{p[0]}  || screen stored: {p[1]}"),
        "vendor_only": _class_bearing(len(matched["vendor_only"]), matched["vendor_only"],
                                      lambda v: v),
        "screen_only": _class_bearing(len(matched["screen_only"]), matched["screen_only"],
                                      lambda s: s),
        # Subclass of screen_only — like filed_as_assistant on the user axis, a breakdown that
        # must reconcile, never a second count.
        "screen_duplicate": _class_bearing(len(duplicate), duplicate, lambda s: s)
                            or {"count": 0},
        "_matched": matched,   # the full pairing, for the subclass passes; not rendered
    }


def _screen_duplicates(matched):
    """The screen_only texts that are RE-STORAGE of an already-matched vendor turn.

    Measured on the closed coder session: 15,086 screen_only assistant sections against 1,761
    vendor turns — the screen stores the same reply again and again (per-sweep re-appends its
    dedup does not catch). Without this subclass that number reads as fifteen thousand invented
    turns; with it, the inflated store is distinguishable from genuine invention. The predicate
    is a prefix relation EITHER WAY against an already-consumed vendor fold (the re-stored copy
    is the turn, a fragment of it, or the turn with noise glued on), inside the same head bucket.
    A screen_only text shorter than PREFIX_MIN cannot establish the relation and is not counted —
    the same floor as everywhere else.
    """
    consumed = [fold(v) for pairs in (matched["identical"], matched["screen_truncated"],
                                      matched["screen_merged"], matched["screen_garbled"])
                for v, _s in pairs]
    by_head = {}
    for mvf in consumed:
        if len(mvf) >= PREFIX_MIN:
            by_head.setdefault(mvf[:PREFIX_MIN], []).append(mvf)
    out = []
    for s in matched["screen_only"]:
        fs = fold(s)
        if len(fs) < PREFIX_MIN:
            continue
        for mvf in by_head.get(fs[:PREFIX_MIN], []):
            if fs.startswith(mvf) or mvf.startswith(fs):
                out.append(s)
                break
    return out


def filed_as_assistant(vendor_only_user_texts, screen_assistant_texts) -> dict:
    """Of the user turns the screen lost, how many it filed under the MODEL's name.

    Two strengths of evidence, both counted, both named:

      * ``verbatim``  the whole folded send appears inside a screen ASSISTANT turn. The live store
        shows the user's words embedded in an ``## … - assistant`` section glued to sweep noise,
        so the predicate is CONTAINMENT, not equality.
      * ``head_only`` the full text does not survive, but its first ``HEAD`` folded chars do —
        the screen embedded the send and then cut or garbled the rest. Measured why this half
        exists: on the closed auditor session verbatim found 1 while the heads found 153 — the
        screen files MOST of the user axis under the model's name, and a verbatim-only predicate
        reports the misattribution at 1% of its true size.

    THE PREFIX_MIN FLOOR APPLIES TO BOTH. The first live run quoted "continue" as its example —
    an 8-char send whose folded text appears in ordinary assistant prose, so the hit was noise,
    not evidence. Shorter lost sends stay vendor_only and unrecovered. Searched against one
    concatenated folded blob: O(vendor turns), not O(vendor × screen).
    """
    blob = "\n".join(fold(t) for t in screen_assistant_texts)
    verbatim, head_only = [], []
    for v in vendor_only_user_texts:
        fv = fold(v)
        if len(fv) < PREFIX_MIN:
            continue
        if fv in blob:
            verbatim.append(v)
        elif len(fv) >= HEAD and fv[:HEAD] in blob:
            head_only.append(v)
    hits = verbatim + head_only
    out = _class_bearing(len(hits), hits, lambda v: v) or {"count": 0}
    out["verbatim"] = len(verbatim)
    out["head_only"] = len(head_only)
    return out


def pathfold(value):
    """fold + ONE honest path normalisation: the screen abbreviates $HOME as ``~``.

    Measured on the live store: the screen row stores ``~/agent_observatory_v1/…`` where the
    vendor call carries ``/home/user/agent_observatory_v1/…`` — the same path, display-
    abbreviated, and without this one expansion EVERY paired tool call landed on
    target_disagrees (0 of 178 on the first live run) and EVERY code path matched nothing
    (paths_both 0 with the same file named on both sides, tilde-abbreviated on one) — two
    content splits that do not exist. ``expanduser`` reads the process HOME, which is the
    pane's own env (the ptyd session row carries ``HOME=/home/user``) — not a hardcoded path.
    The expansion is folded too: fold lowercases the vendor side, so an expanded HOME with
    capitals (``/Users/…`` on macOS, ``C:\\Users\\…`` on Windows) must be lowercased alike.
    """
    folded = fold(value)
    return fold(os.path.expanduser(folded)) if folded.startswith("~") else folded


def match_tool_axis(vendor_tools, screen_rows) -> dict:
    """The tool axis. The screen rows carry no ARGUMENTS, so content agreement stops at the name.

    Classes: ``both`` (multiset intersection on the folded tool NAME — a Bash call on each side
    pairs off, and two Bash calls need two rows), ``only_vendor`` / ``only_screen`` (the
    difference). A second, weaker signal is reported inside ``both``: ``target_agrees`` counts
    pairs where the vendor call's first named path and the screen row's target/status prefix-match
    either way (or neither side names anything). The screen's own field names are not trusted —
    measured live, its ``status`` holds the command/path and its ``target`` holds the activity
    summary — so both fields are tried.
    """
    def vname(t):
        head = (t.text or "").splitlines()[0] if t.text else ""
        return fold(head)

    names_v = [vname(t) for t in vendor_tools]
    names_s = [fold(r.get("tool") or "") for r in screen_rows]
    pool = {}
    for i, n in enumerate(names_s):
        pool.setdefault(n, []).append(i)
    used = set()
    both, only_v = [], []
    for t, n in zip(vendor_tools, names_v):
        cand = next((i for i in pool.get(n, []) if i not in used), None)
        if cand is None:
            only_v.append(t)
        else:
            used.add(cand)
            both.append((t, screen_rows[cand]))
    only_s = [r for i, r in enumerate(screen_rows) if i not in used]

    def target_class(vt, sr):
        """Three-way, because a call that NAMES no path cannot disagree about one.

        The first live run reported target_disagrees 3,790 of 3,793 — and 90% of it was an
        artifact: a Bash call carries no ``file_path``, so the vendor side was empty while the
        screen row always says SOMETHING, and empty-vs-something scored as disagreement. A
        pathless pair is not checkable, and an instrument that cannot say so invents a content
        split. So: ``no_vendor_target`` when the vendor call names no path; ``agrees`` /
        ``disagrees`` only over pairs where it does (a screen row with blank fields against a
        named path is a genuine non-confirmation — the screen says nothing about the target).
        """
        vp = pathfold(vt.paths[0]) if getattr(vt, "paths", ()) else ""
        if not vp:
            return "no_vendor_target"
        sfields = [pathfold(sr.get("target") or ""), pathfold(sr.get("status") or "")]
        sfields = [s for s in sfields if s]
        # prefix EITHER WAY: the screen also cuts a long command/path at the terminal edge, so
        # the screen's field can be a proper prefix of the vendor's path.
        if sfields and any(vp.startswith(s) or s.startswith(vp) for s in sfields):
            return "agrees"
        return "disagrees"

    agrees = [(v, s) for v, s in both if target_class(v, s) == "agrees"]
    disagrees = [(v, s) for v, s in both if target_class(v, s) == "disagrees"]
    no_target = [(v, s) for v, s in both if target_class(v, s) == "no_vendor_target"]
    return {
        "vendor": len(vendor_tools),
        "screen": len(screen_rows),
        "both": _class_bearing(len(both), both, lambda p: p[0].text),
        "both_no_vendor_target": _class_bearing(len(no_target), no_target, lambda p: p[0].text),
        "target_agrees": _class_bearing(len(agrees), agrees, lambda p: p[0].text),
        "target_disagrees": _class_bearing(
            len(disagrees), disagrees,
            lambda p: f"{p[0].text!s}  || screen: {p[1].get('target')} / {p[1].get('status')}"),
        "only_vendor": _class_bearing(len(only_v), only_v, lambda t: t.text),
        "only_screen": _class_bearing(
            len(only_s), only_s,
            lambda r: f"{r.get('tool')} {r.get('target')} {r.get('status')}"),
    }


def match_code_axis(vendor_code, screen_sections) -> dict:
    """The code axis: PATHS are the comparable content — see the module docstring's limit note.

    The vendor's ``file-history-*`` records state WHICH files changed and carry no file body; the
    screen's code sections carry the diff PREVIEW the CLI printed and name a path only when the
    header row was on screen (``(unknown file — header scrolled off)`` is a real stored value).
    So the diff here is over the path sets plus the byte counts each side holds, stated as such.
    """
    vpaths = {}
    for t in vendor_code:
        for p in getattr(t, "paths", ()):
            vpaths[pathfold(p)] = p
    spaths = {}
    unknown_marker = 0
    for s in screen_sections:
        p = pathfold(s.get("path") or "")
        if "unknown file" in p:
            # NOT A PATH — the screen's own marker for "the header row scrolled off". Counted in
            # its own class; letting it into the path set would diff a confession against the
            # vendor's file names (503 such sections on the closed coder session, folding into
            # ONE fake distinct path).
            unknown_marker += 1
            continue
        if p:
            spaths.setdefault(p, s.get("path"))
    # paths match on the pathfolded key (tilde expanded — the same file abbreviated on the screen
    # is not a disagreement); the EXAMPLE shown is the vendor's spelling where they differ.
    both_paths = sorted(set(vpaths) & set(spaths))
    only_v = sorted(set(vpaths) - set(spaths))
    only_s = sorted(set(spaths) - set(vpaths))
    return {
        "vendor": len(vendor_code),
        "screen": len(screen_sections),
        "vendor_bytes": sum(len(t.text or "") for t in vendor_code),
        "screen_bytes": sum(len(s.get("text") or "") for s in screen_sections),
        "vendor_distinct_paths": len(vpaths),
        "screen_distinct_paths": len(spaths),
        "screen_unknown_path_sections": unknown_marker,
        "paths_both": _class_bearing(len(both_paths), both_paths, lambda p: p),
        "paths_vendor_only": _class_bearing(len(only_v), only_v, lambda p: p),
        "paths_screen_only": _class_bearing(len(only_s), only_s, lambda p: p),
    }


def classify(vendor_turns, screen) -> dict:
    """The whole diff: four axes + the misattribution subclass. Pure — both sides already read.

    ``screen`` is the ``screen_axes`` mapping. The user axis gets one pass the others do not:
    ``filed_as_assistant``, the screen's worst ownership error, measured as a subclass of
    ``vendor_only`` so the counts reconcile (``vendor_only`` ⊇ ``filed_as_assistant``).
    """
    va = vendor_axes(vendor_turns)
    out = {}
    for axis in ("user", "assistant"):
        out[axis] = match_axis(va[axis], screen[axis])
    out["user"]["filed_as_assistant"] = filed_as_assistant(
        [v for v in out["user"]["_matched"]["vendor_only"]],
        [s["text"] for s in screen["assistant"]])
    out["tool"] = match_tool_axis(va["tool"], screen["tool"])
    out["code"] = match_code_axis(va["code"], screen["code"])
    return out


# ----------------------------------------------------------------------------------------------
# Pairing evidence — NOT a bind. See report section 3.
# ----------------------------------------------------------------------------------------------

def correspondence(chat_assistant_texts, candidate_assistant_texts) -> int:
    """How many of the chat's assistant turns appear in ONE candidate vendor file, folded prefix.

    The count is the evidence that a chat and a vendor file are the same session when the ledger
    cannot bind them: hundreds of exact head matches against ≤ a handful for every other file on
    the box. It is a CORRESPONDENCE, reported as one — it is not passed to ``vendor_binding.bind``,
    because a screen-derived key is exactly the inference that module exists to refuse.
    """
    prefixes = {fold(t)[:HEAD] for t in candidate_assistant_texts if len(fold(t)) >= 20}
    return sum(1 for t in chat_assistant_texts
               if len(fold(t)) >= 20 and fold(t)[:HEAD] in prefixes)


# ----------------------------------------------------------------------------------------------
# Time scoping. A pane's chat can span SEVERAL claude session files (a /clear starts a new JSONL
# inside the same pane); the vendor file is ONE session. So the screen side is scoped to the
# vendor file's own time window, and what the scoping excluded is counted, never silently dropped.
# ----------------------------------------------------------------------------------------------

_WHEN_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+(\S+)")


def parse_when(label):
    """``(aware datetime, zone name)`` from a store heading label, or ``None``. Never raises."""
    m = _WHEN_RE.match(str(label or "").strip())
    if not m:
        return None
    try:
        zone = ZoneInfo(m.group(2))
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone), m.group(2)
    except Exception:  # noqa: BLE001 — an unparseable label is an unscopable row, not a crash
        return None


def parse_ts(value):
    """An aware datetime from an ISO timestamp (vendor ``Z`` or store ``+03:00``), or None."""
    try:
        dt = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt


def vendor_window(records):
    """``(min, max, n_dated)`` over the vendor records' own UTC timestamps.

    The window is DERIVED FROM THE FILE, not passed in — a hand-copied window is how a diff
    quietly compares overlapping-but-different sessions. Records without a parseable timestamp are
    counted in ``n_dated``'s shortfall, stated in the report.
    """
    stamps = [parse_ts(r.get("timestamp")) for r in records if isinstance(r, dict)]
    stamps = [s for s in stamps if s is not None]
    if not stamps:
        return None, None, 0
    return min(stamps), max(stamps), len(stamps)


def scope_label(label, since, until) -> "bool | None":
    """Is a store timestamp inside [since, until]? None = the label could not be parsed.

    None is a third answer on purpose: an unparseable timestamp must be COUNTED as such (the
    caller reports it) rather than being silently kept or silently dropped — the two silent
    choices are how a scoped diff quietly becomes an unscoped one. Two label shapes reach this:
    the chat/code heading (``2026-08-04 08:58:30 Europe/Athens``) and the tool row's ISO
    ``ts`` (``2026-08-04T08:58:30+03:00``).
    """
    parsed = parse_when(label)
    dt = parsed[0] if parsed else parse_ts(label)
    if dt is None:
        return None
    if since and dt < since:
        return False
    if until and dt > until:
        return False
    return True


# ----------------------------------------------------------------------------------------------
# I/O shell. Everything below reads the live box; everything above is graded by the suite.
# ----------------------------------------------------------------------------------------------

def _get_json(url, timeout=15):
    """One GET, JSON-decoded. Returns ``(status, body-or-None, error-or-None)`` — the harness
    reports the ledger's unavailability as a MEASURED OUTCOME, so an HTTP error is data here."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read()), None
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            body = ""
        return exc.code, None, body or str(exc)
    except Exception as exc:  # noqa: BLE001 — refused/timeout: also data, reported verbatim
        return None, None, str(exc)


def _read_tool_rows(path):
    """The screen tool axis: one JSONL row per rendered invocation. Read-only; malformed lines
    skipped and counted, same contract as ``vendor_ingest.read_records``."""
    rows, skipped = [], 0
    try:
        with open(path, errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    skipped += 1
                    continue
                if isinstance(rec, dict):
                    rows.append(rec)
                else:
                    skipped += 1
    except OSError:
        return [], 0
    return rows, skipped


_CODE_HEADING_RE = re.compile(r"^## (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \S+) - (\S+) (.*)$")


def _read_code_sections(path):
    """The screen code axis: ``## <ts> - <tool> <path>`` + an optional fenced preview.

    The sibling store has no public read API (its only reader rebuilds dedup hashes), so the
    sections are split here on the writer's own TIMESTAMPED heading shape — the same anchor
    ``code_history.store`` documents — and the fence stripped when present. Read-only.
    """
    try:
        text = open(path, errors="replace").read()
    except OSError:
        return []

    def _body(buf):
        """The section's preview text: leading blanks dropped, the outer fence pair stripped.

        The closing fence is the LAST ``` line, matching ``code_history.store``'s own reader
        (a captured diff can itself contain fences; the store's docstring names the same rule).
        """
        lines = list(buf)
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and lines[0].strip() == "```":
            lines.pop(0)
            closes = [k for k, ln in enumerate(lines) if ln.strip() == "```"]
            if closes:
                lines = lines[:closes[-1]]
        return "\n".join(lines).strip()

    sections, cur, buf = [], None, []
    for line in text.splitlines():
        m = _CODE_HEADING_RE.match(line)
        if m:
            if cur is not None:
                sections.append({**cur, "text": _body(buf)})
            cur = {"when": m.group(1), "tool": m.group(2), "path": m.group(3).strip()}
            buf = []
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        sections.append({**cur, "text": _body(buf)})
    return sections


def _scope(items, when_of, since, until):
    """Split items into (inside, outside, undated) by the session window. Nothing is dropped:
    the caller prints all three counts, and only `inside` reaches the diff."""
    inside, outside, undated = [], [], 0
    for item in items:
        verdict = scope_label(when_of(item), since, until)
        if verdict is None:
            undated += 1
            inside.append(item)   # undated stays IN and is counted — dropping it would be silent
        elif verdict:
            inside.append(item)
        else:
            outside.append(item)
    return inside, outside, undated


def _fmt_class(name, cls):
    if not cls:
        return f"    {name:22s}     0"
    line = f"    {name:22s} {cls['count']:5d}   e.g. “{cls.get('example', '')}”"
    return line


def build_report(*, pane, chat_meta, vendor_file, records, vendor_turns, screen, scope_info,
                 binding_section, pairing_section, moment) -> str:
    """Render the numbered report. All numbers arrive already derived; this only lays them out."""
    cs = vendor_census(vendor_turns)
    conv = vendor_conversation(vendor_turns)
    diff = classify(vendor_turns, screen)
    L = []
    add = L.append
    add("=" * 78)
    add("VENDOR CONTROL DIFF — one claude session, derived twice (read-only)")
    add("=" * 78)
    add("")
    add("1. SUBJECT")
    add(f"    pane (ptyd id)      {pane.get('id') or '(none)'}  pid={pane.get('pid')} "
        f"cwd={pane.get('cwd')}")
    add(f"    chat (screen side)  {chat_meta.get('chat_id')}  "
        f"{chat_meta.get('turns')} turns, {chat_meta.get('bytes')} bytes")
    add(f"    vendor file         {vendor_file}")
    add(f"    vendor records      {len(records)} parsed (producer: vendor_ingest.read_records)")
    add(f"    report taken at     {moment}  (both sides are LIVE and may have grown since)")
    add("")
    add("2. BINDING — the prescribed path: ptyd input ledger -> vendor_binding.bind")
    for line in binding_section:
        add(f"    {line}")
    add("")
    add("3. PAIRING EVIDENCE — content correspondence, NOT a bind")
    for line in pairing_section:
        add(f"    {line}")
    add("")
    add("4. VENDOR SIDE — census (producer: chat_history.vendor_turns.census)")
    for owner in chain.OWNERS:
        row = cs[owner]
        add(f"    {owner:10s} turns={row['turns']:5d} chars={row['chars']:8d} "
            f"empty={row['empty']:4d} paths={row['paths']:5d}")
    add(f"    renderable conversation turns: {len(conv)} "
        f"(producer: vendor_turns.conversation — hidden kinds excluded)")
    add("")
    add("5. SCREEN SIDE — buckets and session-window scoping")
    add(f"    window (local)      {scope_info['since_label']} .. {scope_info['until_label']}  "
        f"(derived from the vendor file's own timestamps; grace "
        f"+{scope_info['grace_minutes']}m at the tail)")
    for axis in AXES:
        add(f"    {axis:10s} in-window={len(screen[axis]):5d}  "
            f"excluded={scope_info['excluded'][axis]:5d}  undated-kept={scope_info['undated'][axis]}")
    add("")
    sections = (("6", "user", "USER — who said the human's words"),
                ("7", "assistant", "ASSISTANT — the reply stream"),
                )
    for num, axis, title in sections:
        d = diff[axis]
        add(f"{num}. AXIS: {title}")
        add(f"    vendor={d['vendor']}  screen={d['screen']}")
        for name in ("identical", "screen_truncated", "screen_merged", "screen_garbled",
                     "vendor_only", "screen_only"):
            add(_fmt_class(name, d[name]))
        dup = d["screen_duplicate"]
        extra = f"    {'screen_duplicate':22s} {dup['count']:5d}"
        if dup.get("example"):
            extra += f"   e.g. “{dup['example']}”"
        add(extra + "   <- subclass of screen_only: re-storage of an already-matched turn")
        if axis == "user":
            faa = d["filed_as_assistant"]
            extra = f"    {'filed_as_assistant':22s} {faa['count']:5d}"
            if faa["count"]:
                extra += (f" (verbatim {faa.get('verbatim', 0)} / head-only "
                          f"{faa.get('head_only', 0)})")
            if faa.get("example"):
                extra += f"   e.g. “{faa['example']}”"
            add(extra + "   <- subclass of vendor_only: the human's words under the MODEL's name")
        add("")
    d = diff["tool"]
    add("8. AXIS: TOOL — calls, matched on the vendor's own type vs the screen's rendered row")
    add(f"    vendor={d['vendor']}  screen={d['screen']}")
    for name in ("both", "both_no_vendor_target", "target_agrees", "target_disagrees",
                 "only_vendor", "only_screen"):
        add(_fmt_class(name, d[name]))
    add("")
    d = diff["code"]
    add("9. AXIS: CODE — paths and bytes (the vendor code turn names files; the screen shows diffs)")
    add(f"    vendor: {d['vendor']} file-history turns naming {d['vendor_distinct_paths']} "
        f"distinct paths, {d['vendor_bytes']} chars of path text")
    add(f"    screen: {d['screen']} sections naming {d['screen_distinct_paths']} distinct paths, "
        f"{d['screen_bytes']} preview chars; {d['screen_unknown_path_sections']} sections with "
        f"the path unscrolled ('unknown file')")
    for name in ("paths_both", "paths_vendor_only", "paths_screen_only"):
        add(_fmt_class(name, d[name]))
    add("")
    add("10. LIMITS — what this run does not establish")
    for line in scope_info["limits"]:
        add(f"    - {line}")
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="diff the vendor-JSONL and screen derivations of one "
                                             "claude session (read-only)")
    ap.add_argument("--pane-id", required=True)
    ap.add_argument("--chat-id", required=True)
    ap.add_argument("--vendor-file", required=True)
    # V2's ptyd, and the ENV override first — the shape `scripts/classify_pane_colour.py:72`
    # already uses. This defaulted to :8032, which is V1's PROTECTED ptyd: the one instance this
    # card's first rule says never to drive. It was the outlier among its own siblings —
    # `live_matrix.py` takes `config.PTYD_BASE` and `classify_pane_colour.py` takes this exact
    # env-then-V2 form — so the fix is to match practice that already existed in the same
    # directory rather than to design anything.
    #
    # The tool is read-only (44 GETs, 0 mutating calls) and logs the full URL it read, so a
    # wrong-instance run was visible rather than silent. That bounds the severity; it does not
    # make a no-flag default onto production the right default.
    ap.add_argument("--ptyd-base",
                    default=os.environ.get("PTYD_BASE", "http://127.0.0.1:8132"))
    ap.add_argument("--pane-logs-root", default=None,
                        help="the pane_logs dir to read; default: THIS checkout's config")
    ap.add_argument("--since", default=None, help="override window start, local heading label")
    ap.add_argument("--until", default=None, help="override window end, local heading label")
    ap.add_argument("--grace-minutes", type=int, default=15,
                    help="tail grace past the vendor file's last record (the screen lags a sweep)")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    moment = datetime.now().astimezone().isoformat(timespec="seconds")

    # --- the pane row (read-only GET) ---------------------------------------------------------
    status, body, err = _get_json(f"{args.ptyd_base}/sessions")
    pane = {}
    if body and isinstance(body.get("sessions"), list):
        pane = next((s for s in body["sessions"] if s.get("id") == args.pane_id), {}) or {}
    pane_note = "" if pane else f"ptyd session row not found (status={status} err={err}); " \
                                 "continuing with flags alone"

    # --- 2. BINDING: the prescribed ledger path, attempted first --------------------------------
    binding_section = []
    ledger_status, ledger_body, ledger_err = _get_json(
        f"{args.ptyd_base}/sessions/{args.pane_id}/input_log")
    binding_section.append(
        f"GET {args.ptyd_base}/sessions/{args.pane_id}/input_log -> "
        f"status={ledger_status} err={ledger_err!r}")
    if ledger_body and isinstance(ledger_body.get("events"), list):
        sends = [e.get("text") for e in ledger_body["events"]
                 if isinstance(e, dict) and isinstance(e.get("text"), str)]
        since = ledger_body.get("session_started_at")
        verdict = vendor_ingest.bind_session("claude", sends, since=since,
                                             cwd=pane.get("cwd") or None)
        binding_section.append(
            f"ledger answered: {len(sends)} sends; vendor_binding.bind -> {verdict.status} "
            f"session={verdict.session} candidates={len(verdict.candidates)} "
            f"corroboration={verdict.corroboration}")
        if verdict.reason:
            binding_section.append(f"reason: {verdict.reason}")
    else:
        binding_section.append(
            "the ledger COULD NOT ANSWER, so vendor_binding.bind could not be attempted: there is "
            "no key to match. bind() is not called with a substitute key — a screen-derived key "
            "is the inference the binder exists to refuse.")
        if pane_note:
            binding_section.append(pane_note)

    # --- the screen side, through the real store ----------------------------------------------
    from observatory import config
    if args.pane_logs_root:
        root = Path(args.pane_logs_root)
        config.CHAT_HISTORY_DIR = root / "chat_history"   # process-local; nothing is written
    from chat_history import store
    chat = store.read_chat(args.chat_id)
    if chat is None:
        print(f"ERROR: chat {args.chat_id!r} not found under {config.CHAT_HISTORY_DIR}",
              file=sys.stderr)
        return 2
    logs_root = Path(args.pane_logs_root) if args.pane_logs_root else \
        Path(config.CHAT_HISTORY_DIR).parent
    tool_rows, tool_skipped = _read_tool_rows(logs_root / "tool_calls" / f"{args.chat_id}.jsonl")
    code_sections = _read_code_sections(logs_root / "code_history" / f"{args.chat_id}.md")

    # --- the vendor side ------------------------------------------------------------------------
    records = vendor_ingest.read_records(args.vendor_file)
    vturns = vendor_claude.turns(records)

    # --- the session window, derived from the vendor file ----------------------------------------
    vmin, vmax, n_dated = vendor_window(records)
    grace = timedelta(minutes=args.grace_minutes)
    # The comparison is in the CHAT's own zone: the screen headings are local wall time and the
    # vendor records are UTC, and the zone is read out of the first parseable heading rather than
    # assumed — this box writes Europe/Athens, but the label is the producer.
    zone = None
    for t in (chat.get("turns_detail") or []):
        parsed = parse_when(t.get("when"))
        if parsed:
            zone = ZoneInfo(parsed[1])
            break
    if args.since:
        parsed = parse_when(args.since) or (None, None)
        since = parsed[0]
    else:
        since = vmin.astimezone(zone) if vmin and zone else vmin
    if args.until:
        parsed = parse_when(args.until) or (None, None)
        until = parsed[0]
    else:
        until = (vmax + grace).astimezone(zone) if vmax and zone else None

    screen_all = screen_axes(chat.get("turns_detail") or [], tool_rows, code_sections)
    screen, excluded, undated = {}, {}, {}
    when_of = {"user": lambda s: s["when"], "assistant": lambda s: s["when"],
               "tool": lambda s: s["when"], "code": lambda s: s["when"]}
    for axis in AXES:
        screen[axis], out_list, undated[axis] = _scope(screen_all[axis], when_of[axis],
                                                       since, until)
        excluded[axis] = len(out_list)

    # --- 3. PAIRING EVIDENCE ---------------------------------------------------------------------
    pairing_section = []
    cwd = pane.get("cwd")
    cand_files = vendor_ingest.FORMATS["claude"].files(cwd=cwd) if cwd else []
    chat_asst = [t["text"] for t in screen_all["assistant"]]
    rows = []
    for path in cand_files:
        cands_turns = vendor_claude.turns(vendor_ingest.read_records(path))
        cands_asst = [t.text for t in vendor_conversation(cands_turns)
                      if t.owner == chain.ASSISTANT]
        rows.append((correspondence(chat_asst, cands_asst), os.path.basename(path)))
    rows.sort(reverse=True)
    for hits, name in rows:
        mark = "  <== the diffed file" if os.path.basename(args.vendor_file) == name else ""
        pairing_section.append(f"{name:44s} assistant-turn head matches: {hits}{mark}")
    if rows:
        hits_by_name = {name: hits for hits, name in rows}
        mine = hits_by_name.get(os.path.basename(args.vendor_file), 0)
        others = sorted(h for h, n in rows if n != os.path.basename(args.vendor_file))
        # A pane's chat legitimately spans TWO session files (a /clear starts a new JSONL inside
        # the same pane — measured on all three live panes), so "the diffed file must beat the
        # runner-up" is the WRONG rule: the runner-up is often the pane's other session. The right
        # question is whether the diffed file stands out from NOISE, and the noise here is single
        # digits (stock openers every session shares). Median-of-others resists the one
        # legitimate big neighbour; the floor refuses a pairing that is nothing but boilerplate.
        noise = max(1, others[len(others) // 2]) if others else 1
        ok = mine >= 20 and mine >= 10 * noise
        pairing_section.append(
            f"pairing {'ACCEPTED' if ok else 'REFUSED'}: the diffed file holds {mine} head "
            f"matches against a noise level of {noise} (rule: >= 20 and >= 10x the median of the "
            f"other candidates — a pane's chat spans its OWN sessions, so the runner-up may be "
            f"the same pane's other session; single digits are stock openers every session "
            f"shares). This is correspondence evidence, not a ledger bind — see section 2.")

    limits = [
        "the binding key prescribed for step 3 (ptyd input ledger) was unavailable on this box: "
        "V1's ptyd build has no /sessions/<id>/input_log route (measured, section 2), so "
        "vendor_binding.bind could not be attempted for this pane; pairing rests on section 3's "
        "content correspondence instead",
        "the screen's tool rows carry no call ARGUMENTS (one rendered row per invocation), so "
        "tool agreement stops at (name, target-ish) — content-level equality is not checkable",
        "the vendor code axis names files but holds no file bodies (file-history records point at "
        "backup files; diffs live in toolUseResult.structuredPatch, outside the Turn surface), so "
        "the code byte counts compare preview-vs-paths by construction",
        "both sides were live when read; figures are stamped with the moment and may drift",
    ]
    if tool_skipped:
        limits.append(f"{tool_skipped} malformed tool-call lines were skipped (counted, not hidden)")

    scope_info = {"since_label": since.strftime("%Y-%m-%d %H:%M:%S %Z") if since else "(none)",
                  "until_label": until.strftime("%Y-%m-%d %H:%M:%S %Z") if until else "(none)",
                  "grace_minutes": args.grace_minutes, "excluded": excluded, "undated": undated,
                  "limits": limits}

    report = build_report(pane=pane or {"id": args.pane_id}, chat_meta=chat,
                          vendor_file=args.vendor_file, records=records, vendor_turns=vturns,
                          screen=screen, scope_info=scope_info,
                          binding_section=binding_section, pairing_section=pairing_section,
                          moment=moment)
    print(report)
    if args.out:
        Path(args.out).write_text(report + "\n", encoding="utf-8")
        print(f"\n(report written to {args.out})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
