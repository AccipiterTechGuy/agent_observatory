"""Antigravity's ``transcript_full.jsonl`` as the source of OWNERSHIP — the eighth vendor reader.

WHAT THIS MODULE DOES NOT DO. It does not touch the disk — same seam as the whole family: the file
lives under ``~/.gemini/antigravity-cli``, outside the repo, so a test cannot depend on it; records
arrive already parsed (`vendor_ingest.read_records` owns the read). It also does not DELETE anything
it fails to recognise: an unenumerated row type becomes an ``unknown`` turn and stays in the stream
— the family's standing fail-safe, a leak is visible and recoverable, a deletion is neither.

THE FILE. ``~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/
transcript_full.jsonl`` — one JSON object per line, appended by the live CLI (agy 1.1.12/1.1.13
here). The sibling ``transcript.jsonl`` and ``logs/chunks/`` exist and are NOT read — this card
reads transcript_full only.

MEASURED ACROSS THE WHOLE LIVE CORPUS, NOT A SAMPLE — the family's standing rule. Probed read-only
on 2026-08-15 against all 174 transcript_full files on this box (10,189 rows), then re-verified
against fresh 1.1.13 conversations driven live for this card (a `hi` and the two-pane fd probe —
see `provider_adapters`' antigravity section for the binding measurements):

    type                     rows   ownership (this module)
    USER_INPUT                 505  USER — the operator's typed prompt, inside an envelope (below)
    PLANNER_RESPONSE          4633  ASSISTANT when it carries `content` (the visible reply);
                                    TOOL for its `tool_calls` payload — one row can be both
    RUN_COMMAND               1920  TOOL — a shell result: `content` + `exit_code`
    VIEW_FILE                  888  TOOL
    GENERIC                    396  TOOL — async task lifecycle rows ("Task: … Status: RUNNING")
    SYSTEM_MESSAGE             343  dropped — "not actually sent by the user", it says so itself
    EPHEMERAL_MESSAGE          327  dropped — same sentence, ephemeral variant
    CODE_ACTION                308  CODE — a file mutation ("Created file file:///…")
    GREP_SEARCH                213  TOOL
    LIST_DIRECTORY             197  TOOL
    CHECKPOINT                 184  UNKNOWN — the compaction wrapper ("{{ CHECKPOINT 0 }} … The
                                    earlier parts of this conversation have been truncated …"):
                                    the summary the model continues from. No honest owner among
                                    the four (not the operator, not the model's visible reply,
                                    not a tool, not code) — kimi's `_WRAPPER` precedent: kept,
                                    marked, never rendered. A fresh conversation can carry one
                                    from step 4 (measured live on `hi`), so it is not rare.
    CONVERSATION_HISTORY       183  dropped — a marker row, never any content
    ERROR_MESSAGE               63  TOOL — a tool-call failure is tool-lane fact, kept as text
    SEARCH_WEB / READ_URL_CONTENT / GENERATE_IMAGE / INVOKE_SUBAGENT / ASK_QUESTION
                          8/7/8/3/3 TOOL (GENERATE_IMAGE: CODE — it creates a file)

THE ENVELOPE — THE ONE SHAPE TRAP THIS FORMAT HAS. Every USER_INPUT (505/505) wraps the typed
prompt in the SAME two blocks, and a live 1.1.13 row adds a third (`USER_SETTINGS_CHANGE`):

    <USER_REQUEST>\n{what the operator typed}\n</USER_REQUEST>\n
    <ADDITIONAL_METADATA>\nThe current local time is: …\n</ADDITIONAL_METADATA>

`user_request_text` strips the envelope — GREEDILY, anchored on the metadata block: a prompt that
itself contains literal `<USER_REQUEST>`/`</USER_REQUEST>` text as PROSE keeps those bytes (the
close tag it strips is the envelope's own, the one abutting `<ADDITIONAL_METADATA>`), and a row
whose shape is not the measured one is returned UNTOUCHED (fail-closed: alignment then compares
the raw text and simply holds — a reply held is safe, a prompt mis-stripped is not). After
stripping, 507 of 508 prompts open plain and the one `<` opener is prose (`<-- Observatory arrow`),
so antigravity has no vendor wrappers of its own; `vendor_binding.BOILERPLATE` carries the shared
`_OURS` drop only.

step_index IS THE IDENTITY, AND IT IS NOT THE ORDER. Every row carries one (10,189/10,189, int) and
it is NEVER duplicated within a file (0 collisions across the corpus) — but 40 of 174 files have a
local inversion (a CHECKPOINT or PLANNER_RESPONSE landing a few steps below its predecessor), so
the stream order is the truth and step_index is the per-row identity, exactly the card's "file
identity + step_index + content digest" cursor. ``status`` is DONE 9,856 / RUNNING 333, and RUNNING
rides only GENERIC (160) and RUN_COMMAND (173) rows: a content-carrying row (USER_INPUT,
PLANNER_RESPONSE) is complete when written — measured 0 RUNNING content rows.
"""
from __future__ import annotations

