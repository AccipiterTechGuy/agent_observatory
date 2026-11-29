"""codex's rollout records -> owned turns. The vendor step this thread named and never started.

WHAT THIS MODULE DOES NOT DO. It does not read files — same seam as `vendor_grok` and
`vendor_binding`: the records door and the disk are different concerns, and `vendor_ingest` owns
the second.

MEASURED ACROSS ALL 481 ROLLOUT FILES (1.3 GB), NOT A SAMPLE — the trap this card has paid for
three times. `~/.codex/sessions/<yyyy>/<mm>/<dd>/rollout-*.jsonl`, 351,441 records, 33 distinct
`cli_version`s from 0.81.0-alpha.8 to 0.147.0. Every count below is from that sweep.

CODEX RECORDS EVERY CONVERSATION TWICE, AND THAT IS THIS FORMAT'S DEFINING HAZARD. Two streams sit
interleaved in one file:

    response_item   the API wire items          message / reasoning / function_call / ...
    event_msg       the TUI's own event stream  user_message / agent_message / agent_reasoning /
                                                token_count / exec_command_end / ...

They are the same conversation. 18,808 assistant `output_text` parts against 18,620
`event_msg/agent_message`; 5,880 wire user messages against 4,779 `event_msg/user_message`. A
parser that reads both reports every turn twice and every census doubles.

SO ONE STREAM HAD TO WIN, AND THE OBVIOUS CHOICE IS THE WRONG ONE. `event_msg/user_message` looks
like the better key — it is the CLI's own record of a submitted message and carries ZERO tagged
synthetic openers, where the wire stream carries 889 of them. It is also the stream that reports
ZERO on exactly the sessions this system drives:

  * codex 0.147.0 — the newest version on this box — writes NO `event_msg/user_message` at all.
    6 of 6 files at that version have none, and the newest train-worktree codex session (the
    auditor pane of run 2026-08-12_0003) has 11 wire user messages and 0 event ones.
  * `response_item/message` is present in 481 of 481 rollouts, across all 33 versions.

That is §0's rule arriving in production: an extractor keyed on the event stream would have
reported "no prompts" for the newest sessions — the only ones a live binder is ever asked about —
and reported it silently. The wire stream is the one that has never changed shape here, so the
wire stream is what this module reads. `event_msg` is skipped as a MIRROR, and `unread()` counts
what it skipped by payload type so the day an event type stops being mirrored is visible.

THE ROLE IS A TRANSPORT, NOT AN OWNER — claude's lesson, qwen's repeat, grok's third time. codex
puts three different owners behind `role`:

    role=user       5,880 prompts, of which 889 are INJECTIONS codex wrote itself (below)
    role=assistant 18,808 output_text parts  -> ASSISTANT
    role=developer  1,018 prompts            -> never the operator; permissions, collaboration_mode,
                                                model_switch and personality_spec blocks

AND CODEX HAS NO `synthetic_reason` FIELD, which is what grok gave us. The discriminator is the
text head, so `_SYNTHETIC` is a MEASURED table rather than a guess, and anything matching it is
owned UNKNOWN with codex's own word for the shape — never the operator's, never dropped:

    <environment_context>       413   cwd/shell/date, injected at session start and after a compact
    # AGENTS.md instructions    286   the repo's AGENTS.md, injected as a user turn
    <turn_aborted>              269   "the user interrupted the previous turn", written by codex
    <codex_internal_context>     16   goal-runner scaffolding
    <recommended_plugins>         6
    <subagent_notification>       3

TWO MORE SHAPES ARE REAL PROMPTS AND MUST NOT JOIN THAT TABLE. `<image>...</image>` (182) is an
attachment marker PREFIXED to text the operator typed, and `# Context from my IDE setup:` (1,331)
is the VS Code extension's context dump WRAPPING the operator's request under a
`## My request for Codex:` heading. Dropping either deletes real prompts — 1,513 of them, a
quarter of the corpus — which is grok's `<user_query>` finding with two new wrappers. They are
whole USER turns here and are unwrapped in `vendor_binding.BOILERPLATE["codex"]`, where equality
with the input ledger is what matters.

THE ENCRYPTED MAJORITY. 24,849 of 42,322 `reasoning` records carry an empty summary, a null
`content` and nothing but `encrypted_content` — 59%, where grok's equivalent dialect was 6%. They
are emitted as a visible encrypted marker rather than dropped: an absence that is recorded is
recoverable, one that is silent is not.

THE CODE AXIS IS FULLY ATTRIBUTABLE, which is unusual for this family. codex writes files through
`custom_tool_call name="apply_patch"`, whose input carries the patch envelope — 4,898 of 4,898 with
a `*** <verb> File: <path>` line, 4,756 Update / 798 Add / 149 Delete. No guessing from argument
values, and no hollow code turns.
"""
from __future__ import annotations

