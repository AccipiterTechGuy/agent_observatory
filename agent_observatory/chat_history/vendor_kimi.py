"""Kimi's ``wire.jsonl`` as the source of OWNERSHIP — step 4 of the operator's order.

WHY KIMI IS THE ONE THAT MATTERS MOST. The card's own note: this "retires kimi's truncation rather
than merging around it". Kimi is the CLI whose screen capture could not be reassembled — 62 screens
sharing a 3046/6345/2475 prefix, seven passes and eight splice families spent on a merge that never
beat the crude concatenation. None of that is a problem here. ``wire.jsonl`` is the protocol
stream, so an assistant reply is one ``ContentPart`` with its whole text, whether or not the
terminal ever showed it.

WHAT KIMI GIVES THAT CLAUDE DOES NOT: ownership needs no pair. Claude's record ``type`` is a
transport role — a tool_result rides in a record typed "user" — so ownership there is keyed on
(record type, block type). Kimi's ``message.type`` IS the event: ``TurnBegin``, ``ContentPart``,
``ToolCall``, ``ToolResult``. Only ``ContentPart`` needs its payload type, to separate the visible
reply from the model's thinking.

WHAT KIMI DOES NOT GIVE, AND IT CHANGES AN OWNER. Claude writes a dedicated ``file-history-*``
record per file touched, so its code axis is a record type. Kimi writes NOTHING of the kind: a file
change appears only as a ``ToolCall`` to ``StrReplaceFile`` or ``WriteFile``, carrying the edit
itself. So kimi's code axis is derived from the TOOL NAME, enumerated in ``_WRITE_TOOLS``.

That asymmetry is deliberate and it has a cost worth stating plainly: a write is owned ``code``
here and ``tool`` in ``vendor_claude``, so the two CLIs' raw TOOL counts are NOT comparable. What
IS comparable is ``paths`` — both populate it, and it is the surface the screen path guesses at.
Comparing owner totals across vendors without reading this paragraph would be a mistake.
"""
from __future__ import annotations

import json

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_binding import _WRAPPER
from .vendor_turns import records as vendor_records
from .vendor_turns import Turn, mapping, sequence

#: ``message.type`` -> owner, for the events where the type alone decides. ``ContentPart`` is
#: absent on purpose: it is the one event whose payload type is load-bearing, and putting it here
#: with a single owner is how the visible reply and the hidden thinking would get merged.
_OWNER_BY_EVENT = {
    "TurnBegin": USER,
    "ToolCall": TOOL,
    "ToolCallPart": TOOL,
    "ToolResult": TOOL,
}

#: ``ContentPart.payload.type`` -> owner. Both are the assistant; only one is ever rendered.
#: Measured across 26 wire files: think 1023, text 279 — so four fifths of what this event carries
#: never reached a screen, which is precisely the content a screen-scraper cannot recover at all.
_OWNER_BY_CONTENT = {"text": ASSISTANT, "think": ASSISTANT}

#: Tools whose call IS a file change. Kimi has no file-history record, so this is the entire code
#: axis; getting the list wrong empties it silently, which is the defect this module family has
#: already shipped once. Counts across 26 wire files: StrReplaceFile 56, WriteFile 54.
#:
#: A CEILING, NOT A GAP, and it should be read as a limit on the axis rather than a bug in it:
#: 91 of 777 `Shell` calls mutate a file through a redirect, `tee`, `sed -i`, `mv`, `cp`, `mkdir`
#: or `rm`. They are owned `tool`, they carry no path, and no enumeration of tool NAMES can reach
#: them — the same ceiling claude's `Bash` has. (91 rather than the ~150 a first regex reports:
#: `2>&1` is a file-descriptor redirect, `>=` is a comparison, and `>/dev/null` is a discard. The
#: rate is quotable only after printing what survived the filter.)
_WRITE_TOOLS = ("StrReplaceFile", "WriteFile")

#: Argument keys that name a file. Kimi uses one (`path`, 239 uses); the tuple exists so a second
#: does not have to become a second branch.
_PATH_ARGS = ("path", "file_path")

#: Events carrying no conversation, ENUMERATED so dropping them is a decision. Counts across 26
#: wire files. Anything not listed here and not owned above survives as ``unknown`` with its
#: payload — a protocol version bump looks exactly like that.
_NO_CONVERSATION = (
    "StepBegin",          # 864 — turn scaffolding
    "StatusUpdate",       # 858 — token and context accounting
    "ApprovalRequest",    # 3 — the permission prompt, a UI event rather than a reply
    "ApprovalResponse",   # 3
    "CompactionBegin",    # 3 — see the `<system>Previous context has been compacted` prompt that
    "CompactionEnd",      # 3   these bracket, which vendor_binding drops from the binding key
    "StepInterrupted",    # 1
    "TurnEnd",            # 48 across all 26 files — the close of every TurnBegin.
    "StepRetry",          # 4
    "Notification",       # 1
    "metadata",           # 1 — protocol_version, and the only record with no `message` at all
)


