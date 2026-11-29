"""The codex provider Conversation adapter."""
from __future__ import annotations

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde, antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# --------------------------------------------------------------------------- codex records


#: The wire stream's known payload types — `vendor_codex.unread`'s own census list, restated as
#: a SET because the health gate needs membership, not counts.
_KNOWN_PAYLOAD_TYPES = frozenset({
    "message", "reasoning", "function_call", "function_call_output",
    "custom_tool_call", "custom_tool_call_output", "web_search_call",
    "image_generation_call", "tool_search_call", "tool_search_output",
})


def _payload(rec) -> dict:
    return vendor_codex.mapping(rec.get("payload"))


def _message_text(payload: dict) -> str:
    """The joined text parts of a message payload — `vendor_codex._text_parts`, so the
    body-shape knowledge (input_image parts carry no `text`) stays in the measured module."""
    return vendor_codex._text_parts(payload.get("content"))


def _usable_prompt(text: str) -> str:
    """The operator's own words out of a wire user message, or "" for an injection.

    THE vendor-lane measurement, applied unchanged: `usable_prompts` strips `<image>` markers,
    unwraps the IDE context block, drops codex's own injections (environment_context,
    AGENTS.md, turn_aborted, user_instructions, …) and folds whitespace. What survives is
    exactly what the PTY input ledger committed, which is what ledger alignment compares
    against.
    """
    usable = vendor_binding.usable_prompts([text], "codex")
    return usable[0] if usable else ""


def group_turns_codex(records) -> list:
    """codex rollout records → ordered logical turns, same group shape as claude's grouper.

    Sequential, not a parent walk: a real user message OPENS a group, assistant message texts
    append to the open group, and everything else — reasoning, tool calls and outputs, the
    event mirror, meta/context/compacted scaffolding — is not conversation and touches nothing.
    A synthetic user-role injection opens NO group (it is not a prompt, aligns to no ledger
    turn, and its exclusion from the cursor's per-turn digests is covered by the consumed-prefix
    digest like every other consumed byte). An assistant text with no open group is orphaned and
    left out rather than guessed in — claude's unknown-parent rule, reached sequentially.
    """
    groups: list = []
    current = None
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("type") != "response_item":
            continue
        payload = _payload(rec)
        if payload.get("type") != "message":
            continue
        role = payload.get("role")
        uid = payload.get("id") if isinstance(payload.get("id"), str) else None
        if role == "user":
            usable = _usable_prompt(_message_text(payload))
            if not usable:
                continue                        # an injection opens nothing
            current = {"prompt_uuid": uid or f"index:{index}", "seq": len(groups),
                       "texts": [], "uuids": [], "blocks": [], "last_index": index,
                       "prompt_text": usable, "wrapper": False}
            groups.append(current)
            continue
        if role != "assistant" or current is None:
            continue
        text = _message_text(payload)
        if not text.strip():
            continue
        current["last_index"] = index
        current["texts"].append(text)
        current["blocks"].append((uid, text))
        if uid and uid not in current["uuids"]:
            current["uuids"].append(uid)
    return groups


def tail_ends_on_text_codex(records) -> bool:
    """True when the wire stream's last MEANINGFUL record is an assistant message with text —
    the shape a finished codex turn ends on.

    Keyed on the last `response_item` of ANY payload kind, not the last message: mid-tool the
    file ends on a `function_call`/its output, and reading only messages would call the turn
    done after a pre-tool "Starting." text (claude's version sees the tool_use record itself;
    codex's tool calls are not messages, so they must answer here as work-in-flight). A trailing
    real prompt (reply not arrived) and a trailing reasoning record read False; the event
    mirror, meta/context/compacted scaffolding and developer/synthetic messages answer nothing
    and are skipped over."""
    for rec in reversed(records):
        if not isinstance(rec, dict) or rec.get("type") != "response_item":
            continue
        payload = _payload(rec)
        ptype = payload.get("type")
        if ptype != "message":
            return False                    # reasoning / tool call / tool output: in flight
        role = payload.get("role")
        if role == "assistant":
            return bool(_message_text(payload).strip())
        if role == "user" and _usable_prompt(_message_text(payload)):
            return False                    # a real prompt awaits its reply
        # developer messages and synthetic injections: not conversation — keep walking.
    return False