import json
import re

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_turns import Turn, mapping
from .vendor_turns import records as vendor_records
from .vendor_turns import sequence

#: Scaffolding: no conversation in any of them. `session_meta` is the preamble (489 records, one
#: per session plus forks), `turn_context` the per-turn settings (23,747 — and the ONLY place
#: `model` lives, see `model_of`), `world_state` an IDE state snapshot (209).
#: `token_usage_record` (codex 0.153.4, first seen 2026-09-07; in 96 of 194 rollouts since) is a
#: per-turn usage sidecar — `{timestamp, ordinal, type, payload: {usage, turn_id, …}}`, no text.
#: Left out, the provider health gate counted it unknown and every short train session tripped
#: `unknown_record_types` (6/52, 7/49 on 2026-10-02) — a permanent fall back to the screen parser.
_NO_CONVERSATION = ("session_meta", "turn_context", "world_state", "token_usage_record")

#: The TUI mirror. See the module docstring: skipping it is what stops every turn counting twice,
#: and `unread()` reports what was skipped so the decision stays measurable.
_MIRROR = "event_msg"

#: Injections codex writes into the `user` role itself. MEASURED HEADS, not guessed: matched at the
#: start of the prompt, over the 5,880 wire user prompts of the full sweep. The value is the kind
#: the turn carries, so the census names what was refused rather than reporting a hole.
_SYNTHETIC = (
    (re.compile(r"\s*<environment_context\b"), "environment_context"),
    (re.compile(r"\s*<turn_aborted\b"), "turn_aborted"),
    (re.compile(r"\s*<codex_internal_context\b"), "codex_internal_context"),
    (re.compile(r"\s*<recommended_plugins\b"), "recommended_plugins"),
    (re.compile(r"\s*<subagent_notification\b"), "subagent_notification"),
    (re.compile(r"\s*#\s*AGENTS\.md instructions for\b"), "agents_md"),
)

#: The patch envelope. DELIBERATELY GENERAL IN THE VERB: `Add`, `Update` and `Delete` are all that
#: 4,898 patches contain today, and an envelope verb this module has not seen must WIDEN the path
#: set rather than silently drop the file it names — the rule qwen's and grok's parsers carry for
#: argument keys, applied to the one place codex names a file.
_PATCH_FILE = re.compile(r"^\*\*\* ([A-Za-z][A-Za-z ]*?) File: (.+)$", re.M)

#: Where a tool call's arguments name a file: `path`, on `view_image` (233) and `_fetch_file` (3).
#: `cmd`/`command`/`workdir` are NOT path keys — a shell command line is not a file this turn
#: touched, and reading one as a path is the inference the code axis exists to avoid.
_PATH_KEYS = ("path",)

#: The tool that writes. `apply_patch` arrives as a CUSTOM tool call (4,898) — not a function call —
#: which is why the code axis is keyed on the name and not on the record type. 13 exec-family calls
#: out of 46,442 mention `apply_patch` inside a shell command line; those stay TOOL, because the
#: envelope is not in the record and inferring one from a command string is a guess.
_WRITE_TOOL = "apply_patch"

#: codex's word for a reasoning turn. Registered in `vendor_turns.HIDDEN_KINDS` (as `reasoning`,
#: shared with grok) so a consumer excludes it BY KIND.
_REASONING_KIND = "reasoning"

#: A reasoning record with no plaintext at all — 24,849 of 42,322. Visible, never dropped.
_ENCRYPTED_KIND = "encrypted"


