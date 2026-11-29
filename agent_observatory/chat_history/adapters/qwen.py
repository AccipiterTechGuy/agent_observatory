"""The qwen provider Conversation adapter."""
from __future__ import annotations

import re

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde, antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# --------------------------------------------------------------------------- qwen records
#
# THE QWEN ADAPTER, AND THE MEASUREMENTS IT STANDS ON (this box, 2026-08-14, qwen 0.21.10 —
# `/home/user/.nvm/versions/node/v24.13.0/bin/qwen`, the argv the suite spawns):
#
#   * NO MINT FLAG — probed live: `qwen --help` (the FULL option list, `qwen sessions
#     --help` included) offers `-c/--continue` (most recent session for the project) and
#     `-r/--resume [id]`, both naming a PRE-EXISTING session. Nothing assigns a fresh
#     session id at spawn. Same position as codex and kimi: pending record, post-spawn
#     discovery binding.
#   * THE ENVELOPE IS CLAUDE'S OWN, measured over all 160 chat files / 3,296 records:
#     every record carries `uuid` + `sessionId` + `parentUuid` + `timestamp` (3,296/3,296);
#     `sessionId` equals the filename's uuid in 160/160 files (exactly one per file); zero
#     duplicate uuids corpus-wide; zero orphaned records (the chain is one contiguous
#     linked list per file, null parent only on the first record — 79 user + 81 system).
#     Record types are exactly `user` 288 / `assistant` 464 / `tool_result` 282 /
#     `system` 2,262 — nothing else. So qwen's answer to claude's per-record sessionId
#     gate is the SAME field, and grouping is claude's parentUuid walk, not codex's
#     sequential rule.
#   * THE QWEN TRAP (the card's headline): the payload is `message.parts`, and an
#     assistant record's parts mix `{text, thought: true}` (the model's reasoning, IN the
#     text field — 390 measured) with plain `{text}` (the visible reply, 400) in the SAME
#     record (360 records carry both). The exclusion is PER PART, on the part's own
#     `thought` flag — vendor_qwen's `_part_kind`, the vendor family's HIDDEN_KINDS
#     vocabulary. A record-level rule would leak reasoning as prose or eat the reply it
#     rides with. `functionCall` (283) and `functionResponse` (282) parts and the
#     `tool_result` record type never reach the Conversation — qwen's screen lane leaked
#     exactly those, the card notes.
#   * SUBTYPED user records ride the user record type with qwen's own marker — kimi's
#     `origin.kind != "user"` rule on qwen's typed equivalent — and the two measured subtypes
#     are NOT the same animal (re-measured 2026-08-16 over all 178 chat files / 3,550 records
#     on this box — and this is the correction this lane's reply-loss card exists for):
#       - `notification` IS qwen injecting into its own session: a `<task-notification>` about
#         its own background shell, `provenance: system`, carried by no ingress door. It opens
#         a WRAPPER group — a real turn boundary (its reply must not attach to the previous
#         operator turn), never aligned, never written — and its reply is now COUNTED by
#         `unowned_replies_qwen` so the refusal is visible rather than silent.
#       - `mid_turn_user_message` is NOT. It is a message that reached the CLI from OUTSIDE
#         while a turn was running (the operator typing, or the send-box posting, during a
#         tool call): `provenance: real_user` on 0.21.12, `systemPayload.displayText` carrying
#         the sender's words verbatim. Refusing it by TYPE made its group a wrapper and lost
#         the reply in silence — reproduced live 2026-08-16 on pane 142b0a3f1a5e and found in
#         the operator's own corpus. It now opens a REAL turn (`_turn_prompt_qwen`) and the
#         ledger decides, exactly as for every other prompt: matched → written, unmatched (a
#         crew briefing, a conveyor command — machine traffic no human door sent) → HELD with
#         a visible `no_ledger_user_turn`. The BINDER's rule (`_usable_prompt_qwen`) is
#         deliberately NOT widened with it — see `_turn_prompt_qwen`'s docstring.
#   * `provenance` — qwen's own word for who wrote a record — exists on the 0.21 line only
#     (147 `real_user` plain prompts; absent entirely on 0.18-0.20, 170 records). Believed
#     when present, never inferred from the text when absent.
#   * THE SETTLE SHAPE: 134 of 160 files END on a `system` record (ui_telemetry and
#     friends flush after the reply), so the tail check skips system records entirely.
#     The last non-system record settles the tail only when it is an assistant record
#     carrying a visible text part AND no functionCall — turn-ending compositions measured:
#     (text, thought) 213, (text) 33, and (functionCall, text, thought) 4 which is
#     mid-tool narration, NOT an ending. qwen has no close record (an interrupted turn is
#     the completed shape minus its final text), so it keeps the generic stall release —
#     claude and codex's position, the opposite of kimi's.
#   * FD EVIDENCE IS TRANSIENT, NOT HELD — measured live on 0.21.10 (0.1s /proc poll
#     through a turn): between writes the pane's process tree holds NO chat fd; DURING the
#     reply flush it holds the chat JSONL itself. So discovery matches fd targets under
#     `*/.qwen/projects/*/chats/*.jsonl`: exactly one = binding evidence (corroborated by
#     the first record's sessionId equalling the filename — 160/160 — AND by the file
#     yielding a usable prompt, see the next bullet); zero is the steady
#     state between writes and is NEVER a verdict — the ledger binder owns the timeout,
#     and ambiguity is a permanent visible fallback, never a guess. The card's named risk
#     stands ON BOTH PATHS: a large share of qwen session files carry NO user prompt at all
#     (the calibration-scratch directories are pure machine sessions), so a prompt-less
#     file is UNBINDABLE — on the fd path by an explicit gate, on the ledger path by the
#     bind-door guard below (a BOUND is converted to UNBINDABLE). The guard asks
#     `_usable_prompt_qwen`'s typed rule — subtyped machine injections and wrappers count
#     for nothing, exactly the prompts the grouper could ever align — and, on the ledger
#     path, requires those prompts to ALIGN with this pane's usable sends as an ordered
#     subsequence (a shared steer text must not bind a file whose real prompts are someone
#     else's). The absence waits on the fd path (the first user record may still be
#     mid-first-write) and is terminal at the bind timeout, never a bind on the fd
#     evidence alone. The BINDER's candidate extractor stays flattened — its measured
#     contract, and what its prefix matching needs for qwen's steer-mid-turn sessions.

