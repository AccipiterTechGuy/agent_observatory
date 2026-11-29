"""The step-3 CONTROL diff, graded: scripts/vendor_control_diff.py's pure core.

FIXTURES, NOT THE LIVE BOX. The harness's I/O shell reads a live pane's vendor JSONL and durable
stores, and both grow while they are read — the run's own coder chat gained turns between two
reads inside one pass. What CAN be graded offline is the classification seam: synthetic Turn lists
and synthetic screen records in, diff classes out, including the disagreement classes. That is the
same seam ``test_vendor_claude.py`` / ``test_vendor_ingest.py`` grade the parsers and binder at.

The module is loaded from its script path (scripts/ is not a package), the way
``test_audit_chat_leaks.py`` does it. ``VENDOR_CONTROL_DIFF_SCRIPT`` overrides the path for ONE
purpose — the revert-probe: point it at a deliberately broken copy and the key tests below must go
RED. The probe's results are recorded in the commit summary and in
``docs/todo/VENDOR_CLAUDE_CONTROL_DIFF_MEASUREMENT.md``; the tree never carries the broken copy.
"""
import importlib.util
import os
from pathlib import Path

import pytest

from chat_history import chain
from chat_history.vendor_turns import Turn

_SCRIPT = Path(os.environ.get("VENDOR_CONTROL_DIFF_SCRIPT")
               or Path(__file__).resolve().parent.parent / "scripts" / "vendor_control_diff.py")