#: codex's memory-citation trailer: `<oai-mem-citation>` wrapping `<citation_entries>` (MEMORY.md
#: line refs) and `<rollout_ids>` (other sessions' uuids). Internal provenance, never answer prose.
#: Measured over the 60 newest rollouts (2026-10-20): 102 assistant messages carry one, and all 102
#: END the message with it, the open and close tags each on a line of their own. The match is
#: anchored to whole lines so prose that QUOTES the tag inline is left alone.
_MEM_CITATION = re.compile(
    r"^[ \t]*<oai-mem-citation>[ \t]*\n.*?\n[ \t]*</oai-mem-citation>[ \t]*$", re.M | re.S)


def strip_memory_citations(text: str) -> str:
    """``text`` without its complete ``<oai-mem-citation>`` blocks (display/speech hygiene).

    Only a WHOLE block on its own lines is removed; an unclosed or inline tag stays, because a
    partial match cannot be told apart from an answer that talks about the markup. The raw
    rollout and the stored chat keep the block — this is a read-side presentation step."""
    if not text or "<oai-mem-citation>" not in text:
        return text
    return _MEM_CITATION.sub("", text).rstrip()


def _text_parts(value) -> str:
    """The `text` of a content/output list, and NOTHING else.

    283 tool-output parts are `{"type": "input_image", "image_url": "data:image/png;base64,..."}`
    and 452 user content parts are `input_image`. Joining those in would put megabytes of base64
    into a turn's text and into every char count taken over it — grok's `{type, url}` finding, one
    encoding worse.
    """
    out = []
    for part in sequence(value):
        part = mapping(part)
        if isinstance(part.get("text"), str) and part["text"]:
            out.append(part["text"])
    return "\n".join(out)


def _output_text(value) -> str:
    """A tool output, which codex ships as a str (57,028) or a list of parts (5,853)."""
    if isinstance(value, str):
        return value
    return _text_parts(value)


def _arguments(call: dict) -> dict:
    """A function call's arguments, which codex ships as a JSON STRING.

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


def _paths_of(args: dict) -> tuple:
    found = [str(args[key]) for key in _PATH_KEYS if args.get(key)]
    return tuple(dict.fromkeys(found))


def _patch_paths(patch) -> tuple:
    """The files an `apply_patch` input names, from its envelope."""
    if not isinstance(patch, str):
        return ()
    return tuple(dict.fromkeys(path.strip() for _verb, path in _PATCH_FILE.findall(patch)))


def _synthetic_kind(text: str):
    """codex's own word for an injection it wrote into the `user` role, or ``None``."""
    for pattern, kind in _SYNTHETIC:
        if pattern.match(text):
            return kind
    return None


def _message_turn(payload: dict, index: int):
    role = str(payload.get("role") or "")
    text = _text_parts(payload.get("content"))
    if role == "assistant":
        return Turn(owner=ASSISTANT, kind="assistant", text=text, index=index) if text else None
    if role == "user":
        if not text:
            return None
        kind = _synthetic_kind(text)
        if kind:
            # NOT the operator. Kept, kinded with codex's own word, owned UNKNOWN so nothing
            # downstream can render it as a typed turn — grok's `synthetic_reason` rule, reached
            # by a measured text head because codex records no such field.
            return Turn(owner=UNKNOWN, kind=kind, text=text, index=index)
        return Turn(owner=USER, kind="user", text=text, index=index)
    # `developer` (1,018) and any role this module has not met. Never the operator, never dropped.
    return Turn(owner=UNKNOWN, kind=f"message:{role or '?'}", text=text, index=index)