#: The whole record-type census, restated as a set (the health gate needs membership, not
#: counts — codex's `_KNOWN_PAYLOAD_TYPES` rule). Anything else counts toward the shared
#: unknown threshold: one novel sidecar must not freeze the lane, a format shift must.
_KNOWN_RECORD_TYPES_QWEN = frozenset({"user", "assistant", "tool_result", "system"})


def _qwen_parts(rec) -> list:
    """The record's `message.parts` as dicts — qwen's Gemini-shaped payload envelope."""
    message = rec.get("message")
    if not isinstance(message, dict):
        return []
    return [p for p in (message.get("parts") or []) if isinstance(p, dict)]


#: A part-leading orphan `</think>` (optionally the whole part). See `_visible_text_qwen`.
_ORPHAN_THINK_CLOSE = re.compile(r"\A\s*</think>\s*")


def _visible_text_qwen(part: dict) -> str:
    """A part's VISIBLE text, or "" — THE QWEN TRAP, mechanised at the part level.

    A `{text, thought: true}` part is the model's own reasoning recorded in the text field
    (390 measured); rendering it as a reply is the exact defect this card exists to retire.
    The flag — never the text's content — decides. `functionCall`/`functionResponse` parts
    carry no visible text by construction.
    """
    if part.get("thought") or "functionCall" in part or "functionResponse" in part:
        return ""
    text = part.get("text")
    if not isinstance(text, str):
        return ""
    # A reasoning model served through qwen closes its thinking with a literal `</think>`,
    # and qwen records that marker in an UNFLAGGED text part of its own — it is the tail of
    # the hidden reasoning, not a reply (live 2026-10-02, train run 2026-10-02_0018: the
    # Conversation opened "</think> I'll build a worm…"). A part that is nothing but the tag
    # is dropped, and an orphan closing tag at the head of a part is cut. Anything else —
    # including a reply that QUOTES the tag mid-sentence — is left exactly as written.
    return _ORPHAN_THINK_CLOSE.sub("", text, count=1) if _ORPHAN_THINK_CLOSE.match(text) else text


def _prompt_text_qwen(rec) -> str:
    """The joined visible text of a user record — the prompt as the operator typed it."""
    return "\n".join(t for t in (_visible_text_qwen(p) for p in _qwen_parts(rec)) if t)


def _usable_prompt_qwen(rec) -> str:
    """The operator's own words out of a user record, or "" for machine/wrapper traffic.

    TYPED FIRST: a user record carrying a `subtype` (`mid_turn_user_message`,
    `notification`) is qwen injecting into its own session — kimi's `origin.kind` rule on
    qwen's marker, and the only door the `<task-notification>`-shaped traffic needs.
    THEN the vendor lane's measured text filter (`BOILERPLATE["qwen"]`) strips our own
    `<…>` wrappers, exactly the filter the binder's qwen row was measured against.
    """
    if rec.get("type") != "user" or rec.get("subtype"):
        return ""
    usable = vendor_binding.usable_prompts([_prompt_text_qwen(rec)], "qwen")
    return usable[0] if usable else ""


#: qwen's subtype for a message that reached the CLI from OUTSIDE while a turn was already
#: running. It is NOT qwen talking to itself — see `_turn_prompt_qwen`.
_MID_TURN_SUBTYPE = "mid_turn_user_message"

#: qwen's own delivery envelope around such a message on the 0.18 line (measured verbatim).
#: `systemPayload.displayText` carries the un-enveloped text on both recorded shapes and is
#: the door `_display_text_qwen` uses; this is its belt, for a record that carries no
#: displayText at all — a measured literal, never a guessed pattern.
_MID_TURN_ENVELOPE = "\n[User message received during tool execution]: "

#: qwen's OWN word for who wrote a record (`provenance`, on the 0.21 line — absent entirely on
#: 0.18-0.20, where 170 of the corpus' plain user records carry no such key). Measured over all
#: 178 chat files on this box, 2026-08-16: `real_user` on 151 plain prompts AND on both 0.21.12
#: `mid_turn_user_message` records; `system` on the 0.21.12 `notification`; `assistant_output`
#: and `tool_result` elsewhere. It is grok's `synthetic_reason` rule in qwen's vocabulary —
#: typed evidence, believed when present, never inferred from the text when absent.
_REAL_USER_QWEN = "real_user"


