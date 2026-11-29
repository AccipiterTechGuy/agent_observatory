"""The opencode provider Conversation adapter."""
from __future__ import annotations

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde, antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# ----------------------------------------------------------------------- opencode records
#
# THE OPENCODE ADAPTER — the sixth lane and the first DB-backed one — AND THE MEASUREMENTS IT
# STANDS ON (this box, 2026-08-15, opencode 1.18.16, the compiled Bun executable the suite spawns
# as bare `opencode`; store probed read-only: `~/.local/share/opencode/opencode.db`, 247 MB WAL,
# 383 sessions / 7,216 messages / 29,821 parts — the full census is `vendor_opencode`'s
# docstring):
#
#   * NO MINT FLAG — probed live: `opencode --help` offers `-c/--continue` (the last session),
#     `-s/--session <id>` (a PRE-EXISTING one) and `--fork` (fork on continue); and
#     `opencode run --session <fresh-id> "hi"` exits with `Session not found`, creating NOTHING
#     (scratch HOME, no model call). Same position as codex/kimi/qwen: pending record, post-spawn
#     discovery binding.
#   * THE STORE IS ONE DB FOR EVERY SESSION, and the pane's process holds it open CONTINUOUSLY
#     (measured live: `opencode serve` holds `opencode.db` + `-wal` + `-shm` from start). So
#     open-fd discovery proves WHICH STORE — and unlike codex's rollout/lock, kimi's session dir,
#     qwen's chat or grok's dir, the fd CANNOT NAME THE SESSION. The session-level decision is
#     the ledger prompt binder's, over candidates the DB itself narrows (`session.directory` ==
#     the pane's cwd — the row's own recorded cwd, claude's scoped() rule one table over — and
#     `time_created` inside the pane's lifetime — the honest window, one column over; subagent
#     sessions, `parent_id` non-null, are excluded by construction). Never a bind on the fd
#     evidence alone (qwen's named risk, sharpened: here the fd names nothing session-shaped at
#     all), and never a bind PAST UNREADABLE EVIDENCE either: an in-scope session whose
#     committed rows fail to parse is carried as uncertainty (wait, then a visible fallback at
#     the timeout), not dropped into a manufactured uniqueness for a same-prompt competitor
#     (audit rework #1). `open_transcripts` is None for the same reason: no fd re-verification
#     can name a session, so the per-tick gates below own re-proving the binding.
#   * THE REWRITE GATE IS RETHOUGHT FOR A DB, per the card — SQLite is not append-only. The
#     cursor is a set of SEALS: (message id, content digest) per CONSUMED message, where consumed
#     means COMPLETE — an assistant message seals when its `data.time.completed` is set
#     (6,363/6,373 measured; the 10 without are in flight or crashed), a user message when
#     opencode has finished writing it (`data.summary` present — NOT "on sight": the 2026-08-16
#     card measured a `/compact` user row being INSERTed incomplete and completed 2.8 s later,
#     which froze a live lane; see `_sealed_opencode`). `seal_check_opencode` STOPS the lane on any sealed message whose digest
#     changed, vanished, or un-sealed. HONEST LIMITS, stated rather than pretended away:
#       — CAN detect: a content edit of any consumed message or its parts (tool inputs included —
#         the seal covers every part row, the prefix-gate's "excluded bytes" rule one row over),
#         a deletion of a consumed message (opencode's undo/`revert` rewrites history by
#         deleting), and an un-seal (completed unset).
#       — CANNOT detect and does not need to: edits to OTHER sessions' rows (never read —
#         irrelevant by construction); a whole-DB swap where the bound session's sealed rows are
#         byte-identical (the Conversation is the same — benign); digest collisions
#         (theoretical). A fabricated mid-stream INSERT collides with the store's
#         `provider_opencode#seq` refusal: group seqs are positional in the session's stream, and
#         the store refuses a different turn under an already-written seq.
#       — IN-FLIGHT messages are not consumed and cannot trip the gate: opencode STREAMS by
#         UPDATEing part rows in place (48,609 `message.part.updated.1` events measured), so a
#         pre-seal message legitimately changes between ticks. An in-flight tail is judged by the
#         settle rule below; once WRITTEN, the coordinator's per-group text_sha/prompt_sha guard
#         it until it seals.
#   * GROUPING IS claude's PARENT WALK, flattened to one hop: every assistant message carries
#     `parentID` to the user message it answers (6,373/6,373 measured). A user message OPENS a
#     group — the operator's prompt (wrapper=False), or opencode's machine traffic
#     (wrapper=True): a `compaction` part (2 measured), a text part flagged `synthetic` (2 —
#     opencode's compaction re-injection, TYPED, never the operator), or a text the measured
#     BOILERPLATE filter drops (only this system's own `_OURS` wrappers; opencode itself wraps
#     NOTHING — 841/841 user texts open plain). The reply is the turn's assistant text parts in
#     stream order, member identity THE STORE'S MESSAGE IDS (the card's prescription). That is
#     safe for growth detection because opencode continues a turn in a NEW message per agent-loop
#     iteration (7.6 assistant messages per user message measured) — within-message growth is
#     streaming only, and streaming moves the quiet marker below, so a growing tail never reads
#     as settled.
#   * THE SETTLE SHAPE: the tail is done when its last message is a SEALED assistant carrying
#     visible text whose `finish` is not `tool-calls` (5,614 tool-calls messages go ON to call
#     tools — mid-loop; a text-carrying one is narration before the call, qwen's
#     (functionCall, text, thought) rule). A user tail = the reply has not arrived; an unsealed
#     tail = in flight. opencode writes NO close record for an interrupted turn (finish stays
#     null/`unknown`, the partial text stands) — so the generic stall release stays ON
#     (claude/codex/qwen/grok's position, the opposite of kimi's always-closing wire).
#   * `session_message` (1 row, June) and `session_input` (0 rows) are NOT the conversation
#     store; the `event` table (74,184 rows) is the persisted SSE journal — the card scopes the
#     live-events channel OUT. This lane reads `message` + `part` only.