import re

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_turns import Turn, mapping
from .vendor_turns import records as vendor_records
from .vendor_turns import sequence

#: Row types carrying no conversational content, ENUMERATED so that dropping them is a decision
#: rather than an accident (counts above). Anything not listed here and not owned below survives
#: as an ``unknown`` turn — a format shift becomes a row, never a shortfall.
_NO_CONVERSATION = (
    "CONVERSATION_HISTORY",  # 183 — a marker row; content is always absent (measured)
    "EPHEMERAL_MESSAGE",     # 327 — system injection; says "not actually sent by the user"
    "SYSTEM_MESSAGE",        # 343 — same injection, non-ephemeral variant
)

#: Single-owner row types. PLANNER_RESPONSE is absent on purpose: it is the one row whose TWO
#: payloads split ownership (content -> ASSISTANT, tool_calls -> TOOL), so it is handled beside
#: USER_INPUT rather than trusted to one table cell — claude's (record type, block type) lesson.
_OWNER_BY_TYPE = {
    "RUN_COMMAND": TOOL,
    "VIEW_FILE": TOOL,
    "GENERIC": TOOL,
    "GREP_SEARCH": TOOL,
    "LIST_DIRECTORY": TOOL,
    "SEARCH_WEB": TOOL,
    "READ_URL_CONTENT": TOOL,
    "INVOKE_SUBAGENT": TOOL,
    "ASK_QUESTION": TOOL,
    "ERROR_MESSAGE": TOOL,
    "CODE_ACTION": CODE,
    "GENERATE_IMAGE": CODE,
    "CHECKPOINT": UNKNOWN,
}

#: The measured envelope: the typed prompt between the request tags, the metadata block after
#: them, optionally more blocks (`<USER_SETTINGS_CHANGE>` on 1.1.13) after that. GREEDY on
#: purpose — see the module docstring's quoting paragraph. The newline abutting the close tag is
#: part of the ENVELOPE (`\n</USER_REQUEST>`, measured on every row), never of the prompt: a row
#: without it is not the measured shape and is returned unstripped — fail-closed.
_ENVELOPE = re.compile(r"\s*<USER_REQUEST>\n?(.*)\n</USER_REQUEST>\s*<ADDITIONAL_METADATA>", re.S)

#: `file://` URLs inside a CODE row's content — antigravity's own word for the file it touched
#: ("Created file file:///home/… with requested content."). The code axis's path surface.
_FILE_URL = re.compile(r"file://(\S+)")


def user_request_text(content) -> str:
    """The operator's typed prompt out of a USER_INPUT row's envelope — or the content UNTOUCHED.

    Stripping is anchored on the metadata block and greedy up to it (the docstring's quoting
    rule): only the envelope's own close tag can be stripped, never a prose one. A row that does
    not carry the measured two-block shape is returned as-is — fail-closed, because the consumer
    (ledger alignment) holds what it cannot match rather than guessing.
    """
    if not isinstance(content, str):
        return ""
    found = _ENVELOPE.match(content)
    return found.group(1) if found else content