def _display_text_qwen(rec) -> str:
    """A subtyped user record's `systemPayload.displayText` — qwen's own un-enveloped copy of
    the message, which is what the sender actually sent.

    Why not `message.parts` for these: on 0.18.4 the part text carries qwen's delivery envelope
    (`"\\n[User message received during tool execution]: "` prepended, measured), and the ledger
    committed the message WITHOUT it, so the enveloped text matches no ledger turn under
    `_prompt_matches_ledger`'s equality door. 0.21.12 records the bare text in both places, so
    the two agree there; the fallback keeps the older shape working when displayText is absent.
    """
    payload = rec.get("systemPayload")
    text = payload.get("displayText") if isinstance(payload, dict) else None
    if isinstance(text, str) and text.strip():
        return text
    body = _prompt_text_qwen(rec)
    head = _MID_TURN_ENVELOPE.strip("\n")
    return body.split(head, 1)[1] if head in body else body


def _turn_prompt_qwen(rec) -> str:
    """THE GROUPER'S prompt rule — deliberately ONE door wider than the binder's
    `_usable_prompt_qwen` above, and the difference is this card's fix.

    A `mid_turn_user_message` is qwen's record of a message that arrived from OUTSIDE while a
    turn was still running — the operator typing into the pane, or the send-box posting, while
    a tool executes. qwen never authors one: measured on 0.21.12 it carries
    `provenance: real_user`, and its `systemPayload.displayText` is the sender's words verbatim.
    Treating it as a machine injection made its group a WRAPPER, and a wrapper group's reply is
    never written — so the CLI answered the operator, rendered the answer on screen, recorded it
    in the chat file, and the Conversation showed the prompt with no reply under it, with
    `effective_source=provider`, `fallback_reason=""` and nothing held. Live repro, pane
    142b0a3f1a5e 2026-08-16 10:53:33 (send-box prompt delivered during a `run_shell_command`):
    record 21 is the prompt, record 23 is "A lighthouse shines a bright light…", and the served
    Conversation carried three prompts and two replies. The same shape sits in the operator's
    own corpus (crew session 6c7f24d5, 209 chars of reply prose owned by no served turn).

    So the TYPE decides only that this is a real turn boundary; whether its reply may be written
    stays the LEDGER's call, unchanged — the coordinator aligns this prompt like any other, and
    a mid-turn message no ledger door ever sent (a crew briefing, a conveyor command — machine
    traffic that declares no human source) finds no ledger turn and is HELD with a visible
    `no_ledger_user_turn`. Fail-closed both ways: never a reply without its own durable user
    turn, and never a silent drop.

    `notification` and every future subtype stay refused: qwen writes those itself (the measured
    one is `provenance: system`, a `<task-notification>` about its own background shell) and no
    ingress door ever carried them. So does any record whose `provenance` is present and is not
    `real_user` — qwen's own word for "not the operator", believed over the subtype.

    WHY THE BINDER'S RULE IS NOT WIDENED WITH IT. `_usable_prompt_qwen` answers a different
    question — "can this file, on its own, be recognised as an interactive session of THIS
    pane?" — and a mid-turn message is not evidence for that: it is exactly the shape a crew
    engine's write leaves in a machine-driven session, and binding a file whose only prompts are
    those would trade a working screen Conversation for an empty provider one (the risk
    `discover_qwen_binding` and `_ledger_decide_qwen` name, with reworks #3-#6 measured against
    the narrower rule). The grouper asks "is this a real turn boundary?", and there the answer
    is yes.
    """
    if rec.get("type") != "user":
        return ""
    provenance = rec.get("provenance")
    if isinstance(provenance, str) and provenance and provenance != _REAL_USER_QWEN:
        return ""
    if rec.get("subtype") != _MID_TURN_SUBTYPE:
        return _usable_prompt_qwen(rec)
    usable = vendor_binding.usable_prompts([_display_text_qwen(rec)], "qwen")
    return usable[0] if usable else ""


