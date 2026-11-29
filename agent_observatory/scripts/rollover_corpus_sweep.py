#!/usr/bin/env python3
"""Drive the chat-history ROLLOVER against EVERY chat in a real corpus and prove no transcript is
split or duplicated by the roll.

WHY A SWEEP AND NOT A FIXTURE. The card's rule, paid for once already: *never accept a file set*
— a parser written from six sample files had no tool axis at all, and the full sweep of 143 found
three more shapes. A rollover touches chat identity, the dedup reseed and turn ordering, and all
three are sensitive to the SHAPE of what a transcript contains (fenced headings, tool/code rows
the router pulls out of the conversation, unicode, half-rendered user turns, sections with empty
bodies). So this runs the roll over every file it is given, not a curated handful, and reports
what it saw per shape.

WHAT IS ASSERTED, PER CHAT — the four properties that together mean "not split, not duplicated":

  1. PRESERVED   the closed segment's turns are byte-identical after the roll, and its FILE differs
                 from before by exactly the one ``rolled_to`` header line;
  2. CONTINUED   the turn that would have been refused is durable in the new segment;
  3. UNION       chain(old) + chain(new) == original turns + the probe, in that order — nothing
                 lost, nothing reordered, nothing appearing twice;
  4. NO REDUP    re-offering the tail of the ORIGINAL transcript at the new segment (which is what
                 the sweep does on the very next tick) appends NOTHING the chain already holds.

READ-ONLY ON THE CORPUS. Every chat is copied into a scratch directory first and the original is
opened for reading only. The scratch root defaults to /srv (never /home — a previous run filled
/home to zero and truncated 22.5 h of ledger) and each chat's working copy is deleted as soon as
it has been checked, so peak extra disk is one chat file.

The default corpus is this suite's own ``pane_logs/chat_history``; the card's evidence was
taken against the V1 install's 500-chat one with ``--corpus``.

Usage:
    python3 scripts/rollover_corpus_sweep.py [--corpus DIR] [--scratch DIR] [--limit N]
                                             [--attribute | --control]
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

#: The corpus this suite writes itself — ``pane_logs/chat_history`` under whatever RECORDER_DIR
#: resolves to. Derived, never spelled: a hardcoded home path is a tree rule here (and it would be
#: wrong on any other box). Pass ``--corpus`` to sweep somebody else's chats, which is what this
#: was run against for the card's evidence: the V1 install's 500-chat corpus, read-only.
def _default_corpus() -> Path:
    from observatory import config
    return Path(config.CHAT_HISTORY_DIR)


#: Working copies go to the system temp dir, never under $HOME — /home hit ZERO during an earlier
#: run and truncated 22.5 h of ledger. One chat file at a time; the tree is removed on the way out.
#:
#: AND NEVER INSIDE THE REPO, which is where this pointed first. A scratch tree under the worktree
#: root is one concurrent ``git add -A`` away from being committed, and that is not hypothetical:
#: it put 137 files and 15 MB of copied chat transcripts into two commits on this very branch
#: while a background sweep was running. Somewhere outside every worktree is the fix; the
#: .gitignore entry is only the second line of defence.
DEFAULT_SCRATCH = Path(tempfile.gettempdir()) / "rollover_sweep"

PROBE_ASSISTANT = "<<the reply the cap would have eaten — rollover probe>>"
#: How much of the original transcript's tail to re-offer at the new segment.
#:
#: MEASURED IN PANE BYTES, NOT IN TURNS, and the first version got this wrong in the same way the
#: product did. It re-offered a flat 12 turns, which is a fine model of a chatty transcript and a
#: useless one for a dense short-turn pane: 12 turns of seven bytes is 276 bytes of window, so on
#: those chats the sweep never reached even one screenful — and it reported 500 green chats while
#: the carry's own byte-domain defect was live in exactly that region.
#:
#: 256 KiB IS A CHOSEN BOUND AND HERE IS THE COST THAT CHOSE IT. The pane can re-offer a whole
#: 2 MiB ring, and re-offering a ring per chat is what this would ideally do. Measured on a
#: synthetic dense transcript: 2,000 assistant re-offers cost 0.90 s and one ``sync_messages``
#: over 2,000 blocks cost 1.06 s, and a ring of seven-byte turns is ~87,000 of them — roughly
#: 80 s per chat, per phase, over 500 chats and two phases. That does not finish. So the sweep
#: takes ptyd's OTHER real bound: ``_RENDER_TAIL_BYTES`` (daemon.py), the 256 KiB window the
#: screen-render readers take, which is still ~50x a 122x43 screen and 1000x the old 12-turn
#: model on a dense pane.
#:
#: WHAT THAT LEAVES UNCOVERED IS COVERED ELSEWHERE, NOT DROPPED: the ring-scale byte-domain
#: property is proven exactly, on the shipped constants, by the auditor's own repro and by
#: tests/test_chat_rollover.py::test_the_carry_is_spent_in_PANE_bytes_not_in_stored_markdown_bytes.
#: This sweep's job is SHAPE coverage across a real corpus, and the report below states, per run,
#: how many chats the budget truncated and the worst coverage fraction — a bounded probe that does
#: not say it is bounded is how the 12-turn version read as 500 green chats.
REOFFER_PANE_BYTES = 256 * 1024


def _shape(turns: list) -> str:
    """A coarse shape label, so the report says what the sweep actually covered rather than just
    how many files it opened."""
    roles = {t["role"] for t in turns}
    if not turns:
        return "empty"
    bits = []
    bits.append("both" if roles == {"user", "assistant"} else
                ("user-only" if roles == {"user"} else "assistant-only"))
    if any(t.get("input_seq") is not None for t in turns):
        bits.append("seqs")
    if any("⁠" in (t.get("text") or "") for t in turns):
        bits.append("fenced")
    if any("```" in (t.get("text") or "") for t in turns):
        bits.append("code")
    if any(not (t.get("text") or "").strip() for t in turns):
        bits.append("empty-body")
    if any(not (t.get("text") or "").isascii() for t in turns):
        bits.append("unicode")
    return "+".join(bits)


def _install(store, ids, src: Path, chat_id: str, pane: dict) -> Path:
    """Copy one corpus chat into the scratch CHAT_HISTORY_DIR under its own id and map the pane at
    it, so the store resolves this pane to this chat exactly as production would."""
    dst = store._root() / f"{chat_id}.md"
    store._ensure_dir()
    shutil.copyfile(src, dst)
    ids.reserve_chat_id(chat_id, meta={"pane_id": pane["pane_id"],
                                       "identity": store._identity_key(pane)})
    store._atomic_write_json(store._pane_registry_path(), {"panes": {
        store._identity_key(pane): {
            "chat_id": chat_id, "pane_id": pane["pane_id"],
            "identity": store._identity_key(pane), "runtime": "claude",
            "first_seen": "2026-08-12T00:00:00+03:00",
            "last_used": "2099-01-01T00:00:00+03:00",   # never pruned mid-sweep
        }}})
    return dst


def _ring_tail(store, turns: list) -> tuple:
    """``(tail, covered)`` — the newest turns fitting ``REOFFER_PANE_BYTES``, and what fraction of
    the transcript's pane bytes that is.

    Priced through the STORE's own ``_pane_bytes``, deliberately: if the product ever changes what
    it thinks a turn costs on the pane, this probe changes with it instead of quietly measuring a
    different window than the one under test. ``covered`` is returned so the report can state the
    bound rather than let a truncated probe read as full coverage."""
    total = sum(store._pane_bytes(t) for t in turns) or 1
    out, spent = [], 0
    for t in reversed(turns):
        out.append(t)
        spent += store._pane_bytes(t)
        if spent >= REOFFER_PANE_BYTES:
            break
    out.reverse()
    return out, min(1.0, spent / total)


def _reoffer(store, pane, turns: list) -> None:
    """Re-present the tail of a transcript the way the archive sweep does on its next tick: the
    WHOLE visible window in one call, not one block at a time.

    The shape matters and the first version of this got it wrong. Offering each turn alone puts a
    middle-of-conversation user turn at the head of a one-block window, where the ordinal anchor
    has nothing to align it against and the direct-terminal door eventually writes it — which it
    does identically on a chat that never rolled (that is what ``--control`` measures). A sweep
    never offers a window like that."""
    window: list = []
    for t in turns:
        body = (t.get("text") or "")
        if not body.strip():
            continue
        window += ["❯ user" if t["role"] == "user" else "● assistant",
                   *body.split("\n"), ""]
    if window:
        # TWO ticks: the direct-terminal door requires a candidate to survive consecutive sweeps,
        # so one tick would leave every user block merely pending and prove nothing.
        store.sync_messages(pane, window, source="claude")
        store.sync_messages(pane, window, source="claude")


def control_one(store, ids, src: Path, index: int) -> dict:
    """The SAME re-offer against a chat that does NOT roll — the scientific control.

    Without it, any duplicate the sweep reports is unattributable: the re-offer path has its own
    pre-existing behaviour, and blaming the roll for it would be exactly the "true facts, false
    therefore" failure this campaign has already paid for once."""
    chat_id = store._chat_id_from_path(src)
    pane = {"pane_id": f"ctl{index}", "addr": f"ctl{index}", "agent_kind": "claude",
            "runtime": "claude", "pid": 200000 + index, "created_at": 1.0 + index}
    store._DEDUP_CACHE.clear()
    path = _install(store, ids, src, chat_id, pane)
    before_turns = store._split_turns(path.read_text(encoding="utf-8", errors="replace"))
    res = {"chat": chat_id, "turns": len(before_turns), "bytes": path.stat().st_size,
           "shape": _shape(before_turns), "ok": True, "why": ""}
    if not before_turns:
        return res
    store._APPEND_SIZE_CAP = 8 * 1024 * 1024            # roomy: no roll can happen
    held = {(t.get("text") or "").strip() for t in before_turns if (t.get("text") or "").strip()}
    tail, res["covered"] = _ring_tail(store, before_turns)
    _reoffer(store, pane, tail)
    after = store.read_chat(chat_id)["turns_detail"]
    grew = [(t.get("text") or "").strip() for t in after[len(before_turns):]]
    dupes = [x for x in grew if x in held]
    if dupes:
        res["ok"] = False
        res["why"] = f"{len(dupes)} re-appended WITHOUT any roll, first: {dupes[0][:80]!r}"
    return res