def _record_epoch(rec):
    stamp = rec.get("timestamp")
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def latest_turn_reply_codex(records):
    """The CURRENT turn's reply out of a rollout's records (oldest first), or ``None`` when the
    records hold no real prompt. Pure; the /talk reply door (`provider_reply`) feeds it a tail.

    THE TURN is everything after the last real prompt (`_usable_prompt` — codex's own injections
    open nothing, exactly as in `group_turns_codex`). Within it codex says which message is the
    answer: assistant messages carry ``phase`` = ``commentary`` (a progress note before a tool
    call) or ``final_answer``. Measured 2026-10-20 over the 60 newest rollouts: 0.159+ tags its
    messages (773 commentary / 224 final_answer); 0.149 and some 0.159 sessions carry no phase.
    So the reply is:

      * the last ``final_answer`` message after the prompt — available the moment it is written;
      * otherwise, once the turn ENDED (``event_msg/task_complete``, 588 of 593 started turns), the
        last assistant message — an untagged rollout's final is the message the turn ended on;
      * otherwise nothing: a commentary note is ``progress``, never the reply, so a status line
        can neither be spoken nor consume the turn its final answer belongs to.

    A ``turn_aborted`` end (Esc) has no reply. Memory-citation trailers are stripped from both
    texts. Returns ``{prompt, prompt_id, prompt_at, prompt_index, text, reply_id, reply_at,
    phase, progress, ended, aborted}``; ``*_at`` are epoch seconds from the record timestamps.
    """
    prompt_index = None
    for index in range(len(records) - 1, -1, -1):
        rec = records[index]
        if not isinstance(rec, dict) or rec.get("type") != "response_item":
            continue
        payload = _payload(rec)
        if payload.get("type") == "message" and payload.get("role") == "user" \
                and _usable_prompt(_message_text(payload)):
            prompt_index = index
            break
    if prompt_index is None:
        return None
    prompt_rec = records[prompt_index]
    prompt_payload = _payload(prompt_rec)
    final = last = progress = None
    ended = aborted = False
    for rec in records[prompt_index + 1:]:
        if not isinstance(rec, dict):
            continue
        payload = _payload(rec)
        if rec.get("type") == "event_msg":
            if payload.get("type") == "task_complete":
                ended = True
            elif payload.get("type") == "turn_aborted":
                ended = aborted = True
            continue
        if rec.get("type") != "response_item" or payload.get("type") != "message" \
                or payload.get("role") != "assistant":
            continue
        text = vendor_codex.strip_memory_citations(_message_text(payload)).strip()
        if not text:
            continue
        last = (rec, payload, text)
        if payload.get("phase") == "final_answer":
            final = last
        else:
            progress = text
    chosen, phase = (final, "final_answer") if final else (None, "")
    if chosen is None and ended and not aborted and last is not None:
        chosen, phase = last, "last_message"
    if chosen is not None:
        progress = None                    # answered: a progress note has nothing left to say
    pid = prompt_payload.get("id")
    rid = chosen[1].get("id") if chosen else None
    return {
        "prompt": _usable_prompt(_message_text(prompt_payload)),
        "prompt_id": pid if isinstance(pid, str) else f"index:{prompt_index}",
        "prompt_at": _record_epoch(prompt_rec),
        "prompt_index": prompt_index,
        "text": chosen[2] if chosen else "",
        "reply_id": rid if isinstance(rid, str) else "",
        "reply_at": _record_epoch(chosen[0]) if chosen else None,
        "phase": phase,
        "progress": progress or "",
        "ended": ended,
        "aborted": aborted,
    }