def group_turns_qwen(records) -> list:
    """qwen chat records → ordered logical turns, same group shape as claude's grouper.

    THE parentUuid WALK — qwen's envelope is claude's (zero orphans measured), so ownership
    propagates down the chain in one pass: EVERY user record opens a group (a real prompt
    ``wrapper=False``; a machine injection, a wrapper text or a textless one
    ``wrapper=True`` — kimi's machine-turn rule: the boundary is real, the content is not
    conversation), and every later record inherits the group its parent belongs to —
    `system` and `tool_result` records included, which is how an assistant reply chained
    behind telemetry and tool results stays with ITS prompt. The reply is the chain's
    visible text parts in stream order, each keyed on its record's own `uuid`. A record
    whose parent is unknown (pre-prompt scaffolding) is left out rather than guessed in —
    claude's unknown-parent rule, unchanged, and `unowned_replies_qwen` below is what stops
    that exclusion from ever costing a reply in silence.

    WHICH PROMPTS OPEN A REAL TURN IS `_turn_prompt_qwen`'s CALL, not the binder's
    (2026-08-16, this lane's reply-loss card): a mid-turn message is somebody's real prompt,
    so its reply is the ledger's decision to make rather than a silent drop. `text_indexes`
    records which FILE ROWS the group's reply text came from — claude's own occurrence key,
    and what the drop census below is keyed on (a uuid can repeat; a row cannot).
    """
    from chat_history import provider_adapters as _root
    owner: dict = {}
    groups: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        uid = rec.get("uuid") if isinstance(rec.get("uuid"), str) else None
        parent = rec.get("parentUuid") if isinstance(rec.get("parentUuid"), str) else None
        if rec.get("type") == "user":
            usable = _root._turn_prompt_qwen(rec)
            group = {"prompt_uuid": uid or f"index:{index}", "seq": len(groups),
                     "texts": [], "uuids": [], "blocks": [], "last_index": index,
                     "text_indexes": [], "prompt_text": usable, "wrapper": not bool(usable)}
            groups.append(group)
            if uid:
                owner[uid] = group
            continue
        group = owner.get(parent)
        if group is None:
            continue
        if uid:
            owner[uid] = group
        group["last_index"] = index
        if rec.get("type") != "assistant":
            continue
        for part in _qwen_parts(rec):
            text = _visible_text_qwen(part)
            if not text.strip():
                continue
            group["texts"].append(text)
            group["blocks"].append((uid, text))
            if uid and uid not in group["uuids"]:
                group["uuids"].append(uid)
            if not group["text_indexes"] or group["text_indexes"][-1] != index:
                group["text_indexes"].append(index)
    return groups


def unowned_replies_qwen(records, groups) -> list:
    """``[(uuid, text)]`` for the visible reply text NO WRITABLE TURN carries — this lane's
    remaining silent drops, made countable (claude's `unowned_replies` hook, qwen's rows).
    ``groups`` must be `group_turns_qwen(records)` over THIS record list.

    Two exclusions are correct and stay; what was wrong is that neither could be SEEN:

      * a record whose parentUuid chain reaches no prompt (the grouper's unknown-parent rule).
        Zero occurrences over all 178 chat files on this box, 2026-08-16 — qwen's chain is one
        contiguous linked list per file, no record names a parent written later, and no uuid
        repeats — which is why the walk stays a single forward pass instead of being rebuilt on
        claude's full-file index. Counted anyway: what makes it safe to leave alone is that it
        can no longer happen quietly.
      * a WRAPPER group's reply — `notification` traffic, qwen's `<task-notification>` about its
        own background shell. Its prompt is not anybody's message and aligns to no ledger turn,
        so its reply may never be quoted as the answer to one; but the CLI did say it and did
        render it, so the payload NAMES it instead of dropping it. Live: pane 142b0a3f1a5e's
        "Background sleep finished cleanly (exit 0). All done."

    Reply text a WRITABLE turn carries is excluded whether it is written or held — the hold
    half of `hold_reason` already speaks for those, and a reason that cries wolf is worth no
    more than the silence it replaced.
    """
    owned = {i for g in groups if not g["wrapper"] for i in (g.get("text_indexes") or [])}
    out: list = []
    for index, rec in enumerate(records):
        if index in owned or not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        texts = [t for t in (_visible_text_qwen(p) for p in _qwen_parts(rec)) if t.strip()]
        if not texts:
            continue
        uid = rec.get("uuid") if isinstance(rec.get("uuid"), str) else None
        out.append((uid, "\n\n".join(texts)))
    return out


def tail_ends_on_text_qwen(records) -> bool:
    """True when the file's last MEANINGFUL record is an assistant record carrying visible
    text and no functionCall — the shape a finished qwen turn ends on.

    `system` records answer nothing and are skipped (134/160 files END on one — telemetry
    flushes after the reply). A trailing `user` record means the reply has not arrived; a
    trailing `tool_result` or a functionCall-carrying assistant record means mid-tool —
    narration before the call is not the ending (4 measured turn tails carry all three of
    functionCall/text/thought). A thought-only assistant record is thinking in flight."""
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "system":
            continue
        if rtype != "assistant":
            return False                    # user: reply pending; tool_result: mid-tool
        parts = _qwen_parts(rec)
        if any("functionCall" in p for p in parts):
            return False                    # narrated or not, a tool call is in flight
        return any(_visible_text_qwen(p).strip() for p in parts)
    return False


def _part_shape_known_qwen(rtype: str, part: dict) -> bool:
    """The measured (record type, part shape) pairs — anything else is format drift.

    text on user/assistant (the `thought` flag is an ASSISTANT shape — 390 measured, zero
    on user); functionCall on assistant; functionResponse on tool_result. A part with none
    of the three keys is a shape nobody has seen — counted, so a flood trips the gate.
    """
    if "functionCall" in part:
        return rtype == "assistant"
    if "functionResponse" in part:
        return rtype == "tool_result"
    if "text" in part:
        if rtype not in ("user", "assistant"):
            return False
        return not part.get("thought") or rtype == "assistant"
    return False


