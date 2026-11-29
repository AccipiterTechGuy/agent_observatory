"""Claude's own JSONL as the source of OWNERSHIP — the mapping, not the I/O.

Step 3 of the operator's order (``docs/todo/CHAT_HISTORY_INGRESS_CHAIN_CURRENT_GOAL.md``). Steps 1
and 2 established which vendor file belongs to which pty session (``vendor_binding``); this is what
we do with it once bound.

WHY THIS EXISTS AT ALL. The screen path infers ownership from pixels: it reads a rendered frame and
decides, by regex, whether a row is prose, a tool line or source. Every routing defect this card
has paid for lands on that guessed side — the tally arc, the numbered-source turn, the five leaked
rows. The vendor file does not guess. `tool_use` is a tool call because claude wrote it down as
one. That is the whole point of the amendment.

THE TRAP, AND IT IS THE FIRST THING A CONSUMER HITS. **The record's `type` is a transport role, not
an owner.** A `tool_result` is carried in a record typed `"user"`, because that is the direction it
travels on the wire — the model is being told something. It is not the user speaking. Measured on
this run's own session file (11,803 records):

    records typed "user"        2930
      actually tool results     2790
      our own wrapper text        20
      really the user            120

A consumer that trusts `type` attributes 2790 tool results to the user against 120 genuine prompts
— a 23x over-count, and every one of them lands in the CONVERSATION stream, which is the exact
defect class ("zero tool/code rows in conversation") the screen path has spent this whole card
closing. So ownership here is keyed on the (record type, content block type) PAIR, never on either
alone, and the pairs are enumerated below so the table can be walked rather than trusted.

WHAT THIS MODULE DOES NOT DO. It does not read files — same reason as ``vendor_binding``: the
JSONL lives under ``~/.claude``, outside the repo, so a test cannot depend on it. Records arrive
already parsed. It also does not DELETE anything it fails to recognise: an unenumerated record type
becomes an ``unknown`` turn and stays in the stream. That is this module family's standing
fail-safe — a leak is visible in the transcript and recoverable, a deletion is neither.
"""
from __future__ import annotations

from dataclasses import dataclass

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_binding import _WRAPPER
from .vendor_turns import records as vendor_records
from .vendor_turns import HIDDEN_KINDS, Turn, mapping, sequence
from .vendor_turns import census as _census
from .vendor_turns import conversation as _conversation

#: (record type, content block type) -> owner. The PAIR is the key; neither half decides alone.
#: ``None`` as the block type means the record carries no content blocks — either a bare string
#: body or a record whose whole shape is the payload.
#:
#: Enumerated rather than expressed as branches so ``tests/test_vendor_claude.py`` can walk it and
#: prove every pair is both reachable and graded. The four that matter:
#:   ("user", "tool_result")   TOOL       the trap above — 2790 of them in one session
#:   ("assistant", "tool_use") TOOL       the call, typed by the vendor, not inferred from a glyph
#:   ("assistant", "thinking") ASSISTANT  assistant output that is not shown on screen; see below
#:   ("file-history-*", None)  CODE       the code axis, without parsing a diff out of a frame
_OWNER_BY_PAIR = {
    ("user", None): USER,
    ("user", "text"): USER,
    ("user", "tool_result"): TOOL,
    ("user", "image"): UNKNOWN,
    ("assistant", "text"): ASSISTANT,
    ("assistant", "thinking"): ASSISTANT,
    ("assistant", "tool_use"): TOOL,
    ("file-history-snapshot", None): CODE,
    ("file-history-delta", None): CODE,
}

#: Record types that carry no conversational content, ENUMERATED so that dropping them is a
#: decision rather than an accident. Counts are from this run's own session file. Anything not in
#: this tuple and not in the pair table above survives as an ``unknown`` turn — the parser never
#: silently swallows a record shape it has not been taught.
_NO_CONVERSATION = (
    "mode",              # 665 — the operator's /model and /effort switches
    "permission-mode",   # 665
    "ai-title",          # 665 — the sidecar field; see the 187-file finding in the binding doc
    "last-prompt",       # 664
    "attachment",        # 564
    "system",            # 225
    "queue-operation",   # 160
    "bridge-session",    # 138
    # Newer Claude Code (seen 2026-09-08, 88/1359 records on 2026-10-01): a bare
    # ``{"type":"atis-latch","atis":"","sessionId":…}`` sidecar, no message body. Left out, the
    # coordinator's health gate (``_KNOWN_TYPES`` is built from this tuple) counted it as an
    # unknown shape and every short session tripped ``unknown_record_types`` (6/57 = 10.5%) —
    # the pane then fell back to the screen parser for good.
    "atis-latch",
    # Claude Code 2.1.302 (live 2026-10-18): ten more sidecar types — 323 of 1,083 records in a
    # session with 290 user/assistant rows. Left out, every fresh Claude pane tripped
    # `unknown_record_types` (12/65, 8/60) and was pinned to the screen lane — the operator saw
    # it as "code leaking into Conversation again". None carries conversation:
    "custom-title",      # the session's /rename title, re-written on every turn
    "agent-name",        # same title, as the agent's display name
    "api-request",       # the request envelope (model, betas, params) — bookkeeping
    "api-request-blob",  # the request BODY: a ``message`` key, but it is the system-reminder-laden
                         # payload Claude SENT, a duplicate of the user turn, never a new one
    "api-request-shape", # the system-prompt shape hash
    "cost-state",        # running cost / token totals
    "frame-link",        # an artifact's canvas path + URL
    "pr-link",           # the bound pull request
    "artifact-comment-monitor",
    "artifact-autoreact-ledger",
)

