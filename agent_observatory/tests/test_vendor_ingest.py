"""The layer that makes the vendor modules consumable — and the one that reads the disk.

Four pure modules and ~966 lines had NO production importer for five passes: correct, measured,
defended, inert. This is the I/O and orchestration they were missing, plus the read-only operator
surface `api/chat_history.py` calls. Tests here use tmp trees, never `~/.claude`.
"""
import json
import logging
import os

import pytest

from chat_history import vendor_ingest as vi


def _write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _claude(prompt):
    return {"type": "user", "message": {"content": prompt}}


def test_the_project_directory_transform_replaces_FOUR_characters_not_one():
    """Derived from 243 (cwd, dirname) pairs read out of the files themselves — the records carry
    their own `cwd` — and exact for all 243. `/` alone gets 29 of 243; `/`, `_`, `.` gets 241. The
    two it misses are directories with a SPACE in the name, which is the case a single eyeballed
    example never shows and the reason this is derived rather than guessed."""
    fmt = vi.FORMATS["claude"]
    assert fmt.scoped("/srv/example/agent_observatory_clone/.train-worktrees/2026-08-04_0001") == (
        ".claude/projects/-srv-example-agent-observatory-clone--train-worktrees-2026-08-04-0001"
        "/*.jsonl")
    assert fmt.scoped("/home/user/agent_observatory_v1/snake 2/.train-worktrees/2026-07-11_0005") == (
        ".claude/projects/-home-user-agent-observatory-v1-snake-2--train-worktrees-2026-07-11-0005"
        "/*.jsonl"), "the space case, which `/_.` alone gets wrong"


def test_a_cli_with_no_directory_map_scopes_to_nothing_rather_than_guessing():
    """kimi's sessions are not named after a cwd. Returning None means "no narrowing available",
    which the caller reads as the global set — not as an empty candidate list."""
    assert vi.FORMATS["kimi"].scoped("/srv/example") is None


def test_a_half_written_final_line_is_skipped_not_fatal(tmp_path):
    """These files are appended to by live programs WHILE we read them; this run's own claude
    session grew by 15 records between two reads inside one pass. A truncated last line is the
    normal case."""
    f = tmp_path / "s.jsonl"
    f.write_text(json.dumps(_claude("hi")) + "\n" + '{"type": "user", "mess', encoding="utf-8")
    got = vi.read_records(f)
    assert len(got) == 1 and got[0]["message"]["content"] == "hi"


def test_read_records_on_a_missing_file_returns_empty_rather_than_raising(tmp_path):
    assert vi.read_records(tmp_path / "nope.jsonl") == []


def test_a_file_with_CONTENT_that_yields_ZERO_records_is_not_silent(tmp_path, caplog):
    """A short read is safe; a TOTAL zero from a file with content is a FORMAT error, and until
    this warning the two were the same event to every caller.

    THE SHAPE IS MEASURED, not invented: this reader is line-oriented, and every one of the 64
    `.json` files under `~/.hermes/sessions` is a pretty-printed object, so it returns 0 records
    for 64 of 64 and raises nothing while the same call returns records from a claude JSONL.
    The operator's plan change routes hermes through exactly this path. Wire it up unwarned and
    "this source is empty" and "this reader cannot read this format" are indistinguishable —
    which is `21b01d6`, the qwen iterator that silently read as zero turns, one layer down.

    The zero is still RETURNED. Callers legitimately tolerate a short read and one unreadable
    file must not abort a sweep over thousands; the fix is that it stops being silent.
    """
    pretty = tmp_path / "session_abc.json"
    pretty.write_text(json.dumps({"messages": [{"role": "user", "content": "hi"}]}, indent=2), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=vi.log.name):
        assert vi.read_records(pretty) == []
    assert [r for r in caplog.records if "ZERO records" in r.getMessage()], (
        f"a pretty-printed JSON file read as zero records and said nothing: {caplog.records}")