def format_health_qwen(records, session_id: str) -> str:
    """"" when the chat file is the shape this build knows; otherwise the diagnostic string.

    claude's per-record gate, field-for-field on qwen's identical envelope: every user and
    assistant record must carry a non-empty `uuid` and `sessionId` and the `parentUuid` KEY
    (3,296/3,296 measured), and the sessionId must equal the bound one (it equals the
    filename in 160/160 files — the bind-time corroboration below re-proves it). An EMPTY
    or missing field is exactly as unbindable as a mismatch — claude's fail-closed rule.
    Unknown record types and unmeasured part shapes trip the shared count-and-fraction
    threshold; `system` records skip the part gate (their payload is `systemPayload`, never
    `message.parts`).
    """
    total = unknown = 0
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        rtype = rec.get("type")
        if rtype not in _KNOWN_RECORD_TYPES_QWEN:
            unknown += 1
            continue
        if rtype in ("user", "assistant"):
            for key in ("uuid", "sessionId"):
                value = rec.get(key)
                if not (isinstance(value, str) and value):
                    return f"required_identifier_missing:{key}"
            if "parentUuid" not in rec:
                return "required_identifier_missing:parentUuid"
            sid = rec["sessionId"]
            if session_id and sid != session_id:
                return f"session_id_mismatch:{sid[:8]}!={session_id[:8]}"
        if rtype == "system":
            continue
        for part in _qwen_parts(rec):
            if not _part_shape_known_qwen(rtype, part):
                unknown += 1
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def record_when_qwen(records, group):
    """The turn's own moment: the newest record-level `timestamp` (ISO Z, claude's exact
    shape) among the group's member records, localised."""
    if not group["uuids"]:
        return None
    members = set(group["uuids"])
    newest = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if rec.get("uuid") in members and isinstance(rec.get("timestamp"), str):
            newest = rec["timestamp"]
    if not newest:
        return None
    try:
        return datetime.fromisoformat(newest.replace("Z", "+00:00")).astimezone()
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ qwen binding: discovery

#: The declared on-disk shape as a matchable absolute-path pattern — `FORMATS["qwen"]`'s own
#: pattern made absolute-tolerant, so a match is recognisably a qwen chat and never the
#: billing data (`~/.qwen/usage/*.jsonl` — the trap that pattern's docstring names) or
#: MEMORY.md (held alongside the chat mid-flush, measured live).
_CHAT_ABS = "*/.qwen/projects/*/chats/*.jsonl"


def qwen_session_fds(pid) -> dict | None:
    """The qwen session evidence held open in the pane's process tree:
    ``{"chats": [abs chat JSONL paths]}``, de-duplicated.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from
    an empty list, which means the tree was walked and holds nothing RIGHT NOW. The
    distinction matters double for qwen: 0.21.10 holds the chat fd only DURING a flush
    (measured live through a turn at 0.1s poll), so empty is the steady state of a healthy
    pane, never a verdict — only the bind timeout may end the wait, via the ledger binder.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    tree = _process_tree_pids(pid)
    if not tree:
        return None
    chats = []
    for member in tree:
        for target in _held_paths(member):
            if target.endswith(_DELETED_SUFFIX):
                continue
            if fnmatch.fnmatch(target, _CHAT_ABS) and target not in chats:
                chats.append(target)
    return {"chats": chats}


def held_session_ids_qwen(pane: dict):
    """The session ids (chat filenames) the pane's process tree advertises RIGHT NOW — the
    restart re-attach re-verification surface. ``None`` = could not enumerate; empty set =
    enumerated, nothing held (qwen's STEADY STATE between flushes — a real state, no
    verdict); a non-empty set that excludes the recorded session id is positive evidence
    the pane's live session moved."""
    from chat_history import provider_adapters as _root
    held = _root.qwen_session_fds(pane.get("pid"))
    if held is None:
        return None
    return {os.path.basename(p)[:-len(".jsonl")] for p in held["chats"]}


def _record_session_id(path: str):
    """The session id a chat file's own records name — the first `sessionId` found (every
    record carries one, 3,296/3,296 measured). Read through the family's tolerant reader:
    this is BINDING evidence, not the per-tick writer path — a torn early write means 'not
    yet bindable', never 'bad file'."""
    try:
        records = vendor_ingest.read_records(path)
    except Exception:  # noqa: BLE001
        return None
    for rec in records:
        if isinstance(rec, dict):
            sid = rec.get("sessionId")
            if isinstance(sid, str) and sid:
                return sid
    return None


def _bind_chat_path(path: str, via: str, *, conflict: str) -> dict:
    """The bind verdict for one chat file: its records' own session id, which must EQUAL
    the filename (160/160 measured) — the bind-time corroboration, qwen's answer to codex's
    session_meta check. A wait while the file is still mid-first-write; a refusal when the
    records name a DIFFERENT session — positive contradictory evidence, never an averaged
    guess."""
    sid = _record_session_id(path)
    if sid is None:
        return {"wait": "chat_meta_not_readable_yet"}
    if sid != os.path.basename(path)[:-len(".jsonl")]:
        return {"fallback": conflict}
    return {"bind": {"transcript_path": _tilde(path), "session_uuid": sid, "via": via}}