@pytest.fixture(scope="module")
def diff():
    spec = importlib.util.spec_from_file_location("vendor_control_diff", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def vt(owner, kind, text, paths=(), index=0):
    """One vendor Turn, the shape ``vendor_claude.turns`` emits."""
    return Turn(owner, kind, text, index, paths)


def u(text, when=""):
    return {"text": text, "when": when, "source": ""}


def a(text, when=""):
    return {"text": text, "when": when, "source": ""}


def trow(tool, target="", status="", ts=""):
    return {"tool": tool, "target": target, "status": status, "ts": ts}


def csec(path, text="", tool="edit", when=""):
    return {"path": path, "text": text, "tool": tool, "when": when}


def screen(user=(), assistant=(), tool=(), code=()):
    return {"user": list(user), "assistant": list(assistant),
            "tool": list(tool), "code": list(code)}


# ---- the fold: honest about what it erases ---------------------------------------------------

def test_the_fold_collapses_whitespace_and_case_and_NOTHING_more(diff):
    """The screen reflows one logical reply into terminal rows, so whitespace must fold before
    anything compares equal. Case folds with it. But the fold is where the measurement could be
    cheated: a fold that repaired pixel noise would report agreement on text the screen never
    recorded."""
    assert diff.fold("  Reproducing   the\nfinding  ") == "reproducing the finding"
    assert diff.fold("Read 4 f2les") != diff.fold("Read 4 files"), (
        "a fold that repairs OCR noise folds the CONTROL away with the mismatch")


# ---- user axis -------------------------------------------------------------------------------

def test_user_turns_identical_across_a_screen_reflow(diff):
    """Agreement class N/N: the same words, reflowed by the terminal, still identical."""
    vendor = [vt(chain.USER, "text", "now fix the binder, and keep the tie path pure")]
    got = diff.match_axis(vendor, [u("now fix the binder,\nand keep the tie path pure")])
    assert got["identical"]["count"] == 1
    assert got["vendor_only"] is None and got["screen_only"] is None


def test_identical_is_a_MULTISET_match_so_a_dropped_repeat_is_a_disagreement(diff):
    """Two identical real messages are two turns — the card's own rule ("two identical real
    messages have two sequence numbers"). A SET match would call one stored copy agreement when
    the screen dropped the repeat; the multiset lands the second vendor turn on vendor_only."""
    vendor = [vt(chain.USER, "text", "same words twice", index=0),
              vt(chain.USER, "text", "same words twice", index=1)]
    got = diff.match_axis(vendor, [u("same words twice")])
    assert got["identical"]["count"] == 1
    assert got["vendor_only"]["count"] == 1, "the dropped repeat must stay visible"


def test_a_user_turn_the_screen_FILED_AS_ASSISTANT_is_counted_as_exactly_that(diff):
    """The live finding, as a fixture: the pane's durable chat holds ZERO user-role turns, and
    the human's words sit inside an `## … - assistant` section glued to sweep noise. Equality
    against the assistant stream finds nothing — the words are EMBEDDED — so the predicate is
    containment, and the class is a subclass of vendor_only so the counts reconcile."""
    words = "Your turn on coding session 2026-08-04_0001 (auditor). Run the gate."
    vendor = [vt(chain.USER, "text", words)]
    scr = screen(assistant=[a(words + "  arted. briefly lookedHtheeliveistore")])
    got = diff.classify(vendor, scr)
    assert got["user"]["vendor"] == 1 and got["user"]["screen"] == 0
    assert got["user"]["vendor_only"]["count"] == 1
    faa = got["user"]["filed_as_assistant"]
    assert faa["count"] == 1 and "auditor" in faa["example"]


def test_filed_as_assistant_has_a_HEAD_half_for_embedded_then_cut_sends(diff):
    """Measured on the closed auditor session: verbatim containment found 1 of 239 lost sends
    while the 60-char heads found 153 — the screen embeds the send in an assistant section and
    then cuts or garbles the tail. A verbatim-only predicate reports the misattribution at 1% of
    its true size, so the class carries both halves, named."""
    send = "your turn on coding session 2026-08-04_0001 (auditor). run the gate and then " \
           "the rest of this long send follows here"
    scr = screen(assistant=[a(send[:70] + "Htheeliveistore")])   # embedded, tail garbled away
    got = diff.classify([vt(chain.USER, "text", send)], scr)
    faa = got["user"]["filed_as_assistant"]
    assert faa["count"] == 1 and faa["verbatim"] == 0 and faa["head_only"] == 1


def test_filed_as_assistant_reconciles_with_vendor_only(diff):
    """The subclass is a BREAKDOWN, never a second count: filed_as_assistant <= vendor_only, and
    a vendor_only turn the screen lost entirely leaves the subclass at zero."""
    vendor = [vt(chain.USER, "text", "a prompt the screen lost without a trace of it anywhere")]
    got = diff.classify(vendor, screen(assistant=[a("unrelated assistant prose")]))
    assert got["user"]["vendor_only"]["count"] == 1
    assert got["user"]["filed_as_assistant"]["count"] == 0


# ---- assistant axis: the prefix classes ------------------------------------------------------

def test_a_screen_TRUNCATION_is_named_and_directional(diff):
    """The screen cuts a long reply at the terminal edge; the vendor file holds the whole thing.
    The class names which side is shorter rather than shrugging 'different'."""
    full = "Reproducing the finding first, then patching the tie path, then the report."
    vendor = [vt(chain.ASSISTANT, "text", full)]
    got = diff.match_axis(vendor, [a("Reproducing the finding first, then patching the tie")])
    assert got["screen_truncated"]["count"] == 1
    assert got["screen_truncated"]["example"] == diff.fold(full), (
        "the example quotes the VENDOR side — the part the screen cut is the evidence")
    assert got["identical"] is None and got["screen_merged"] is None


def test_a_screen_MERGE_is_named_and_directional(diff):
    """The screen glues several logical turns into one stored section; one vendor turn is a
    proper prefix of the stored blob. The opposite direction from truncation, and a different
    failure — merged is a chaining artifact, truncated is a capture artifact."""
    vendor = [vt(chain.ASSISTANT, "text", "Four new findings in 3B, not recorded BLOCKED here.")]
    got = diff.match_axis(vendor, [a("Four new findings in 3B, not recorded BLOCKED here. "
                                     "The only genuine absentee is wavefront.")])
    assert got["screen_merged"]["count"] == 1
    assert got["screen_truncated"] is None


def test_a_prefix_relation_younger_than_the_FLOOR_is_not_a_match(diff):
    """"x" is a prefix of half the corpus. Below PREFIX_MIN folded chars the shorter side is
    noise, not evidence, and both texts land on their only-classes instead of being matched."""
    vendor = [vt(chain.ASSISTANT, "text", "ok, doing that now and reporting back after the gate")]
    got = diff.match_axis(vendor, [a("ok")])
    assert got["screen_truncated"] is None and got["screen_merged"] is None
    assert got["vendor_only"]["count"] == 1 and got["screen_only"]["count"] == 1


def test_garbled_screen_rows_are_screen_only_and_the_clean_vendor_turn_is_vendor_only(diff):
    """The corruption PAIR: pixel garbage ("Read 4 f2les, listed 1 s…rectory") matches nothing
    the vendor wrote, and the vendor's clean text matches nothing the screen stored. Both sides
    of one defect, counted separately — a single 'disagree' bucket would hide that BOTH happened."""
    vendor = [vt(chain.ASSISTANT, "text",
                 "Read 4 files, listed 1 directory, ran 4 shell commands to check the gate")]
    scr = [a("Read 4 f2les, listed 1 s…rectory, ran 4 shell commandsagent_observatory/tests")]
    got = diff.match_axis(vendor, scr)
    assert got["screen_only"]["count"] == 1 and "f2les" in got["screen_only"]["example"]
    assert got["vendor_only"]["count"] == 1
    assert got["identical"] is None and got["screen_truncated"] is None


def test_a_screen_RE_STORAGE_of_a_matched_turn_is_a_duplicate_not_an_invention(diff):
    """The screen's dominant inflation: the same reply stored again after it was already matched
    — per-sweep re-appends its dedup does not catch (15,086 screen_only sections against 1,761
    vendor turns on the closed coder session before this subclass existed). Counted as a subclass
    of screen_only, so the store's inflation is distinguishable from genuine invention and the
    classes still reconcile."""
    words = "let me record the v1 preflight state before anything else, as required."
    vendor = [vt(chain.ASSISTANT, "text", words)]
    scr = [a(words), a(words + " read 4 f2les, listed 1 s…rectory")]
    got = diff.match_axis(vendor, scr)
    assert got["identical"]["count"] == 1
    assert got["screen_only"]["count"] == 1, "membership is unchanged — this is a BREAKDOWN"
    assert got["screen_duplicate"]["count"] == 1


def test_a_screen_only_text_that_matches_nothing_is_NOT_a_duplicate(diff):
    """The subclass must not absorb genuine screen invention: a stored row sharing no head with
    any matched turn stays unclassified screen_only."""
    vendor = [vt(chain.ASSISTANT, "text", "the gate is green and the tree is clean, logging done.")]
    scr = [a("the gate is green and the tree is clean, logging done."),
           a("completely unrelated chrome row that nothing sent or wrote at all today")]
    got = diff.match_axis(vendor, scr)
    assert got["screen_only"]["count"] == 1
    assert got["screen_duplicate"]["count"] == 0


def test_a_shared_head_then_divergence_is_GARBLED_not_invented(diff):
    """The live screen's largest disagreement class: the stored section opens EXACTLY as the
    vendor turn does, then diverges mid-text ("the─── s'│claims" where the vendor wrote "the
    logs' claims"). Lumping it into screen_only would read as "the screen invented 900 turns";
    the truth is it garbled the turns it had, and the class says so."""
    vendor = [vt(chain.ASSISTANT, "text",
                 "read the brief. here is where the run stands, taken from the logs' claims.")]
    scr = [a("read the brief. here is where the run stands, taken from the─── s'│claims.")]
    got = diff.match_axis(vendor, scr)
    assert got["screen_garbled"]["count"] == 1
    assert "|| screen stored:" in got["screen_garbled"]["example"], (
        "the example shows BOTH sides — the divergence point is the evidence")
    assert got["screen_only"] is None and got["vendor_only"] is None


# ---- tool axis --------------------------------------------------------------------------------

def test_tool_calls_pair_off_by_NAME_with_multiset_semantics(diff):
    """The screen stores one row per rendered invocation, no arguments. Agreement stops at the
    name — and it is a multiset: two Bash calls against one stored Bash row is one pair plus one
    only_vendor call, not a match."""
    vendor = [vt(chain.TOOL, "tool_use", "Bash\ncommand: ls -la", index=0),
              vt(chain.TOOL, "tool_use", "Bash\ncommand: wc -l x", index=1)]
    got = diff.match_tool_axis(vendor, [trow("Bash", "Running 1 shell command")])
    assert got["both"]["count"] == 1
    assert got["only_vendor"]["count"] == 1


def test_tool_target_agreement_tries_BOTH_screen_fields_because_the_field_names_lie(diff):
    """Measured on the live store: a row's `status` holds the command/path and its `target`
    holds the activity summary ("Reading 1 file, running 2 shell commands") — the reverse of
    what the names suggest. The agreement check reads both rather than trusting either."""
    vendor = [vt(chain.TOOL, "tool_use", "Read\nfile_path: docs/todo/CARD.md",
                 ("docs/todo/CARD.md",))]
    got = diff.match_tool_axis(vendor, [trow("Read", "Reading 1 file", "docs/todo/CARD.md")])
    assert got["both"]["count"] == 1
    assert got["target_agrees"]["count"] == 1 and got["target_disagrees"] is None


def test_tool_target_agreement_expands_the_screens_tilde(diff):
    """The screen abbreviates $HOME as ``~`` where the vendor call carries the absolute path —
    the same path, display-abbreviated. Measured on the first live run: without the expansion,
    0 of 178 paired calls agreed on target; the disagreement was the abbreviation, not the
    content."""
    vendor = [vt(chain.TOOL, "tool_use", "Read\nfile_path: " + os.path.expanduser("~/x/y.py"),
                 (os.path.expanduser("~/x/y.py"),))]
    got = diff.match_tool_axis(vendor, [trow("Read", "Reading 1 file", "~/x/y.py")])
    assert got["target_agrees"]["count"] == 1 and got["target_disagrees"] is None


def test_a_tool_call_naming_no_path_cannot_disagree_about_one(diff):
    """A Bash call carries no ``file_path``, and the screen row always says SOMETHING — so
    empty-vs-something scored as a target disagreement and the first live run read 3,790 of
    3,793, a content split that did not exist. Pathless pairs are not checkable, and the class
    must SAY that rather than invent the split."""
    vendor = [vt(chain.TOOL, "tool_use", "Bash\ncommand: ls -la")]
    got = diff.match_tool_axis(vendor, [trow("Bash", "Running 1 shell command", "$ ls -la")])
    assert got["both"]["count"] == 1
    assert got["both_no_vendor_target"]["count"] == 1
    assert got["target_agrees"] is None and got["target_disagrees"] is None
    assert got["both_no_vendor_target"]["count"] + 0 == got["both"]["count"], (
        "the three target classes partition `both` — here all of it is uncheckable")


def test_a_tool_row_the_vendor_never_made_is_only_screen(diff):
    """A hallucinated or mis-swept row — the screen's own known failure class — must be visible
    as its own class with the row quoted, not absorbed into a net count."""
    got = diff.match_tool_axis([], [trow("Edit", "Editing 1 file", "ghost/path.py")])
    assert got["only_screen"]["count"] == 1
    assert "ghost/path.py" in got["only_screen"]["example"]
    assert got["both"] is None


# ---- code axis --------------------------------------------------------------------------------

def test_code_paths_are_the_comparable_content_and_the_unknown_marker_is_counted(diff):
    """The vendor's file-history records name paths and carry no body; the screen's sections
    carry a diff preview and name a path only when the header row was on screen. So the axis
    diffs PATH SETS plus byte counts, and the screen's own '(unknown file — header scrolled
    off)' marker is a counted class, not a silent empty string."""
    vendor = [vt(chain.CODE, "file-history-snapshot", "a.py\nb.py", ("a.py", "b.py"))]
    scr = [csec("a.py", "+import re"), csec("(unknown file — header scrolled off)", "+x = 1")]
    got = diff.match_code_axis(vendor, scr)
    assert got["paths_both"]["count"] == 1 and got["paths_both"]["example"] == "a.py"
    assert got["paths_vendor_only"]["count"] == 1
    assert got["screen_unknown_path_sections"] == 1
    assert got["screen_distinct_paths"] == 1, (
        "the unknown-file marker is a confession, not a path — it must not enter the path set")
    assert got["screen_bytes"] > 0 and got["vendor_bytes"] > 0


def test_code_paths_match_across_the_screens_tilde_abbreviation(diff):
    """Measured on the live auditor run: the vendor names
    ``/home/user/agent_observatory_v1/.../plan_validated.md`` and the screen section names
    ``~/agent_observatory_v1/.../plan_validated.md`` — the same file, and paths_both read 0
    until the expansion applied to this axis too."""
    home = os.path.expanduser("~")
    vendor = [vt(chain.CODE, "file-history-delta", "x", (home + "/proj/plan.md",))]
    got = diff.match_code_axis(vendor, [csec("~/proj/plan.md", "+1")])
    assert got["paths_both"]["count"] == 1
    assert got["paths_vendor_only"] is None and got["paths_screen_only"] is None


def test_code_bytes_are_reported_PER_SIDE_not_as_a_fake_ratio(diff):
    """A byte RATIO between a diff preview and a path list would be a ratio of unlike things —
    the same lesson ``vendor_claude.unread`` learned with its JSON-syntax denominator. The
    report carries both counts and lets the prose say what they are."""
    vendor = [vt(chain.CODE, "file-history-delta", "only/path.py", ("only/path.py",))]
    got = diff.match_code_axis(vendor, [])
    assert got["vendor_bytes"] == len("only/path.py") and got["screen_bytes"] == 0
    assert got["paths_screen_only"] is None


# ---- pairing evidence --------------------------------------------------------------------------

def test_correspondence_counts_head_matches_and_only_head_matches(diff):
    """The pairing evidence is a COUNT of folded-head matches — hundreds against the right file,
    single digits against every other. A garbled or absent head must not count."""
    chat = ["the rollover design is 181 lines in docs/todo, written for auditor review first",
            "short"]
    candidate = ["The rollover design is 181 lines in docs/todo, written for auditor review",
                 "unrelated text that never reached the screen at all in this session"]
    other = ["a different session altogether, nothing here overlaps the chat at all"]
    assert diff.correspondence(chat, candidate) == 1
    assert diff.correspondence(chat, other) == 0


# ---- scoping: the window excludes and COUNTS ---------------------------------------------------

def test_scoping_excludes_out_of_window_items_and_COUNTS_them(diff):
    """A pane's chat can span several claude session files (a /clear starts a new JSONL in the
    same pane), so the screen side is scoped to the vendor file's own window. The excluded items
    are COUNTED — a scoped diff that silently drops what it excluded is an unscoped diff with
    better marketing."""
    items = [a("before the session", when="2026-08-04 08:00:00 Europe/Athens"),
             a("inside it", when="2026-08-04 09:00:00 Europe/Athens"),
             a("after it", when="2026-08-09 12:00:00 Europe/Athens")]
    since = diff.parse_when("2026-08-04 08:58:00 Europe/Athens")[0]
    until = diff.parse_when("2026-08-09 11:30:00 Europe/Athens")[0]
    inside, outside, undated = diff._scope(items, lambda s: s["when"], since, until)
    assert [t["text"] for t in inside] == ["inside it"]
    assert len(outside) == 2 and undated == 0


def test_an_undatable_row_is_KEPT_and_counted_never_silently_dropped(diff):
    """None is a third answer on purpose: a row whose timestamp cannot be parsed stays in the
    diff AND in the undated count. Silently keeping it hides it; silently dropping it loses a
    turn — counting it is the only honest option."""
    items = [a("no clock on this one", when="not a timestamp")]
    since = diff.parse_when("2026-08-04 08:58:00 Europe/Athens")[0]
    inside, outside, undated = diff._scope(items, lambda s: s["when"], since, None)
    assert len(inside) == 1 and undated == 1 and outside == []


def test_scope_label_reads_BOTH_store_timestamp_shapes(diff):
    """The chat heading is local wall time with a zone name; the tool row's ts is ISO with an
    offset. One predicate reads both, because a scoping rule per store is how rows leak."""
    since = diff.parse_when("2026-08-04 08:58:00 Europe/Athens")[0]
    assert diff.scope_label("2026-08-04 09:00:00 Europe/Athens", since, None) is True
    assert diff.scope_label("2026-08-04T08:58:30+03:00", since, None) is True
    assert diff.scope_label("2026-08-04T05:00:00+00:00", since, None) is False
    assert diff.scope_label("garbage", since, None) is None


# ---- the whole surface -------------------------------------------------------------------------

def test_classify_walks_all_four_axes_and_reports_both_sides_counts(diff):
    """The report's axes are enumerated, and a diff that forgets an axis fails here rather than
    shipping a three-legged CONTROL — the same walk-the-table discipline as the parser tests."""
    vendor = [vt(chain.USER, "text", "a real prompt that is long enough to matter"),
              vt(chain.ASSISTANT, "text", "a real reply that is long enough to matter"),
              vt(chain.TOOL, "tool_use", "Bash\ncommand: true"),
              vt(chain.CODE, "file-history-delta", "x.py", ("x.py",))]
    got = diff.classify(vendor, screen(user=[u("a real prompt that is long enough to matter")],
                                       assistant=[a("a real reply that is long enough to matter")],
                                       tool=[trow("Bash", "Running 1 shell command", "true")],
                                       code=[csec("x.py", "+1")]))
    assert set(got) == {"user", "assistant", "tool", "code"}
    assert got["user"]["identical"]["count"] == 1
    assert got["assistant"]["identical"]["count"] == 1
    assert got["tool"]["both"]["count"] == 1
    assert got["code"]["paths_both"]["count"] == 1
    for axis in ("user", "assistant", "tool", "code"):
        assert got[axis]["vendor"] == 1 and got[axis]["screen"] == 1


def test_screen_axes_maps_the_stores_vocabularies_into_the_four_axes(diff):
    """``read_chat``'s turns_detail, the tool JSONL rows and the code sections all arrive with
    different field names; the mapping is where a role or a path could be silently lost."""
    scr = diff.screen_axes([{"role": "user", "text": "hi", "when": "w", "source": "s"},
                            {"role": "assistant", "text": "hello", "when": "w"},
                            {"role": "assistant", "text": "   ", "when": "w"}],
                           [{"tool": "Read", "target": "t", "status": "p", "ts": "1"}],
                           [{"path": "a.py", "text": "+1", "tool": "edit", "when": "w"}])
    assert [len(scr[k]) for k in ("user", "assistant", "tool", "code")] == [1, 1, 1, 1], (
        "the whitespace-only assistant turn is dropped BY RULE (vendor_turns.conversation does "
        "the same on the other side) — an empty row is not a turn either side can diff")


@pytest.mark.parametrize("vendor,scr", [
    ([], screen()),
    ([vt(chain.USER, "text", "")], screen(user=[u("")])),
    ([vt(chain.ASSISTANT, "text", "")], screen(assistant=[{"text": None}])),
    ([vt(chain.TOOL, "tool_use", "x")], screen(tool=[{"tool": None}])),
    ([vt(chain.CODE, "file-history-delta", "")], screen(code=[{"path": None, "text": None}])),
])
def test_the_diff_never_raises_on_malformed_rows(diff, vendor, scr):
    """Both input sides are being written while they are read. A half-written row is the normal
    case, and the CONTROL that raises on it measures nothing."""
    diff.classify(vendor, scr)