@pytest.mark.parametrize("name,body", [
    ("normal.jsonl", json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"),
    ("empty.jsonl", ""),
    ("blank.jsonl", "\n\n   \n"),
])
def test_the_zero_record_warning_does_not_fire_on_a_read_that_is_merely_EMPTY(
        tmp_path, caplog, name, body):
    """An empty source is not a format error, and a guard that cries wolf gets waved through.

    The whitespace case is the one worth having: it has bytes but no CONTENT, so keying the
    warning on file size rather than on non-blank lines would flag it.
    """
    f = tmp_path / name
    f.write_text(body, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=vi.log.name):
        vi.read_records(f)
    assert not [r for r in caplog.records if "ZERO records" in r.getMessage()], (
        f"{name} is empty, not unreadable, and must not warn")


def test_the_zero_guard_TRIPPED_ONLY_AT_ZERO_and_the_next_format_did_not_land_there(
        tmp_path, caplog):
    """The guard above fires for hermes — the format it was written from — and stayed quiet for the
    store that needed it most.

    MEASURED, ON THE REAL FILE: `~/.local/share/opencode/opencode.db` is 247 MB of SQLite, and this
    reader returns **42 records from 135,005 content lines**. Forty-two JSON blobs scraped out of
    binary pages, no exception, no warning, and a caller sees a non-empty list and a clean parse of
    a store holding thousands of sessions. A silent PARTIAL read of an unreadable format is the
    same defect as a silent zero and it is harder to notice, because the count is not zero.

    This is `coverage`'s own history one module down — "the first version set `stale` only when the
    pattern matched NOTHING" — so the fix is the same one: make it PROPORTIONAL."""
    junk = tmp_path / "opencode.db"
    junk.write_text("\n".join(["\x00\x01binary page garbage"] * 200
                              + [json.dumps({"type": "step-finish"})]), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=vi.log.name):
        got = vi.read_records(junk)
    assert len(got) == 1, "the fragment is still returned; the contract did not change"
    assert [r for r in caplog.records if "did not parse" in r.getMessage()], (
        "a majority of unparseable lines is not a half-written tail, and said nothing")


def test_the_proportional_guard_cannot_fire_on_a_HALF_WRITTEN_TAIL(tmp_path, caplog):
    """The threshold is measured, not picked. Swept over all 1,405 files of the five declared
    formats plus antigravity's 169: 1,393 have ZERO unparseable content lines and the worst has
    TWO, against 336 parsed. opencode's ratio is 134,963 against 42. "More lines failed than
    parsed" separates them by three orders of magnitude, and these files are appended to WHILE we
    read them — a guard that flagged that would be waved through within a day."""
    live = tmp_path / "live.jsonl"
    live.write_text(json.dumps({"type": "user"}) + "\n" + '{"type": "assis', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=vi.log.name):
        assert len(vi.read_records(live)) == 1
    assert not [r for r in caplog.records if "did not parse" in r.getMessage()]


def test_the_THIRD_zero_is_a_path_that_could_not_be_READ_and_it_had_no_guard_at_all(
        tmp_path, caplog):
    """A directory, a file that is gone, a permission this process does not hold: `read_records`
    returned `[]` with nothing logged, which is the same conflation one step earlier. It still
    returns `[]` — a caller must not have to handle an exception to read a vendor file that may
    legitimately vanish under it — but it now says which fact it is reporting."""
    for target in (tmp_path / "gone.jsonl", tmp_path):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=vi.log.name):
            assert vi.read_records(target) == []
        assert [r for r in caplog.records if "could not be READ" in r.getMessage()], target


def test_coverage_flags_a_pattern_that_has_STOPPED_matching(monkeypatch):
    """The failure this module is most likely to have, and the only one this surface can show. Every
    file-shaped defect on this card came from a sweep that verified its extractor and not its file
    set — grok's `updates.jsonl` picked by size, kimi's missing `context_1..3.jsonl`."""
    import dataclasses
    stale = dataclasses.replace(vi.FORMATS["claude"], pattern="nothing/matches/this/*.jsonl")
    monkeypatch.setitem(vi.FORMATS, "claude", stale)
    got = vi.coverage("claude")
    assert got["files"] == 0 and got["stale"] is True
    assert got["matched_when_written"] > 0, "the tripwire needs a baseline to be a tripwire"


def test_binding_end_to_end_through_the_ingest_layer(tmp_path, monkeypatch):
    """Two sessions in one directory — the case `cwd` cannot resolve and this whole module family
    exists for — separated by their prompts."""
    root = tmp_path / ".claude" / "projects" / "-proj"
    _write(root / "ours.jsonl", [_claude("hi"), _claude("run the corpus protocol")])
    _write(root / "theirs.jsonl", [_claude("hi"), _claude("something else entirely")])
    monkeypatch.setenv("OBSERVATORY_VENDOR_HOME", str(tmp_path))
    out = vi.bind_session("claude", ["hi", "run the corpus protocol"])
    assert out.status == vi.vendor_binding.BOUND
    assert out.session.endswith("ours.jsonl")


def test_the_report_degrades_with_a_STATED_condition_rather_than_a_silent_empty_list(monkeypatch):
    """Matching `report_consumer_state`: an operator surface that cannot answer must say so."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: (_ for _ in ()).throw(OSError("boom")))
    got = vi.report_vendor_state([])
    assert got["ok"] is False and "boom" in got["condition"]


def test_the_report_never_raises_when_one_pane_fails(monkeypatch):
    """One pane must never break the report — the same rule `consume_panes` follows for a tick."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("nope")))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude", "sends": ["hi"]}])
    assert got["ok"] is True
    assert got["panes"][0]["status"] == "error" and "nope" in got["panes"][0]["reason"]


#: Every CLI the suite drives. How many of them have a vendor reader is NOT stated here — it is
#: derived below, because the sentence that used to live at this line went stale the moment qwen's
#: parser landed and nothing would have caught it. It read "FORMATS holds two of them, so six pane
#: kinds have no vendor reader", and it is the number this whole vendor thread is measured by: it
#: had already been quoted back to the operator as "2 of 8" in a progress report and in the plan
#: file. A coverage line that says a CLI is unread when it is read is worse than no line.
SUPPORTED_CLIS = ("claude", "codex", "opencode", "antigravity", "hermes", "grok", "kimi", "qwen")