def _qwen_prompts_of(path: str) -> list:
    """A candidate chat file's user prompts, for the binder: the format's own measured
    extractor (keyed on the RECORD type — every tool_result rides a user-roled message, and
    binding on the role would hand the binder hundreds of tool outputs as 'prompts').

    THE BINDER'S CONTRACT, NOT THE LANE'S. This flattens every user record to its text —
    subtyped machine injections included — which is what `vendor_binding`'s qwen row was
    measured against, AND what its prefix matching needs: a real interactive session's
    ledger key interleaves plain prompts with mid-turn steers (qwen records a steer as a
    `mid_turn_user_message`), so a type-filtered candidate sequence would drift out of step
    at the first steer and condemn healthy panes. The machine-session refusal lives at the
    bind door: the fd gate refuses by `_usable_prompts_of_chat` directly, and the ledger
    decide converts a BOUND on a lane-prompt-less file to UNBINDABLE (reworks #1-#3).
    """
    try:
        return list(vendor_ingest.FORMATS["qwen"].prompts(vendor_ingest.read_records(path)))
    except Exception:  # noqa: BLE001
        return []


def _usable_prompts_of_chat(path: str) -> list:
    """A candidate chat file's LANE-usable operator prompts — `_usable_prompt_qwen`'s typed
    rule per record (the subtype door, then the wrapper filter). The fd gate's question is
    'could this file, ON ITS OWN, be recognised as an interactive session of this pane'; a
    file whose only user records are machine injections is as unalignable as a prompt-less
    one. Read through the family's tolerant reader: binding evidence, not the per-tick writer
    path.

    NARROWER THAN THE GROUPER'S RULE BY ONE DOOR, on purpose (2026-08-16): the grouper opens
    a real turn for a `mid_turn_user_message` and lets the ledger decide it, while this gate
    still refuses one — a mid-turn message is exactly the shape a crew engine's write leaves
    in a machine-driven session, and binding a file whose only prompts are those would trade
    a working screen Conversation for an empty provider one. `_turn_prompt_qwen`'s docstring
    carries the full reasoning."""
    try:
        records = vendor_ingest.read_records(path)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        usable = _usable_prompt_qwen(rec)
        if usable:
            out.append(usable)
    return out




def _lane_prompts_align_in_prefix(path: str, usable_sends) -> bool:
    """The bind-door OCCURRENCE check: does the candidate hold lane-usable evidence inside
    the prefix the binder's match actually covers?

    The flattened binder's match is POSITIONAL — and it is positional over the FILTERED
    sequence: `vendor_binding.bind` runs `usable_prompts` over both the candidate's texts
    and the ledger's sends before matching, so a `<task-notification>` wrapper occupies NO
    binder position on either side (rework #6's finding — the window must be built over
    the same filtered sequence, or a healthy wrapper-then-prompt session is refused). This
    check rebuilds THAT sequence — every text part of every user record, in stream order,
    kept only when the binder's own filter keeps it — with the record beside each surviving
    occurrence, windows it to the matched prefix (``min(len(filtered), len(key))``), and
    requires (a) at least one LANE-usable record inside the window and (b) the window's
    typed prompts aligning to the ledger as an ordered subsequence. A match riding ENTIRELY
    on subtyped machine records inside the prefix has no typed evidence within it — the
    only typed occurrence lying BEYOND the prefix would recycle a ledger occurrence the
    machine record already occupies (rework #5's finding), and that is a confident wrong
    bind, not a session of this pane's."""
    try:
        records = vendor_ingest.read_records(path)
    except Exception:  # noqa: BLE001
        return False
    occurrences = []          # [(record, folded_text)] — the binder's FILTERED candidate
    for rec in records:       # sequence, the record kept beside each surviving occurrence
        if not isinstance(rec, dict) or rec.get("type") != "user":
            continue
        for part in _qwen_parts(rec):
            text = part.get("text")
            if not isinstance(text, str):
                continue
            kept = vendor_binding.usable_prompts([text], "qwen")
            if kept:
                occurrences.append((rec, kept[0]))
    window = occurrences[:min(len(occurrences), len(usable_sends))]
    typed = [usable for usable in (_usable_prompt_qwen(rec) for rec, _ in window) if usable]
    return bool(typed) and _ordered_subsequence(typed, usable_sends)


def _windowed_chat_candidates(since_epoch) -> list:
    """qwen chat files modified at or after ``since_epoch`` — the fallback binder's
    candidate set. Same honest narrowing as codex's: the pane's own chat was necessarily
    written inside its lifetime; the stale same-`hi` stubs (57% full-sequence collision,
    measured in `vendor_binding`'s qwen row) were not. Corroboration is then trivially the
    windowed set itself."""
    if since_epoch is None:
        return []
    try:
        paths = vendor_ingest.FORMATS["qwen"].files()
    except Exception:  # noqa: BLE001
        return []
    return vendor_ingest.written_within(paths, since=since_epoch)


