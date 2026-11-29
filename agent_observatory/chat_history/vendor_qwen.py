"""qwen's session JSONL -> owned turns. Vendor step 5.

WHAT THIS FILE IS FOR. Everything this card says about qwen's transcript has been inferred from
captured SCREENS. The vendor file is what qwen itself wrote down, so it settles ownership questions
the screen can only guess at — and qwen is one of the two CLIs whose live 8a row fabricated a turn
from a wrapped prompt, which is exactly the class a screen-derived transcript produces and a
vendor-derived one cannot.

THE SHAPE, DERIVED FROM THE WHOLE CORPUS RATHER THAN A SAMPLE. 143 files under
``~/.qwen/projects/<slug>/chats/*.jsonl``. A six-file sample showed only ``text`` and
``text``+``thought`` parts and would have produced a parser with no tool axis at all; the full sweep
found ``functionCall`` (268) and ``functionResponse`` (267) and a distinct ``tool_result`` record
type (267). That is the same file-set trap this card has already paid for four times, so the counts
are recorded here and `unread()` reports anything this module has not been taught.

    record types   system 1876 · assistant 395 · tool_result 267 · user 220
    message.role   user 487 · model 395
    part shapes    text 554 · text+thought 331 · functionCall 268 · functionResponse 267

TWO THINGS IT DOES NOT SHARE WITH CLAUDE, both of which a copied parser gets wrong:

  * the payload is ``message.parts``, not ``message.content`` — a Gemini-shaped envelope.
  * the assistant's role string is ``model``, not ``assistant``.

AND THE ROLE IS A TRANSPORT, NOT AN OWNER — the lesson claude's parser already carries. There are
487 ``user`` roles against 220 ``user`` records, because every ``tool_result`` rides inside a
user-roled message. Ownership is keyed on the (record type, part shape) PAIR, never on the role
alone, or 267 tool results would be attributed to the operator.
"""
from __future__ import annotations

from .chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from .vendor_turns import Turn, mapping
from .vendor_turns import records as vendor_records
from .vendor_turns import sequence

#: Record types that carry no conversation. ``system`` is qwen's own scaffolding — 1,876 of them,
#: the single commonest record in the corpus, and none is anything a person said or a model replied.
_NO_CONVERSATION = ("system",)

#: Tools whose call MEANS a file changed. This is the whole code axis: qwen records no separate
#: file-history record, so a write is only ever visible as the tool that performed it — the same
#: position kimi's parser is in, and for the same reason.
_WRITE_TOOLS = ("write_file", "replace", "edit_file", "create_file")

#: Where a functionCall's arguments name the file it touched. Recorded as a tuple because qwen has
#: not been observed to use more than one, and an unknown key must widen this list rather than be
#: guessed at from the argument values.
_PATH_KEYS = ("file_path", "path", "absolute_path", "filename")


def _part_owner(record_type: str, part: dict):
    """The owner of ONE part, from the (record type, part shape) pair.

    Returns ``None`` when the part carries no ownable text, which is different from ``UNKNOWN``:
    None means "nothing here", UNKNOWN means "something here that this module has not been taught",
    and only the second is a leak worth reporting.
    """
    if "functionCall" in part:
        call = mapping(part.get("functionCall"))
        name = str(call.get("name") or "")
        return CODE if name in _WRITE_TOOLS else TOOL
    if "functionResponse" in part:
        return TOOL
    if "text" in part:
        if record_type == "tool_result":
            return TOOL
        if record_type == "user":
            return USER
        if record_type == "assistant":
            return ASSISTANT
        return UNKNOWN
    return None


def _part_kind(part: dict) -> str:
    """qwen's OWN word for the shape, never a normalised one — a renamed vendor term hides which
    file a disagreement came from."""
    if "functionCall" in part:
        return "functionCall"
    if "functionResponse" in part:
        return "functionResponse"
    if part.get("thought"):
        return "thought"
    return "text"