def test_the_vendor_COVERAGE_is_derived_and_cannot_go_stale_silently():
    """The headline number of the vendor thread, asserted rather than written in prose.

    `SUPPORTED_CLIS` was already used by a test — but only for row reconciliation
    (`len(got["panes"]) == len(SUPPORTED_CLIS)`), and nothing touched `FORMATS` or the uncovered
    set. So the comment above could drift by exactly one CLI per vendor step with the whole suite
    green, which is the guard-you-must-remember-to-update this card has now retired three times in
    the report renderer.

    It fails when a format LANDS, on purpose: vendor step 6 (grok) should update this list in the
    same commit that adds the reader, so the coverage claim and the code move together.

    IT DID EXACTLY THAT. grok landed and this test went red in the same run — 4 of 8 now, and the
    uncovered set lost grok. The guard worked as designed twice over: it caught the coverage claim
    AND its message sent me to sweep everything quoting the old count, which is where the "3 of 8"
    model figure lived in four separate places and took four passes to chase the last time.

    AND A THIRD TIME, for codex: 5 of 8 readers then; AND A FOURTH, for antigravity on
    2026-08-15 — 6 of 8 now, and the two left are the two single-file SQLite stores this thread
    has always called the hard ones — opencode is a 247 MB store and hermes is pretty-printed
    JSON that this reader cannot parse at all (64 of 64 files, and it now says so out loud);
    both are served by their own read-only doors below, outside FORMATS, by design.
    The READER count and the MODEL count are different numbers over the same eight CLIs and must
    not be quoted for each other — see `docs/reference/live_matrix_3b.md`, where the model axis is
    4 of 8 with codex, because kimi has a reader whose declared store carries no model."""
    uncovered = sorted(set(SUPPORTED_CLIS) - set(vi.FORMATS))
    assert uncovered == ["hermes", "opencode"], (
        f"vendor coverage changed: {len(vi.FORMATS)} of {len(SUPPORTED_CLIS)} CLIs have "
        f"a reader, {len(uncovered)} do not ({uncovered}). Update this assertion in the same commit "
        "as the reader, and check anything quoting the old count.")
    assert set(vi.FORMATS) <= set(SUPPORTED_CLIS), (
        "a vendor format exists for a CLI the suite does not drive")


def test_a_pane_whose_cli_has_no_vendor_format_gets_a_ROW_saying_so():
    """I WROTE THE OPPOSITE OF THIS TEST AND CALLED IT CORRECT. The previous version asserted
    `panes == []` under the name "skipped not guessed", as though silence were the virtue — so the
    report for a codex pane was BYTE-IDENTICAL to the report for no panes at all, and a test
    defended it.

    Fourth instance of one shape on this surface: the aggregate going quiet on recovery, the
    errored pane reported and not counted, `no_sends` blaming the ledger, and this. "We cannot read
    this one yet" and "there is nothing here" are different answers, and only one of them is
    true."""
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "hermes", "sends": ["hi"]}])
    assert len(got["panes"]) == 1
    row = got["panes"][0]
    assert row["status"] == "unsupported_cli" and "hermes" in row["condition"]
    assert got["totals"]["unsupported_cli"] == 1


def test_EVERY_supported_cli_yields_exactly_one_row_which_is_the_general_form():
    """The guard for the CLASS, not the fourth instance. Any path that ends without appending is a
    silent omission, and this surface has produced four of them; the check is that rows reconcile
    with panes for EVERY kind the suite drives, not that one more branch was remembered."""
    panes = [{"pane_id": f"p{i}", "agent_kind": cli, "sends": ["hi"]}
             for i, cli in enumerate(SUPPORTED_CLIS)]
    got = vi.report_vendor_state(panes)
    assert len(got["panes"]) == len(SUPPORTED_CLIS), "a pane kind vanished"
    assert got["totals"]["panes"] == len(got["panes"])
    buckets = [k for k in got["totals"] if k != "panes"]
    assert sum(got["totals"][b] for b in buckets) == len(got["panes"])
    assert {r["pane_id"] for r in got["panes"]} == {f"p{i}" for i in range(len(SUPPORTED_CLIS))}
    assert all(r.get("status") for r in got["panes"]), "a row with no status is an omission too"


def test_an_UNKNOWN_binding_status_degrades_instead_of_raising(monkeypatch):
    """The docstring says this function never raises into its caller, and a bare dict lookup on the
    status made that false for anything the map did not name. Unreachable today — `bind` returns
    three — but this module has added two new pane statuses in two commits."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: vi.vendor_binding.Binding("something-new"))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude", "sends": ["hi"]}])
    assert got["totals"]["error"] == 1 and len(got["panes"]) == 1


def test_written_within_returns_a_LIST_so_empty_differs_from_absent(tmp_path):
    """`vendor_binding` reports "you passed no corroboration" and "I applied yours and it vouched
    for nobody" as different states. Returning None here would collapse them."""
    f = tmp_path / "s.jsonl"
    f.write_text("{}", encoding="utf-8")
    assert vi.written_within([f], since=0) == [f]
    assert vi.written_within([f], since=2 ** 40) == []
    assert vi.written_within([tmp_path / "gone.jsonl"], since=0) == []