def _parsed(raw):
    """The arguments object if this string is complete JSON, else ``None``.

    Kimi stores tool arguments as a JSON STRING rather than an object, and STREAMS it: a long call
    is emitted as a truncated ``ToolCall`` followed by ``ToolCallPart`` fragments carrying the rest.
    An earlier version of this module read the truncation as "a partially written line ... a file
    another process is appending to" — a read-while-writing race. That diagnosis was wrong. The
    continuation is in the same file, a few records later, and 27 of 110 write calls were left
    without a path because of it while their fragments sat elsewhere in the stream as 159
    free-floating turns holding 60,962 chars: the same information twice, in the wrong shape.
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _tool_call(payload, arguments=None):
    """``(owner, kind, text, paths)`` for a ToolCall — the only place kimi's code axis comes from."""
    call = mapping(payload.get("function"))
    name = call.get("name") or ""
    raw = call.get("arguments") if arguments is None else arguments
    args = _parsed(raw)
    paths = ()
    if args:
        paths = tuple(str(args[k]) for k in _PATH_ARGS if isinstance(args.get(k), str))
        rows = [f"{k}: {args[k]}" for k in sorted(args)]
    else:
        rows = [str(raw or "")]
    owner = CODE if name in _WRITE_TOOLS else TOOL
    return owner, name or "ToolCall", "\n".join([name, *rows]).strip(), paths


def _stated_paths(payload) -> tuple:
    """The paths a ToolResult says it touched — AUTHORITATIVE, and keyed by ``tool_call_id``.

    This is the identifier a ``ToolCallPart`` does not carry, which is what made reassembling
    streamed arguments a guess in the first place. A result carries
    ``return_value.display[].path`` alongside ``new_text``: not what the model ASKED for, what the
    tool DID. Reassembly infers; this states.

    Found only after a wrong path got into the axis. It is the reason the argument-side rule is now
    a fallback rather than the source.
    """
    value = payload.get("return_value")
    if not isinstance(value, dict):
        return ()
    seen = []
    for shown in sequence(value.get("display")):
        if isinstance(shown, dict) and isinstance(shown.get("path"), str):
            if shown["path"] not in seen:
                seen.append(shown["path"])
    return tuple(seen)


def _plausible_path(text) -> bool:
    """Defence in depth for a path nothing authoritative confirms.

    A reassembled path is an inference, and one of them was
    ``/home/s_size_multipliers: [1.5, 2.0, 3.0]\ndca_max_steps: 3…`` — a well-formed JSON join of
    a truncated path onto another call's YAML tail. Parseability proved the concatenation was valid;
    it proved nothing about whose fragment it was. A filename does not contain a newline.
    """
    return bool(text) and "\n" not in text and len(text) <= 4096


def _tool_result(payload):
    """A ToolResult's text, keeping an error as text rather than as an absence.

    ``is_error`` is carried into the kind, not dropped: a failed tool call that reads as an empty
    result is indistinguishable from one that returned nothing, and this module's standing rule is
    that a deletion is unrecoverable while a visible row is not.
    """
    value = payload.get("return_value")
    if not isinstance(value, dict):
        return "ToolResult", "" if value is None else str(value)
    kind = "ToolResult:error" if value.get("is_error") else "ToolResult"
    out = value.get("output")
    return kind, out if isinstance(out, str) else json.dumps(out, default=str)