def discover_qwen_binding(pane: dict, record: dict, *, age_s: float,
                          timeout_s: float) -> dict:
    """The qwen binding decision for one unbound pane. Never raises; never guesses.

    Same door shapes as codex's and kimi's: ``{"bind": …}`` persisted durably,
    ``{"fallback": reason}`` permanent and visible, ``{"wait": why}`` costs a report line.

    THE PRIORITY IS THE CARD'S, mapped onto what 0.21.10 actually holds: (a) a mint is DEAD
    (probed: `-c`/`-r` are resume-only); (b) open-fd discovery — the chat JSONL the pane's
    process tree holds open DURING a flush (the only time qwen holds it — measured live).
    Exactly one chat binds, corroborated by the records' own sessionId equalling the
    filename — AND by the file yielding a LANE-usable prompt. THE CARD'S NAMED RISK APPLIES
    ON THIS PATH TOO: a large share of qwen session files carry NO operator prompt at all
    (machine-driven sessions — pure telemetry, or user records that are all subtyped
    injections like the measured `mid_turn_user_message`), and such a file is UNBINDABLE —
    the ledger alignment door could never
    match a provider prompt to a ledger turn, so binding it would hold every reply forever
    behind an empty Conversation. The file may still be mid-first-write (the first user
    record lands with the first exchange), so the absence WAITS; the bind timeout makes it
    terminal — a permanent visible screen fallback, never a bind on the fd evidence alone.
    More than one chat is separated by the ledger binder or refused, never averaged;
    (c) the ledger prompt binder — `vendor_binding`'s own decision function — at the bind
    timeout over mtime-windowed chat candidates. AMBIGUOUS and UNBINDABLE are both
    permanent visible fallbacks. An empty ledger key is a
    pane nobody has typed into yet, and it waits until the timeout makes it terminal.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    held = _root.qwen_session_fds(pane.get("pid"))
    if held is not None:
        chats = held["chats"]
        if len(chats) == 1:
            outcome = _bind_chat_path(chats[0], via="fd",
                                      conflict="fd_discovery_conflict:filename_vs_record")
            if "bind" not in outcome:
                return outcome
            # THE GATE USES THE LANE'S TYPED RULE, not the binder's flattened extractor:
            # `_usable_prompt_qwen` refuses subtyped machine injections by TYPE (their text
            # passes the wrapper filter — rework #2's measured mid_turn_user_message) and
            # wrappers by TEXT, which is exactly the set of prompts the grouper would ever
            # align to a ledger turn.
            usable = _usable_prompts_of_chat(chats[0])
            if usable:
                return outcome
            # The one held chat yields no usable prompt. Never a bind (above); a wait while
            # the first user record may still be in flight; terminal at the timeout.
            if age_s >= timeout_s:
                return {"fallback": f"fd_bind:{vendor_binding.UNBINDABLE}"}
            return {"wait": "no_usable_prompts_yet"}
        if chats:
            # More than one chat advertised in ONE process tree — two qwens in one pane, a
            # reused pid. The prompts decide if they can; the binder refuses ties, and with
            # no usable key yet there is nothing to decide with, so it waits for one.
            return _ledger_decide_qwen(pane_id, record, chats, via="fd+ledger",
                                       prefix="fd_discovery_ambiguous",
                                       final=age_s >= timeout_s)
    elif age_s < timeout_s:
        return {"wait": "proc_unreadable"}
    # No evidence held (qwen's steady state between flushes) or, past the timeout, an
    # unreadable /proc: the ledger binder owns the verdict over the chats written inside
    # this pane's lifetime.
    if record.get("prompt_authority") == "orchestrator":
        # A crew/train pane has no ledger key and its binding window never opens: live
        # 2026-10-02 (train run 2026-10-02_0017) the pane stayed unbound while its chat file,
        # naming the pane's own cwd in every record, already held the briefing and two replies.
        return _window_decide_qwen(pane_id, record)
    if age_s < timeout_s:
        return {"wait": "no_session_evidence_held_yet"}
    return _ledger_decide_qwen(pane_id, record, None, via="ledger", prefix="ledger_bind",
                               final=True)


#: pane_id -> the chat path the previous tick's window evaluation found unique. A window bind
#: commits only when two consecutive ticks agree (kimi's stability rule: one snapshot of a
#: lazily-flushed store is not uniqueness). Process-local: a restart re-confirms.
_QWEN_WINDOW_MEMO: dict = {}


def _chat_first_record(path: str):
    """The first complete record of a chat file, or None while it is still mid-first-write."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None
    return None


def _window_decide_qwen(pane_id: str, record: dict) -> dict:
    """The chat of an ORCHESTRATOR-driven pane, decided without a ledger key or a held fd: the
    chat file written inside this pane's lifetime whose own records name this pane's cwd,
    whose first record is not older than the pane, claimed by no other registry row. Exactly
    one binds, after two agreeing ticks; an unreadable candidate is uncertainty and waits;
    the filename-vs-record session corroboration is `_bind_chat_path`'s, unchanged."""
    from chat_history import provider_session_registry as _registry
    minted = _epoch(record.get("minted_epoch"))
    if minted is None:
        minted = _epoch(record.get("minted_at"))
    cwd = str(record.get("cwd") or "")
    if minted is None or not cwd:
        return {"wait": "orchestrator_window_unscoped"}
    try:
        claimed = {str(rec.get("session_uuid")) for pid, rec in _registry.pane_records().items()
                   if pid != pane_id and rec.get("cli") == "qwen" and rec.get("session_uuid")}
    except Exception:  # noqa: BLE001 — unreadable evidence is uncertainty, never permission
        return {"wait": "orchestrator_window_unreadable"}
    free = []
    for path in _windowed_chat_candidates(minted - 2.0):
        if os.path.basename(path)[:-len(".jsonl")] in claimed:
            continue
        first = _chat_first_record(path)
        if first is None:
            return {"wait": "chat_meta_not_readable_yet"}
        try:
            same = os.path.realpath(str(first.get("cwd") or "")) == os.path.realpath(cwd)
        except (OSError, ValueError):
            same = False
        born = _epoch(str(first.get("timestamp") or "").replace("Z", "+00:00"))
        if not same or born is None or born < minted - 2.0:
            continue
        free.append(path)
    if len(free) != 1:
        _QWEN_WINDOW_MEMO.pop(str(pane_id), None)
        return {"wait": "orchestrator_window_empty" if not free
                else f"orchestrator_window_ambiguous:{len(free)}"}
    if _QWEN_WINDOW_MEMO.get(str(pane_id)) != free[0]:
        _QWEN_WINDOW_MEMO[str(pane_id)] = free[0]
        return {"wait": "orchestrator_window_confirming"}
    return _bind_chat_path(free[0], via="window",
                           conflict="window_bind_conflict:filename_vs_record")