# ---- the file set, again ------------------------------------------------------------------------

def test_the_baseline_is_measured_with_the_pattern_BESIDE_it():
    """The first version recorded 899 for claude — the count of a RECURSIVE glob — against a flat
    pattern that finds 688. So the tripwire's baseline was 24% above anything the declared pattern
    could ever return, and `stale` reported healthy on the day it shipped, in the module whose
    whole premise is that the FILE SET is where this card keeps going wrong."""
    fmt = vi.FORMATS["claude"]
    assert "**" not in fmt.pattern, "the baseline below is a FLAT count"
    assert fmt.matched_when_written == 688


def test_the_nested_subagent_files_are_excluded_BY_DESIGN_not_by_accident():
    """A recursive glob adds 213 claude files. Every one sits under a `<uuid>/` directory whose
    parent session file is already in the set, and every path contains `/subagents/`: they are
    sub-agents and workflow children spawned INSIDE a session, not panes.

    Recorded as a decision because the obvious "fix" for the 24% shortfall is to add `**`, and that
    would put 213 files of unbindable noise into a candidate set this card has spent six passes
    making honest. Only 3 of them carry the two-plus usable prompts a binder could act on."""
    assert vi.FORMATS["claude"].pattern == ".claude/projects/*/*.jsonl"


def test_files_is_NOT_recursive_so_the_intent_is_not_left_inert(tmp_path, monkeypatch):
    """`recursive=True` was passed to glob while the pattern had no `**` — the intent was in the
    code and did nothing, which reads as coverage that is not there."""
    root = tmp_path / ".claude" / "projects" / "-proj"
    _write(root / "top.jsonl", [_claude("hi")])
    _write(root / "sess" / "subagents" / "agent-1.jsonl", [_claude("hi")])
    monkeypatch.setenv("OBSERVATORY_VENDOR_HOME", str(tmp_path))
    found = vi.FORMATS["claude"].files()
    assert [os.path.basename(f) for f in found] == ["top.jsonl"]


@pytest.fixture()
def kimi_home(tmp_path, monkeypatch):
    """Ten kimi wire files under a fake ~ — the tripwire tests need SOME corpus, and reading the
    real ~/.kimi made them pass only on a machine that happens to have kimi sessions."""
    for i in range(10):
        _write(tmp_path / ".kimi" / "sessions" / "proj" / f"sess{i}" / "wire.jsonl", [{}])
    monkeypatch.setenv("OBSERVATORY_VENDOR_HOME", str(tmp_path))
    return tmp_path


def test_the_tripwire_is_PROPORTIONAL_not_only_zero(monkeypatch, kimi_home):
    """It tripped only when the pattern matched NOTHING. A pattern quietly matching three quarters
    of what it used to is the realistic failure, and it was invisible — a 24% shortfall reported
    stale=False."""
    import dataclasses
    # NON-ZERO ON PURPOSE. A pattern matching NOTHING trips the old zero-only rule too, so a test
    # built that way proves nothing about the proportional part — it passed with the fix reverted.
    shrunk = dataclasses.replace(vi.FORMATS["kimi"], matched_when_written=1000)
    monkeypatch.setitem(vi.FORMATS, "kimi", shrunk)
    got = vi.coverage("kimi")
    assert got["files"] > 0, "the point is a pattern that still matches SOMETHING"
    assert got["files"] < 500 and got["shortfall_pct"] > 50 and got["stale"] is True

    gone = dataclasses.replace(vi.FORMATS["kimi"], pattern="nothing/at/all/*.jsonl")
    monkeypatch.setitem(vi.FORMATS, "kimi", gone)
    assert vi.coverage("kimi")["stale"] is True, "and total collapse still trips it"


def test_a_healthy_pattern_reports_no_shortfall_and_growth_is_not_stale(monkeypatch, kimi_home):
    """Growth is fine; collapse is the signal. A tripwire that fires as the corpus grows is noise."""
    import dataclasses
    grown = dataclasses.replace(vi.FORMATS["kimi"], matched_when_written=1)
    monkeypatch.setitem(vi.FORMATS, "kimi", grown)
    got = vi.coverage("kimi")
    assert got["shortfall_pct"] == 0 and got["stale"] is False


# ---- the report's arithmetic --------------------------------------------------------------------