def turns(records) -> list:
    """Map a kimi wire.jsonl record stream to owned turns, in order.

    ``records`` is an iterable of already-parsed dicts — reading the file is the caller's job, for
    the same reason as the other vendor modules: it lives under ``~/.kimi``, outside the repo.

    STREAMED TOOL ARGUMENTS ARE REASSEMBLED HERE, and the rule never guesses. A ``ToolCallPart``
    carries no ``tool_call_id``, so which call it continues has to be inferred — and the obvious
    inferences are wrong often enough to matter. Correlating by stream order (oldest open call)
    recovers 122 of 162; it also mis-attaches, because more than one call can be open at once.

    The rule used instead is SELF-VALIDATING: a fragment joins an open call when the concatenation
    parses as complete JSON for EXACTLY ONE of them. That is not a heuristic about ordering, it is
    the data confirming the join. Where two calls would both parse, the fragment is REFUSED and
    stays a visible turn of its own.

    Refusing is not free and the cost is measured: 149 of 162 calls reassemble, distinct write
    paths go 44 -> 57, and guessing among the ambiguous would add exactly one more path — 58. It
    would also have appended `": "clawd/HEARTBEAT.md"}` to a `{"query` call as readily as to the
    `{"path` one, filing a web search as a file change. One path is not worth a wrong path in the
    code axis.

    Fragments that never resolve stay in the stream as ``tool`` turns, so nothing is deleted: the
    standing rule that a leak is visible and recoverable while a deletion is neither.
    """
    out = []
    open_calls = []       # [call id, index into `out`, accumulated argument string, payload]
    awaiting = {}         # tool_call_id -> index into `out`, for writes whose result is still ahead
    for index, record in enumerate(vendor_records(records)):
        message = record.get("message")
        if not isinstance(message, dict):
            if record.get("type") in _NO_CONVERSATION:
                continue
            out.append(Turn(UNKNOWN, f"unenumerated:{record.get('type')}", "", index))
            continue
        event = message.get("type")
        payload = mapping(message.get("payload"))
        if event in _NO_CONVERSATION:
            continue
        if event == "TurnBegin":
            for block in sequence(payload.get("user_input")):
                if isinstance(block, dict):
                    text = block.get("text") or ""
                    kind = block.get("type") or "text"
                    # Our own boilerplate reaches kimi too — the operator's slash commands and the
                    # harness's reminders are injected into whatever CLI this system drives. Zero
                    # of 136 wire prompts match today; it is marked anyway because the same user
                    # text appears in `context*.jsonl`, where three DO.
                    if _WRAPPER.match(text):
                        kind = "wrapper"
                    out.append(Turn(USER, kind, text, index))
            continue
        if event == "ContentPart":
            kind = payload.get("type")
            owner = _OWNER_BY_CONTENT.get(kind)
            if owner is None:
                out.append(Turn(UNKNOWN, f"unenumerated:ContentPart/{kind}", "", index))
                continue
            out.append(Turn(owner, kind, payload.get(kind) or "", index))
            continue
        if event == "ToolCall":
            owner, kind, text, paths = _tool_call(payload)
            out.append(Turn(owner, kind, text, index, paths))
            if owner is CODE:
                awaiting[payload.get("id")] = len(out) - 1
            raw = mapping(payload.get("function")).get("arguments")
            if _parsed(raw) is None:
                # The PAYLOAD is carried, not the record index: re-fetching it from `records`
                # required a sequence and quietly broke the "iterable" contract this module
                # documents and `vendor_claude` honours — a caller streaming a 3 MB file line by
                # line worked on small sessions and raised on tool-heavy ones.
                open_calls.append([payload.get("id"), len(out) - 1,
                                   raw if isinstance(raw, str) else "", payload])
            continue
        if event == "ToolCallPart":
            fragment = payload.get("arguments_part") or ""
            joined = [c for c in open_calls if _parsed(c[2] + fragment) is not None]
            if len(joined) == 1:
                call = joined[0]
                call[2] += fragment
                at = call[1]
                owner, kind, text, paths = _tool_call(call[3], arguments=call[2])
                paths = tuple(p for p in paths if _plausible_path(p))
                out[at] = Turn(owner, kind, text, out[at].index, paths)
                open_calls.remove(call)
                continue
            # AMBIGUOUS OR UNMATCHED: kept as its own turn rather than attached to a guess.
            out.append(Turn(TOOL, "ToolCallPart", fragment, index))
            continue
        if event == "ToolResult":
            kind, text = _tool_result(payload)
            out.append(Turn(TOOL, kind, text, index))
            done = payload.get("tool_call_id")
            at = awaiting.pop(done, None)
            stated = _stated_paths(payload)
            if at is not None and stated:
                # THE RESULT WINS. It is keyed by tool_call_id, so it is attribution rather than
                # inference, and it overwrites whatever the argument side reassembled.
                was = out[at]
                out[at] = Turn(was.owner, was.kind, was.text, was.index, stated)
            open_calls = [c for c in open_calls if c[0] != done]
            continue
        owner = _OWNER_BY_EVENT.get(event)
        if owner is None:
            out.append(Turn(UNKNOWN, f"unenumerated:{event}", json.dumps(payload)[:200], index))
            continue
        out.append(Turn(owner, event, "", index))
    return out