#: The part-type census, restated as a set (the health gate needs membership, not counts —
#: codex's `_KNOWN_PAYLOAD_TYPES` rule). Anything else counts toward the shared unknown
#: threshold: one novel sidecar must not freeze the lane, a format shift must.
_KNOWN_PART_TYPES_OPENCODE = frozenset({
    "text", "reasoning", "tool", "step-start", "step-finish", "patch", "file", "compaction",
})

#: The declared on-disk shape as a matchable absolute-path pattern — an fd target that IS the
#: store or its WAL/SHM siblings names exactly one DB. Measured under $HOME; an XDG or scratch
#: HOME still matches (the proof's does) because the pattern is anchored on the suffix.
_DB_ABS = "*/" + vendor_ingest._OPENCODE_DB_PATTERN

#: opencode's own finish word for "this message ends by calling tools" — the turn continues in
#: the NEXT assistant message, so a tool-calls tail is never settled.
_TOOLCALLS_FINISH = "tool-calls"


def _msg_data(rec) -> dict:
    return vendor_opencode.mapping(rec.get("data"))


def _part_texts_opencode(rec, *, visible_only: bool) -> list:
    """A message's text-part bodies in stream order. ``visible_only`` excludes the TYPED
    machine text (`synthetic: true` — opencode's compaction re-injection): the reply surface and
    the operator-prompt surface both want exactly that door, at two different roles."""
    out = []
    for part in vendor_opencode._parts(rec):
        pdata = vendor_opencode.mapping(part.get("data"))
        if str(pdata.get("type") or "") != "text":
            continue
        if visible_only and pdata.get("synthetic"):
            continue
        text = pdata.get("text")
        if isinstance(text, str) and text:
            out.append(text)
    return out


def _visible_text_opencode(rec) -> str:
    """The joined visible text of an assistant message — the reply, and nothing else."""
    return "\n".join(_part_texts_opencode(rec, visible_only=True))


def _usable_prompt_opencode(rec) -> str:
    """The operator's own words out of a user message, or "" for machine traffic.

    TYPED FIRST: a `compaction` part (2 measured) or an all-`synthetic` text (2 measured) is
    opencode writing to itself — kimi's origin-kind door, on opencode's part typing. THEN the
    vendor lane's measured text filter (`BOILERPLATE["opencode"]` — the shared `_OURS` drop;
    opencode itself wraps nothing, 841/841 plain heads) strips whatever rode in under the user
    role. A `file` part (5 measured) is an attachment BESIDE the typed text — it contributes no
    prompt text (codex's `input_image` rule).
    """
    if str(_msg_data(rec).get("role") or "") != "user":
        return ""
    for part in vendor_opencode._parts(rec):
        if str(vendor_opencode.mapping(part.get("data")).get("type") or "") == "compaction":
            return ""
    text = "\n".join(_part_texts_opencode(rec, visible_only=True))
    usable = vendor_binding.usable_prompts([text], "opencode")
    return usable[0] if usable else ""