def sweep_one(store, ids, src: Path, index: int) -> dict:
    """Roll ONE corpus chat and check the four properties. Returns a per-chat result dict."""
    chat_id = store._chat_id_from_path(src)
    pane = {"pane_id": f"sweep{index}", "addr": f"sweep{index}", "agent_kind": "claude",
            "runtime": "claude", "pid": 100000 + index, "created_at": 1.0 + index}
    store._DEDUP_CACHE.clear()
    path = _install(store, ids, src, chat_id, pane)
    before_bytes = path.read_text(encoding="utf-8", errors="replace")
    before_turns = store._split_turns(before_bytes)
    res = {"chat": chat_id, "turns": len(before_turns), "bytes": len(before_bytes.encode()),
           "shape": _shape(before_turns), "ok": True, "why": ""}

    def fail(why):
        res["ok"] = False
        res["why"] = why
        return res

    if not before_turns:
        res["why"] = "no turns — nothing a roll could split"
        return res
    # A ROLL THAT CANNOT HELP IS NOT A FAILURE — it is design R4, and the corpus contains the
    # shape that triggers it: test leftovers of 63-74 bytes, with no frontmatter at all. Putting
    # the cap on a file smaller than a fresh segment's own header asks for a roll that could only
    # produce another unusable file, and the store is right to refuse. Report it as its own
    # category so the sweep's totals never claim coverage it did not get.
    probe_header = len(store._segment_frontmatter(chat_id, pane, store.timekeeper.now_local(),
                                                  {"rolled_from": chat_id}).encode())
    if len(before_bytes.encode()) <= probe_header or not before_bytes.startswith("---"):
        res["why"] = ("cannot roll by design (R4): the whole file is smaller than a fresh "
                      "segment's frontmatter" if len(before_bytes.encode()) <= probe_header
                      else "cannot roll: no frontmatter to link a chain through")
        res["skip"] = True
        store._APPEND_SIZE_CAP = len(before_bytes.encode())
        out = store.append_assistant_message(pane, PROBE_ASSISTANT, source="claude", turn_pos=0)
        if out.get("skipped") != "size_cap":
            return fail(f"expected the R4 refusal, got {out!r}")
        if path.read_text(encoding="utf-8", errors="replace") != before_bytes:
            return fail("a refused roll still wrote to the chat")
        return res

    # AT the cap: move the cap onto this file's size rather than padding it, so the transcript
    # under test is the operator's bytes and not the test's.
    store._APPEND_SIZE_CAP = len(before_bytes.encode())
    out = store.append_assistant_message(pane, PROBE_ASSISTANT, source="claude",
                                         turn_pos=sum(1 for t in before_turns
                                                      if t["role"] == "user"))
    if not out.get("appended"):
        return fail(f"the probe did not land: {out!r}")
    new_id = out["chat_id"]
    if new_id == chat_id:
        return fail("no roll happened")

    # 1. PRESERVED
    after_bytes = path.read_text(encoding="utf-8", errors="replace")
    if after_bytes.replace(f"rolled_to: {new_id}\n", "", 1) != before_bytes:
        return fail("the closed segment changed by more than its rolled_to header")
    if store._split_turns(after_bytes) != before_turns:
        return fail("the closed segment's turns are not what they were")

    # 2. CONTINUED
    new_turns = store.read_chat(new_id)["turns_detail"]
    if [t["text"] for t in new_turns] != [PROBE_ASSISTANT]:
        return fail(f"the new segment holds {[t['text'][:40] for t in new_turns]}")

    # 3. UNION — order preserved, nothing lost, nothing doubled
    union = [(t["role"], t["text"]) for t in before_turns] + \
            [(t["role"], t["text"]) for t in new_turns]
    expect = [(t["role"], t["text"]) for t in before_turns] + [("assistant", PROBE_ASSISTANT)]
    if union != expect:
        return fail("the chain read in sequence is not the transcript in order")

    # 4. NO REDUP — the next sweep tick re-offers the tail it can still see
    held = {(t.get("text") or "").strip() for t in before_turns if (t.get("text") or "").strip()}
    tail, res["covered"] = _ring_tail(store, before_turns)
    _reoffer(store, pane, tail)
    landed = [(t.get("text") or "").strip()
              for t in store.read_chat(new_id)["turns_detail"]]
    dupes = [x for x in landed if x in held]
    if dupes:
        return fail(f"{len(dupes)} turn(s) the chain already held were re-appended after the "
                    f"roll, first: {dupes[0][:80]!r}")

    # …and the closed segment is STILL untouched after all that re-offering.
    if path.read_text(encoding="utf-8", errors="replace") != after_bytes:
        return fail("the closed segment was written to after the roll")
    return res


