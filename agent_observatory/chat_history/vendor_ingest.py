"""Reading the vendor files — the I/O the pure modules deliberately do not do.

``vendor_binding`` decides WHICH file, ``vendor_claude`` and ``vendor_kimi`` decide WHAT IS IN IT,
and both refuse to touch a disk so they can be tested. This is the layer that was missing, and its
absence was the finding: four modules and ~966 lines that nothing outside their own tests imported.
Correct, measured, defended — and inert. This makes them consumable, and
``api/chat_history.py`` consumes them.

READ-ONLY, AND THAT IS A DESIGN CONSTRAINT NOT A PHASE. Nothing here writes, appends, deletes or
ticks. The vendor files belong to other programs and several are being written WHILE we read them —
this run's own claude session grew by 15 records between two reads inside one pass. So every read
tolerates a half-written final line, and no caller can be harmed by a parse that comes back short.

WHERE THE FILES ARE, PER CLI, AND WHY THAT IS THE RISKY PART. Every file-shaped defect on this card
came from a sweep that verified its EXTRACTOR against a sample and never verified its FILE SET:

  * grok's largest session file is ``updates.jsonl`` — JSON-RPC hook events, zero prompts. Picking
    by size picked the wrong one of six file kinds.
  * kimi keeps ``context_1.jsonl``…``context_3.jsonl`` beside ``context.jsonl``; a glob for the
    bare name missed the compaction continuations, which is exactly where the compaction prompt is.
  * a claude-shaped getter returns nothing from qwen, whose text is at ``message.parts[].text``.

So the patterns are declared per CLI, with the counts they matched when they were written, and
``coverage()`` reports what each one finds NOW. A pattern that silently stops matching is the
failure this module is most likely to have, and it is the one thing an operator can see here.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

#: See VendorFormat.scoped — verified 243/243 against the files' own recorded cwd.
_PROJECT_DIR_CHARS = re.compile(r"[/_. ]")

from . import vendor_antigravity, vendor_binding, vendor_claude, vendor_codex, vendor_grok
from . import vendor_kimi, vendor_qwen
from .vendor_turns import census, conversation


def _claude_prompts(records):
    for record in records:
        if record.get("type") != "user":
            continue
        body = (record.get("message") or {}).get("content")
        if isinstance(body, str):
            yield body
        elif isinstance(body, list):
            for block in body:
                if isinstance(block, dict) and block.get("type") == "text" \
                        and isinstance(block.get("text"), str):
                    yield block["text"]


def _grok_prompts(records):
    """grok's user prompts, for the binder.

    Keyed on the RECORD type, same rule as qwen below. grok's content is a LIST of parts and only
    the ``text`` shape carries typed input — the other measured shape is ``{type, url}``, an
    attachment reference, and joining it in would put a URL in the binder's key.

    SYNTHETIC RECORDS ARE YIELDED, DELIBERATELY, which is the opposite of what `vendor_grok.turns`
    does with them. The two consumers want different things: a TURN must never attribute a
    `system_reminder` to the operator, while the BINDER's job is matching a session's prompt
    stream against what was sent, and `vendor_binding` already measured this exact corpus — 869
    prompts, 858 openers, of which 339 are system-reminders it recognises as ours and drops with
    its own vocabulary. Filtering here would silently change the input its recorded numbers were
    taken against.
    """
    for record in records:
        if not isinstance(record, dict) or record.get("type") != "user":
            continue
        for part in (record.get("content") or []):
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                yield part["text"]


def _qwen_prompts(records):
    """qwen's user prompts, for the binder.

    Keyed on the RECORD type rather than on ``message.role``: 487 records carry role ``user`` while
    only 220 are user records, because every ``tool_result`` rides inside a user-roled message.
    Binding on the role would hand the binder 267 tool outputs as though the operator had typed
    them.
    """
    for record in records:
        if record.get("type") != "user":
            continue
        for part in ((record.get("message") or {}).get("parts") or []):
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                yield part["text"]


def _codex_prompts(records):
    """codex's user prompts, for the binder — from the WIRE stream, not the TUI event stream.

    THE OBVIOUS STREAM IS THE WRONG ONE, and it fails in the direction §0 warns about. codex writes
    the same conversation twice: `response_item/message` (the API wire items) and `event_msg`
    (the TUI's own events). `event_msg/user_message` looks cleaner — it carries none of the 889
    synthetic openers the wire stream does — and it reports ZERO for codex 0.147.0, the newest
    version on this box, which no longer emits it. The newest codex session driven by this
    conveyor (the auditor pane of run 2026-08-12_0003) has 11 wire user messages and 0 event ones.
    An extractor on the event stream would have gone silently blind on exactly the live sessions a
    binder is asked about. `response_item/message` is present in 481 of 481 rollouts across all 33
    cli_versions in the corpus.

    Keyed on the RECORD SHAPE, not on the role alone: `developer` (1,018 prompts) is injected
    scaffolding and `assistant` is the reply, so both are excluded here. The 889 injections codex
    writes into the `user` role — `<environment_context>`, `# AGENTS.md instructions`,
    `<turn_aborted>` and three smaller ones — ARE yielded, deliberately and for grok's reason:
    `vendor_binding.BOILERPLATE["codex"]` is where they are measured and dropped, and filtering
    here would silently change the input those numbers were taken against.

    ONE MESSAGE IS ONE PROMPT, AND THE PARTS ARE JOINED — not one prompt per part, which is what
    this function did first and what every other CLI's extractor here does. codex splits a single
    submit across `input_text` parts: 583 messages carry more than one, up to 27, and the commonest
    split puts `<image>` and `</image>` in parts of their OWN. Yielded per part, that is two
    "prompts" the operator never sent, inserted into a sequence the binder matches positionally
    against the ledger — 6,962 parts against 5,880 real submits, so a prefix comparison drifts out
    of step at the first multi-part message. Joined, the count is the ledger's unit.
    """
    for record in records:
        if record.get("type") != "response_item":
            continue
        payload = record.get("payload") or {}
        if payload.get("type") != "message" or payload.get("role") != "user":
            continue
        # `input_text` ONLY. 452 parts are `input_image` and carry a base64 data URI in
        # `image_url` — a key with no `text`, so this is a shape check and not a filter.
        text = "\n".join(part["text"] for part in (payload.get("content") or [])
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
        if text:
            yield text


def _kimi_prompts(records):
    for record in records:
        message = record.get("message") or {}
        if message.get("type") != "TurnBegin":
            continue
        for block in (message.get("payload") or {}).get("user_input") or []:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                yield block["text"]


def _antigravity_prompts(records):
    """antigravity's user prompts, for the binder — the USER_INPUT row's envelope STRIPPED.

    Keyed on the row type (the type alone decides here — antigravity's `type` is the event, not
    a transport role; 505/505 USER_INPUT rows are `source: USER_EXPLICIT`, the operator). The
    `<USER_REQUEST>`/`<ADDITIONAL_METADATA>` envelope is this format's one wrapper, and the
    strip is `vendor_antigravity.user_request_text`'s measured, quoting-safe door — re-deriving
    it here would be the format-knowledge duplication this family already paid for twice.
    """
    for record in records:
        if not isinstance(record, dict) or record.get("type") != "USER_INPUT":
            continue
        yield vendor_antigravity.user_request_text(record.get("content"))


def vendor_home() -> str:
    """The directory every ``VendorFormat.pattern`` is relative to: the user's home.

    ``OBSERVATORY_VENDOR_HOME`` overrides it, and the suite points that at an empty folder
    (tests/conftest.py): a test must never read the operator's real transcripts. Through
    ``coverage`` it did, on every report: 2,152 files and 730k JSON lines, ~21 s a call, and
    growing with every session the operator ran."""
    return os.environ.get("OBSERVATORY_VENDOR_HOME") or os.path.expanduser("~")


@dataclass(frozen=True)
class VendorFormat:
    """One CLI's on-disk shape. The per-CLI seam, which is where this card's bugs lived."""
    cli: str
    pattern: str          #: glob under $HOME, relative
    matched_when_written: int
    prompts: object       #: records -> user prompt strings, for the binding key
    turns: object         #: records -> [Turn]
    #: This CLI's project-directory pattern with a literal ``{slug}``, or None when it has no such
    #: map. A CAPABILITY, not a name — see ``scoped``.
    project_pattern: str = None
    #: ``records -> model name or None``, or None when this CLI's declared store records no model.
    #: A CAPABILITY like ``project_pattern``, and for the same reason: the alternative is a caller
    #: branching on a CLI NAME, which is the shape that made the binder search 143 qwen candidates.
    #: Four of the five formats have one; kimi's is None because its declared store carries no
    #: model in any record of any of its 26 files — re-derive with
    #: ``scripts/vendor_model_axis_survey.py`` rather than trusting this sentence.
    model: object = None

    def files(self, limit: int = 4000, cwd=None) -> list:
        """Session files for this CLI. NOT recursive, and that is a decision — see ``pattern``."""
        pattern = self.pattern if cwd is None else self.scoped(cwd)
        if pattern is None:
            return []
        found = sorted(glob.glob(os.path.join(vendor_home(), pattern)))
        return found[:limit]

    def scoped(self, cwd):
        """The pattern narrowed to ONE project directory, or ``None`` if this CLI has no such map.

        `cwd` CANNOT BIND — 112 of 245 claude project directories hold more than one session, and
        this worktree is one of them. But it can NARROW, and narrowing is the unit the binder is
        actually called in: collisions measured per-directory are 58% -> 8% for claude where the
        global pool reads 79% -> 11%. It is also the difference between a 6.0s operator report and
        a 0.1s one, which is what makes this surface answerable on demand at all.
        """
        # NARROW WHERE A VALIDATED cwd MAP EXISTS — a capability, not a CLI name. This opened with
        # `if self.cli != "claude": return None`, which was correct while claude was the only CLI
        # with a project-directory map and became wrong the moment qwen landed: qwen has CLAUDE'S
        # EXACT layout, so the binder searched 143 candidates where 33 of its 38 directories hold
        # exactly one session. That is not only speed — the binder REFUSES on ambiguity, so a wider
        # pool means more AMBIGUOUS verdicts and fewer sessions on the vendor path at all.
        #
        # The guard read as safe because it IS right for kimi, whose sessions carry no project
        # directory. Naming the one CLI that had the capability and the one that did not happened
        # to agree with reality until a third arrived.
        #
        # DERIVED, NOT GUESSED, FOR EACH. Claude names the directory after the cwd with `/`, `_`,
        # `.` and SPACE each replaced by `-`: exact for all 243 (cwd, dirname) pairs read out of
        # the files themselves. qwen uses the SAME transform — verified the same way, from qwen's
        # own `cwd` records: exact for all 38 of its distinct pairs.
        if not self.project_pattern:
            return None
        slug = _PROJECT_DIR_CHARS.sub("-", str(cwd or ""))
        return self.project_pattern.format(slug=slug) if slug else None


#: The declared file sets. ``matched_when_written`` is a tripwire, and it MUST be measured with the
#: pattern beside it. The first version recorded 899 for claude — the count of a RECURSIVE glob —
#: against a flat pattern that finds 688, so the baseline was 24% above anything the declared
#: pattern could ever return and ``stale`` reported healthy on the day it shipped.
#:
#: THE FLAT PATTERN IS CORRECT AND THE EXCLUSION IS DELIBERATE. A pty session's transcript is
#: ``projects/<dir>/<uuid>.jsonl``; the 213 files a recursive glob adds all sit UNDER a
#: ``<uuid>/`` directory whose parent session file is already in the set, and every one of their
#: paths contains ``/subagents/``. They are sub-agents and workflow children spawned INSIDE a
#: session — not panes, never bindable to one, and putting them in the candidate set would add 213
#: files of another kind of noise to a decision this card has spent six passes making honest.
#: Verified: 213 of 213 nested under a UUID directory, 213 of 213 with the parent present.
#: Sized before deciding: only 3 of them carry the two-plus usable prompts a binder could act on.
FORMATS = {
    "claude": VendorFormat("claude", ".claude/projects/*/*.jsonl", 688,
                           _claude_prompts, vendor_claude.turns,
                           project_pattern=".claude/projects/{slug}/*.jsonl",
                           model=vendor_claude.model_of),
    "kimi": VendorFormat("kimi", ".kimi/sessions/*/*/wire.jsonl", 26,
                         _kimi_prompts, vendor_kimi.turns),   # model=None: measured, see above
    # THE PATTERN EXCLUDES ~/.qwen/usage/*.jsonl DELIBERATELY. Those are token-usage records, not
    # conversations, and the newest .jsonl anywhere under ~/.qwen is one of them — a pattern
    # written from "the most recent file" would have bound the binder to billing data. 143 files
    # matched when this was written.
    "qwen": VendorFormat("qwen", ".qwen/projects/*/chats/*.jsonl", 143,
                         _qwen_prompts, vendor_qwen.turns,
                         project_pattern=".qwen/projects/{slug}/chats/*.jsonl",
                         model=vendor_qwen.model_of),
    # STEP 6. The directory name is the session's CWD — 100 of 100 checkable sessions, zero
    # mismatches (`VENDOR_GROK_PRECONDITIONS.md` precondition 2), which is why grok gets a
    # `project_pattern` at all. The measured failure modes are already in `vendor_binding`'s
    # vocabulary: same-cwd sessions with overlapping lifetimes come back AMBIGUOUS, wrapper-only
    # sessions UNBINDABLE. 120 files when measured, across all of which the shapes were taken.
    "grok": VendorFormat("grok", ".grok/sessions/*/*/chat_history.jsonl", 120,
                         _grok_prompts, vendor_grok.turns, model=vendor_grok.model_of),
    # THE CODEX STEP. Swept, not sampled: 484 `.jsonl` files exist under `~/.codex`, and this
    # pattern matches the 481 that are sessions. The three it excludes are the point of writing it
    # this way, and one of them is the worst candidate file on this box:
    #
    #   ~/.codex/history.jsonl        1.8 MB, 2,635 records of `{session_id, ts, text}` — EVERY
    #                                 prompt the operator has ever typed, across every session,
    #                                 in one file. qwen's excluded `usage/*.jsonl` is billing data
    #                                 that could only ever bind to nothing; this is PROMPT-SHAPED,
    #                                 so a pattern that swept it in would offer the binder one
    #                                 candidate whose prompt list is a superset of every session's.
    #                                 That is not a missed bind, it is a confident wrong one.
    #   ~/.codex/session_index.jsonl  16 KB of `{id, thread_name, updated_at}` — titles, no prompts.
    #   ~/.codex/.tmp/plugins/…/observed-usage/responses.jsonl   a plugin-eval FIXTURE, 667 bytes.
    #
    # NO `project_pattern`, and not by omission: codex partitions by DATE
    # (`sessions/<yyyy>/<mm>/<dd>/`), so there is no directory to narrow to. The cwd IS recorded —
    # `session_meta.cwd` and on all 23,747 `turn_context` records — but reading it means opening
    # every file, which is the work the narrowing was for. codex is kimi's case, not claude's.
    #
    # AND THAT COSTS, MEASURED RATHER THAN GUESSED: `coverage("codex")` reads 1.3 GB and takes
    # 13.2s against claude's 10.4s, so the un-narrowed half of `report_vendor_state` roughly
    # doubles. Recorded and NOT optimised on this card: an early-out inside `read_records` would
    # change a reader every other consumer shares, which is a bigger blast radius than the number
    # justifies. `bind_session` for a codex pane pays the same 13s, where claude's cwd narrowing
    # pays 0.1s — that asymmetry is the argument for a codex cwd index, and it belongs to whoever
    # takes it, not here.
    "codex": VendorFormat("codex", ".codex/sessions/*/*/*/rollout-*.jsonl", 481,
                          _codex_prompts, vendor_codex.turns, model=vendor_codex.model_of),
    # ANTIGRAVITY, the 2026-08-15 card. One directory per conversation under `brain/`, the FULL
    # transcript under its `.system_generated/logs/` — the sibling `transcript.jsonl` (compact)
    # and `logs/chunks/` exist and are deliberately not matched: this card reads transcript_full
    # only. 174 files matched when written (the reader's census is `vendor_antigravity`'s
    # docstring). NO `project_pattern`: the brain dir names a conversationId, not a cwd (the
    # workspace path appears only inside tool rows' args), and no per-row session field exists —
    # binding is the provider adapter's fd evidence (the pane's held `presence/<id>.lock`), not
    # this surface's narrowing. `model=None`, measured: zero model-shaped keys at any depth.
    "antigravity": VendorFormat(
        "antigravity",
        ".gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl", 174,
        _antigravity_prompts, vendor_antigravity.turns),
}


def read_records(path, limit: int = 200_000) -> list:
    """Parse one JSONL file, skipping lines that do not parse.

    A half-written final line is the NORMAL case here, not the exceptional one: these files are
    appended to by live programs. Skipping is safe because every consumer of this list treats a
    short read as a short read — nothing infers "the session ended" from a missing record.

    A SHORT READ IS SAFE; A TOTAL ZERO FROM A FILE WITH CONTENT IS NOT, and until now they were
    the same event to every caller. This reader is LINE-oriented, so a pretty-printed JSON object
    yields no parseable line at all: measured, it returns 0 records for 64 of 64 files under
    ``~/.hermes/sessions`` and raises nothing, while the same call returns records from a claude
    JSONL. Wire a new vendor through here and "this source is empty" and "this reader cannot read
    this format" are indistinguishable — which is `21b01d6`, the qwen iterator that silently read
    as zero turns, one layer down. The zero is still returned (callers legitimately tolerate a
    short read) but it is no longer SILENT.

    THAT GUARD TRIPPED ONLY AT ZERO, AND ZERO IS NOT WHERE THE NEXT FORMAT LANDED. Probed against
    every store in the census, it fires for hermes — the format it was written from — and stays
    quiet for the one that needed it most: `~/.local/share/opencode/opencode.db`, a 247 MB SQLite
    file, yields **42 records from 135,005 content lines**. Forty-two JSON blobs scraped out of
    binary pages, no exception, no warning, and a caller sees a non-empty list and a clean parse of
    a store holding thousands of sessions. A silent PARTIAL read of an unreadable format is the
    same defect as a silent zero, and it is the harder one to notice because the count is not zero.
    This is `coverage`'s own history — "the first version set `stale` only when the pattern matched
    NOTHING" — repeated one module down, so the fix is the same: make it PROPORTIONAL.

    THE THRESHOLD IS MEASURED, NOT PICKED. Swept over all 1,405 files of the five declared formats
    plus antigravity's 169: 1,393 have ZERO unparseable content lines and the worst has TWO — a
    half-written tail, against 336 parsed. opencode's ratio is 134,963 skipped against 42 parsed.
    So "more lines failed than parsed" separates them by three orders of magnitude and cannot trip
    on a live file being appended to while we read it.

    AND THE THIRD ZERO, which had no guard at all: an OSError — a path that is a directory, a file
    that is gone, a permission this process does not hold — returned `[]` with nothing logged,
    which is the same conflation one step earlier. Reported by name, still returning `[]`, because
    a caller must not have to handle an exception to read a vendor file that may legitimately
    vanish under it.
    """
    out = []
    had_content = False
    skipped = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if len(out) >= limit:
                    break
                line = line.strip()
                if line:
                    had_content = True
                if not line:
                    continue
                if not line.startswith("{"):
                    skipped += 1
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    skipped += 1
    except OSError as exc:
        log.warning(
            "vendor read_records: %s could not be READ at all (%s). This returns zero records, "
            "which is what an empty session also returns — the two are different facts and only "
            "this line separates them.", path, exc)
        return []
    if had_content and not out:
        log.warning(
            "vendor read_records: %s has content but yielded ZERO records. This reader is "
            "line-oriented JSONL; a pretty-printed JSON object or a non-JSON container parses "
            "as no lines. An unreadable format and an empty source must not look alike.", path)
    elif skipped > len(out):
        log.warning(
            "vendor read_records: %s yielded %d records but %d of its content lines did not "
            "parse. A half-written final line is normal and is ONE line; a majority that does not "
            "parse means this is not the JSONL this reader thinks it is, and the records it did "
            "return are fragments rather than a session.", path, len(out), skipped)
    return out


# --------------------------------------------------------------------- opencode's SQLite store

#: The declared on-disk shape — one DB holds ALL sessions, which is exactly why there is no
#: FORMATS entry: FORMATS models one-file-is-one-session, and a per-file candidate built over
#: this store would be the whole 247 MB history — codex's `history.jsonl` prompt-superset trap
#: in a worse form. opencode's binding surface is per-SESSION, below.
_OPENCODE_DB_PATTERN = ".local/share/opencode/opencode.db"



def _ro_uri(db_path) -> str:
    """The read-only SQLite URI for ``db_path``. ``Path.as_uri`` percent-escapes ``?``/``#``/
    ``%``/spaces and writes Windows paths as ``file:///C:/…`` — a raw ``file:{path}`` is wrong
    for both. A Windows UNC path (``\\\\host\\share\\db``) comes out as ``file://host/…``,
    whose authority SQLite refuses; it takes the ``file:////host/share/db`` form instead."""
    uri = Path(os.path.abspath(os.path.expanduser(str(db_path)))).as_uri()
    if not uri.startswith("file:///"):
        uri = "file:////" + uri[len("file://"):]
    return uri + "?mode=ro"

def _opencode_connect(db_path):
    """A READ-ONLY connection to opencode's WAL store, or ``None``.

    `mode=ro` + `query_only`: the pattern the research measured safe (a `serve` and a TUI ran
    against the same DB with no corruption), and this lane never holds a write lock. Probed on
    this box 2026-08-15: opens cleanly both while opencode is running and after a clean close.
    `busy_timeout` rides out a checkpoint rather than erroring into a caller. ``None`` means the
    store could not be opened AT ALL — which reads to every caller as "no records yet", the same
    fact an unreadable JSONL reports; the bind-timeout clock owns condemning it.
    """
    import sqlite3
    try:
        con = sqlite3.connect(
            _ro_uri(db_path), uri=True)
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA busy_timeout=3000")
        return con
    except Exception:  # noqa: BLE001 — an unreadable store must not raise into a census/binder
        log.warning("opencode store %s could not be opened READ-ONLY", db_path, exc_info=True)
        return None


def read_opencode_session(db_path, session_id=None):
    """``(records, diagnostic)`` — opencode's message rows for one session, parts nested.

    One record per `message` row::

        {"id", "session_id", "time_created", "time_updated", "data": <parsed>,
         "parts": [{"id", "time_created", "time_updated", "data": <parsed>}, …]}

    ordered by ``(time_created, id)`` — the ids are monotone with time_created across the whole
    store (7,216/7,216 messages, 29,821/29,821 parts measured), so the order is the stream's.

    STRICT, and that is the DB's own property, not a choice: SQLite commits whole transactions
    (opencode writes one complete message+parts at a time), so there is no half-written row to
    tolerate — a row whose `data` does not parse is a COMPLETE record this build cannot read,
    which is the exact fact `_read_transcript`'s malformed-line door reports for JSONL. The
    diagnostic names it (``malformed_row:message:<id>``); the caller decides — the per-tick
    writer path fails closed on it, a binding candidate reads as keyless. A store that cannot be
    OPENED is a different fact: ``([], "")`` — "no records yet", never a corruption verdict.
    """
    con = _opencode_connect(db_path)
    if con is None:
        return [], ""
    try:
        where = "WHERE session_id = ?" if session_id else ""
        args = (session_id,) if session_id else ()
        msg_rows = con.execute(
            f"SELECT id, session_id, time_created, time_updated, data FROM message {where} "
            f"ORDER BY time_created, id", args).fetchall()
        part_rows = con.execute(
            f"SELECT id, message_id, time_created, time_updated, data FROM part {where} "
            f"ORDER BY time_created, id", args).fetchall()
    except Exception:  # noqa: BLE001 — a failed QUERY is 'no records yet', same as open failure
        log.warning("opencode store %s query failed", db_path, exc_info=True)
        return [], ""
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    parts_of = {}
    for pid, mid, pcreated, pupdated, pdata in part_rows:
        try:
            parsed = json.loads(pdata)
        except (TypeError, ValueError):
            return [], f"malformed_row:part:{pid}"
        if not isinstance(parsed, dict):
            return [], f"malformed_row:part:{pid}"
        parts_of.setdefault(mid, []).append(
            {"id": pid, "time_created": pcreated, "time_updated": pupdated, "data": parsed})
    records = []
    for mid, sid, mcreated, mupdated, mdata in msg_rows:
        try:
            parsed = json.loads(mdata)
        except (TypeError, ValueError):
            return [], f"malformed_row:message:{mid}"
        if not isinstance(parsed, dict):
            return [], f"malformed_row:message:{mid}"
        records.append({"id": mid, "session_id": sid, "time_created": mcreated,
                        "time_updated": mupdated, "data": parsed,
                        "parts": parts_of.get(mid, [])})
    return records, ""


def opencode_session_candidates(db_path, *, cwd=None, since_ms=None):
    """``({session_id: [user prompt texts]}, [in-scope unreadable session ids])`` — the
    binder's candidate set, from the DB, plus the uncertainty the narrowing could not read.

    NARROWED, NEVER GUESSED: ``parent_id IS NULL`` always (the explore/general sessions are
    SUBAGENT sessions — 7 measured, spawned inside a parent session; claude's `subagents/` rule,
    one table over), ``directory == cwd`` when given (the session row's OWN recorded cwd —
    claude's `scoped()` rule: cwd cannot BIND, it can NARROW), and ``time_created >= since_ms``
    when given (a fresh pane's session is necessarily created inside the pane's lifetime — the
    honest mtime-window narrowing, one column over). An unreadable store reads as an empty
    pair: the binder refuses empty candidate sets honestly, and the window is re-tried next
    tick.

    A session INSIDE the narrowing whose committed rows fail to parse is NEVER dropped into
    silence: its id comes back in the second list. SQLite commits whole transactions, so a
    malformed row is a COMPLETE record this build cannot read — and it might be the pane's own
    session. Dropping it would manufacture uniqueness for a readable same-prompt competitor
    (the audit's false-BOUND trap): the caller must treat every id in that list as binding
    uncertainty — wait, or fall back visibly — never bind past it.
    """
    con = _opencode_connect(db_path)
    if con is None:
        return {}, []
    try:
        clauses, args = ["parent_id IS NULL"], []
        if cwd:
            clauses.append("directory = ?")
            args.append(str(cwd))
        if isinstance(since_ms, (int, float)):
            clauses.append("time_created >= ?")
            args.append(int(since_ms))
        rows = con.execute(
            f"SELECT id FROM session WHERE {' AND '.join(clauses)} ORDER BY time_created",
            args).fetchall()
    except Exception:  # noqa: BLE001
        log.warning("opencode session enumeration failed for %s", db_path, exc_info=True)
        rows = []
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    found = {}
    unreadable = []
    for (sid,) in rows:
        records, diagnostic = read_opencode_session(db_path, sid)
        if diagnostic:
            # In-scope and unreadable: not a candidate, NOT nothing — binding uncertainty the
            # caller must carry (see the docstring).
            unreadable.append(sid)
            continue
        prompts = []
        for rec in records:
            if str(rec["data"].get("role") or "") != "user":
                continue
            texts = [str(p["data"].get("text")) for p in rec["parts"]
                     if str(p["data"].get("type") or "") == "text"
                     and not p["data"].get("synthetic")
                     and isinstance(p["data"].get("text"), str) and p["data"].get("text")]
            # ONE MESSAGE IS ONE PROMPT — codex's joined rule: the binder matches the ledger's
            # unit, not the part's.
            if texts:
                prompts.append("\n".join(texts))
        if prompts:
            found[sid] = prompts
    return found, unreadable


def opencode_session_row(db_path, session_id):
    """The bound session's own `session` row: ``{id, directory, time_created, parent_id, agent,
    model}`` or ``None`` — the bind-time corroboration (the row exists, names this cwd, and is no
    subagent), read on the same read-only door as everything else."""
    con = _opencode_connect(db_path)
    if con is None:
        return None
    try:
        row = con.execute(
            "SELECT id, directory, time_created, parent_id, agent, model FROM session "
            "WHERE id = ?", (str(session_id),)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    if not row:
        return None
    return {"id": row[0], "directory": row[1], "time_created": row[2],
            "parent_id": row[3], "agent": row[4], "model": row[5]}


# ----------------------------------------------------------------------- hermes' SQLite store

#: The declared on-disk shape — one DB holds ALL sessions, exactly opencode's reason for having
#: no FORMATS entry: a per-file candidate built over this store would be the whole 130 MB history.
#: hermes' binding surface is per-SESSION, below (the card: `cwd` + `started_at` make binding
#: tractable without prompts).
_HERMES_DB_PATTERN = ".hermes/state.db"

#: hermes' own content envelope (`SessionDB._encode_content`): multimodal list/dict content is
#: stored as this sentinel + JSON. Zero occurrences in the live store (12,870 rows measured) —
#: handled because the shape is DECLARED, not because it was seen.
_CONTENT_JSON_PREFIX = "\x00json:"


def _hermes_connect(db_path):
    """A READ-ONLY connection to hermes' WAL store, or ``None`` — opencode's door, verbatim:
    `mode=ro` + `query_only`, never a write lock, `busy_timeout` rides out a checkpoint. ``None``
    means the store could not be opened AT ALL, which reads to every caller as "no records yet";
    the bind-timeout clock owns condemning it."""
    import sqlite3
    try:
        con = sqlite3.connect(
            _ro_uri(db_path), uri=True)
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA busy_timeout=3000")
        return con
    except Exception:  # noqa: BLE001 — an unreadable store must not raise into a census/binder
        log.warning("hermes store %s could not be opened READ-ONLY", db_path, exc_info=True)
        return None


def _hermes_content(raw, row_id):
    """``(text, diagnostic)`` — the message's content through hermes' own decode door.

    Plain strings pass through (12,870/12,870 measured). The `\x00json:` sentinel marks a
    structured payload: a decoded LIST keeps only its typed `text` parts joined (an attachment
    part is not the operator's words — codex's `input_text` rule, zero measured); a decoded
    string is used as-is; anything else — a dict, a scalar, an unparseable body — is a COMPLETE
    record this build cannot read, reported by name (the strict door, one column over).
    """
    if not (isinstance(raw, str) and raw.startswith(_CONTENT_JSON_PREFIX)):
        return raw, ""
    try:
        decoded = json.loads(raw[len(_CONTENT_JSON_PREFIX):])
    except (TypeError, ValueError):
        return None, f"malformed_row:message:{row_id}"
    if isinstance(decoded, str):
        return decoded, ""
    if isinstance(decoded, list):
        texts = [part["text"] for part in decoded
                 if isinstance(part, dict) and part.get("type") == "text"
                 and isinstance(part.get("text"), str)]
        return "\n".join(texts), ""
    return None, f"malformed_row:message:{row_id}"


#: hermes' own word for "this session ended because the context was compressed" — written by
#: `agent/conversation_compression.py` (`end_session(old, "compression")`) immediately before it
#: creates the CONTINUATION session that carries the same conversation on. Measured over the live
#: store 2026-08-16: 6 of 123 sessions, every one with exactly ONE same-source child.
_HERMES_COMPRESSION_END = "compression"

#: A runaway bound on the chain walk, not a working size: the deepest live chain is 3
#: (20260614 -> 20260615_1347 -> 20260615_1645 -> 20260615_1949). A cycle cannot happen through
#: hermes' own writes (the child is minted after the parent ends), and the walk is de-duplicated
#: anyway — this stops a hand-edited store from spinning a reader. REACHING IT IS FAIL-CLOSED,
#: not a quiet truncation (audit 2026-08-16, rework #1 finding 3): a chain deeper than this is a
#: shape this build has never measured, and returning its first 65 sessions as if they were the
#: whole conversation would drop every reply past the cap with no visible reason — the exact
#: silence this card exists to end. `compression_chain_too_deep` stops the lane and names it.
_HERMES_CHAIN_MAX = 64


def hermes_session_chain(db_path, session_id):
    """``(chain, diagnostic)`` — the bound session plus every COMPRESSION CONTINUATION of it,
    oldest first, and "" when the chain is unambiguous.

    THE FACT THIS EXISTS FOR (measured live 2026-08-16, and reproduced on a scratch pane):
    hermes does NOT keep one session id for the life of a pane. When the context fills — or the
    operator types `/compress` — `agent/conversation_compression.py` ends the session with
    `end_reason='compression'` and MINTS A NEW ONE carrying `parent_session_id=<the old id>`, in
    the SAME process, and the conversation simply continues there. The child's `cwd` is NULL (its
    `create_session` passes none), so the binder can never find it on its own, and a lane reading
    only the bound session goes quiet forever at the boundary while the CLI keeps answering on
    screen. Over the live store that is 1,415 assistant rows / 557,811 characters across 6
    boundaries; on the scratch pane it was every reply after 15:15.

    THE LINK IS HERMES' OWN, NOT A GUESS — and it is narrowed twice, because `parent_session_id`
    is also how a SUBAGENT session names its spawner (`tools/delegate_tool.py`) and how
    background review names its parent:
      * the PARENT must have ended with `end_reason='compression'` (a live session, or one closed
        by `cli_close`, has no continuation by definition — 14 measured), and
      * the child's `source` must equal the parent's (the 4 live subagent children carry
        `source='subagent'` under parents whose `end_reason` is NULL; both guards agree, and
        either one alone would have been enough).
    MORE THAN ONE surviving child is UNBINDABLE, not newest-wins: ``compression_chain_ambiguous``
    is returned and the caller fails closed. ZERO children is NOT an error — hermes creates the
    child ~1.5 ms after ending the parent (measured), so a read landing in that window simply
    sees the chain end there and the next tick picks it up. A chain still continuing at
    ``_HERMES_CHAIN_MAX`` is ``compression_chain_too_deep`` — fail-closed and named, never a
    silent truncation of the conversation's tail.
    """
    if not session_id:
        return [], ""                       # no bound session: the writer's own refusal door
    con = _hermes_connect(db_path)
    if con is None:
        return [str(session_id)], ""
    chain, seen, cur = [str(session_id)], {str(session_id)}, str(session_id)
    try:
        for _ in range(_HERMES_CHAIN_MAX):
            row = con.execute("SELECT source, end_reason FROM sessions WHERE id = ?",
                              (cur,)).fetchone()
            if not row or (row[1] or "") != _HERMES_COMPRESSION_END:
                break
            kids = [r[0] for r in con.execute(
                "SELECT id FROM sessions WHERE parent_session_id = ? AND source IS ?"
                " ORDER BY started_at, id", (cur, row[0]))]
            kids = [k for k in kids if k not in seen]
            if len(kids) > 1:
                return chain, f"compression_chain_ambiguous:{cur[:16]}:{len(kids)}"
            if not kids:
                break
            cur = str(kids[0])
            chain.append(cur)
            seen.add(cur)
        else:
            # The cap ran out with the chain STILL continuing — the walk never reached a session
            # that ends the conversation. Returning the prefix would serve a truncated
            # conversation as a whole one; the caller stops the lane and says so instead.
            return chain, f"compression_chain_too_deep:{cur[:16]}:{len(chain)}"
    except Exception:  # noqa: BLE001 — an unreadable store reads as "just the bound session"
        log.warning("hermes compression-chain walk failed for %s", db_path, exc_info=True)
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    return chain, ""


def hermes_continuation_pending(db_path, session_id) -> bool:
    """True when THIS session ended by COMPRESSION and no same-source continuation is indexed —
    i.e. the pane's conversation moved somewhere no reader can follow.

    hermes' own compression split is two writes (`end_session`, then `create_session`) and its
    except-branch logs "Session DB compression split failed — new session will NOT be indexed":
    when that fires, the pane keeps talking into a session that exists nowhere. Distinguishing
    that from the ~1.5 ms window between the two writes is not possible from the store, so it is
    reported as a self-retiring VISIBLE note, never a health stop — the opencode card's rule
    about half-written state, one store over.
    """
    con = _hermes_connect(db_path)
    if con is None:
        return False
    try:
        row = con.execute("SELECT source, end_reason FROM sessions WHERE id = ?",
                          (str(session_id),)).fetchone()
        if not row or (row[1] or "") != _HERMES_COMPRESSION_END:
            return False
        kids = con.execute("SELECT COUNT(*) FROM sessions WHERE parent_session_id = ?"
                           " AND source IS ?", (str(session_id), row[0])).fetchone()
        return not (kids and kids[0])
    except Exception:  # noqa: BLE001
        return False
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass


def read_hermes_session(db_path, session_id=None, session_ids=None):
    """``(records, diagnostic)`` — hermes' message rows for one session, ordered by `id`.

    One record per `messages` row, columns carried flat (see `vendor_hermes`' docstring for the
    shape), ACTIVE AND INACTIVE rows both: the seal gate can only tell a rewind (`active=0`) from
    a deletion if it can see the flag, and the conversation surfaces filter `active=1`
    themselves. Ordered by ``id`` — the AUTOINCREMENT primary key is the stream's order (the
    card's "natural cursor"), and it is a STORE-WIDE sequence, so it stays the stream order
    across a compression continuation too.

    ``session_ids`` reads a whole COMPRESSION CHAIN (`hermes_session_chain`) as ONE stream, with
    the first id the bound root: every row from a LATER session is stamped
    ``continuation_root=<the bound id>`` so the health gate can tell "the reader followed hermes'
    own parent link" from "the reader read somebody else's session". Rows are never merged or
    de-duplicated here — what hermes wrote is what the caller sees.

    STRICT, opencode's door one store over: SQLite commits whole transactions (hermes writes one
    complete row per INSERT — the only UPDATEs in the entire source flip `active`), so there is
    no half-written row to tolerate, and a row whose JSON columns do not parse is a COMPLETE
    record this build cannot read: ``malformed_row:message:<id>``. A store that cannot be OPENED
    is a different fact: ``([], "")`` — "no records yet", never a corruption verdict.
    """
    ids = [str(s) for s in (session_ids or []) if s]
    root = ids[0] if ids else (str(session_id) if session_id else "")
    con = _hermes_connect(db_path)
    if con is None:
        return [], ""
    try:
        if ids:
            where = f"WHERE session_id IN ({','.join('?' * len(ids))})"
            args = tuple(ids)
        else:
            where = "WHERE session_id = ?" if session_id else ""
            args = (session_id,) if session_id else ()
        rows = con.execute(
            "SELECT id, session_id, role, content, tool_call_id, tool_calls, tool_name,"
            " timestamp, finish_reason, reasoning, reasoning_content, reasoning_details,"
            " codex_reasoning_items, codex_message_items, observed, active"
            f" FROM messages {where} ORDER BY id", args).fetchall()
    except Exception:  # noqa: BLE001 — a failed QUERY is 'no records yet', same as open failure
        log.warning("hermes store %s query failed", db_path, exc_info=True)
        return [], ""
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    records = []
    for (mid, sid, role, content, tool_call_id, tool_calls, tool_name, stamp, finish,
         reasoning, reasoning_content, reasoning_details, codex_r, codex_m,
         observed, active) in rows:
        text, diagnostic = _hermes_content(content, mid)
        if diagnostic:
            return [], diagnostic
        record = {"id": mid, "session_id": sid, "role": role, "content": text,
                  "tool_call_id": tool_call_id, "tool_name": tool_name, "timestamp": stamp,
                  "finish_reason": finish, "reasoning": reasoning,
                  "reasoning_content": reasoning_content, "observed": observed,
                  "active": active}
        if root and str(sid) != root:
            # THE READER'S OWN STATEMENT, for the health gate one module over: this row is not
            # the bound session's, and it is here because hermes' `parent_session_id` says it
            # continues it. A reader defect that read a foreign session would carry no such
            # marker and still be fail-closed as `session_id_mismatch`.
            record["continuation_root"] = root
        for column, raw in (("tool_calls", tool_calls),
                            ("reasoning_details", reasoning_details),
                            ("codex_reasoning_items", codex_r),
                            ("codex_message_items", codex_m)):
            if raw is None:
                record[column] = None
                continue
            try:
                record[column] = json.loads(raw)
            except (TypeError, ValueError):
                return [], f"malformed_row:message:{mid}"
        records.append(record)
    return records, ""


def hermes_session_candidates(db_path, *, cwd=None, since_s=None):
    """The binder's candidate set, from the DB — SESSION ROWS, never prompts (the card: hermes'
    `cwd` + `started_at` make binding tractable WITHOUT prompts).

    NARROWED, NEVER GUESSED: ``parent_session_id IS NULL`` always (subagent and
    compression-continuation sessions carry the parent link — 10 measured; claude's `subagents/`
    rule, one table over — and a compression continuation is reached from its BOUND ROOT by
    `hermes_session_chain`, never bound on its own: it records no cwd to narrow on),
    ``source = 'cli'`` always — or, on Hermes 1.0 (which runs every chat in its gateway),
    ``source = 'local' AND created_source = 'cli'`` (HERMES_CLI_SQL_V1) — (the TUI's own word — gateway/platform
    sessions record no launch cwd, and a tui_gateway session CAN have a cwd stamped beside a
    non-cli source; the word is what separates them), ``cwd == <pane cwd>`` when given (the
    session row's OWN recorded launch directory — `run_agent._launch_cwd_for_session`, claude's
    `scoped()` rule: cwd cannot BIND, it can NARROW), and ``started_at >= since_s`` when given
    (the session row is created on the pane's FIRST TURN — `_ensure_db_session` — necessarily
    inside the pane's lifetime; the honest window, one column over). An unreadable store reads
    as an empty list: the binder treats no-candidates as wait/UNBINDABLE honestly, and the window
    is re-tried next tick.
    """
    con = _hermes_connect(db_path)
    if con is None:
        return []
    try:
        v1 = _hermes_has_created_source(con)
        clauses, args = ["parent_session_id IS NULL", HERMES_CLI_SQL_V1 if v1 else "source = 'cli'"], []
        if cwd:
            clauses.append("cwd = ?")
            args.append(str(cwd))
        if isinstance(since_s, (int, float)):
            clauses.append("started_at >= ?")
            args.append(float(since_s))
        rows = con.execute(
            "SELECT id, cwd, started_at, source, parent_session_id, model, "
            f"{'created_source' if v1 else 'NULL'} FROM sessions "
            f"WHERE {' AND '.join(clauses)} ORDER BY started_at, id", args).fetchall()
    except Exception:  # noqa: BLE001
        log.warning("hermes session enumeration failed for %s", db_path, exc_info=True)
        rows = []
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    return [{"id": r[0], "cwd": r[1], "started_at": r[2], "source": r[3],
             "parent_session_id": r[4], "model": r[5], "created_source": r[6]} for r in rows]


# Hermes 1.0 (2026-12) runs every chat inside its gateway and stores a pane's REPL session as
# ``source='local'`` with ``created_source='cli'`` (gateway/session_policy.py SURFACES / STORED_AS_LOCAL);
# 0.x stored ``source='cli'`` and has no ``created_source`` column. Both mean "a cli pane's session".
HERMES_CLI_SQL_V1 = "(source = 'cli' OR (source = 'local' AND created_source = 'cli'))"


def _hermes_has_created_source(con) -> bool:
    try:
        return any(r[1] == "created_source" for r in con.execute("PRAGMA table_info(sessions)"))
    except Exception:  # noqa: BLE001
        return False


def hermes_row_is_cli(row: dict) -> bool:
    """A sessions row (as returned here) that a cli pane created, on Hermes 0.x or 1.0."""
    src = row.get("source")
    return src == "cli" or (src == "local" and row.get("created_source") == "cli")


def hermes_session_row(db_path, session_id):
    """The bound session's own `sessions` row: ``{id, source, cwd, started_at,
    parent_session_id, model, end_reason, rewind_count}`` or ``None`` — the bind-time
    corroboration (the row exists, is a cli session, and is no child), read on the same
    read-only door as everything else."""
    con = _hermes_connect(db_path)
    if con is None:
        return None
    try:
        created = "created_source" if _hermes_has_created_source(con) else "NULL"
        row = con.execute(
            "SELECT id, source, cwd, started_at, parent_session_id, model, end_reason,"
            f" rewind_count, {created} FROM sessions WHERE id = ?", (str(session_id),)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    if not row:
        return None
    return {"id": row[0], "source": row[1], "cwd": row[2], "started_at": row[3],
            "parent_session_id": row[4], "model": row[5], "end_reason": row[6],
            "rewind_count": row[7], "created_source": row[8]}


def candidates(cli: str, *, limit: int = 4000, cwd=None) -> dict:
    """``{session path: its user prompts}`` for one CLI — the binder's candidate set."""
    fmt = FORMATS[cli]
    found = {}
    for path in fmt.files(limit=limit, cwd=cwd):
        prompts = list(fmt.prompts(read_records(path)))
        if prompts:
            found[path] = prompts
    return found


def written_within(paths, *, since: float) -> list:
    """Paths whose file was modified at or after ``since`` — the binder's ``corroborated``.

    This is the one out-of-band fact ``vendor_binding`` asks for and cannot get itself: prompts
    cannot tell a live session that is BEHIND the ledger from a week-old stub that opened the same
    way. An mtime can. Supplying it is what turns an AMBIGUOUS prefix match into a bind, and
    supplying an EMPTY list is meaningfully different from supplying none — the binder reports
    those as different states, so this returns a list and never None.
    """
    fresh = []
    for path in paths:
        try:
            if os.path.getmtime(path) >= since:
                fresh.append(path)
        except OSError:
            continue
    return fresh


@dataclass(frozen=True)
class LedgerKey:
    """What the committed input ledger can offer as a binding key, and how complete it is.

    ``complete`` is the field that matters. ptyd reports ``gap`` and ``first_seq`` for exactly this
    reason and says so in its own docstring: "a short answer and a complete one look identical: a
    reader that cannot tell them apart silently drops turns the operator really sent."
    ``ledger_consumer`` honours that in 45 places and persists gap records; this module read
    ``events`` and mentioned gap zero times.

    It is not a cosmetic omission, because the binder matches a PREFIX FROM THE FIRST PROMPT. A key
    whose head retention discarded cannot match anything — so a ledger that lost two events returns
    UNBINDABLE "no candidate's prompts match the ledger" while the true session file sits there,
    present and correct and unchanged. That reads as a verdict about the vendor files when it is a
    statement about the key.
    """
    sends: tuple = ()
    since: object = None
    complete: bool = True
    gap: int = 0
    first_seq: int = 0
    machine_assisted: int = 0
    #: Epoch seconds of the FIRST committed send this key carries, or ``None`` when the ledger is
    #: empty or ptyd's rows carry no stamp. Read-only, additive (2026-08-16, the antigravity
    #: reply-loss card): a lane whose binding evidence cannot exist before the pane's first prompt
    #: needs to measure its bind window from THAT moment, not from the spawn — and the committed
    #: ledger is the one surface that knows when a prompt really crossed into the pty. Meaningful
    #: ONLY TOGETHER WITH ``complete``, like every other field here: on a ledger with a retention
    #: hole this is the first SURVIVING send, which is LATER than the first committed one, so a
    #: window measured from it runs LONGER than the truth and a ledger that keeps rolling could
    #: extend it without end. A consumer that cannot tolerate that must read an incomplete key as
    #: unmeasurable (`provider_adapters.antigravity_bind_age` does — audit rework #1).
    first_at: object = None


def ledger_sends(pane_id):
    """``LedgerKey`` from ptyd's committed input ledger, or ``None`` when ptyd did not answer.

    THE BINDER WAS DESIGNED AROUND THIS LEDGER. ``vendor_binding``'s docstring calls it "the one
    surface on this card that has never failed a check, 32 of 32 across the eight corpora", and its
    ``session_started_at`` is precisely the ``since`` that ``bind_session`` takes for corroboration.

    ``None`` means PTYD COULD NOT ANSWER, which is not a pane that has typed nothing, which is not
    a ledger with a hole in it. Three different facts, three different rows.

    MACHINE-ASSISTED LINES ARE COUNTED AND KEPT, deliberately. ``input_ledger`` marks an event
    ``mixed`` when a machine helped compose it, so that "no durable writer can quote it as
    something a person said" — and this is not a durable writer quoting anybody. The key's job is
    to match what CROSSED INTO THE PTY against what the vendor recorded receiving, and a mixed line
    crossed and was recorded like any other; dropping it would delete a prompt the vendor has and
    break the prefix. So they are counted rather than filtered, and the count is reported so a
    consumer that DOES quote can make its own decision.
    """
    try:
        from observatory import ptyd_client
    except Exception:  # noqa: BLE001 — importable without the observatory package, for tests
        return None
    try:
        log = ptyd_client.input_log(str(pane_id))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(log, dict) or not log.get("ok", True):
        return None
    events = log.get("events")
    if not isinstance(events, list):
        return None
    rows = [e for e in events if isinstance(e, dict) and isinstance(e.get("text"), str)]
    gap = log.get("gap") or 0
    first_seq = log.get("first_seq") or 0
    # BOTH SIGNALS, because either alone can miss it: `gap` counts what retention discarded after
    # the reader's cursor, and `first_seq > 1` on a from-the-top read says the ledger no longer
    # starts at the beginning even when gap was not carried.
    complete = not (isinstance(gap, int) and gap > 0) and not (
        isinstance(first_seq, int) and first_seq > 1)
    return LedgerKey(
        sends=tuple(e["text"] for e in rows),
        since=log.get("session_started_at"),
        complete=complete,
        gap=gap if isinstance(gap, int) else 0,
        first_seq=first_seq if isinstance(first_seq, int) else 0,
        machine_assisted=sum(1 for e in rows if e.get("mixed")),
        # ptyd stamps every committed event with `at` (epoch float — measured on this box's
        # ledger). A row without one leaves the field None rather than inventing a moment.
        first_at=next((e["at"] for e in rows
                       if isinstance(e.get("at"), (int, float))
                       and not isinstance(e.get("at"), bool)), None),
    )


def bind_session(cli: str, sends, *, since=None, limit: int = 4000, cwd=None):
    """Which vendor file belongs to the pane that sent ``sends``. Never raises.

    ``cwd`` narrows the candidate set to one project directory before the prompts decide. That is
    not cwd binding — the directory still holds several sessions, which is the whole reason this
    module exists — it is cwd doing the one job it can do honestly.
    """
    found = candidates(cli, limit=limit, cwd=cwd)
    corroborated = None if since is None else written_within(list(found), since=since)
    return vendor_binding.bind(found, list(sends or []), cli=cli, corroborated=corroborated)


def transcript(cli: str, path) -> list:
    """The owned turns of one vendor session file."""
    return session_view(cli, path)["turns"]


def session_view(cli: str, path) -> dict:
    """One vendor session file read ONCE: its turns and the model it names.

    ONE READ, because the file can be 152 MB — the largest codex rollout on this box — and the
    operator report wants both facts about the same session. `transcript()` keeps its signature and
    delegates here, so nothing outside this module has to know the seam moved.
    """
    fmt = FORMATS[cli]
    records = read_records(path)
    return {"turns": fmt.turns(records),
            "model": fmt.model(records) if fmt.model else None}


def coverage(cli: str, *, limit: int = 4000) -> dict:
    """What this CLI's declared file set finds RIGHT NOW, beside what it found when written.

    ``shortfall_pct`` is the number that matters and it did not exist in the first version, which
    set ``stale`` only when the pattern matched NOTHING. A pattern quietly matching three quarters
    of what it used to is the realistic failure and was invisible. ``keyed`` is how many of those
    yield a binding key at all — roughly 8% of claude sessions are pure boilerplate and 187 files
    are metadata sidecars with no prompts whatsoever.
    """
    fmt = FORMATS[cli]
    files = fmt.files(limit=limit)
    keyed = 0
    for path in files:
        if vendor_binding.usable_prompts(list(fmt.prompts(read_records(path))), cli):
            keyed += 1
    baseline = fmt.matched_when_written
    shortfall = 0 if not baseline else max(0, round(100 * (baseline - len(files)) / baseline))
    return {"cli": cli, "pattern": fmt.pattern, "files": len(files),
            "matched_when_written": baseline, "keyed": keyed,
            "shortfall_pct": shortfall,
            # DERIVED, so the matrix's `model` count stops being a sentence somebody must remember
            # to update. It has been written down as 2, 3 and 4 of 8 at different times and was
            # stale within a commit or two every time; this is the same fix `SUPPORTED_CLIS` gave
            # the reader count. `scripts/vendor_model_axis_survey.py` re-derives the whole table.
            "model_recordable": bool(fmt.model),
            # PROPORTIONAL, because the first version tripped only at ZERO and a 24% shortfall is
            # exactly the shape it could not notice — in the module whose premise is that the FILE
            # SET is where this card keeps going wrong. Growth is fine; collapse is the signal.
            "stale": bool(baseline) and len(files) < baseline // 2}


def report_vendor_state(panes=None) -> dict:
    """READ-ONLY operator surface: can each live agent pane be bound to a vendor file, and what is
    in it? Never ticks, never writes, and never raises into its caller.

    Mirrors ``ledger_consumer.report_consumer_state``: rows plus totals plus a stated ``condition``
    when it cannot answer, rather than a silent empty list.
    """
    generated_at = time.time()
    out = {"ok": True, "condition": "", "generated_at": generated_at,
           "formats": [], "panes": [],
           # `error` and `no_sends` are buckets, not omissions. The first version appended an
           # errored row and `continue`d BEFORE the totals, so `totals["panes"]` disagreed with
           # `len(panes)` and the summary — the half an operator reads first — said nothing
           # happened while a row sat underneath saying something had.
           "totals": {"panes": 0, "bound": 0, "ambiguous": 0, "unbindable": 0,
                      "error": 0, "no_sends": 0, "unsupported_cli": 0,
                      "ledger_unreadable": 0, "ledger_incomplete": 0}}
    try:
        for cli in sorted(FORMATS):
            out["formats"].append(coverage(cli))
    except Exception as exc:  # noqa: BLE001 — an operator report is never a failure path
        out["ok"] = False
        out["condition"] = f"coverage failed: {exc}"
        return out
    for row in panes or []:
        cli = str((row or {}).get("agent_kind") or "").strip().lower()
        # `pane_id` or `addr`, the convention `ledger_consumer` already uses — plus `id`, because
        # a RAW ptyd session row keys on that and handing this function one is an easy mistake to
        # make. It was mine: every live row reported `pane_id: None` while every fixture passed.
        pane_id = ((row or {}).get("pane_id") or (row or {}).get("addr")
                   or (row or {}).get("id") or None)
        since = (row or {}).get("session_started_at")
        out["totals"]["panes"] += 1
        # EVERY PANE GETS A ROW. This is the fourth time this surface has silently omitted
        # something an operator was looking for — the aggregate going quiet on recovery, the
        # errored pane reported and not counted, `no_sends` blaming the ledger, and this. A pane
        # whose CLI has no FORMATS entry used to `continue` before anything was appended, so the
        # report was BYTE-IDENTICAL to having no panes at all.
        #
        # It is live, not hypothetical: FORMATS holds fewer CLIs than the suite drives, so some
        # pane kinds are invisible — which ones changes with every vendor step, so the set is
        # deliberately NOT written here (it went stale within commits each time it was). The
        # derived count lives in `test_the_vendor_COVERAGE_is_derived_and_cannot_go_stale_silently`,
        # which fails when a format lands; that failure is the reminder to check anything quoting
        # the old count. "We cannot read this one yet" and "there is nothing here" are different
        # answers.
        if cli not in FORMATS:
            out["panes"].append({"pane_id": pane_id, "cli": cli, "status": "unsupported_cli",
                                 "condition": f"no vendor format is implemented for {cli!r} yet; "
                                              f"known: {sorted(FORMATS)}"})
            out["totals"]["unsupported_cli"] += 1
            continue
        # THE ROW DOES NOT CARRY SENDS — no pane list on this box does — so fetch the committed
        # ledger. A caller that already has them can still pass them and skip the call.
        sends = (row or {}).get("sends")
        if sends is None:
            fetched = ledger_sends(pane_id)
            if fetched is None:
                out["panes"].append({"pane_id": pane_id, "cli": cli, "status": "ledger_unreadable",
                                     "condition": "ptyd did not answer for this pane, so the "
                                                  "binding key could not be read — this is not a "
                                                  "statement about the pane or the vendor file"})
                out["totals"]["ledger_unreadable"] += 1
                continue
            if not fetched.complete:
                # A KEY MISSING ITS HEAD CANNOT MATCH, because the binder matches a prefix from
                # the first prompt. Binding on it produces UNBINDABLE — a verdict about the vendor
                # files — when the truth is that the question could not be asked.
                out["panes"].append({
                    "pane_id": pane_id, "cli": cli, "status": "ledger_incomplete",
                    "gap": fetched.gap, "first_seq": fetched.first_seq,
                    "condition": f"the input ledger is missing its head (gap={fetched.gap}, "
                                 f"first_seq={fetched.first_seq}), so the binding key starts "
                                 f"mid-session and cannot match a prefix — this is not a "
                                 f"statement about the vendor files"})
                out["totals"]["ledger_incomplete"] += 1
                continue
            sends = list(fetched.sends)
            since = since or fetched.since
        # NO SENDS IS THE CALLER'S GAP, NOT A BINDING VERDICT. A pane row carries no ledger sends
        # today, and passing [] makes the binder answer "the ledger sends carry no non-wrapper
        # prompt" — which blames the ledger for something this caller never supplied, and would be
        # the first thing an operator saw the day a live V2 opened this page.
        if not vendor_binding.usable_prompts(list(sends), cli):
            out["panes"].append({"pane_id": pane_id, "cli": cli, "status": "no_sends",
                                 "condition": "no ledger sends were supplied for this pane, so "
                                              "there is nothing to bind on — this is not a "
                                              "statement about the vendor file"})
            out["totals"]["no_sends"] += 1
            continue
        try:
            binding = bind_session(cli, sends, since=since, cwd=(row or {}).get("cwd"))
        except Exception as exc:  # noqa: BLE001 — one pane must never break the report
            out["panes"].append({"pane_id": pane_id, "cli": cli,
                                 "status": "error", "reason": str(exc)})
            out["totals"]["error"] += 1
            continue
        entry = {"pane_id": pane_id, "cli": cli,
                 "status": binding.status, "session": binding.session,
                 "candidates": len(binding.candidates), "reason": binding.reason,
                 "corroboration": binding.corroboration}
        if binding.status == vendor_binding.BOUND and binding.session:
            # SECOND DEFENCE, and independent of the first. The parsers no longer raise on a
            # wrong-typed value, but `transcript` was the one call in this function outside any
            # try — so a single odd record in ONE pane's file removed every OTHER pane's row from
            # the report. That inverts this family's rule rather than bending it: the whole point
            # of the unenumerated fail-safe is that one unreadable thing costs one visible row.
            try:
                view = session_view(cli, binding.session)
                turns = view["turns"]
                entry["census"] = census(turns)
                entry["conversation_turns"] = len(conversation(turns))
                # THE `model` AXIS, REACHING THE PRODUCT. The contract asks for the pane's model and
                # `live_matrix_3b` has carried it as a known gap through four different counts. The
                # value is here for four of the five formats, and it was DORMANT: `vendor_qwen`
                # grew a `model_of` that nothing outside its own test ever called, which is this
                # module family's recorded "correct, measured, defended — and inert" failure.
                #
                # `None` when this CLI records none (kimi) and when the bound file names none, and
                # those are the same row deliberately: this is a per-PANE answer, and "kimi cannot"
                # belongs in `coverage`, not repeated on every pane.
                if FORMATS[cli].model:
                    entry["model"] = view["model"]
            except Exception as exc:  # noqa: BLE001
                entry["condition"] = f"bound, but the session could not be parsed: {exc}"
        out["panes"].append(entry)
        # `.get(..., "error")` and not a bare lookup: a status this map does not name would raise
        # KeyError out of a function whose docstring says it never raises into its caller. Nothing
        # reaches it today — `bind` returns three statuses — but this module has now added TWO new
        # pane statuses in two commits, which is the argument.
        bucket = {vendor_binding.BOUND: "bound",
                  vendor_binding.AMBIGUOUS: "ambiguous",
                  vendor_binding.UNBINDABLE: "unbindable"}.get(binding.status, "error")
        out["totals"][bucket] += 1
    return out
