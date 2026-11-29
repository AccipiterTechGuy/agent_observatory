"""opencode's SQLite session records -> owned turns. The sixth vendor reader, the first DB one.

WHAT THIS MODULE DOES NOT DO. It does not touch the disk, and it does not open the database —
same seam as `vendor_codex` and `vendor_binding`: the records door and the store are different
concerns, and `vendor_ingest` owns the second (`read_opencode_session`, read-only `mode=ro`).
What arrives here is one dict per `message` row with its `part` rows nested::

    {"id": "msg_…", "session_id": "ses_…", "time_created": ms, "time_updated": ms,
     "data": {…parsed message JSON…},
     "parts": [{"id": …, "time_created": ms, "time_updated": ms, "data": {…}}, …]}

MEASURED ACROSS THE WHOLE LIVE STORE, NOT A SAMPLE — this family's standing trap. Probed
read-only on 2026-08-15 against `~/.local/share/opencode/opencode.db` (247 MB, WAL) written by
opencode 1.18.16: 383 sessions, 7,216 messages, 29,821 parts. Every count below is that sweep.

THE STORE IS THIN, THE `data` COLUMN IS THE RECORD. `message` carries `(id, session_id,
time_created, time_updated, data)` and nothing else conversational; `part` adds `message_id`.
The typed record lives in the JSON. Roles: user 843 / assistant 6,373 — and NO third role, so
there is no transport-vs-owner trap of claude's kind here; the trap that remains is PART-LEVEL.

THE CHAIN IS `parentID`, AND IT IS ONE LEVEL. Every assistant message carries `parentID`
(6,373/6,373) pointing at the user message it answers (837 distinct parents; 6 user messages
stand unanswered). User messages carry no parentID. Grouping is therefore claude's parent walk
flattened to one hop — the provider adapter owns it; this module only owns SHAPES.

THE PART CENSUS (29,821):

    on USER messages (843):
      text        841   the prompt, verbatim — 841/841 PLAIN heads, zero `<tag`/`#` openers
                        measured. Two carry `synthetic: true` (opencode's compaction
                        re-injection, one with `metadata.compaction_continue`) — TYPED machine
                        text, never the operator, owned UNKNOWN with opencode's own word.
      file          5   an attachment: {filename, mime, source:{path,text,type}, url}. The
                        operator typed the prompt text BESIDE it; the attachment is not a turn
                        of theirs (codex's `input_image` rule).
      compaction    2   {auto, overflow?, tail_start_id} — opencode compacting its own context.
    on ASSISTANT messages (6,373):
      tool      8,187   {tool, callID, state:{input, metadata?, output?, status, time, …}}.
                        Names: bash 5,258 / read 1,434 / webfetch 392 / edit 359 / todowrite 284
                        / write 260 / grep 121 / glob 60 / task 7 / skill 6 / question 5.
      step-start 6,389  {snapshot?} — agent-loop scaffolding. Skipped, counted in `unread`.
      step-finish 6,344 {reason, cost, tokens, snapshot?} — same. reason replays the message's
                        own finish census (tool-calls 5,614 / stop 715 / unknown 14 / length 1).
      reasoning   4,401 {text, time{start,end}, metadata?} — the model's reasoning, PLAINTEXT
                        here (nothing in this store is encrypted — grok's quarter has no
                        opencode analogue). Hidden BY KIND: `reasoning` has been in
                        `vendor_turns.HIDDEN_KINDS` since vendor step 6, and rendering it as a
                        reply is qwen's `thought` defect with a third vendor's vocabulary.
      text        3,201 {text, time{start,end}} — the visible reply. 3,172 carry `time.end`;
                        29 do not: opencode STREAMS by UPDATEing the part row in place (the
                        event table holds 48,609 `message.part.updated.1`), so an end-less text
                        part is one that was in flight when the store was snapshotted. The
                        rewrite-gate consequence (only COMPLETE messages are sealed) is the
                        provider adapter's docstring, not this module's.
      patch         451 {files: [...], hash} — the code axis, TYPED: `files` names what
                        changed, no guessing from argument values.
      invalid       (1 tool part named "invalid" — kept, kinded, TOOL; never dropped.)

THE CODE AXIS IS TWO TYPED SHAPES: `patch` parts (451, files listed) and the writing tools
`edit` (359) / `write` (260), whose `state.input.filePath` names the file on 359/359 and
247/260 respectively (the 13 `write` rows without one are the failures whose `state.error`
carries the reason — measured, not guessed). `bash.command`/`workdir` and `grep`/`glob`'s
`path` are NOT the code axis — a command line is not a file this turn wrote (codex's rule).

WHY NO `vendor_ingest.FORMATS` ENTRY. FORMATS models one-file-is-one-session; opencode is one
file holding ALL sessions, so a "candidate" built per file would be the whole store — codex's
`history.jsonl` prompt-superset trap in a worse form. opencode's binding surface is the provider
adapter's per-SESSION query (`vendor_ingest.opencode_session_candidates`), and the operator
report keeps saying `unsupported_cli` for opencode panes rather than answer a wrong-shaped
question confidently. The census/diagnostic tooling this module feeds is `vendor_turns.census`
over `turns()`, exactly as the card asks.
"""
from __future__ import annotations

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_turns import Turn, mapping
from .vendor_turns import records as vendor_records
from .vendor_turns import sequence