def dense_probe(store, ids, scratch: Path) -> int:
    """The byte-domain defect, at the SHIPPED constants, end to end. 0 = fixed.

    This is the auditor's own repro from rework #1, kept as a runnable artefact rather than a
    paragraph. The suite's version of it (test_the_carry_is_spent_in_PANE_bytes_...) is scaled
    down so it costs milliseconds — the RATIO is where the bug lives — and this is the one that
    proves the real 8 MiB cap and 2 MiB window behave, which a scaled test cannot claim.

    A dense transcript is the shape that separates the two byte domains: 137k seven-byte replies,
    where a turn is ~23 bytes in the marker stream the sweep re-offers and ~61 on disk. Pick the
    deepest reply still inside the PANE window and check the rolled segment still knows it.
    """
    import hashlib
    import math
    _MARK_ASST = "\u25cf assistant"           # the marker line `_extract_blocks` opens a block on
    #: Turns of headroom below `_HASH_SET_CAP`, so the probe measures the carry WINDOW and not the
    #: dedup set's own eviction edge (see below).
    _HASH_MARGIN = store._HASH_SET_CAP - 1024
    root = Path(tempfile.mkdtemp(prefix="dense_", dir=str(scratch)))
    from observatory import config
    config.CHAT_HISTORY_DIR = root / "chat_history"
    try:
        store._DEDUP_CACHE.clear()
        pane = {"pane_id": "dense", "addr": "dense", "agent_kind": "claude",
                "runtime": "claude", "pid": 991122, "created_at": 1700000000.0}
        info = store.chat_for_pane(pane)
        old, path = info["chat_id"], Path(info["path"])
        header = path.read_text(encoding="utf-8")
        section = "## 2026-08-12 15:00:00 Europe/Athens - assistant\n\n{}\n\n"
        count = math.ceil((store._APPEND_SIZE_CAP - len(header.encode()))
                          / len(section.format("m000000").encode())) + 4
        texts = [f"m{i:06x}" for i in range(count)]
        store._atomic_write_text(path, header + "".join(section.format(t) for t in texts))
        size = path.stat().st_size
        # TWO REAL BOUNDS, NOT ONE, and the first version of this probe tripped over the second.
        # The candidate has to be inside the PANE window (the thing under test) AND inside
        # `_HASH_SET_CAP` turns of the end — the assistant dedup memory keeps at most 50,000
        # hashes however wide the window is. On a transcript this dense (137k replies) that cap
        # binds first: the deepest turn in a 2 MiB pane window is ~91,000 back, so the chat does
        # not remember it BEFORE any roll happens. That is a pre-existing bound on the dedup set,
        # not something rollover introduced (an unrolled chat forgets it identically), but a probe
        # that ignores it fails on its own control instead of measuring the carry.
        #
        # AND IT NEEDS MARGIN, NOT JUST RESPECT. Sitting the candidate exactly at the cap makes the
        # probe fail for a third reason again: the carried turns and the new segment's own turns
        # share one 50,000-hash set, so the first append past the boundary evicts the oldest
        # carried hash. That is the fixed-size set behaving as designed — an unrolled chat evicts
        # identically as it grows — so the probe steps back from the edge and measures the window,
        # which is the thing under test.
        pane_suffix = md_suffix = 0
        candidate = cand_pane = cand_md = None
        # THE ORACLE IS SPELLED OUT HERE, NOT BORROWED FROM THE STORE. `_ring_tail` above prices
        # its re-offer through `store._pane_bytes` on purpose — it should track the product. This
        # does the opposite on purpose: if the probe measured the candidate's depth with the same
        # function the carry uses, then breaking that function would move the candidate too and
        # the probe would report "the domains agree" instead of "the rolled segment forgot it".
        # Verified by reinstating the markdown pricing: with the borrowed oracle this exited on
        # the wrong assertion; with this one it names the forgotten reply.
        for n, t in enumerate(reversed(texts), start=1):
            step = len(f"{_MARK_ASST}\n{t}\n\n".encode())
            if pane_suffix + step > store._ROLL_CARRY_BYTES or n > _HASH_MARGIN:
                break
            pane_suffix += step
            md_suffix += len(section.format(t).encode())
            candidate, cand_pane, cand_md = t, pane_suffix, md_suffix
        print(f"dense fixture: {size} bytes, {len(texts)} replies; candidate {candidate} sits "
              f"{cand_pane} PANE bytes and {cand_md} MARKDOWN bytes from the end "
              f"(window {store._ROLL_CARRY_BYTES}, hash cap {store._HASH_SET_CAP} turns, "
              f"probe margin {_HASH_MARGIN})")
        if cand_md <= store._ROLL_CARRY_BYTES:
            print("  FAIL: the two byte domains do not disagree in this fixture — it proves "
                  "nothing about which one the carry is spending")
            return 1
        digest = hashlib.sha1(candidate.encode()).hexdigest()
        if digest not in store._seed_assistant(old)["hashes"]:
            print("  FAIL control: the pre-roll chat does not know its own reply")
            return 1
        new = store.append_assistant_message(pane, "the boundary reply", source="claude",
                                             turn_pos=0)["chat_id"]
        if new == old:
            print("  FAIL: the fixture did not roll")
            return 1
        if digest not in store._seed_assistant(new)["hashes"]:
            print(f"  FAIL: the rolled segment forgot {candidate}, which the pane can still offer")
            return 1
        again = store.append_assistant_message(pane, candidate, source="claude", turn_pos=0)
        if again.get("appended"):
            print(f"  FAIL: re-offering {candidate} appended a second copy")
            return 1
        occurrences = sum(1 for cid in (old, new)
                          for t in store.read_chat(cid)["turns_detail"] if t["text"] == candidate)
        if occurrences != 1:
            print(f"  FAIL: {occurrences} copies of one reply across the chain")
            return 1
        print("  the rolled segment still knows it; re-offer skipped as "
              f"{again.get('skipped')!r}; exactly one copy across the chain")
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", type=Path, default=None)
    ap.add_argument("--scratch", type=Path, default=DEFAULT_SCRATCH)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dense", action="store_true",
                    help="skip the corpus and run the SHIPPED-constants byte-domain probe (the "
                         "rework #1 repro): a dense short-turn transcript at the real 8 MiB cap")
    ap.add_argument("--attribute", action="store_true",
                    help="run the control first and subtract it, so the number reported is what "
                         "the ROLL causes rather than what the re-offer path already did")
    ap.add_argument("--control", action="store_true",
                    help="run the re-offer against chats that do NOT roll, to attribute any "
                         "duplication to the roll rather than to the sweep's own behaviour")
    args = ap.parse_args()

    args.scratch.mkdir(parents=True, exist_ok=True)
    if args.dense:
        from observatory import config
        config.CHAT_HISTORY_ENABLED = True
        config.CHAT_HISTORY_ASSISTANT_ENABLED = True
        from chat_history import ids, store
        return dense_probe(store, ids, args.scratch)

    args.corpus = args.corpus or _default_corpus()

    files = sorted(p for p in args.corpus.glob("*.md")
                   if p.is_file() and not p.name.endswith("_compacted.md"))
    if args.limit:
        files = files[:args.limit]
    if not files:
        print(f"no chats under {args.corpus}", file=sys.stderr)
        return 2

    root = Path(tempfile.mkdtemp(prefix="sweep_", dir=str(args.scratch)))
    from observatory import config
    config.CHAT_HISTORY_DIR = root / "chat_history"
    config.CHAT_HISTORY_ENABLED = True
    config.CHAT_HISTORY_DIRECT_TERMINAL_KINDS = ("*",)
    config.CHAT_HISTORY_ASSISTANT_ENABLED = True
    from chat_history import ids, store

    print(f"corpus  {args.corpus}  ({len(files)} chats)")
    print(f"scratch {root}")
    one = control_one if args.control else sweep_one
    if args.control:
        print("CONTROL RUN — no chat rolls; this measures the re-offer path on its own")
    control_bad: set = set()
    shapes: dict = {}
    bad: list = []
    unrollable = 0
    partial = 0
    worst = 1.0
    skipped = 0
    total_turns = total_bytes = 0
    try:
        for i, src in enumerate(files):
            if not store._chat_id_from_path(src):
                skipped += 1
                continue
            res = one(store, ids, src, i)
            shapes[res["shape"]] = shapes.get(res["shape"], 0) + 1
            unrollable += 1 if res.get("skip") else 0
            if res.get("covered") is not None and res["covered"] < 1.0:
                partial += 1
                worst = min(worst, res["covered"])
            total_turns += res["turns"]
            total_bytes += res["bytes"]
            if not res["ok"]:
                bad.append(res)
                print(f"  FAIL {res['chat']} ({res['shape']}): {res['why']}")
            # one working copy at a time: the corpus is 100 MB+ and the disk is not free
            for p in (root / "chat_history").glob("*"):
                if p.is_file():
                    p.unlink()
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\nchecked {len(files) - skipped} chats, {total_turns} turns, "
          f"{total_bytes / 1e6:.1f} MB   (skipped {skipped} non-chat files)")
    if partial:
        print(f"  BOUNDED PROBE: {partial} chat(s) are larger than the {REOFFER_PANE_BYTES // 1024}"
              f" KiB re-offer window, so only their newest turns were re-presented "
              f"(worst coverage {worst:.1%} of the transcript's pane bytes). The ring-scale "
              f"property is proven by test_the_carry_is_spent_in_PANE_bytes_..., not here.")
    if unrollable:
        print(f"  of which {unrollable} cannot roll BY DESIGN (R4 / no frontmatter) and were "
              f"checked for the correct refusal instead")
    print("shapes covered:")
    for shape, n in sorted(shapes.items(), key=lambda kv: -kv[1]):
        print(f"  {n:5d}  {shape}")
    if args.attribute:
        # THE CONTROL RUNS ONLY ON WHAT FAILED, and that is not a shortcut — it is the whole
        # question. A chat that showed no duplication under a roll has nothing to attribute; the
        # control exists to answer "would this chat have duplicated anyway", which is only asked
        # of the ones that did. Running it over all 500 first doubled a sweep that already does
        # not fit in its own timeout, and answered a question nobody asked 494 times.
        print(f"\nattributing {len(bad)} failure(s): re-running each WITHOUT a roll")
        by_chat = {store._chat_id_from_path(f): f for f in files}
        for j, b in enumerate(bad):
            src = by_chat.get(b["chat"])
            if src is None:
                continue
            if not control_one(store, ids, src, 10_000 + j)["ok"]:
                control_bad.add(b["chat"])
            for q in (root / "chat_history").glob("*"):
                if q.is_file():
                    q.unlink()
        caused = [b for b in bad if b["chat"] not in control_bad]
        print(f"\nrolled-run failures: {len(bad)}   also failing WITHOUT a roll: "
              f"{len([b for b in bad if b['chat'] in control_bad])}")
        print(f"ATTRIBUTABLE TO THE ROLL: {len(caused)}"
              + ("" if caused else "  — the roll splits and duplicates nothing"))
        for b in caused:
            print(f"  {b['chat']} ({b['shape']}): {b['why']}")
        return 1 if caused else 0
    print(f"\n{'FAILURES: ' + str(len(bad)) if bad else 'no transcript split or duplicated'}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