def test_every_reported_row_is_COUNTED_including_the_errors(monkeypatch):
    """The first version appended an errored row and `continue`d before the totals, so
    `totals["panes"]` disagreed with `len(panes)` and there was no error bucket at all. For a
    surface whose stated design is rows plus totals, the summary said nothing happened while a row
    underneath said something had."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude", "sends": ["hi"]}])
    buckets = ("bound", "ambiguous", "unbindable", "error", "no_sends")
    assert got["totals"]["panes"] == len(got["panes"]) == 1
    assert sum(got["totals"][b] for b in buckets) == len(got["panes"])
    assert got["totals"]["error"] == 1


def test_a_pane_with_NO_SENDS_gets_a_condition_not_a_binding_verdict(monkeypatch):
    """A pane row carries no ledger sends today, and passing [] made the binder answer "the ledger
    sends carry no non-wrapper prompt" — blaming the ledger for what this caller never supplied.
    That would have been the first thing an operator saw the day a live V2 opened the page."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude", "sends": []}])
    row = got["panes"][0]
    assert row["status"] == "no_sends" and "not a statement about the vendor file" in row["condition"]
    assert "reason" not in row, "no binding verdict is offered, because none was reached"
    assert got["totals"]["no_sends"] == 1 and got["totals"]["unbindable"] == 0


# ---- wrong-typed VALUES, not just unknown record types -----------------------------------------

def _wrong_typed_shapes():
    """Every position a vendor could change shape at, against every wrong type.

    The audit named four. Sweeping the general form found THREE MORE it had not — a non-str
    `trackingPath` breaks the join in `_file_history` — which is the argument for sweeping rather
    than fixing the four reported.
    """
    from chat_history import vendor_claude as vc, vendor_codex as vx, vendor_kimi as vk
    bad = ([1], "str", 7, {"k": "v"}, None, [], (), True, 1.5)
    for v in bad:
        # codex, at every position its parser reaches into — payload, the content/summary/output
        # part lists, the arguments JSON string and the apply_patch input. `model_of` too: it walks
        # the same records and is called by the same report.
        yield vx.turns, [{"type": "response_item", "payload": v}]
        yield vx.turns, [{"type": "response_item", "payload": {"type": "message", "content": v}}]
        yield vx.turns, [{"type": "response_item",
                          "payload": {"type": "message", "role": v, "content": [{"text": "x"}]}}]
        yield vx.turns, [{"type": "response_item", "payload": {"type": "reasoning", "summary": v}}]
        yield vx.turns, [{"type": "response_item",
                          "payload": {"type": "function_call", "name": "x", "arguments": v}}]
        yield vx.turns, [{"type": "response_item",
                          "payload": {"type": "custom_tool_call", "name": "apply_patch",
                                      "input": v}}]
        yield vx.turns, [{"type": "response_item",
                          "payload": {"type": "function_call_output", "output": v}}]
        yield vx.turns, [{"type": "compacted", "message": v}]
        yield vx.model_of, [{"type": "turn_context", "payload": v}]
        yield vx.unread, [{"type": "event_msg", "payload": v}]
        yield vk.turns, [{"message": v}]
        for ev in ("ToolCall", "ContentPart", "TurnBegin", "ToolResult", "ToolCallPart"):
            yield vk.turns, [{"message": {"type": ev, "payload": v}}]
        yield vk.turns, [{"message": {"type": "ToolCall", "payload": {"function": v}}}]
        yield vk.turns, [{"message": {"type": "ToolCall",
                                      "payload": {"function": {"arguments": v}}}}]
        yield vk.turns, [{"message": {"type": "TurnBegin", "payload": {"user_input": v}}}]
        yield vk.turns, [{"message": {"type": "ToolResult", "payload": {"return_value": v}}}]
        yield vc.turns, [{"type": "file-history-snapshot", "snapshot": v}]
        yield vc.turns, [{"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": v}}]
        yield vc.turns, [{"type": "file-history-delta", "trackingPath": v}]
        yield vc.turns, [{"type": "user", "message": v}]
        yield vc.turns, [{"type": "assistant", "message": {"content": v}}]
        yield vc.turns, [{"type": "user",
                          "message": {"content": [{"type": "tool_result", "content": v}]}}]
        yield vc.turns, [{"type": "assistant",
                          "message": {"content": [{"type": "tool_use", "input": v}]}}]


def test_no_wrong_typed_VALUE_can_raise_out_of_a_parser():
    """The fail-safe covered unknown RECORD TYPES and not unknown VALUE TYPES. A record type nobody
    has seen became one visible `unknown` turn; a value type nobody has seen raised out of
    `turns()`. Same standing rule, opposite outcomes.

    And the idiom is why it hid: `(x or {}).get(...)` catches FALSY, not wrong-typed — safe for
    None and for an EMPTY list, raising on a non-empty one. The obvious probe uses `[]`, and `[]`
    is falsy, so a first search finds nothing."""
    failures = []
    for fn, records in _wrong_typed_shapes():
        try:
            fn(records)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{type(exc).__name__}: {exc} on {records}")
    assert not failures, "\n".join(failures[:6])


def test_the_probe_that_finds_NOTHING_is_the_empty_list():
    """Named so the next person does not conclude the class is closed after testing with `[]`."""
    from chat_history import vendor_kimi as vk
    from chat_history.vendor_turns import mapping
    assert mapping([]) == {} and mapping([1]) == {}, "both, and only one of them was ever safe"
    vk.turns([{"message": {"type": "ContentPart", "payload": []}}])