def format_health_codex(records, session_id: str) -> str:
    """"" when the rollout is the shape this build knows; otherwise the diagnostic string.

    codex's analog of claude's per-record gate, mapped onto the rollout's own identity fields:
    the session id lives ONLY in the first `session_meta` record (payload.id, which equals the
    filename uuid), and conversational identity lives in each message payload's `id`. Both are
    required and non-empty, and the meta id must equal the bound one — an EMPTY or missing
    field is exactly as unbindable as a mismatch (claude's fail-closed rule, finding 2 of the
    claude audit, applied to codex's fields). Unknown record/payload types trip the same
    count-and-fraction threshold claude uses; `event_msg` is known-and-skipped (the mirror),
    never unknown.
    """
    total = unknown = 0
    meta_seen = False
    meta_checked = False
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        rtype = rec.get("type")
        if rtype == "session_meta":
            meta_seen = True
            if meta_checked:
                continue            # fork lineage may append more metas; the FIRST owns identity
            meta_checked = True
            sid = _payload(rec).get("id")
            if not (isinstance(sid, str) and sid):
                return "required_identifier_missing:session_meta.id"
            if session_id and sid != session_id:
                return f"session_id_mismatch:{sid[:8]}!={session_id[:8]}"
            continue
        if rtype in vendor_codex._NO_CONVERSATION or rtype in ("event_msg", "compacted"):
            continue
        if rtype != "response_item":
            unknown += 1
            continue
        payload = _payload(rec)
        ptype = payload.get("type")
        if ptype not in _KNOWN_PAYLOAD_TYPES:
            unknown += 1
            continue
        if ptype == "message":
            rid = payload.get("id")
            if not (isinstance(rid, str) and rid):
                return "required_identifier_missing:id"
    if total and not meta_seen:
        # Every rollout opens with session_meta (489 across the 481-file sweep). A file without
        # one is not the shape this lane binds, and a writer must not guess past it.
        return "required_identifier_missing:session_meta"
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def record_when_codex(records, group):
    """The turn's own moment: the newest top-level `timestamp` among the group's member records,
    localised — rollout records carry it at the record root, not inside a message body."""
    if not group["uuids"]:
        return None
    members = set(group["uuids"])
    newest = None
    for rec in records:
        if not isinstance(rec, dict) or rec.get("type") != "response_item":
            continue
        if _payload(rec).get("id") in members and isinstance(rec.get("timestamp"), str):
            newest = rec["timestamp"]
    if not newest:
        return None
    try:
        return datetime.fromisoformat(newest.replace("Z", "+00:00")).astimezone()
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------- codex binding: discovery

#: The declared on-disk shape as a matchable absolute-path pattern — `FORMATS["codex"]`'s own
#: pattern made absolute-tolerant, so a match is recognisably a codex rollout and never
#: `history.jsonl` (the prompt-superset trap that pattern's docstring names) or the session
#: index.
_ROLL_OUT_ABS = "*/.codex/sessions/*/*/*/rollout-*.jsonl"

#: THE SECOND HELD SHAPE, found by the 2026-08-14 live proof and then verified on every live
#: codex process on this box: 0.147.0 creates the rollout file and holds its fd only from the
#: FIRST EXCHANGE, but holds `~/.codex/thread-writer-locks/<session-id>.lock` open from SPAWN
#: (the pre-first-message pane holds exactly that lock and nothing else). The lock's basename
#: IS the session id — checked against the rollout's filename uuid and its session_meta.id on
#: two live panes, all three equal. So the lock names the session before the file exists, and
#: the rollout fd names it after; an active codex holds both, an idle corpse (this box's Aug-3
#: process) holds neither.
_LOCK_ABS = "*/.codex/thread-writer-locks/*.lock"

