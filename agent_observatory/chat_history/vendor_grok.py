"""grok's session records -> owned turns. Vendor step 6, the last of the eight.

WHAT THIS MODULE DOES NOT DO. It does not read files — same reason as `vendor_binding`: the
records door and the disk are different concerns, and `vendor_ingest` owns the second.

MEASURED ACROSS ALL 120 FILES, NOT A SAMPLE, which is qwen's recorded trap arriving at step 6:
`~/.grok/sessions/*/*/chat_history.jsonl`, 11,045 records.

    tool_result        4,600   content str, tool_call_id      -> TOOL
    reasoning          2,729   summary + encrypted_content    -> hidden, or an encrypted marker
    assistant          2,561   content str + tool_calls[]      -> ASSISTANT, and TOOL/CODE per call
    user                 873   content[] parts                 -> USER, unless synthetic (below)
    backend_tool_call    162   kind{} provider-side web_search -> TOOL
    system               120   scaffolding                     -> no conversation

THE ENCRYPTED QUARTER IS ALL OF THE REASONING AND NOTHING BUT (`VENDOR_GROK_PRECONDITIONS.md`,
precondition 1): every encrypted record is a `reasoning` record and every reasoning record is
encrypted — zero on the conversation, tool or code axes. So a plaintext consumer loses reasoning
BODIES and nothing else. 2,565 of 2,729 keep a plaintext `summary`, which is what this module
renders; the remaining 164 are the `tco_` dialect, which carries NO summary and is emitted as a
visible encrypted marker rather than dropped. An absence that is recorded is recoverable; one that
is silent is not, and this family's fail-safe ranks a leak above a deletion.

341 OF 873 `user` RECORDS ARE NOT THE OPERATOR, and this is the fabrication hazard of the format:
`synthetic_reason` is set on 312 `system_reminder`, 20 `task_completed` and 9
`project_instructions` records that carry the `user` type because that is the transport the API
wants. Attributing them to the operator would write turns nobody typed — the non-waivable
FABRICATION category, on a corpus where they are 39% of all user-typed records. They are owned
UNKNOWN with grok's own word as the kind: never the operator's, never dropped, visible in the
census as material this module refused to attribute.

AND THE ROLE IS A TRANSPORT, NOT AN OWNER — the lesson claude's parser carries and qwen's repeats.
Ownership is keyed on the (record type, part shape) PAIR. grok's `tool_calls` are FLAT
(`{id, name, arguments}`) where qwen nests under `functionCall`, so a parser copied from qwen
would have read zero tool calls while reporting a clean parse.
"""
from __future__ import annotations

import json

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_turns import Turn, mapping
from .vendor_turns import records as vendor_records
from .vendor_turns import sequence

#: Record types that carry no conversation. 120 of them, one per session — grok's own preamble.
_NO_CONVERSATION = ("system",)

#: Tools whose call MEANS a file changed — the whole code axis. `search_replace` (893) and `write`
#: (257), measured over every file. grok also ships `hunk_records.jsonl` beside the transcript for
#: the structured half; this module reads the transcript only, so a write is visible as the tool
#: that performed it, the position kimi's and qwen's parsers are in.
_WRITE_TOOLS = ("write", "search_replace")

#: Where a tool call's arguments name the file it touched: file_path 1,150, target_file 1,105,
#: path 266. A tuple because an unknown key must WIDEN this list rather than be guessed at from
#: the argument values — the same rule qwen's parser carries.
_PATH_KEYS = ("file_path", "target_file", "path")

#: grok's own word for a reasoning turn. Registered in `vendor_turns.HIDDEN_KINDS` so a consumer
#: excludes it BY KIND — which it can only do because the kind survived. qwen's `thought` was
#: missed once and 331 thinking parts would have rendered as assistant prose.
_REASONING_KIND = "reasoning"

#: The `tco_` dialect: a reasoning record with no summary, whose blob names a tool-call-shaped id
#: that joins zero plaintext tool_calls. 164 of them, exactly the `backend_tool_call` count plus
#: two — the provider-side search RESULTS. Emitted, never dropped.
_ENCRYPTED_KIND = "encrypted"


def _arguments(call: dict) -> dict:
    """A tool call's arguments, which grok ships as a JSON STRING.

    Unparseable arguments give ``{}`` rather than raising: one malformed call must not cost the
    whole session, and the call itself is still owned and still counted.
    """
    raw = call.get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _paths_of(call: dict) -> tuple:
    args = _arguments(call)
    found = [str(args[key]) for key in _PATH_KEYS if args.get(key)]
    return tuple(dict.fromkeys(found))          # de-duplicated, order preserved