def test_one_unparseable_session_costs_ONE_ROW_not_the_whole_report(monkeypatch):
    """`transcript()` was the one call outside any try, so a single odd record in ONE pane's file
    removed every OTHER pane's row. One unreadable thing must cost one visible row.

    THE SEAM MOVED AND THE PROPERTY DID NOT. `report_vendor_state` now calls `session_view`, which
    reads the file once and returns the turns AND the model — a 152 MB rollout should not be read
    twice to answer two questions about it. `transcript()` still exists and still delegates here,
    so this patches the call the report actually makes; the assertions below are unchanged."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: vi.vendor_binding.Binding(
                            vi.vendor_binding.BOUND, session="/tmp/x.jsonl"))
    monkeypatch.setattr(vi, "session_view",
                        lambda *a, **k: (_ for _ in ()).throw(AttributeError("list has no get")))
    got = vi.report_vendor_state([{"pane_id": "a", "agent_kind": "claude", "sends": ["hi"]},
                                  {"pane_id": "b", "agent_kind": "kimi", "sends": ["hi"]}])
    assert got["ok"] is True and len(got["panes"]) == 2, "the other pane still has a row"
    assert all("could not be parsed" in r["condition"] for r in got["panes"])
    assert got["totals"]["bound"] == 2, "still bound; it is the PARSE that failed, not the bind"


# ---- the row CONVENTION, which only a live pane exposed -----------------------------------------

@pytest.mark.parametrize("row, expected", [
    ({"pane_id": "abc", "agent_kind": "hermes"}, "abc"),
    ({"addr": "abc", "agent_kind": "hermes"}, "abc"),
    ({"id": "abc", "agent_kind": "hermes"}, "abc"),
    ({"pane_id": "abc", "addr": "zzz", "agent_kind": "hermes"}, "abc"),
])
def test_a_pane_row_is_identified_in_EVERY_shape_this_box_produces(row, expected):
    """Found by running it against a live ptyd, not by a test — which is the point.

    `report_vendor_state` read `pane_id` only. An enriched pane row (`list_panes_rich`, what the
    ledger consumer's sweep is fed) carries `pane_id` and `addr`; a RAW ptyd session row carries
    `id`. The route was handed the raw list, so EVERY live row came back `pane_id: None` while
    every unit test passed — because the fixtures were written in the convention the code expected
    rather than the one the source produces.

    Three passes of tests could not see it. One live pane did, immediately."""
    got = vi.report_vendor_state([dict(row, sends=["hi"])])
    assert got["panes"][0]["pane_id"] == expected


def test_the_route_takes_the_ENRICHED_pane_list_not_the_raw_session_list():
    """The source, not just the accessor. `list_panes_rich` is where every other pane consumer on
    this box reads from, and taking the raw list is what produced the mismatch above."""
    import ast, inspect, textwrap
    from api import chat_history as api_chat_history
    tree = ast.parse(textwrap.dedent(
        inspect.getsource(api_chat_history._live_panes_for_vendor_state)))
    body = tree.body[0].body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]        # the docstring NAMES the rejected source to explain why
    names = {n.attr for x in body for n in ast.walk(x) if isinstance(n, ast.Attribute)}
    assert "list_panes_rich" in names
    assert "list_sessions_checked" not in names, "checked on the CODE, not on prose that cites it"


# ---- the ledger supplies the binding key --------------------------------------------------------

def test_the_sends_come_from_the_COMMITTED_LEDGER_because_no_pane_row_carries_them(monkeypatch):
    """Every branch this surface could reach was a branch that said it could not answer. A
    `list_panes_rich` row has no `sends`, so the short-circuit fired for every live pane and the
    BOUND path — the entire point of the surface — had never run against one.

    The supplier already existed: ptyd's committed input ledger, which `vendor_binding`'s own
    docstring calls "the one surface on this card that has never failed a check, 32 of 32 across
    the eight corpora". The binder was designed around it; the surface simply did not fetch it."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "ledger_sends",
                        lambda pid: vi.LedgerKey(sends=("hi", "run the protocol"), since=1234.5))
    seen = {}

    def fake_bind(cli, sends, *, since=None, cwd=None, limit=4000):
        seen.update(sends=list(sends), since=since)
        return vi.vendor_binding.Binding(vi.vendor_binding.UNBINDABLE)

    monkeypatch.setattr(vi, "bind_session", fake_bind)
    vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude"}])
    assert seen["sends"] == ["hi", "run the protocol"], "the ledger's text became the binding key"
    assert seen["since"] == 1234.5, (
        "and its session_started_at became `since` — the corroboration argument bind_session "
        "already took and nothing was supplying")


def test_a_caller_that_ALREADY_has_sends_is_not_overridden(monkeypatch):
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "ledger_sends",
                        lambda pid: (_ for _ in ()).throw(AssertionError("must not be called")))
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: vi.vendor_binding.Binding(vi.vendor_binding.UNBINDABLE))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude", "sends": ["typed"]}])
    assert got["totals"]["unbindable"] == 1