def group_turns_opencode(records) -> list:
    """opencode message records → ordered logical turns, same group shape as claude's grouper.

    claude's parentUuid walk, flattened to the one hop this store has: EVERY user message opens a
    group (an operator prompt ``wrapper=False``; machine traffic ``wrapper=True`` — the boundary
    is real, the content is not conversation, kimi's machine-turn rule), and an assistant message
    joins the group its `parentID` names. One whose parent is unknown is left out rather than
    guessed in — claude's unknown-parent rule, unchanged. The reply is the group's visible
    assistant texts in stream order, keyed on the assistant MESSAGE ids (the store's record
    identity — the card's prescription).
    """
    owner: dict = {}
    groups: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        data = _msg_data(rec)
        role = str(data.get("role") or "")
        uid = rec.get("id") if isinstance(rec.get("id"), str) else None
        if role == "user":
            usable = _usable_prompt_opencode(rec)
            group = {"prompt_uuid": uid or f"index:{index}", "seq": len(groups),
                     "texts": [], "uuids": [], "blocks": [], "last_index": index,
                     "prompt_text": usable, "wrapper": not bool(usable)}
            groups.append(group)
            if uid:
                owner[uid] = group
            continue
        if role != "assistant":
            continue
        parent = data.get("parentID")
        group = owner.get(parent) if isinstance(parent, str) else None
        if group is None:
            continue
        group["last_index"] = index
        text = _visible_text_opencode(rec)
        if not text.strip():
            continue
        group["texts"].append(text)
        group["blocks"].append((uid, text))
        if uid and uid not in group["uuids"]:
            group["uuids"].append(uid)
    return groups


def unowned_replies_opencode(records, groups) -> list:
    """``[(message id, text)]`` for the visible reply text NO WRITABLE TURN carries — this
    lane's silent drops, made countable (claude's `unowned_replies` hook, opencode's rows).
    ``groups`` must be `group_turns_opencode(records)` over THIS record list.

    Two exclusions are correct and stay; what was wrong is that neither could be SEEN — the
    2026-08-16 opencode reply-loss card's own drop point:

      * A WRAPPER group's reply — and on this store that is COMPACTION, the one machine turn
        opencode writes into its own conversation. Two shapes, both measured: a user message
        carrying a `compaction` part (`auto: true` when the context overflowed, `auto: false`
        when the operator typed `/compact`), whose reply is the SUMMARY the model wrote; and
        the `compaction_continue` re-injection that follows the auto path — a user text part
        flagged `synthetic` ("Continue if you have next steps…"), whose reply is the model
        picking the operator's own work back up and carrying it on, tool calls and all. Nobody
        typed either prompt and neither aligns to a ledger turn, so their replies may never be
        quoted as the answer to one — but the CLI said them and the screen showed them.
        Measured over the whole live store on 2026-08-16 (398 sessions / 7,331 messages /
        30,286 parts): 4 wrapper groups, 3 of them carrying 18,763 characters of assistant
        prose the Conversation simply did not have, with `effective_source=provider`,
        `fallback_reason=""` and nothing held anywhere. The refusal is kept; the silence is not.

        WHY NOT SIMPLY WRITE IT, given the operator's `/compact` IS in the ledger (measured:
        `observatory_sendbox#4` on the live repro, served as its own user turn with no reply)?
        Because the store's compaction message carries NO TEXT AT ALL — only the `compaction`
        part — so there is nothing to match that ledger turn against, and alignment is a TEXT
        match by construction (an unrelated ledger turn authorizes nothing). Claiming it would
        be a text-blind guess, and the auto path has no ledger turn to guess at in the first
        place. One rule covers both: never written, always counted.
      * An assistant message whose `parentID` reaches NO group (the grouper's unknown-parent
        rule). Zero occurrences over those same 398 sessions — every one of the 6,461 assistant
        messages carries a `parentID` naming a user message in its own session — which is why
        the one-hop walk is left exactly as it is. Counted anyway: what makes a fail-closed
        exclusion safe to keep is that it can no longer fail QUIETLY.

    Reply text a WRITABLE turn carries is excluded whether it was written or HELD — the hold
    half of `hold_reason` already speaks for those, and a reason that cries wolf is worth no
    more than the silence it replaced. The key is the store's own message id (the grouper's
    member identity); a record without one cannot reach the writer path at all
    (`format_health_opencode` fails closed on it), and is keyed by stream index here so a
    census run straight over raw records still names it.
    """
    owned = {uid for g in groups if not g["wrapper"] for uid in g["uuids"]}
    out: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        if str(_msg_data(rec).get("role") or "") != "assistant":
            continue
        text = _visible_text_opencode(rec)
        if not text.strip():
            continue
        uid = rec.get("id")
        if isinstance(uid, str) and uid:
            if uid in owned:
                continue
        else:
            uid = f"index:{index}"
        out.append((uid, text))
    return out


#: opencode's own closing field on a USER message — `{"diffs": [...]}`, the file changes the
#: turn produced. It is what makes "this user row is finished" ANSWERABLE, and the answer is not
#: "always": measured 2026-08-16 on the live store, 875 of 886 user messages carry it, and a
#: sub-second watch of a live pane showed WHY the other 11 do not — it is written when the turn
#: CLOSES, and a turn that never closed never gets one.
_USER_CLOSED_KEY = "summary"