def _user_text(record: dict) -> str:
    """grok's user content is a LIST of parts; only ``text`` parts carry what was typed.

    The other shape measured is ``{type, url}`` (37 of them) — an attachment reference, not typed
    text. Joining it in would put a URL into the operator's turn.
    """
    out = []
    for part in sequence(record.get("content")):
        part = mapping(part)
        if part.get("text"):
            out.append(str(part["text"]))
    return "\n".join(out)


def turns(records) -> list:
    """grok's records -> ``Turn``s, in stream order.

    One record is one turn, except an assistant record that also calls tools: that is one
    ASSISTANT turn plus one turn per call, which is how the tool and code axes stay attributable
    to the reply that caused them.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype in _NO_CONVERSATION:
            continue

        if rtype == "user":
            synthetic = rec.get("synthetic_reason")
            text = _user_text(rec)
            if not text:
                continue
            if synthetic:
                # NOT the operator. Kept, kinded with grok's own word, owned UNKNOWN so nothing
                # downstream can render it as a typed turn.
                out.append(Turn(owner=UNKNOWN, kind=str(synthetic), text=text, index=index))
            else:
                out.append(Turn(owner=USER, kind="user", text=text, index=index))
            continue

        if rtype == "assistant":
            body = str(rec.get("content") or "")
            if body:
                out.append(Turn(owner=ASSISTANT, kind="assistant", text=body, index=index))
            for call in sequence(rec.get("tool_calls")):
                call = mapping(call)
                name = str(call.get("name") or "")
                if not name:
                    continue
                owner = CODE if name in _WRITE_TOOLS else TOOL
                out.append(Turn(owner=owner, kind=name, text=name, index=index,
                                paths=_paths_of(call)))
            continue

        if rtype == "reasoning":
            summary = rec.get("summary")
            if summary:
                out.append(Turn(owner=ASSISTANT, kind=_REASONING_KIND,
                                text=_summary_text(summary), index=index))
            else:
                # The `tco_` dialect: no plaintext at all. A marker, so the absence is VISIBLE.
                out.append(Turn(owner=UNKNOWN, kind=_ENCRYPTED_KIND, text="", index=index))
            continue

        if rtype == "tool_result":
            out.append(Turn(owner=TOOL, kind="tool_result",
                            text=str(rec.get("content") or ""), index=index))
            continue

        if rtype == "backend_tool_call":
            kind = mapping(rec.get("kind"))
            out.append(Turn(owner=TOOL, kind=str(kind.get("tool_type") or "backend_tool_call"),
                            text="", index=index))
            continue

        # A type this module has not been taught. UNKNOWN, never dropped — that is how a format
        # change becomes visible instead of becoming a quiet shortfall.
        out.append(Turn(owner=UNKNOWN, kind=rtype or "?", text="", index=index))
    return out


def _summary_text(summary) -> str:
    """grok's reasoning summary, which is a list of parts in the corpus and a str in older files."""
    if isinstance(summary, str):
        return summary
    out = []
    for part in sequence(summary):
        part = mapping(part)
        if part.get("text"):
            out.append(str(part["text"]))
    return "\n".join(out)


def model_of(records):
    """The model grok recorded for this session, or None — the matrix's `model` axis for grok.

    `model_id`, on `assistant` records: 2,557 of them, 117 of 132 files. grok spells it differently
    from claude (`message.model`), qwen (`model`) and codex (`payload.model`), which is the whole
    reason `scripts/vendor_model_axis_survey.py` walks for a model-SHAPED key at any depth instead
    of reading a path somebody assumed.
    """
    found = None
    for record in vendor_records(records):
        rec = mapping(record)
        if rec.get("type") != "assistant":
            continue
        value = rec.get("model_id")
        if isinstance(value, str) and value:
            found = value
    return found


def unread(records) -> dict:
    """What this module did NOT understand, so a format change is visible rather than silent.

    Reports its own structural floor the way claude's and qwen's parsers do: a record type nobody
    has taught it, and a tool call with no name.
    """
    seen_types, nameless = {}, 0
    for record in vendor_records(records):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype not in ("system", "user", "assistant", "reasoning", "tool_result",
                         "backend_tool_call"):
            seen_types[rtype] = seen_types.get(rtype, 0) + 1
        for call in sequence(rec.get("tool_calls")):
            if not mapping(call).get("name"):
                nameless += 1
    return {"unknown_record_types": seen_types, "tool_calls_without_a_name": nameless}