#: Part types that carry no conversation and no attribution — opencode's agent-loop scaffolding.
#: Skipped by ``turns`` and counted by ``unread`` (codex's `_NO_CONVERSATION` rule, part-level).
_SCAFFOLD_PARTS = ("step-start", "step-finish")

#: The writing tools — the tool half of the code axis. Measured over all 8,187 tool parts.
_WRITE_TOOLS = ("edit", "write")

#: Where a call's input names the file it touches: `filePath` on edit 359/359, write 247/260,
#: read 1,434/1,434. A tuple because an unknown key must WIDEN the list, never be guessed from
#: argument values (qwen's parser rule). `bash.command`/`workdir`, `webfetch.url` and
#: `grep`/`glob`'s `path` are deliberately absent — they name where a tool RAN, not what it WROTE.
_PATH_KEYS = ("filePath",)

#: opencode's own words for the shapes that are never the operator and never dropped. `synthetic`
#: is the flag on a text part (2 measured, both compaction re-injection); `compaction` is the
#: part type. grok's `synthetic_reason` rule on opencode's vocabulary.
_SYNTHETIC_KIND = "synthetic"
_COMPACTION_KIND = "compaction"

#: opencode's word for a reasoning turn — already in `vendor_turns.HIDDEN_KINDS` (shared with
#: codex and grok), so a consumer excludes it BY KIND.
_REASONING_KIND = "reasoning"


def _parts(message: dict) -> list:
    """The message's nested part rows, as dicts — the records-door guard, one level in."""
    return [p for p in sequence(message.get("parts")) if isinstance(p, dict)]


def _data(row: dict) -> dict:
    return mapping(row.get("data"))


def _part_paths(tool: str, part_data: dict) -> tuple:
    """The files a tool part names — only through the measured keys, never guessed."""
    state = mapping(part_data.get("state"))
    inp = mapping(state.get("input"))
    found = [str(inp[key]) for key in _PATH_KEYS if inp.get(key)]
    return tuple(dict.fromkeys(found))