def _paths_of(content: str) -> tuple:
    """The `file://` paths a CODE row's content names — stated by the tool, never inferred."""
    return tuple(_FILE_URL.findall(content or ""))


def _tool_calls_turns(record: dict, index: int) -> list:
    """One turn per entry of a PLANNER_RESPONSE's `tool_calls` payload — TOOL, by the call's own
    name, and THE CALL IS THE ARGUMENTS (claude's rule: `run_command` is 4 chars; the command it
    ran is the content)."""
    out = []
    for call in sequence(record.get("tool_calls")):
        call = mapping(call)
        name = str(call.get("name") or "")
        args = mapping(call.get("args"))
        rows = [f"{k}: {args[k]}" for k in sorted(args)]
        out.append(Turn(TOOL, name or "tool_calls",
                        "\n".join([name, *rows]).strip() if rows else name, index))
    return out


def turns(records) -> list:
    """Map an antigravity transcript_full record stream to owned turns, in stream order.

    ``records`` is an iterable of already-parsed dicts. Ownership: USER_INPUT is the operator
    (envelope stripped); a PLANNER_RESPONSE's `content` is the assistant's visible reply and its
    `tool_calls` payload is tool traffic — a row carrying both yields both turns, content first
    (the reply text accompanies the calls; within one row no finer order exists). Every other
    conversational-looking row type is enumerated above; anything else stays visible as
    ``unknown``.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rec = mapping(record)
        rtype = rec.get("type")
        if rtype in _NO_CONVERSATION:
            continue
        if rtype == "USER_INPUT":
            out.append(Turn(USER, "USER_INPUT", user_request_text(rec.get("content")), index))
            continue
        if rtype == "PLANNER_RESPONSE":
            content = rec.get("content")
            if isinstance(content, str) and content:
                out.append(Turn(ASSISTANT, "PLANNER_RESPONSE", content, index))
            out.extend(_tool_calls_turns(rec, index))
            continue
        owner = _OWNER_BY_TYPE.get(rtype)
        if owner is None:
            # NOT dropped — an unenumerated row type is what a format change looks like, and a
            # parser that swallows it reports a clean transcript with holes in it.
            out.append(Turn(UNKNOWN, f"unenumerated:{rtype}",
                            rec.get("content") if isinstance(rec.get("content"), str) else "",
                            index))
            continue
        if rtype == "ERROR_MESSAGE":
            # The failure text lives in `error` (63/63 measured), not `content` — a failed tool
            # call kept as text rather than as an absence (kimi's ToolResult:error rule).
            content = rec.get("error") if isinstance(rec.get("error"), str) else ""
        else:
            content = rec.get("content") if isinstance(rec.get("content"), str) else ""
        paths = _paths_of(content) if owner is CODE else ()
        out.append(Turn(owner, str(rtype), content, index, paths))
    return out


def model_of(records):
    """``None``, always — measured: zero model-shaped keys at any depth in this store (the model
    axis survey's standing antigravity row; the hook payloads carry `modelName`, a different
    surface and a different card's lane)."""
    return None


def unread(records) -> dict:
    """What this module did NOT turn into a turn, so a format change is visible rather than silent.

    ``dropped_rows`` is the enumerated sidecar set (marker/system-injection rows — dropped BY
    DECISION, counted here so the decision stays checkable); ``unknown_row_types`` is the one that
    matters: a row type this module has not met, by name — antigravity self-updates, and a new
    type is where the drift shows first.
    """
    dropped, unknown = {}, {}
    for record in vendor_records(records):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype in _NO_CONVERSATION:
            dropped[rtype] = dropped.get(rtype, 0) + 1
        elif rtype not in _OWNER_BY_TYPE and rtype not in ("USER_INPUT", "PLANNER_RESPONSE"):
            unknown[rtype or "?"] = unknown.get(rtype or "?", 0) + 1
    return {"dropped_rows": dropped, "unknown_row_types": unknown}