def _text_of(part: dict) -> str:
    if "functionCall" in part:
        call = mapping(part.get("functionCall"))
        return str(call.get("name") or "")
    if "functionResponse" in part:
        resp = mapping(part.get("functionResponse"))
        return str(resp.get("name") or "")
    return str(part.get("text") or "")


def _paths_of(part: dict) -> tuple:
    """The files a functionCall names, from its ARGUMENTS rather than from its prose.

    A path parsed out of a tool's text is the inference the screen path already makes and gets
    wrong; the arguments are what qwen recorded itself.
    """
    if "functionCall" not in part:
        return ()
    args = mapping(mapping(part.get("functionCall")).get("args"))
    found = [str(args[k]) for k in _PATH_KEYS if args.get(k)]
    return tuple(dict.fromkeys(found))


def turns(records) -> list:
    """qwen's records -> ``Turn``s, in stream order.

    One part is one turn. A model reply that thinks and then answers is TWO turns of the same
    owner, distinguished by ``kind`` — the consumer excludes ``thought`` by kind, which it can only
    do because the kind survived.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype in _NO_CONVERSATION:
            continue
        message = mapping(rec.get("message"))
        parts = sequence(message.get("parts"))
        if not parts:
            continue
        for part in parts:
            part = mapping(part)
            owner = _part_owner(rtype, part)
            if owner is None:
                continue
            out.append(Turn(owner=owner, kind=_part_kind(part), text=_text_of(part),
                            index=index, paths=_paths_of(part)))
    return out


def unread(records) -> dict:
    """What this module did NOT understand, so a format change is visible rather than silent.

    Reports its own structural floor the way the claude parser does: a record type nobody has seen
    and a part shape nobody has seen are different failures, and lumping them would hide which one
    happened.
    """
    unknown_types, unknown_parts = {}, {}
    for record in vendor_records(records):
        rec = mapping(record)
        rtype = str(rec.get("type") or "")
        if rtype in _NO_CONVERSATION:
            continue
        message = mapping(rec.get("message"))
        parts = sequence(message.get("parts"))
        if not parts and rtype not in ("user", "assistant", "tool_result"):
            unknown_types[rtype] = unknown_types.get(rtype, 0) + 1
            continue
        for part in parts:
            part = mapping(part)
            if _part_owner(rtype, part) is UNKNOWN:
                key = f"{rtype}:{'/'.join(sorted(part))}"
                unknown_parts[key] = unknown_parts.get(key, 0) + 1
    return {"unknown_record_types": unknown_types, "unknown_part_shapes": unknown_parts}


def model_of(records):
    """The model qwen recorded for this session, or None.

    Acceptance item 8a asks for the CLI's model. This is the authoritative source for qwen's — the
    value the CLI wrote down, not one inferred from a banner on screen.

    NO COUNT IS STATED HERE ON PURPOSE. This docstring said "cannot currently record it for six of
    eight", and landing THIS function is what made that five — the stale sentence was in the
    docstring of the function that moved the number. It also survived a sweep, because the sweep
    searched the wording of the other sites ("claude and kimi", "two of eight") and this one states
    the COMPLEMENT. Search for the number, not the phrasing. The live figure is derived by
    `test_the_vendor_COVERAGE_is_derived_and_cannot_go_stale_silently`.

    WIDENED 2026-08-12, MEASURED OVER ALL 160 FILES. This read `model` and `message.model` and
    found one in 69 files. qwen writes it in a second place — `systemPayload.uiEvent.model` on
    `system` records, 783 of them — and 11 files carry ONLY that one, so the narrower version
    reported "no model" for 11 sessions that name theirs. Where both are present, 69 of 69 agree,
    which is why the second path is a widening rather than a conflict to resolve.
    """
    for record in vendor_records(records):
        rec = mapping(record)
        found = (rec.get("model") or mapping(rec.get("message")).get("model")
                 or mapping(mapping(rec.get("systemPayload")).get("uiEvent")).get("model"))
        if found:
            return str(found)
    return None