#: ``Turn``, ``HIDDEN_KINDS``, ``census`` and ``conversation`` are the COMPARISON SURFACE and
#: live in ``vendor_turns``, shared with the kimi parser on purpose: the whole point of
#: reading vendor files is to put both streams into one vocabulary so they can be diffed.
#: Everything format-shaped — which record means which owner, which key holds the text —
#: stays here, because that is where this module family's two shipped defects were.

#: Keys under a ``tool_use``'s ``input`` that name a file. The code axis is SPLIT across two record
#: shapes and this is half of it: ``file-history-*`` records name paths but carry no content, while
#: an ``Edit``'s ``old_string``/``new_string`` and a ``Write``'s ``content`` are the change itself
#: and live here. Reading only one half is how the axis looked populated and was empty.
_TOOL_PATH_KEYS = ("file_path", "path", "notebook_path")


def _blocks(record):
    """Yield ``(block_type, text, paths)`` for one record, normalising claude's body shapes.

    A body is a bare string, a list of typed blocks, or absent. ABSENT IS NOT EMPTY, and getting
    that wrong is what made the code axis look populated while carrying nothing: a
    ``file-history-*`` record has no ``message`` key AT ALL — the record itself is the payload —
    so reading only ``record["message"]["content"]` yielded 170 code turns of which 170 were empty
    strings, while 51 distinct file paths sat unread beside them.
    """
    rtype = record.get("type")
    if rtype in _FILE_HISTORY:
        yield (None,) + _file_history(record)
        return
    message = record.get("message")
    body = message.get("content") if isinstance(message, dict) else None
    if isinstance(body, str):
        yield None, body, ()
    elif isinstance(body, list):
        for block in body:
            if not isinstance(block, dict):
                yield None, str(block), ()
                continue
            yield block.get("type"), _block_text(block), _block_paths(block, record)
    else:
        yield None, "", ()


#: The two record types whose payload is the record, not a message body.
_FILE_HISTORY = ("file-history-snapshot", "file-history-delta")


def _file_history(record):
    """``(text, paths)`` for a file-history record — the code axis's path half.

    A snapshot carries ``snapshot.trackedFileBackups``, a map KEYED BY REPO-RELATIVE PATH; a delta
    carries a single ``trackingPath``. NEITHER CARRIES FILE CONTENT: the bytes live in a backup
    file outside the JSONL, named but not embedded. So these records state WHICH FILES CHANGED AND
    WHEN, exactly and without inference, and nothing about what changed.

    That is a claim about THESE RECORDS, not about the session. The diff itself is in the file
    under ``toolUseResult.structuredPatch`` — 270 of them, 696,243 chars of patch lines — reached
    from the tool_result side. "Claude does not record the change" would be wrong, and an earlier
    draft of this docstring said it.
    """
    tracked = mapping(record.get("snapshot")).get("trackedFileBackups")
    if isinstance(tracked, dict) and tracked:
        # str KEYS ONLY. A path is a string; anything else in that position is a format change,
        # and sorting or joining it raises out of a parser whose whole contract is that an
        # unrecognised shape becomes a visible turn rather than an exception.
        paths = tuple(sorted(k for k in tracked if isinstance(k, str)))
    elif isinstance(record.get("trackingPath"), str) and record["trackingPath"]:
        paths = (record["trackingPath"],)
    else:
        paths = ()
    return "\n".join(paths), paths


def _block_paths(block, record) -> tuple:
    """File paths a tool block names — on the CALL from its input, on the RESULT from its sibling.

    ``toolUseResult`` sits BESIDE ``message`` on the record, not inside it, which is why the first
    version never saw it: 2,821 records carry one, holding the tool's real stdout and — on 270 of
    them — a ``filePath`` and a ``structuredPatch``, the actual diff. Reading only the rendered
    ``tool_result`` block kept claude's summary of what happened and dropped the structured record
    of it.
    """
    kind = block.get("type")
    if kind == "tool_use":
        args = block.get("input")
        if not isinstance(args, dict):
            return ()
        return tuple(str(args[k]) for k in _TOOL_PATH_KEYS if isinstance(args.get(k), str))
    if kind == "tool_result":
        result = record.get("toolUseResult")
        if isinstance(result, dict) and isinstance(result.get("filePath"), str):
            return (result["filePath"],)
    return ()