_ROLLOUT_SID_RE = re.compile(r"rollout-.*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                             r"[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")



def codex_session_fds(pid) -> dict | None:
    """The codex session evidence held open in the pane's process tree:
    ``{"rollouts": [abs paths], "lock_sids": [session ids]}``, both de-duplicated.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from
    empty lists, which mean the tree was walked and holds nothing. The distinction matters: an
    empty result lets the ledger fallback binder run at the bind timeout; ``None`` keeps the
    pane waiting, because a verdict computed while the primary evidence is unreadable would be
    a guess with extra steps.

    Verified live on this box (2026-08-14): the pane's ptyd process is the node WRAPPER and
    holds nothing; the native codex child holds the evidence — hence the tree walk. Also
    verified: a codex process CAN legitimately hold neither shape (an idle Aug-3 process does),
    so empty is a state, not a condemnation.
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
    rollouts, lock_sids = [], []
    for member in tree:
        for target in _held_paths(member):
            if target.endswith(_DELETED_SUFFIX):
                continue
            if fnmatch.fnmatch(target, _ROLL_OUT_ABS):
                if target not in rollouts:
                    rollouts.append(target)
                continue
            if fnmatch.fnmatch(target, _LOCK_ABS):
                sid = os.path.basename(target)[:-len(".lock")]
                if _SID_RE.search(sid) and sid not in lock_sids:
                    lock_sids.append(sid)
    return {"rollouts": rollouts, "lock_sids": lock_sids}


def held_session_ids(pane: dict):
    """The session ids the pane's process tree advertises RIGHT NOW — from held rollout
    filenames and held thread-writer locks. The restart re-attach re-verification surface:
    ``None`` = could not enumerate; empty set = enumerated, nothing held (a real state, no
    verdict); a non-empty set that excludes the recorded session id is positive evidence the
    pane's live session moved."""
    from chat_history import provider_adapters as _root
    held = _root.codex_session_fds(pane.get("pid"))
    if held is None:
        return None
    sids = set(held["lock_sids"])
    for path in held["rollouts"]:
        match = _ROLLOUT_SID_RE.search(os.path.basename(path))
        if match:
            sids.add(match.group(1))
    return sids


def _rollout_path_for_sid(session_id: str):
    """The rollout file for a lock-named session id, by the declared pattern — the date dirs
    make the path underivable without a glob, and the sid suffix makes the glob unambiguous by
    construction. ``None`` when the file is not written yet (codex creates it on the first
    exchange, not at spawn — measured)."""
    import glob
    pattern = os.path.expanduser(f"~/.codex/sessions/*/*/*/rollout-*-{session_id}.jsonl")
    found = [p for p in glob.glob(pattern)
             if _ROLLOUT_SID_RE.search(os.path.basename(p))]
    # The sid suffix makes more-than-one match a shape this build does not recognise — refuse
    # it (None reads as "not written yet", and the gates below stay closed) rather than guess.
    return found[0] if len(found) == 1 else None




def rollout_session_id(path: str):
    """The session id of a rollout file: its FIRST record's `session_meta.payload.id`.

    Read through `vendor_ingest.read_records` (the family's tolerant reader) because this is
    BINDING evidence, not the per-tick writer path — the fail-closed reader and the health gate
    own every subsequent read, so a torn early line here means 'not yet bindable', not 'bad
    file'. ``None`` when no readable meta exists yet (a file created seconds ago may still be
    mid-first-write) — the caller waits rather than guessing.
    """
    for rec in vendor_ingest.read_records(path):
        if isinstance(rec, dict) and rec.get("type") == "session_meta":
            sid = _payload(rec).get("id")
            return sid if isinstance(sid, str) and sid else None
    return None


def _prompts_of(path: str) -> list:
    """A candidate rollout's wire user prompts — the format's own measured extractor."""
    try:
        return list(vendor_ingest.FORMATS["codex"].prompts(vendor_ingest.read_records(path)))
    except Exception:  # noqa: BLE001
        return []




def _windowed_rollout_candidates(since_epoch) -> list:
    """Rollout files modified at or after ``since_epoch`` — the fallback binder's candidate set.

    NOT `vendor_ingest.candidates("codex")`: that reads all ~481 rollouts (1.3 GB, measured
    13.2s in `vendor_ingest`'s own docstring) and an archiver tick cannot pay that per pane.
    The mtime window is the honest narrowing: the pane's own rollout was necessarily written
    inside its lifetime, so it survives the window; the months of stale stubs that make `hi`
    collide 59 times do not. Corroboration is then trivially the windowed set itself.
    """
    if since_epoch is None:
        return []
    try:
        paths = vendor_ingest.FORMATS["codex"].files()
    except Exception:  # noqa: BLE001
        return []
    return vendor_ingest.written_within(paths, since=since_epoch)


def discover_codex_binding(pane: dict, record: dict, *, age_s: float,
                           timeout_s: float) -> dict:
    """The codex binding decision for one unbound pane. Never raises; never guesses.

    Returns one of::

        {"bind": {"transcript_path", "session_uuid", "via"}}   persist it, durably
        {"fallback": "<reason>"}                               permanent screen, visible
        {"wait": "<why>"}                                      no decision yet

    THE PRIORITY IS THE CARD'S: (a) open-fd discovery, deterministic — the evidence the pane's
    process tree holds open (a held rollout after the first exchange; a session-named
    thread-writer lock from spawn — 0.147.0 creates the rollout file only on the first
    exchange, measured live). Exactly one session advertised binds it: the rollout's own
    `session_meta.id` is read and must AGREE with any held lock's name — a contradiction is
    refused, not averaged. (b) the ledger prompt binder — `vendor_binding`'s own decision
    function — as the fallback, consulted at the bind timeout over mtime-windowed candidates,
    and EARLY only to separate a genuinely ambiguous fd set. AMBIGUOUS and UNBINDABLE are both
    permanent visible fallbacks; an empty ledger key is neither — it is a pane nobody has typed
    into yet, and it waits until the timeout makes the absence terminal.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    held = _root.codex_session_fds(pane.get("pid"))
    if held is not None:
        rollouts, lock_sids = held["rollouts"], held["lock_sids"]
        if len(rollouts) == 1 and len(lock_sids) <= 1:
            sid = rollout_session_id(rollouts[0])
            if not sid:
                return {"wait": "rollout_meta_not_readable_yet"}
            if lock_sids and sid not in lock_sids:
                # The file says one session, the lock names ANOTHER — positive contradictory
                # evidence (a fork mid-flight is the benign reading; nobody has measured one).
                return {"fallback": "fd_discovery_conflict:rollout_meta_vs_lock"}
            return {"bind": {"transcript_path": _tilde(rollouts[0]), "session_uuid": sid,
                             "via": "fd"}}
        if not rollouts and len(lock_sids) == 1:
            # The pre-first-exchange state: the lock names the session, the file is not written
            # yet. Derive the path by the sid suffix; the file's own meta must confirm the name.
            sid = lock_sids[0]
            path = _root._rollout_path_for_sid(sid)
            if not path:
                return {"wait": "rollout_not_written_yet"}
            meta_sid = rollout_session_id(path)
            if not meta_sid:
                return {"wait": "rollout_meta_not_readable_yet"}
            if meta_sid != sid:
                return {"fallback": "fd_discovery_conflict:lock_vs_rollout_meta"}
            return {"bind": {"transcript_path": _tilde(path), "session_uuid": sid,
                             "via": "fd"}}
        if rollouts or lock_sids:
            # More than one session advertised in ONE process tree — a fork in flight, two
            # codexes in one pane. The prompts decide if they can; the binder refuses ties,
            # and with no usable key yet there is nothing to decide with, so it waits for one.
            candidates = list(rollouts)
            for sid in lock_sids:
                derived = _root._rollout_path_for_sid(sid)
                if derived and derived not in candidates:
                    candidates.append(derived)
            return _ledger_decide(pane_id, record, candidates, via="fd+ledger",
                                  prefix="fd_discovery_ambiguous",
                                  final=age_s >= timeout_s)
    elif age_s < timeout_s:
        return {"wait": "proc_unreadable"}
    # No evidence held (empty tree or, past the timeout, an unreadable /proc): the ledger
    # binder owns the verdict over the rollouts written inside this pane's lifetime.
    if age_s < timeout_s:
        return {"wait": "no_session_evidence_held_yet"}
    return _ledger_decide(pane_id, record, None, via="ledger", prefix="ledger_bind",
                          final=True)


def _ledger_decide(pane_id: str, record: dict, paths, *, via: str, prefix: str,
                   final: bool) -> dict:
    """Run `vendor_binding.bind` over ``paths`` (or the mtime-windowed filesystem set when
    ``paths`` is None) and translate its verdict into a discovery outcome."""
    from chat_history import provider_adapters as _root
    try:
        key = vendor_ingest.ledger_sends(pane_id)
    except Exception:  # noqa: BLE001 — a binding defect must never stall the coordinator tick
        log.exception("codex ledger key read failed for pane %s", pane_id)
        key = None
    if key is None:
        return {"fallback": f"{prefix}:ledger_unreadable"} if final else {
            "wait": "ledger_unreadable"}
    sends = list(key.sends)
    try:
        usable = vendor_binding.usable_prompts(sends, "codex")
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
        paths = _root._windowed_rollout_candidates(since)
    candidates = {p: _prompts_of(p) for p in paths}
    verdict = vendor_binding.bind(candidates, sends, cli="codex", corroborated=list(paths))
    if verdict.status == vendor_binding.BOUND:
        sid = rollout_session_id(verdict.session)
        if not sid:
            return {"wait": "rollout_meta_not_readable_yet"}
        return {"bind": {"transcript_path": _tilde(verdict.session), "session_uuid": sid,
                         "via": via}}
    return {"fallback": f"{prefix}:{verdict.status}"}


CODEX = Adapter(
    cli="codex",
    provenance="provider_codex",
    group_turns=group_turns_codex,
    format_health=format_health_codex,
    tail_ends_on_text=tail_ends_on_text_codex,
    record_when=record_when_codex,
    discover=discover_codex_binding,
    open_transcripts=held_session_ids,
    # A rollout `response_item` message is written ONCE, complete (the deltas live in the
    # skipped `event_msg` mirror), so the open turn's text is shown as it lands. Measured live
    # 2026-10-02 (train run 2026-10-02_0011): four finished messages sat in the rollout for
    # ~40s behind a view showing only the briefing, and no written message changed between
    # samples.
    tail_streams=True,
)