def _part_turns(message: dict, index: int) -> list:
    """One message row -> its owned turns, in part-stream order.

    THE UNIT IS THE PART, NOT THE MESSAGE — one assistant message interleaves reasoning, text,
    tool calls and step markers, and a message-level rule would either leak reasoning as prose or
    eat the reply it rides with (qwen's trap, at the same seam). Ownership is keyed on the
    (message role, part type) pair.
    """
    role = str(_data(message).get("role") or "")
    out = []
    for part in _parts(message):
        pdata = _data(part)
        ptype = str(pdata.get("type") or "")
        if ptype in _SCAFFOLD_PARTS:
            continue
        if ptype == "text":
            text = pdata.get("text")
            text = text if isinstance(text, str) else ""
            if role == "user":
                if pdata.get("synthetic"):
                    # opencode's own compaction re-injection riding the user role. Kept,
                    # kinded, owned UNKNOWN — never the operator, never dropped.
                    out.append(Turn(owner=UNKNOWN, kind=_SYNTHETIC_KIND, text=text, index=index))
                else:
                    out.append(Turn(owner=USER, kind="user", text=text, index=index))
            elif role == "assistant":
                out.append(Turn(owner=ASSISTANT, kind="assistant", text=text, index=index))
            else:
                # A text part on a role this module has not met — visible, never dropped.
                out.append(Turn(owner=UNKNOWN, kind=f"text:{role or '?'}", text=text, index=index))
            continue
        if ptype == "reasoning":
            text = pdata.get("text")
            # Kept AND marked, empty body included: an absence that is recorded is recoverable.
            out.append(Turn(owner=ASSISTANT, kind=_REASONING_KIND,
                            text=text if isinstance(text, str) else "", index=index))
            continue
        if ptype == "tool":
            name = str(pdata.get("tool") or "")
            if name in _WRITE_TOOLS:
                out.append(Turn(owner=CODE, kind=name, text=name, index=index,
                                paths=_part_paths(name, pdata)))
            else:
                out.append(Turn(owner=TOOL, kind=name or "tool", text=name, index=index,
                                paths=_part_paths(name, pdata)))
            continue
        if ptype == "patch":
            files = [str(f) for f in sequence(pdata.get("files"))]
            out.append(Turn(owner=CODE, kind="patch", text="", index=index,
                            paths=tuple(dict.fromkeys(files))))
            continue
        if ptype == "file":
            source = mapping(pdata.get("source"))
            name = pdata.get("filename")
            path = source.get("path") or name
            out.append(Turn(owner=TOOL, kind="file",
                            text=str(name or ""), index=index,
                            paths=(str(path),) if path else ()))
            continue
        if ptype == _COMPACTION_KIND:
            out.append(Turn(owner=UNKNOWN, kind=_COMPACTION_KIND, text="", index=index))
            continue
        # A part type this module has not been taught — visible, never dropped. That is how a
        # format change becomes a row instead of a shortfall.
        out.append(Turn(owner=UNKNOWN, kind=f"part:{ptype or '?'}", text="", index=index))
    return out


def turns(records) -> list:
    """opencode's per-message records -> ``Turn``s, in stream order.

    One message is its parts' turns; the message itself carries no text of its own. The index a
    disagreement points at is the MESSAGE's stream position.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rec = mapping(record)
        role = str(_data(rec).get("role") or "")
        if role not in ("user", "assistant"):
            # No third role exists in the census; one appearing is a format change, and it is
            # surfaced rather than skipped past.
            out.append(Turn(owner=UNKNOWN, kind=f"message:{role or '?'}", text="", index=index))
            continue
        out.extend(_part_turns(rec, index))
    return out


def model_of(records):
    """The model this session ran on, or ``None`` — opencode's answer to the matrix's axis.

    Read from the NEWEST message carrying one: assistant records carry `modelID`/`providerID`
    (6,373/6,373), user records the same pair under `model` (843/843), so the last carrier in
    stream order reports what the session finished on (codex's last-value rule), and a session
    with no reply yet still answers.
    """
    found = None
    for record in vendor_records(records):
        rec = mapping(record)
        data = _data(rec)
        role = str(data.get("role") or "")
        if role == "assistant":
            mid, pid = data.get("modelID"), data.get("providerID")
        elif role == "user":
            model = mapping(data.get("model"))
            mid, pid = model.get("modelID"), model.get("providerID")
        else:
            continue
        if isinstance(mid, str) and mid:
            found = f"{pid}/{mid}" if isinstance(pid, str) and pid else mid
    return found


def unread(records) -> dict:
    """What this module did NOT turn into a turn, so a format change is visible rather than silent.

    ``scaffold_parts`` is the one that matters and it is not an error count: step-start/step-finish
    are skipped BY DESIGN (agent-loop scaffolding, 12,733 of 29,821 parts), and this is the number
    that lets an operator check that claim rather than trust it. An unknown part type or a third
    message role shows up here as a rising count under a name.
    """
    scaffold, unknown_parts, unknown_roles = {}, {}, {}
    for record in vendor_records(records):
        rec = mapping(record)
        role = str(_data(rec).get("role") or "")
        if role not in ("user", "assistant"):
            unknown_roles[role or "?"] = unknown_roles.get(role or "?", 0) + 1
            continue
        for part in _parts(rec):
            ptype = str(_data(part).get("type") or "")
            if ptype in _SCAFFOLD_PARTS:
                scaffold[ptype] = scaffold.get(ptype, 0) + 1
            elif ptype not in ("text", "reasoning", "tool", "patch", "file", "compaction"):
                unknown_parts[ptype or "?"] = unknown_parts.get(ptype or "?", 0) + 1
    return {"scaffold_parts": scaffold, "unknown_part_types": unknown_parts,
            "unknown_message_roles": unknown_roles}