def _ledger_decide_qwen(pane_id: str, record: dict, paths, *, via: str, prefix: str,
                        final: bool) -> dict:
    """Run `vendor_binding.bind` over ``paths`` (or the mtime-windowed filesystem set when
    ``paths`` is None) and translate its verdict into a discovery outcome.

    THE CANDIDATES STAY ON THE BINDER'S MEASURED CONTRACT (the flattened extractor —
    `vendor_binding`'s qwen row was taken against it, and its prefix matching NEEDS the
    subtyped records in place: qwen records a mid-turn steer as a `mid_turn_user_message`,
    so a real interactive session's ledger key interleaves plain prompts and steers, and a
    candidate sequence filtered by TYPE would drift out of step at the first steer and
    condemn healthy panes). The machine-session refusal lives at the BIND door instead:
    `_lane_prompts_align_in_prefix` replays the binder's own occurrence sequence with the
    records beside it and requires LANE-usable evidence INSIDE the matched prefix — a file
    with none (a machine session, rework #3), typed prompts that are someone else's
    (rework #4), or typed evidence only BEYOND the prefix (recycling a ledger occurrence a
    machine record already occupies, rework #5) all convert to UNBINDABLE — closed without
    moving the binder's measured input.
    """
    from chat_history import provider_adapters as _root
    try:
        key = vendor_ingest.ledger_sends(pane_id)
    except Exception:  # noqa: BLE001 — a binding defect must never stall the coordinator tick
        log.exception("qwen ledger key read failed for pane %s", pane_id)
        key = None
    if key is None:
        return {"fallback": f"{prefix}:ledger_unreadable"} if final else {
            "wait": "ledger_unreadable"}
    sends = list(key.sends)
    try:
        usable = vendor_binding.usable_prompts(sends, "qwen")
    except ValueError:
        usable = []
    if not usable:
        # No key, no verdict: a pane with nothing typed (or only wrappers) must not be
        # condemned by a binder that was given nothing to match. ``final`` makes it terminal.
        return {"fallback": f"{prefix}:{vendor_binding.UNBINDABLE}"} if final else {
            "wait": "no_usable_prompts_yet"}
    if paths is None:
        since = _epoch(getattr(key, "since", None))
        if since is None:
            since = _epoch(record.get("minted_at"))
        paths = _root._windowed_chat_candidates(since)
    candidates = {p: _qwen_prompts_of(p) for p in paths}
    verdict = vendor_binding.bind(candidates, sends, cli="qwen", corroborated=list(paths))
    if verdict.status == vendor_binding.BOUND:
        outcome = _bind_chat_path(verdict.session, via=via,
                                  conflict=f"{prefix}:record_conflict:filename_vs_record")
        if "bind" not in outcome:
            return outcome
        if _lane_prompts_align_in_prefix(verdict.session, usable):
            return outcome
        # THE GUARD, ON OCCURRENCES INSIDE THE MATCHED PREFIX (rework #5): the flattened
        # binder's match is positional, so the lane-usable evidence must live inside the
        # prefix the verdict actually rests on — a machine session (rework #3), a file
        # whose typed prompts are someone else's (rework #4), and a match that recycles a
        # ledger occurrence already occupied by a machine record all convert to
        # UNBINDABLE — permanent and visible, never a bind the alignment door would starve.
        return {"fallback": f"{prefix}:{vendor_binding.UNBINDABLE}"}
    return {"fallback": f"{prefix}:{verdict.status}"}


QWEN = Adapter(
    cli="qwen",
    provenance="provider_qwen",
    group_turns=group_turns_qwen,
    format_health=format_health_qwen,
    tail_ends_on_text=tail_ends_on_text_qwen,
    record_when=record_when_qwen,
    discover=discover_qwen_binding,
    open_transcripts=held_session_ids_qwen,
    # THE DROP CENSUS, claimed for this lane by its own reply-loss card (2026-08-16): the two
    # exclusions the grouper makes — an unowned chain and a wrapper group's reply — are correct
    # and now VISIBLE, in `/api/session_log`'s `hold_reason`, instead of silent.
    unowned_replies=unowned_replies_qwen,
    # qwen writes NO close record (the record-type census is user/assistant/tool_result/
    # system — an interrupted turn is the completed shape minus its final text), so the
    # generic stall release is the only door an interrupted reply has: claude and codex's
    # position, the opposite of kimi's always-closing wire.
    tail_stall_settles=True,
    # A chat JSONL record is appended WHOLE and never rewritten, and assistant records land
    # mid-turn (measured live 2026-10-02, train run 2026-10-02_0017: two replies on disk 25 s
    # into the turn), so the open turn's text is shown as it lands.
    tail_streams=True,
)