def _block_text(block) -> str:
    """The renderable text of a typed block, without inventing any.

    Each block type keeps its payload under a different key, and a tool_result's may itself be a
    list of blocks. Returning ``""`` for a shape we cannot read is safe here ONLY because the turn
    still exists with its owner and kind — the row is not deleted, just empty.
    """
    if block.get("type") == "tool_use":
        # THE CALL IS THE ARGUMENTS, not the tool's name. Returning `name` alone gave 2,812 turns
        # holding 11,450 chars between them — a mean of 4.1, the length of "Bash" — while 3,914,060
        # chars of `input` went unread. An Edit's old_string/new_string IS the code change; a
        # Bash's command IS what ran. A census counting turns reported that as coverage.
        args = block.get("input")
        head = block.get("name") or ""
        if not isinstance(args, dict):
            return head
        rows = [f"{k}: {args[k]}" for k in sorted(args)]
        return "\n".join([head, *rows]) if head else "\n".join(rows)
    for key in ("text", "thinking", "content"):
        value = block.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "\n".join(part.get("text", "") for part in value if isinstance(part, dict))
    return ""


def turns(records) -> list:
    """Map a claude JSONL record stream to owned turns, in order.

    ``records`` is an iterable of already-parsed dicts. Ownership comes from the (record type,
    block type) pair — see ``_OWNER_BY_PAIR`` and the docstring's 23x trap.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rtype = record.get("type")
        if rtype in _NO_CONVERSATION:
            continue
        for btype, text, paths in _blocks(record):
            owner = _OWNER_BY_PAIR.get((rtype, btype))
            if owner is None:
                # NOT dropped. An unenumerated shape is exactly what a vendor format change looks
                # like, and a parser that swallows it reports a clean transcript with holes in it.
                out.append(Turn(UNKNOWN, f"unenumerated:{rtype}/{btype}", text, index, paths))
                continue
            kind = btype or rtype
            if owner is USER and _WRAPPER.match(text or ""):
                kind = "wrapper"
            out.append(Turn(owner, kind, text, index, paths))
    return out


def conversation(records) -> list:
    """The turns a transcript should RENDER. See ``vendor_turns.conversation``."""
    return _conversation(turns(records))


def census(records) -> dict:
    """Owner -> turns/chars/empty/paths. See ``vendor_turns.census``."""
    return _census(turns(records))


def unread(records) -> dict:
    """How much CONTENT ``turns()`` did not keep — and the floor under that number.

    THE FIRST VERSION WAS A RATIO OF THE WRONG THING. It divided by ``len(json.dumps(record))``,
    which counts JSON syntax, uuids, timestamps and cryptographic signatures — roughly HALF this
    file is structurally unkeepable, so "76% unread" was not 76% of anything recoverable. Worse as
    an instrument: emptying the code axis again moves that ratio by under two points, while
    ``census()[CODE]["empty"]`` moves from 5 to 249. Census is the sensitive instrument for "is
    this axis populated"; this one is a budget, and it now reports its own floor.

    ``content_chars`` counts leaf STRINGS only. ``structural_chars`` is the part of those that is
    machinery rather than content — signatures, ids, paths-to-self, timestamps — named explicitly
    so the headroom is a number rather than an impression.
    """
    content = _leaf_strings(records)
    structural = _leaf_strings(records, only=_STRUCTURAL_KEYS)
    kept = sum(len(t.text) for t in turns(records))
    headroom = max(content - structural, 0)
    return {"content_chars": content,
            "structural_chars": structural,
            "recoverable_chars": headroom,
            "kept_chars": kept,
            "unread_recoverable": max(headroom - kept, 0)}


def model_of(records):
    """The model claude recorded for this session, or None — the matrix's `model` axis for claude.

    MEASURED, NOT GUESSED AT A PATH: `message.model` on `assistant` records, 96,016 of them, and
    405 of 606 files carry one. The 201 that do not are the metadata sidecars and prompt-free
    sessions `coverage()` already reports as unkeyed — a session with no assistant reply names no
    model, which is data rather than a gap.

    THE LAST ONE, like codex's, because `/model` mid-session is a thing an operator does and what a
    session finished on is the answer to "what is this pane running".
    """
    found = None
    for record in vendor_records(records):
        rec = mapping(record)
        if rec.get("type") != "assistant":
            continue
        value = mapping(rec.get("message")).get("model")
        if isinstance(value, str) and value:
            found = value
    return found


#: Leaf keys whose strings are machinery, not conversation. Enumerated because "structural" is a
#: judgement and an unnamed floor is just a smaller impression.
_STRUCTURAL_KEYS = ("signature", "uuid", "parentUuid", "sessionId", "messageId", "snapshotMessageId",
                    "timestamp", "backupTime", "cwd", "version", "gitBranch", "id", "tool_use_id",
                    "backupFileName", "realParentDir", "type", "role", "model", "requestId")


def _leaf_strings(records, only=None) -> int:
    """Total length of leaf string values, optionally restricted to certain keys."""
    total = 0
    stack = [(None, r) for r in records]
    while stack:
        key, node = stack.pop()
        if isinstance(node, dict):
            stack.extend(node.items())
        elif isinstance(node, list):
            stack.extend((key, v) for v in node)
        elif isinstance(node, str) and (only is None or key in only):
            total += len(node)
    return total