def _sealed_opencode(rec) -> bool:
    """A message is CONSUMED when it is complete — the gate's whole premise.

    AN ASSISTANT MESSAGE seals when its `time.completed` is set (6,363/6,373 measured; the rest
    are in flight or crashed).

    A USER MESSAGE IS NOT SEALED "ON SIGHT", and the 2026-08-16 card is why. That premise —
    "written complete in one transaction" — is true of an ordinary prompt and FALSE of a
    COMPACTION one, measured live to 200 ms on scratch pane 0376a3cace21 (13:50:08 → 13:50:11):
    the `/compact` user row is INSERTed as `{role, model, agent, time}` and gains
    `summary: {"diffs": []}` **2.8 SECONDS LATER**, while an ordinary prompt sent through either
    door 3 minutes later was INSERTed carrying it already. A coordinator tick landing in that
    window sealed the half-written row, the next tick read a different digest, and
    `seal_check_opencode` reported `store_rewritten_under_cursor` — which HEALTH-STOPS the lane
    for good. Live cost, pane 6617d4af90aa at 13:42:42: the lane froze on the compaction row and
    the next turn's reply (`provider_opencode#7`, 111 characters, on screen and in the store)
    never reached the Conversation, and no later tick could ever recover it. That is a bigger
    reply loss than the drop this card was written for, from the same shape.

    So a user message seals when opencode has FINISHED it — `data.summary` present. Byte-identical
    for the ordinary prompt (it carries the key at INSERT — 875/886 measured), and the one
    measured-incomplete shape is simply not consumed until it is complete. A row that never
    closes (an interrupted turn — the 11) is never sealed, which costs it message-level rewrite
    protection and nothing else: a WRITTEN turn's prompt and reply are separately sealed by the
    coordinator's own per-group `prompt_sha`/`text_sha`. Fail-closed either way — the gate can
    still only ever refuse, never invent, and it no longer stops the lane over the CLI finishing
    a write it had already started.
    """
    data = _msg_data(rec)
    if str(data.get("role") or "") == "user":
        return _USER_CLOSED_KEY in data
    return vendor_opencode.mapping(data.get("time")).get("completed") is not None