def test_PTYD_NOT_ANSWERING_is_a_different_row_from_a_pane_that_has_typed_nothing(monkeypatch):
    """The distinction this surface has now got wrong four times in other places. An absent answer
    and a negative one are not the same, and a row that says "no sends" when ptyd never replied
    blames the pane for the daemon."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "ledger_sends", lambda pid: None)
    unreadable = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude"}])
    assert unreadable["panes"][0]["status"] == "ledger_unreadable"
    assert unreadable["totals"]["ledger_unreadable"] == 1
    assert "not a statement about the pane" in unreadable["panes"][0]["condition"]

    monkeypatch.setattr(vi, "ledger_sends", lambda pid: vi.LedgerKey(sends=(), since=99.0))
    empty = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude"}])
    assert empty["panes"][0]["status"] == "no_sends"
    assert empty["totals"]["ledger_unreadable"] == 0


@pytest.mark.parametrize("reply", [
    None, {}, {"ok": False}, {"ok": True}, {"ok": True, "events": "nope"},
    {"ok": True, "events": [None, 7, {"text": 5}]},
])
def test_ledger_sends_never_raises_on_a_malformed_reply(reply, monkeypatch):
    """It reads another daemon over HTTP; a shape it has not been taught must not take the report
    down — the same rule the parsers were just given for wrong-typed values."""
    import types
    fake = types.SimpleNamespace(input_log=lambda sid: reply)
    monkeypatch.setitem(__import__("sys").modules, "observatory.ptyd_client", fake)
    monkeypatch.setattr("observatory.ptyd_client.input_log", fake.input_log, raising=False)
    got = vi.ledger_sends("p")
    assert got is None or isinstance(got.sends, tuple)


# ---- a ledger with a hole in it -----------------------------------------------------------------

def _log(events, **kw):
    base = {"ok": True, "gap": 0, "first_seq": 1, "session_started_at": 5.0,
            "events": [{"seq": i + 1, "text": t} for i, t in enumerate(events)]}
    base.update(kw)
    return base


def _stub_ptyd(monkeypatch, reply):
    import sys, types
    module = types.ModuleType("observatory.ptyd_client")
    module.input_log = lambda sid: reply
    monkeypatch.setitem(sys.modules, "observatory.ptyd_client", module)
    import observatory
    monkeypatch.setattr(observatory, "ptyd_client", module, raising=False)


def test_a_ledger_that_LOST_ITS_HEAD_is_not_a_verdict_about_the_vendor_files(monkeypatch):
    """ptyd reports `gap` and `first_seq` for exactly this, and says why: "a short answer and a
    complete one look identical: a reader that cannot tell them apart silently drops turns the
    operator really sent." `ledger_consumer` honours it in 45 places; this module mentioned it
    ZERO times.

    It is not cosmetic, because the binder matches a PREFIX FROM THE FIRST PROMPT. A key whose head
    retention discarded cannot match anything, so a ledger that lost two events returned UNBINDABLE
    — "no candidate's prompts match the ledger" — while the true session file sat there present,
    correct and unchanged. A statement about the key, read as a verdict about the files."""
    _stub_ptyd(monkeypatch, _log(["third"], gap=2, first_seq=3))
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: pytest.fail("must not bind on a truncated key"))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude"}])
    row = got["panes"][0]
    assert row["status"] == "ledger_incomplete" and row["gap"] == 2 and row["first_seq"] == 3
    assert "not a statement about the vendor files" in row["condition"]
    assert got["totals"]["ledger_incomplete"] == 1 and got["totals"]["unbindable"] == 0


@pytest.mark.parametrize("reply, complete", [
    (_log(["a", "b"]), True),
    (_log(["b"], gap=1), False),
    (_log(["b"], first_seq=2), False),
    (_log(["b"], gap=0, first_seq=1), True),
])
def test_BOTH_signals_are_read_because_either_alone_can_miss_it(monkeypatch, reply, complete):
    """`gap` counts what retention discarded after the reader's cursor; `first_seq > 1` on a
    from-the-top read says the ledger no longer starts at the beginning even when gap was not
    carried. Reading one and not the other leaves a hole open."""
    _stub_ptyd(monkeypatch, reply)
    assert vi.ledger_sends("p").complete is complete


def test_the_gap_demonstration_end_to_end(monkeypatch):
    """The audit's own construction: the whole ledger binds, the gapped one must not report a
    verdict about the files."""
    from chat_history import vendor_binding as vb
    true_sends = ["first real task", "second real task", "third"]
    cands = {"the-true-session": true_sends, "someone-else": ["unrelated opening"]}
    assert vb.bind(cands, true_sends).status == vb.BOUND
    assert vb.bind(cands, true_sends[2:]).status == vb.UNBINDABLE, "the raw binder still says this"

    _stub_ptyd(monkeypatch, _log(true_sends[2:], gap=2, first_seq=3))
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "claude"}])
    assert got["panes"][0]["status"] == "ledger_incomplete", (
        "the surface must not pass a truncated key to the binder and repeat its answer")


def test_machine_assisted_lines_are_COUNTED_and_KEPT_which_is_a_decision(monkeypatch):
    """`input_ledger` marks an event `mixed` when a machine helped compose it, so "no durable
    writer can quote it as something a person said". This is not a durable writer quoting anybody:
    the key's job is to match what CROSSED INTO THE PTY against what the vendor recorded receiving,
    and a mixed line crossed and was recorded like any other — dropping it would delete a prompt
    the vendor has and break the prefix.

    So they are kept, and counted, and the count is reported for a consumer that DOES quote. The
    audit could not demonstrate harm either way; this records the reading rather than leaving the
    contract unread."""
    reply = _log(["typed by a person", "composed with help"])
    reply["events"][1]["mixed"] = True
    _stub_ptyd(monkeypatch, reply)
    key = vi.ledger_sends("p")
    assert key.sends == ("typed by a person", "composed with help"), "kept — the vendor has both"
    assert key.machine_assisted == 1, "and counted, so a quoting consumer can decide for itself"


# --- the records door, asserted for EVERY format ------------------------------------------------

_MIXED_RECORDS = [
    {"type": "user", "message": {"role": "user", "parts": [{"text": "hi"}],
                                 "content": [{"type": "text", "text": "hi"}]}},
    {"type": "assistant", "message": {"role": "model", "parts": [{"text": "yo"}],
                                      "content": [{"type": "text", "text": "yo"}]}},
    {"type": "TurnBegin", "message": {"type": "TurnBegin",
                                      "payload": {"user_input": [{"text": "hi"}]}}},
]


@pytest.mark.parametrize("cli", sorted(vi.FORMATS))
def test_every_parser_reads_an_ITERATOR_the_same_as_a_list(cli):
    """A caller streaming a large JSONL rather than holding it must get the same turns.

    qwen's parser did not: `turns(recs)` gave 64 and `turns(iter(recs))` gave 0 — SILENTLY, with no
    exception and every census reconciling to zero, so a session that was never read reported a
    clean empty parse. It survived SIX commits, two of which edited that file.

    THE REASON IT SURVIVED IS WHY THIS TEST IS PARAMETRISED OVER `FORMATS`. kimi's parser had the
    identical defect fixed at pass 106 — and the assertion written then named kimi, so qwen was
    free to reintroduce it and grok would have been free to do it again at step 6. This is the same
    generalisation the report renderer needed three times and the coverage count needed once:
    assert the CONTRACT over every member, not the member that happened to break."""
    fmt = vi.FORMATS[cli]
    from_list = fmt.turns(list(_MIXED_RECORDS))
    from_iter = fmt.turns(iter(_MIXED_RECORDS))
    assert from_iter == from_list, (
        f"{cli}: an iterator yielded {len(from_iter)} turns where a list yielded "
        f"{len(from_list)} — a streamed read is silently empty")


def test_the_records_DOOR_refuses_every_iterable_that_is_not_a_record_stream():
    """Asserted at the DOOR, because `turns()` cannot see this one.

    A dict allowed through yields its KEYS — strings — and `mapping()` already turns a string
    record into `{}`, so every parser returns `[]` whether the door refuses the dict or not. I
    wrote the parser-level assertion first and probed it: allowing dicts back through left all 56
    tests green. A test that cannot distinguish the fix from the defect is not a test of the fix,
    and the semantics of this door are the door's, not the parsers'.

    The parser-level check below still earns its place for str/bytes, where claude and kimi really
    would have walked characters."""
    from chat_history.vendor_turns import records
    one = {"type": "user", "message": {"role": "user", "parts": [{"text": "hi"}]}}
    assert records(one) == [], f"a dict yields its KEYS, not records: {records(one)}"

    class _Mappingish(dict):
        pass
    assert records(_Mappingish(one)) == [], "any mapping, not only the exact dict type"

    assert records([one, one]) == [one, one], "a real list still passes"
    assert records(iter([one, one])) == [one, one], "and so does an iterator"


@pytest.mark.parametrize("cli", sorted(vi.FORMATS))
@pytest.mark.parametrize("wrong", [
    "not a record stream",
    b"not a record stream",
    {"type": "user", "message": {"role": "user", "parts": [{"text": "hi"}]}},
], ids=["str", "bytes", "one_record_not_a_list"])
def test_no_parser_iterates_an_ITERABLE_BUT_WRONG_type_as_records(cli, wrong):
    """Every type that is iterable and is NOT a record stream, refused the same way.

    A bare str is an iterable of one-character strings, so iterating one does not raise — it
    silently means something else, the confusion that produced a confident wrong bind in
    `vendor_binding`. A DICT is the same hazard: iterating one yields its KEYS. The first version
    of this door refused two of the three and let the dict through, and handed ONE record where a
    list belongs, claude and kimi raised AttributeError while qwen returned a clean EMPTY PARSE —
    the failure this door exists to eliminate, one type across.

    Parametrised over both axes on purpose: this defect has now recurred twice by being fixed for
    the member that broke rather than for the contract."""
    assert vi.FORMATS[cli].turns(wrong) == []