def turns(records) -> list:
    """codex's records -> ``Turn``s, in stream order.

    One record is one turn. A `function_call` and its `function_call_output` are two turns, which
    is how the tool axis stays attributable to the call that produced it.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype in _NO_CONVERSATION or rtype == _MIRROR:
            continue
        payload = mapping(rec.get("payload"))
        ptype = str(payload.get("type") or "")

        if rtype == "compacted":
            # codex replacing the history with its own summary. Not the operator and not a reply:
            # UNKNOWN, kinded, visible — kimi's `<system>Previous context has been compacted`
            # finding in codex's vocabulary. 274 records across 112 files.
            out.append(Turn(owner=UNKNOWN, kind="compacted",
                            text=str(rec.get("message") or ""), index=index))
            continue

        if rtype != "response_item":
            # `inter_agent_communication`, `response.done`, and whatever arrives next. UNKNOWN,
            # never dropped — that is how a format change becomes visible instead of a shortfall.
            out.append(Turn(owner=UNKNOWN, kind=rtype or "?", text="", index=index))
            continue

        if ptype == "message":
            turn = _message_turn(payload, index)
            if turn is not None:
                out.append(turn)
            continue

        if ptype == "reasoning":
            text = _text_parts(payload.get("summary")) or _text_parts(payload.get("content"))
            if text:
                out.append(Turn(owner=ASSISTANT, kind=_REASONING_KIND, text=text, index=index))
            else:
                out.append(Turn(owner=UNKNOWN, kind=_ENCRYPTED_KIND, text="", index=index))
            continue

        if ptype == "function_call":
            name = str(payload.get("name") or "")
            args = _arguments(payload)
            out.append(Turn(owner=TOOL, kind=name or "function_call", text=name, index=index,
                            paths=_paths_of(args)))
            continue

        if ptype == "custom_tool_call":
            name = str(payload.get("name") or "")
            if name == _WRITE_TOOL:
                out.append(Turn(owner=CODE, kind=name, text=name, index=index,
                                paths=_patch_paths(payload.get("input"))))
            else:
                out.append(Turn(owner=TOOL, kind=name or "custom_tool_call", text=name,
                                index=index))
            continue

        if ptype in ("function_call_output", "custom_tool_call_output"):
            out.append(Turn(owner=TOOL, kind=ptype,
                            text=_output_text(payload.get("output")), index=index))
            continue

        if ptype in ("web_search_call", "image_generation_call", "tool_search_call",
                     "tool_search_output"):
            out.append(Turn(owner=TOOL, kind=ptype, text="", index=index))
            continue

        # A payload type this module has not been taught — including `response_item/agent_message`
        # (6), the multi-agent transport. UNKNOWN, never dropped.
        out.append(Turn(owner=UNKNOWN, kind=ptype or "?", text="", index=index))
    return out


def model_of(records):
    """The model this session ran on, or ``None`` — codex's answer to the matrix's `model` axis.

    IT IS ONLY ON `turn_context`, AND THAT IS THE WHOLE FINDING. 23,747 records carry
    `payload.model` and every one of them is a `turn_context`; `session_meta` — the record a probe
    naturally reaches for, and the one that carries `cwd`, `cli_version` and `originator` — does
    NOT carry it. The recorded history of this axis is three probes that read `record["model"]` or
    `record["message"]["model"]` and reported "no model" for a CLI that has one three levels down.

    THE LAST value, not the first: 34 sessions carry a `model_switch` developer block, so a session
    that started on one model and finished on another must report what it finished on.
    """
    found = None
    for record in vendor_records(records):
        rec = mapping(record)
        if str(rec.get("type") or "") != "turn_context":
            continue
        value = mapping(rec.get("payload")).get("model")
        if isinstance(value, str) and value:
            found = value
    return found


def unread(records) -> dict:
    """What this module did NOT turn into a turn, so a format change is visible rather than silent.

    ``mirrored_event_msg`` is the one that matters and it is not an error count: the event stream is
    skipped BY DESIGN as a duplicate of the wire stream, and this is the number that lets an
    operator check that claim rather than trust it. An event payload type that stops having a wire
    twin shows up here as a rising count under a name.
    """
    seen_types, mirrored, nameless = {}, {}, 0
    known_payloads = ("message", "reasoning", "function_call", "function_call_output",
                      "custom_tool_call", "custom_tool_call_output", "web_search_call",
                      "image_generation_call", "tool_search_call", "tool_search_output")
    for record in vendor_records(records):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype == _MIRROR:
            kind = str(mapping(rec.get("payload")).get("type") or "?")
            mirrored[kind] = mirrored.get(kind, 0) + 1
            continue
        if rtype in _NO_CONVERSATION or rtype == "compacted":
            continue
        if rtype != "response_item":
            seen_types[rtype] = seen_types.get(rtype, 0) + 1
            continue
        payload = mapping(rec.get("payload"))
        ptype = str(payload.get("type") or "")
        if ptype not in known_payloads:
            seen_types[f"response_item/{ptype}"] = seen_types.get(f"response_item/{ptype}", 0) + 1
        if ptype in ("function_call", "custom_tool_call") and not payload.get("name"):
            nameless += 1
    return {"unknown_record_types": seen_types, "mirrored_event_msg": mirrored,
            "tool_calls_without_a_name": nameless}