def _seal_digest_opencode(rec) -> str:
    """The content fingerprint of one consumed message: its `data` plus every part's identity,
    content and stamps — canonically serialised, so a byte-level rewrite of ANY of it (a tool
    call's input as much as a visible text) is a different digest."""
    parts = [{"id": p.get("id"), "data": p.get("data"),
              "time_created": p.get("time_created"), "time_updated": p.get("time_updated")}
             for p in vendor_opencode._parts(rec)]
    blob = json.dumps({"data": rec.get("data"), "time_created": rec.get("time_created"),
                       "parts": parts},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()


def seal_check_opencode(records, seals: dict):
    """The DB rewrite gate: ``(diagnostic, updated_seals)``.

    THE CARD'S PRESCRIPTION, MECHANISED: the cursor holds (message id, content digest) per
    CONSUMED message; any already-consumed message whose digest changes — or vanishes, or
    un-seals — STOPS the lane. New complete messages seal as they arrive. What this can and
    cannot detect is written down at the section head, not pretended into JSONL semantics.
    """
    current = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rid = rec.get("id")
        if not isinstance(rid, str) or not rid or not _sealed_opencode(rec):
            continue
        current[rid] = _seal_digest_opencode(rec)
    for rid, digest in current.items():
        prev = seals.get(rid)
        if prev is not None and prev != digest:
            return f"store_rewritten_under_cursor:digest:{rid}", seals
    for rid in seals:
        if rid not in current:
            return f"store_rewritten_under_cursor:vanished:{rid}", seals
    updated = dict(seals)
    updated.update(current)
    return "", updated


def tail_ends_on_text_opencode(records) -> bool:
    """True when the session's last message is a SEALED assistant carrying visible text whose
    finish is not `tool-calls` — the shape a finished opencode turn ends on.

    A trailing user message means the reply has not arrived (a machine/wrapper one included —
    the compaction turn expects its continuation). An unsealed assistant is in flight
    (`time.completed` unset — the streaming UPDATEs have not finished). A sealed one with
    `finish == "tool-calls"` is mid-loop — narration before the call is not an ending (qwen's
    rule); a sealed one with no visible text is a pure tool message, also mid-loop."""
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        data = _msg_data(rec)
        role = str(data.get("role") or "")
        if role == "user":
            return False
        if role != "assistant":
            continue
        if not _sealed_opencode(rec):
            return False
        if data.get("finish") == _TOOLCALLS_FINISH:
            return False
        return bool(_visible_text_opencode(rec).strip())
    return False


def format_health_opencode(records, session_id: str) -> str:
    """"" when the session's records are the shape this build knows; otherwise the diagnostic.

    claude's per-record gate on the store's own identity fields, every requirement measured at
    100% over the live store (7,216 messages / 29,821 parts, 2026-08-15): non-empty string `id`
    on every message AND every part; integer `time_created` on every message; the row's
    `session_id` equal to the bound one (the reader filters, so a mismatch is a reader defect —
    fail closed); `parentID` a non-empty string on every assistant message (6,373/6,373). An
    EMPTY or missing field is exactly as unbindable as a mismatch — the fail-closed rule.
    Unknown part types and third message roles trip the shared count-and-fraction threshold:
    opencode self-updates too, one novel sidecar must not freeze the lane, a format shift must.
    """
    total = unknown = 0
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        rid = rec.get("id")
        if not (isinstance(rid, str) and rid):
            return "required_identifier_missing:message.id"
        sid = rec.get("session_id")
        if session_id and sid != session_id:
            return f"session_id_mismatch:{str(sid)[:12]}!={session_id[:12]}"
        if not isinstance(rec.get("time_created"), (int, float)):
            return "required_identifier_missing:time_created"
        data = _msg_data(rec)
        role = str(data.get("role") or "")
        if role not in ("user", "assistant"):
            unknown += 1
            continue
        if role == "assistant":
            parent = data.get("parentID")
            if not (isinstance(parent, str) and parent):
                return "required_identifier_missing:parentID"
        parts = rec.get("parts")
        if not isinstance(parts, list):
            return "required_identifier_missing:parts"
        for part in parts:
            if not isinstance(part, dict):
                unknown += 1
                continue
            pid = part.get("id")
            if not (isinstance(pid, str) and pid):
                return "required_identifier_missing:part.id"
            ptype = str(vendor_opencode.mapping(part.get("data")).get("type") or "")
            if ptype not in _KNOWN_PART_TYPES_OPENCODE:
                unknown += 1
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def record_when_opencode(records, group):
    """The turn's own moment: the newest `time.completed` (falling back to `time.created`, ms
    epoch) among the group's member messages, localised — so a reply written a tick late is
    stamped when it was SAID, not noticed (claude's rule, on the store's own stamps)."""
    if not group["uuids"]:
        return None
    members = set(group["uuids"])
    newest = None
    for rec in records:
        if not isinstance(rec, dict) or rec.get("id") not in members:
            continue
        stamps = vendor_opencode.mapping(_msg_data(rec).get("time"))
        stamp = stamps.get("completed") or stamps.get("created")
        if isinstance(stamp, (int, float)):
            newest = stamp if newest is None else max(newest, stamp)
    if newest is None:
        return None
    try:
        return datetime.fromtimestamp(newest / 1000.0, tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def read_transcript_opencode(path: str, session_uuid: str):
    """``(records, diagnostic, marker)`` — the per-tick read of the bound session, through
    `vendor_ingest`'s read-only door (`mode=ro`, query_only, busy_timeout — never a write lock).

    WITHOUT A SESSION ID THIS REFUSES TO READ: the store holds EVERY session, and the writer
    path may only ever see the bound one (a missing id reads as "no records yet", the wait door
    — never a whole-store read).

    ``marker`` feeds ONLY the quiet detector: `max(time_updated) * 1e6 + row_count` over the
    session's messages and parts. WAL checkpoints make FILE size non-monotonic, so the JSONL
    lane's shrink gate has no meaning here — the seal gate owns rewrite detection. The marker is
    exactly what streaming moves (every in-place part UPDATE bumps its row's time_updated), so a
    growing tail is never quiet.
    """
    if not session_uuid:
        return [], "", -1
    records, diagnostic = vendor_ingest.read_opencode_session(path, session_uuid)
    if diagnostic:
        return [], diagnostic, -1
    max_upd = 0
    count = 0
    for rec in records:
        count += 1
        for stamp in (rec.get("time_updated"), rec.get("time_created")):
            if isinstance(stamp, (int, float)):
                max_upd = max(max_upd, stamp)
        for part in rec.get("parts") or []:
            count += 1
            if not isinstance(part, dict):
                continue
            for stamp in (part.get("time_updated"), part.get("time_created")):
                if isinstance(stamp, (int, float)):
                    max_upd = max(max_upd, stamp)
    return records, "", int(max_upd) * 1_000_000 + (count % 1_000_000)


# --------------------------------------------------------------- opencode binding: discovery


def opencode_session_fds(pid) -> dict | None:
    """The opencode store evidence held open in the pane's process tree:
    ``{"dbs": [abs db paths]}``, de-duplicated across the `-wal`/`-shm` siblings.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from an
    empty list, which means the tree was walked and holds no store RIGHT NOW (the pane's CLI has
    not started, or has exited). Measured live on this box: opencode holds the DB open
    CONTINUOUSLY from process start, so a live pane advertises exactly one — but the held fd
    names the STORE, never the session (one DB holds every session), which is why the
    session-level decision below belongs to the ledger binder alone.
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
    dbs = []
    for member in tree:
        for target in _held_paths(member):
            if target.endswith(_DELETED_SUFFIX):
                continue
            for suffix in ("-wal", "-shm"):
                if target.endswith(suffix):
                    target = target[:-len(suffix)]
                    break
            if fnmatch.fnmatch(target, _DB_ABS) and target not in dbs:
                dbs.append(target)
    return {"dbs": dbs}


def _default_opencode_db() -> str:
    return os.path.expanduser("~/" + vendor_ingest._OPENCODE_DB_PATTERN)


def _since_ms(key, record: dict):
    """The pane-lifetime window's lower bound, in the store's own unit (ms epoch), with a
    minute of slack for the registry's local-ISO `minted_at` — the same honest narrowing as the
    other lanes' mtime window: the pane's own session is necessarily created inside its
    lifetime."""
    since = _epoch(getattr(key, "since", None))
    if since is None:
        since = _epoch(record.get("minted_at"))
    return None if since is None else int(since * 1000) - 60_000


def _ledger_decide_opencode(pane_id: str, record: dict, pane: dict, db_paths, *, via: str,
                            prefix: str, final: bool) -> dict:
    """Run `vendor_binding.bind` over the store's narrowed sessions and translate its verdict
    into a discovery outcome.

    THE SESSION-LEVEL DECISION IS ALWAYS THIS BINDER — the fd evidence can only say WHICH store
    (and it does: ``db_paths`` are the held ones, or the declared default at the timeout). The
    candidates are the DB's own narrowing: subagent sessions excluded by `parent_id`, the pane's
    cwd by `session.directory`, the pane's lifetime by `time_created` — and the corroboration is
    trivially the windowed set itself. AMBIGUOUS and UNBINDABLE wait while the binding window is
    open: the CLI may not have committed its candidate row yet, and a later prompt may make a
    prefix distinctive. At the timeout they become permanent visible fallbacks. An empty ledger
    key is a pane nobody has typed into yet, and it waits until the timeout makes the absence
    terminal. An IN-SCOPE session whose committed rows cannot be read is not
    dropped: `opencode_session_candidates` hands its id back as uncertainty, and this door
    waits on it (terminal, visible, at the timeout) rather than bind a readable same-prompt
    competitor past it — unreadable evidence can never manufacture uniqueness. A session id
    advertised by MORE THAN ONE held store is ambiguous by multiplicity — permanently (a
    third store never re-adds what the second removed) — and blocks the decision the same
    way. A BOUND is
    corroborated by the session's own row (it exists, and is no subagent) before it is
    persisted — never averaged, never guessed.
    """
    from chat_history import provider_adapters as _root
    try:
        key = vendor_ingest.ledger_sends(pane_id)
    except Exception:  # noqa: BLE001 — a binding defect must never stall the coordinator tick
        log.exception("opencode ledger key read failed for pane %s", pane_id)
        key = None
    if key is None:
        return {"fallback": f"{prefix}:ledger_unreadable"} if final else {
            "wait": "ledger_unreadable"}
    sends = list(key.sends)
    try:
        usable = vendor_binding.usable_prompts(sends, "opencode")
    except ValueError:
        usable = []
    if not usable:
        if record.get("prompt_authority") == "orchestrator":
            # A crew/train pane: its prompts are orchestrator sends, which leave no ledger
            # event, so there is never a key to match — and the binding window never opens
            # either. The prompt binder would wait forever (live 2026-10-02, train run
            # 2026-10-02_0006: three panes pending until retired, three empty chats).
            return _window_decide_opencode(pane_id, record, pane, db_paths, via=via,
                                           prefix=prefix, final=final)
        # No key, no verdict: a pane with nothing typed (or only wrappers) must not be
        # condemned by a binder that was given nothing to match. ``final`` makes it terminal.
        return {"fallback": f"{prefix}:{vendor_binding.UNBINDABLE}"} if final else {
            "wait": "no_usable_prompts_yet"}
    if db_paths is None:
        default = _root._default_opencode_db()
        db_paths = [default] if os.path.exists(default) else []
    cwd = str(record.get("cwd") or pane.get("cwd") or "") or None
    since_ms = _since_ms(key, record)
    candidates = {}
    home_of = {}
    duplicated = []
    unreadable = []
    for db in db_paths:
        found, bad = vendor_ingest.opencode_session_candidates(db, cwd=cwd, since_ms=since_ms)
        for sid, prompts in found.items():
            if sid in candidates:
                # A session id advertised by MORE THAN ONE held store stays ambiguous no
                # matter how many stores advertise it — multiplicity is PERMANENT, never
                # parity (audit rework #2: a third store must not re-add what the second
                # removed): the id is never bound, from any path, and its existence makes
                # the whole decision uncertain — a same-prompt match of the duplicated id
                # would otherwise manufacture uniqueness for a competitor (rework #1's trap,
                # one row over).
                duplicated.append(sid)
                candidates.pop(sid)
                home_of.pop(sid, None)
                continue
            if sid not in duplicated:
                candidates[sid] = prompts
                home_of[sid] = db
        unreadable.extend(bad)
    if duplicated:
        reason = f"ambiguous_store_multiplicity:{str(duplicated[0])[:12]}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    if unreadable:
        # An IN-SCOPE session whose committed rows cannot be read is binding UNCERTAINTY,
        # never absence: it might be the pane's own session, and dropping it would
        # manufacture uniqueness for a readable same-prompt competitor (audit rework #1).
        # Wait while the window is open; at the timeout the uncertainty is terminal and
        # VISIBLE — never bind past it.
        reason = f"session_unreadable:{str(unreadable[0])[:12]}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    verdict = vendor_binding.bind(candidates, sends, cli="opencode",
                                  corroborated=sorted(candidates))
    if verdict.status != vendor_binding.BOUND:
        # A usable ledger can race opencode's first session-row transaction. In that state the
        # real binder quite correctly says UNBINDABLE for the candidates visible *right now*, but
        # it is not yet a terminal identity verdict. Likewise a one-prompt tie can become
        # distinctive on a later accepted prompt. Honour the caller's binding window: wait while
        # it is open, then fail visibly rather than guessing once its 120 seconds are spent.
        return {"fallback": f"{prefix}:{verdict.status}"} if final else {
            "wait": verdict.status}
    row = vendor_ingest.opencode_session_row(home_of[verdict.session], verdict.session)
    if row is None:
        return {"wait": "session_row_not_readable_yet"}
    if row.get("parent_id"):
        # The candidates query excludes subagent sessions by construction; one surfacing here
        # anyway is contradictory evidence — refused, never averaged (the conflict doors above).
        return {"fallback": f"{prefix}:bound_session_is_a_subagent"}
    return {"bind": {"transcript_path": _tilde(home_of[verdict.session]),
                     "session_uuid": verdict.session, "via": via}}


def _window_decide_opencode(pane_id: str, record: dict, pane: dict, db_paths, *, via: str,
                            prefix: str, final: bool) -> dict:
    """The session of an ORCHESTRATOR-driven pane, decided without a ledger key (hermes' rule,
    one store over): the top-level session whose own row names THIS pane's cwd, created inside
    THIS pane's lifetime, and claimed by no other registry row. Exactly one such session binds;
    none waits (opencode creates the row on its first exchange); more than one is ambiguous and
    waits — a sibling pane in the same folder binds its own and the claim then removes it.
    Unreadable in-scope sessions and store multiplicity block the decision exactly as they do
    for the prompt binder: uncertainty never manufactures uniqueness.
    """
    from chat_history import provider_adapters as _root
    from chat_history import provider_session_registry as _registry
    if db_paths is None:
        default = _root._default_opencode_db()
        db_paths = [default] if os.path.exists(default) else []
    cwd = str(record.get("cwd") or pane.get("cwd") or "") or None
    minted = _epoch(record.get("minted_epoch"))
    if minted is None:
        minted = _epoch(record.get("minted_at"))
    if not cwd or minted is None:
        return {"fallback": f"{prefix}:orchestrator_window_unscoped"} if final else {
            "wait": "orchestrator_window_unscoped"}
    since_ms = int(minted * 1000) - 2_000
    try:
        claimed = {str(rec.get("session_uuid")) for pid, rec in _registry.pane_records().items()
                   if pid != pane_id and rec.get("cli") == "opencode" and rec.get("session_uuid")}
    except Exception:  # noqa: BLE001 — an unreadable registry is uncertainty, not permission
        return {"wait": "registry_unreadable"}
    home_of: dict = {}
    duplicated: list = []
    unreadable: list = []
    for db in db_paths:
        found, bad = vendor_ingest.opencode_session_candidates(db, cwd=cwd, since_ms=since_ms)
        for sid in found:
            if sid in home_of or sid in duplicated:
                duplicated.append(sid)
                home_of.pop(sid, None)
                continue
            home_of[sid] = db
        unreadable.extend(bad)
    if duplicated:
        reason = f"ambiguous_store_multiplicity:{str(duplicated[0])[:12]}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    if unreadable:
        reason = f"session_unreadable:{str(unreadable[0])[:12]}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    free = [sid for sid in home_of if sid not in claimed]
    if len(free) != 1:
        reason = "orchestrator_window_empty" if not free else \
            f"orchestrator_window_ambiguous:{len(free)}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    session = free[0]
    row = vendor_ingest.opencode_session_row(home_of[session], session)
    if row is None:
        return {"wait": "session_row_not_readable_yet"}
    if row.get("parent_id"):
        return {"fallback": f"{prefix}:bound_session_is_a_subagent"}
    return {"bind": {"transcript_path": _tilde(home_of[session]),
                     "session_uuid": session, "via": via + "+window"}}


def discover_opencode_binding(pane: dict, record: dict, *, age_s: float,
                              timeout_s: float) -> dict:
    """The opencode binding decision for one unbound pane. Never raises; never guesses.

    Same door shapes as the four JSONL lanes: ``{"bind": …}`` persisted durably,
    ``{"fallback": reason}`` permanent and visible, ``{"wait": why}`` costs a report line.

    THE PRIORITY IS THE CARD'S, mapped onto what 1.18.16 actually holds: (a) a mint is DEAD
    (probed: `-s` is resume-only, exit "Session not found"); (b) open-fd discovery — the store
    the pane's process tree holds open CONTINUOUSLY (measured). One or more held DBs prove the
    store; the session inside it is decided by the ledger prompt binder over the DB's own
    narrowed rows (cwd + pane-lifetime + no subagents), with the windowed set as corroboration;
    (c) no evidence held — the pane's CLI has not started or has exited — waits, and the bind
    timeout hands the verdict to the same binder over the declared default store path.
    AMBIGUOUS and UNBINDABLE become permanent visible fallbacks at the timeout; before then a
    not-yet-materialized row or a still-short prompt prefix remains retryable. An empty ledger key
    is a pane nobody has typed into yet, and it waits until the timeout makes the absence terminal.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    held = _root.opencode_session_fds(pane.get("pid"))
    if held is not None:
        dbs = held["dbs"]
        if dbs:
            return _ledger_decide_opencode(pane_id, record, pane, dbs, via="fd+ledger",
                                           prefix="fd_bind", final=age_s >= timeout_s)
    elif age_s < timeout_s:
        return {"wait": "proc_unreadable"}
    # No store held (the pane's opencode is not up, or is gone) or, past the timeout, an
    # unreadable /proc: the ledger binder owns the verdict over the default store's sessions
    # written inside this pane's lifetime.
    if age_s < timeout_s:
        return {"wait": "no_store_evidence_held_yet"}
    return _ledger_decide_opencode(pane_id, record, pane, None, via="ledger",
                                   prefix="ledger_bind", final=True)


def stream_final_opencode(records, group) -> set:
    """The group's member messages whose text can no longer change: SEALED assistant messages
    (`time.completed` set). opencode continues a turn in a NEW message per agent-loop step, so
    a long turn is a run of sealed messages plus at most one in flight — measured live
    2026-10-02 (train run 2026-10-02_0013): five completed messages, two carrying text, sat
    behind a view showing only the briefing for ~55 s while the sixth streamed."""
    members = set(group.get("uuids") or ())
    return {rec.get("id") for rec in records
            if isinstance(rec, dict) and rec.get("id") in members and _sealed_opencode(rec)}


OPENCODE = Adapter(
    cli="opencode",
    provenance="provider_opencode",
    group_turns=group_turns_opencode,
    format_health=format_health_opencode,
    tail_ends_on_text=tail_ends_on_text_opencode,
    record_when=record_when_opencode,
    discover=discover_opencode_binding,
    # No `open_transcripts`: the held fd names the STORE, never the session — a re-verification
    # that cannot name the recorded session would be a guess with extra steps. The per-tick seal
    # gate and the session-scoped health gate own re-proving the binding instead.
    open_transcripts=None,
    # opencode writes NO close record for an interrupted turn (finish stays null/`unknown`, the
    # partial text stands), so the generic stall release is the only door an interrupted reply
    # has: claude, codex, qwen and grok's position, the opposite of kimi's always-closing wire.
    tail_stall_settles=True,
    read_transcript=read_transcript_opencode,
    seal_check=seal_check_opencode,
    # Sealed messages are shown as they complete; the in-flight one never is (stream_final).
    tail_streams=True,
    stream_final=stream_final_opencode,
    # THE DROP CENSUS (2026-08-16, this lane's reply-loss card): the compaction turn's reply and
    # the unknown-parent orphan are still excluded — they are not answers to anything the
    # operator typed — but the coordinator now folds them into the operator-visible
    # `reply_unowned:` clause of `hold_reason` instead of dropping them without a word.
    unowned_replies=unowned_replies_opencode,
)
