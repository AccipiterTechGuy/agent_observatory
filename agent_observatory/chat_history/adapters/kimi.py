"""The kimi provider Conversation adapter."""
from __future__ import annotations

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _held_dir_re, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde,
    antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# --------------------------------------------------------------------------- kimi records
#
# THE KIMI ADAPTER, AND THE MEASUREMENTS IT STANDS ON (this box, 2026-08-14, kimi 0.34.0 —
# the ONLY kimi binary here: `/home/user/.local/bin/kimi` symlinks to the same
# `/home/user/.kimi-code/bin/kimi` the suite spawns):
#
#   * THE STORE MOVED, AND THE CARD'S PATH IS THE OLD ONE. The card names
#     `~/.kimi/sessions/*/*/wire.jsonl` — protocol 1.10, records `{timestamp, message:{type:
#     TurnBegin|ContentPart|...}}`, the format `vendor_kimi` parses. That store froze on
#     2026-07-21 (`~/.kimi-code/migration-report.json`: the CLI migrated homes that day); its
#     newest file is from July. kimi 0.34.0 writes `~/.kimi-code/sessions/
#     wd_<basename>_<sha256(cwd)[:12]>/session_<uuid>/agents/main/wire.jsonl` — protocol 1.5,
#     records `{type, time(ms epoch), ...}`, the shapes the card's id claim actually describes
#     (`uuid`/`turnId`/`toolCallId`/`parentUuid` live HERE, not in the old store). Every shape
#     below is measured over ALL 220 kimi-code wire files (162,285 records); the path transform
#     is verified against three known cwds, including this worktree's.
#   * KIMI HAS NO MINT FLAG — probed twice live: `kimi -S <fresh-uuid> -p hi` and
#     `-S session_<fresh-uuid>` both exit 1 with `Session "<id>" not found` and create nothing.
#     `-S/--session` is resume-only, exactly as the card verified.
#   * FD EVIDENCE IS TRANSIENT, NOT HELD. Two live kimi processes (one mid-turn) hold NO
#     per-session fd — only the global search-index files. DURING a write the process
#     transiently holds its SESSION DIRECTORY fd and `state.json.tmp.<pid>.*` under it
#     (measured polling /proc at 0.1s through a long run). So open-fd discovery matches any fd
#     target under `*/.kimi-code/sessions/*/session_*`: exactly one session dir = binding
#     evidence (corroborated by state.json's id equalling the dir name); zero matches is the
#     steady state between writes and is NEVER a verdict — the ledger binder owns the timeout,
#     and ambiguity is a permanent visible fallback, never a guess.
#   * SESSION IDENTITY LIVES IN THE DIRECTORY NAME. No record carries a session identifier
#     (zero in 162,285) — `session_<uuid>` is the dir name and state.json `{"id","cwd"}`
#     corroborates it at bind. kimi's answer to claude's per-record sessionId gate is the
#     per-record identity fields below plus the consumed-prefix digest, not a session field.
#   * GROUPING IS SEQUENTIAL OVER TURN BOUNDARIES. Every `turn.prompt` OPENS a turn — the next
#     one's arrival closes the previous — but only `origin.kind == "user"` is the operator:
#     measured origins are user 434 / system_trigger 69 / task 12 / skill_activation 1, and
#     machine-origin turns are REAL turns (turnId increments, replies follow) that are not
#     conversation — kimi's typed equivalent of codex's text-head injections. They open groups
#     marked wrapper: never aligned, never written, cursor-tracked, so their records never
#     leak into the previous operator turn's reply. A `turn.prompt` carries NO id of its own
#     (keys are exactly input/origin/time/type, 516/516), so the group keys on `index:<n>` —
#     safe because the consumed-prefix digest makes a rewritten file a health stop. The
#     visible reply is the concatenation of the turn's `content.part` TEXT events in stream
#     order, keyed on each event's own `uuid` (4339 text parts over 516 turns — narration
#     between tool calls is the norm, up to 148 parts in one turn). `think` parts are the
#     hidden kind (11,645 — never rendered); `tool.call`/`tool.result` never reach the
#     Conversation. `turn.steer` NEVER opens a group (270 measured: mid-turn injections; the
#     content keeps the same turnId).
#   * THE SETTLE SIGNAL CLAUDE AND CODEX LACK: `turn.ended` (120 measured: reason
#     completed|cancelled|failed, record-level int turnId). A file whose last meaningful record
#     is `turn.ended` holds a CLOSED turn — cancelled included (an interrupted reply is still a
#     reply the operator saw, codex's `<turn_aborted>` rule). Mid-turn the file ends on a loop
#     event; a fresh `turn.prompt` means the reply has not arrived. AND THE STALL RULE IS OFF
#     for kimi (`tail_stall_settles=False`): kimi's stream is append-only and every completed
#     protocol-1.5 turn writes its close (30/31 closed sessions on this box — the exception is
#     one live mid-turn right now), so a text tail released on quiet ticks alone would be a
#     partial the next flush REWRITES in place — kimi's own store-lane habit
#     (`_replace_last_assistant_section` exists for kimi's screen path) crossing into the wire
#     lane, the exact shape this card exists to forbid. A kimi tail settles on its close, on a
#     following prompt, or never.

#: The wire stream's known RECORD types — the full census of protocol 1.5 as shipped by
#: 0.34.0. Anything else counts toward the unknown threshold (5 and 10%, the shipped lane's
#: own): one novel sidecar must not freeze the lane, a format shift must.
_KNOWN_RECORD_TYPES = frozenset({
    "metadata", "profile.bind",
    "permission.set_mode", "permission.record_approval_result",
    "turn.prompt", "turn.steer", "turn.ended", "turn.cancel",
    "context.append_message", "context.append_loop_event", "context.apply_compaction",
    "llm.request", "llm.tools_snapshot", "usage.record",
    "tools.update_store", "tools.set_active_tools", "config.update",
    "full_compaction.begin", "full_compaction.complete", "full_compaction.cancel",
    "goal.update", "goal.create", "goal.clear", "plan_mode.enter",
    "interaction.request", "interruptionReminder.recorded",
    "swarm_mode.enter", "swarm_mode.exit", "task.started", "task.terminated",
    # The wire as shipped since 2026-08-26 (measured 2026-10-02: 32 of the 40 newest wires
    # failed the gate, e.g. `unknown_record_types:99/332`, so every kimi pane fell back to the
    # screen). ALL SIDECARS OR MIRRORS — the conversational records above are still written:
    # `prompt.accepted` mirrors `turn.prompt` and `prompt.steered` mirrors `turn.steer` (counts
    # equal in 55 of 56 wires carrying them; the 56th has one fewer mirror, never more), and
    # `agent.message.appended` mirrors `content.part`. Known-and-skipped, never conversation.
    "agent.message.appended", "agent.turn.started", "agent.turn.ended",
    "prompt.accepted", "prompt.completed", "prompt.aborted", "prompt.steered",
    "token_counting.measured", "token_counting.turn_recorded", "token_counting.rebased",
    "file_history.tracked", "file_history.checkpoint",
    "runtime.set_binding", "plugin.session_start", "task.waitDelivered",
    "turn.step.interrupted", "turn.step.retrying",
    "plan_mode.cancel", "interaction.resolved",
})

#: The known LOOP EVENT types inside `context.append_loop_event`. A novel event type is where
#: kimi's format drift would show first (the conversational content rides these), so an
#: unlisted one counts toward the same unknown threshold as an unknown record type.
_KNOWN_EVENT_TYPES = frozenset({
    "step.begin", "step.end", "content.part", "tool.call", "tool.result",
})

#: kimi's own origin word for the operator. Everything else measured (system_trigger / task /
#: skill_activation / injection / background_task / cron_job) is machine traffic.
_USER_ORIGIN = "user"


def _event(rec) -> dict:
    e = rec.get("event")
    return e if isinstance(e, dict) else {}


def _prompt_text_kimi(rec) -> str:
    """The joined text blocks of a `turn.prompt`'s input — image_url blocks carry no text
    (23 text+image and 3 image-only prompts measured), and joining a data URI in would put
    megabytes of base64 where the operator's words belong (codex's `input_image` rule)."""
    blocks = rec.get("input")
    if not isinstance(blocks, list):
        return ""
    return "\n".join(b["text"] for b in blocks
                     if isinstance(b, dict) and isinstance(b.get("text"), str))


def _usable_prompt_kimi(rec) -> str:
    """The operator's own words out of a `turn.prompt`, or "" for machine/wrapper traffic.

    TYPED FIRST: only `origin.kind == "user"` can be the operator at all — machine-origin
    turns (task notifications, system triggers, skill activations) are kimi writing to itself
    and open wrapper groups regardless of their text. THEN the vendor lane's own measured
    text filter (`BOILERPLATE["kimi"]`: our `<…>` wrappers incl. the Compaction bracket)
    strips whatever rides in under the user origin — exactly the filter the binder's numbers
    were taken against.
    """
    origin = rec.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != _USER_ORIGIN:
        return ""
    usable = vendor_binding.usable_prompts([_prompt_text_kimi(rec)], "kimi")
    return usable[0] if usable else ""


def group_turns_kimi(records) -> list:
    """kimi wire records → ordered logical turns, same group shape as claude's grouper.

    Sequential over `turn.prompt` boundaries: EVERY prompt opens a group — machine-origin and
    wrapper ones included, because the turn really happened and its content must not attach to
    the previous operator turn — but a group whose prompt is not the operator's words carries
    ``wrapper=True`` and is never aligned nor written (the coordinator's own doors). The reply
    is the turn's `content.part` text events concatenated in stream order, each keyed on its
    event `uuid`. A text part with no open group is orphaned and left out rather than guessed
    in — claude's unknown-parent rule, reached sequentially.
    """
    groups: list = []
    current = None
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "turn.prompt":
            usable = _usable_prompt_kimi(rec)
            current = {"prompt_uuid": f"index:{index}", "seq": len(groups),
                       "texts": [], "uuids": [], "blocks": [], "last_index": index,
                       "prompt_text": usable, "wrapper": not bool(usable)}
            groups.append(current)
            continue
        if rtype != "context.append_loop_event" or current is None:
            continue
        event = _event(rec)
        if event.get("type") != "content.part":
            continue
        part = event.get("part")
        if not isinstance(part, dict) or part.get("type") != "text":
            continue                        # think parts are the hidden kind — never prose
        text = part.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        uid = event.get("uuid") if isinstance(event.get("uuid"), str) else None
        current["last_index"] = index
        current["texts"].append(text)
        current["blocks"].append((uid, text))
        if uid and uid not in current["uuids"]:
            current["uuids"].append(uid)
    return groups


def tail_ends_on_text_kimi(records) -> bool:
    """True when the wire stream's last MEANINGFUL record is a `turn.ended` — kimi's explicit
    turn close, the finished-turn shape claude and codex have to infer.

    `completed`, `failed` and `cancelled` all close the turn (a cancelled reply is still a
    reply the operator saw). A trailing loop event reads False (mid-part, mid-tool); a
    trailing `turn.prompt`/`turn.steer`/`turn.cancel` reads False (a reply has not arrived or
    a cancellation is in flight). Pure sidecars — usage/llm/tools/config/permission/compaction
    traffic and the context-store `append_message` mirror — answer nothing and are skipped
    over, exactly like codex's meta/context scaffolding."""
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "turn.ended":
            return True
        if rtype in ("turn.prompt", "turn.steer", "turn.cancel",
                     "context.append_loop_event"):
            return False
        # everything else is a sidecar — keep walking.
    return False


def format_health_kimi(records, session_id: str) -> str:
    """"" when the wire file is the shape this build knows; otherwise the diagnostic string.

    kimi's analog of claude's per-record gate, mapped onto the wire stream's own identity
    fields, every requirement measured at 100% over all 162,285 records of the 220-file
    corpus: `time` on every record except `metadata`; `input` + `origin.kind` on every
    `turn.prompt`; and per loop-event identity — `uuid`+`turnId` on content.part/step.*,
    `uuid`+`toolCallId` on tool.call, `parentUuid`+`toolCallId` on tool.result (the one event
    with NO uuid/turnId — measured, not a defect). An EMPTY or missing field is exactly as
    unbindable as a mismatch — claude's fail-closed rule. Unknown record or event types trip
    the shipped count-and-fraction threshold.

    ``session_id`` is unused: NO kimi record carries a session identifier (zero in 162,285 —
    measured). kimi's session identity is the bound directory name, corroborated by
    state.json at bind; per tick, the identity fields above plus the consumed-prefix digest
    are the gate. Kept in the signature because the coordinator's adapter seam passes it.
    """
    del session_id
    total = unknown = 0
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        rtype = rec.get("type")
        if rtype not in _KNOWN_RECORD_TYPES:
            unknown += 1
            continue
        if rtype == "metadata":
            continue
        if not isinstance(rec.get("time"), (int, float)):
            return "required_identifier_missing:time"
        if rtype == "turn.prompt":
            origin = rec.get("origin")
            if not isinstance(origin, dict) \
                    or not (isinstance(origin.get("kind"), str) and origin.get("kind")):
                return "required_identifier_missing:origin.kind"
            if not isinstance(rec.get("input"), list):
                return "required_identifier_missing:input"
            continue
        if rtype != "context.append_loop_event":
            continue
        event = _event(rec)
        etype = event.get("type")
        if etype not in _KNOWN_EVENT_TYPES:
            unknown += 1
            continue
        if etype == "tool.result":
            required = ("parentUuid", "toolCallId")
        elif etype == "tool.call":
            required = ("uuid", "toolCallId")
        else:
            required = ("uuid", "turnId")
        for key in required:
            value = event.get(key)
            if not (isinstance(value, str) and value):
                return f"required_identifier_missing:{key}"
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def record_when_kimi(records, group):
    """The turn's own moment: the newest `time` (ms epoch) among the group's member events,
    localised — so a reply written a tick late is stamped when it was SAID, not noticed."""
    if not group["uuids"]:
        return None
    members = set(group["uuids"])
    newest = None
    for rec in records:
        if not isinstance(rec, dict) or rec.get("type") != "context.append_loop_event":
            continue
        if _event(rec).get("uuid") in members and isinstance(rec.get("time"), (int, float)):
            newest = rec["time"]
    if newest is None:
        return None
    try:
        return datetime.fromtimestamp(newest / 1000.0, tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


# ------------------------------------------------------------------ kimi binding: discovery

#: The declared on-disk shape as a matchable absolute-path piece — a held fd target that IS
#: the session dir or anything under it (`state.json.tmp.<pid>.*` mid-flush, the wire file,
#: the log) names exactly one session. `session_` is kimi's own fixed prefix (state.json's id
#: carries it too) and the store root is the literal `.kimi-code` — the pre-migration
#: `~/.kimi` store (bare-uuid dir names, no `session_` prefix) matches neither, by
#: construction. Built by `_held_dir_re` on the OS's own separators: on POSIX exactly
#: ``^(/.*/\.kimi-code/sessions/[^/]+/(session_[^/]+))(?:/|$)``; on Windows the same shape
#: over psutil's ``C:\Users\…`` targets, which a ``^/`` literal could never match.
_SESSION_DIR_RE = _held_dir_re((".kimi-code", "sessions"), "session_<N>+")


def kimi_session_fds(pid) -> dict | None:
    """The kimi session evidence held open in the pane's process tree:
    ``{"session_dirs": [abs session dir paths]}``, de-duplicated.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from an
    empty list, which means the tree was walked and holds nothing RIGHT NOW. The distinction
    matters double for kimi: 0.34.0 holds NO per-session fd between writes (measured on two
    live processes), so empty is the steady state of a healthy pane, never a verdict — only
    the bind timeout may end the wait, via the ledger prompt binder.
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
    session_dirs = []
    for member in tree:
        for target in _held_paths(member):
            if target.endswith(_DELETED_SUFFIX):
                continue
            match = _SESSION_DIR_RE.match(target)
            if match and match.group(1) not in session_dirs:
                session_dirs.append(match.group(1))
    return {"session_dirs": session_dirs}


def held_session_ids_kimi(pane: dict):
    """The session ids (dir names) the pane's process tree advertises RIGHT NOW — the restart
    re-attach re-verification surface. ``None`` = could not enumerate; empty set = enumerated,
    nothing held (kimi's STEADY STATE between writes — a real state, no verdict); a non-empty
    set that excludes the recorded session id is positive evidence the pane's session moved."""
    from chat_history import provider_adapters as _root
    held = _root.kimi_session_fds(pane.get("pid"))
    if held is None:
        return None
    return {os.path.basename(d) for d in held["session_dirs"]}


def wire_session_id(session_dir: str):
    """The session id of a kimi session dir: state.json's own ``id``, which must EQUAL the
    directory name — the bind-time corroboration, since no wire record carries a session
    identifier (measured). ``None`` when state.json is unreadable, absent, or disagrees — a
    torn early write reads as 'not yet bindable', never as a wrong name."""
    base = os.path.basename(session_dir.rstrip("/"))
    sid = _state_id(session_dir)
    if isinstance(sid, str) and sid and sid == base:
        return sid
    return None


def _state_id(session_dir: str):
    """state.json's ``id``: a non-empty string, or None when the file is absent or unreadable
    (a write still in flight — the caller waits rather than guessing)."""
    try:
        with open(os.path.join(session_dir, "state.json"), "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    sid = state.get("id") if isinstance(state, dict) else None
    return sid if isinstance(sid, str) and sid else None


def _wire_path_for(session_dir: str):
    """The main agent's wire file under a session dir — subagents live in `agents/agent-N/`
    and are never the pane's conversation (52 of 220 measured files are subagent wires; the
    path shape itself excludes them, claude's `subagents/` rule). ``None`` until the file
    exists — kimi writes it from the first exchange, not at spawn."""
    path = os.path.join(session_dir, "agents", "main", "wire.jsonl")
    return path if os.path.isfile(path) else None


def _kimi_prompts_of(path: str) -> list:
    """A candidate wire file's operator prompts, for the binder: `turn.prompt` records with
    the user origin, raw text — the BOILERPLATE filter is the binder's own step, applied to
    whatever the file holds, same contract as codex's `_prompts_of`. Read through the family's
    tolerant reader: this is BINDING evidence, not the per-tick writer path."""
    try:
        records = vendor_ingest.read_records(path)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for rec in records:
        if isinstance(rec, dict) and rec.get("type") == "turn.prompt":
            origin = rec.get("origin")
            if isinstance(origin, dict) and origin.get("kind") == _USER_ORIGIN:
                text = _prompt_text_kimi(rec)
                if text:
                    out.append(text)
    return out


#: The post-migration kimi store root — the ONE root both discovery scans below share.
#: RE-MEASURED 2026-08-15 (the mis-bind card's store-layout check): the live box holds
#: `~/.kimi-code/sessions/wd_*/session_<uuid>/agents/main/wire.jsonl` — 184 wires matched by
#: exactly the candidate glob built from this root, including both of tonight's incident
#: sessions. `vendor_ingest.FORMATS["kimi"]` still names `.kimi/sessions/*/*/wire.jsonl` ON
#: PURPOSE: that is the FROZEN pre-migration store (froze 2026-07-21) whose protocol-1.10
#: `{timestamp, message:{type: TurnBegin|…}}` records are what `vendor_kimi` parses — a
#: different record format at a different path depth from this store's `turn.prompt` /
#: `context.append_loop_event` shapes, which are THIS adapter's own parsers. The two globs
#: cannot match each other's files by construction; the binding path never consults
#: FORMATS["kimi"].
_KIMI_STORE = "~/.kimi-code/sessions"


def _windowed_wire_candidates(since_epoch) -> list:
    """kimi wire files modified at or after ``since_epoch`` — the fallback binder's candidate
    set. Same honest narrowing as codex's: the pane's own wire was necessarily written inside
    its lifetime; the 220-file corpus's stale stubs (this system's own `hi` protocol opens
    every session) were not. Corroboration is then trivially the windowed set itself."""
    from chat_history import provider_adapters as _root
    if since_epoch is None:
        return []
    import glob
    pattern = os.path.expanduser(
        os.path.join(_root._KIMI_STORE, "*", "session_*", "agents", "main", "wire.jsonl"))
    try:
        paths = glob.glob(pattern)
    except Exception:  # noqa: BLE001
        return []
    return vendor_ingest.written_within(paths, since=since_epoch)


def _bind_wire_path(path: str, via: str, *, conflict: str) -> dict:
    """The bind verdict for one wire file: its session dir's corroborated id, a wait while
    state.json is still mid-write, or a refusal when the dir name and the file's own state
    DISAGREE — positive contradictory evidence (codex's lock-vs-meta conflict door, on kimi's
    two shapes), never an averaged guess."""
    session_dir = os.path.dirname(os.path.dirname(os.path.dirname(path.rstrip("/"))))
    sid = _state_id(session_dir)
    if sid is None:
        # Still a WAIT, so still unbound — and requirement 3 (the mis-bind card) says every
        # unbound state must visibly explain itself: this torn-state wait carries its pending
        # reason like every other kimi wait door.
        return {"wait": "session_state_not_readable_yet",
                "pending": "binding_pending:session_state_not_readable_yet"}
    if sid != os.path.basename(session_dir):
        return {"fallback": conflict}
    return {"bind": {"transcript_path": _tilde(path), "session_uuid": sid, "via": via}}


def discover_kimi_binding(pane: dict, record: dict, *, age_s: float,
                          timeout_s: float) -> dict:
    """The kimi binding decision for one unbound pane. Never raises; never guesses.

    Same door shapes as codex's: ``{"bind": …}`` persisted durably, ``{"fallback": reason}``
    permanent and visible, ``{"wait": why}`` costs a report line.

    THE PRIORITY IS THE CARD'S, mapped onto what 0.34.0 actually holds: (a) a mint is DEAD
    (probed: `-S` is resume-only, exit 1 "Session not found"); (b) open-fd discovery — the
    session dir the pane's process tree holds open DURING a write (the only time kimi holds
    anything per-session — measured). Exactly one session dir binds, corroborated by
    state.json's id equalling the dir name; more than one is separated by the ledger binder
    or refused, never averaged; (c) the ledger prompt binder — `vendor_binding`'s own
    decision function — at the bind timeout over mtime-windowed wire candidates. AMBIGUOUS
    and UNBINDABLE are both permanent visible fallbacks; an empty ledger key is a pane nobody
    has typed into yet, and it waits until the timeout makes the absence terminal.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    held = _root.kimi_session_fds(pane.get("pid"))
    if held is not None:
        session_dirs = held["session_dirs"]
        if len(session_dirs) == 1:
            path = _wire_path_for(session_dirs[0])
            if not path:
                return {"wait": "wire_not_written_yet",
                        "pending": "binding_pending:wire_not_written_yet"}
            return _bind_wire_path(path, via="fd",
                                   conflict="fd_discovery_conflict:dir_vs_state")
        if session_dirs:
            # More than one session advertised in ONE process tree — two kimis in one pane, a
            # reused pid. The prompts decide if they can; the binder refuses ties, and with
            # no usable key yet there is nothing to decide with, so it waits for one.
            candidates = [p for p in (_wire_path_for(d) for d in session_dirs) if p]
            return _ledger_decide_kimi(pane_id, record, candidates, via="fd+ledger",
                                       prefix="fd_discovery_ambiguous",
                                       final=age_s >= timeout_s)
    elif age_s < timeout_s:
        return {"wait": "proc_unreadable", "pending": "binding_pending:proc_unreadable"}
    # No evidence held (kimi's steady state between writes) or, past the timeout, an
    # unreadable /proc: the ledger binder owns the verdict over the wires written inside this
    # pane's lifetime.
    if record.get("prompt_authority") == "orchestrator":
        # A crew/train pane has no ledger key and its binding window never opens, so neither
        # the timeout nor the prompt binder ever arrives: live 2026-10-02 (train run
        # 2026-10-02_0015) the pane sat `no_session_evidence_held_yet` for six minutes beside
        # a session dir whose own state.json named its cwd.
        return _window_decide_kimi(pane_id, record)
    if age_s < timeout_s:
        return {"wait": "no_session_evidence_held_yet",
                "pending": "binding_pending:no_session_evidence_held_yet"}
    return _ledger_decide_kimi(pane_id, record, None, via="ledger", prefix="ledger_bind",
                               final=True)


def _window_decide_kimi(pane_id: str, record: dict) -> dict:
    """The session of an ORCHESTRATOR-driven pane, decided without a ledger key or a held fd:
    the session dir CREATED inside this pane's lifetime whose own state.json names this pane's
    cwd, claimed by no other registry row. Exactly one binds — and only once two consecutive
    ticks agree (the mis-bind card's stability rule: one snapshot of a lazily-flushed store is
    not uniqueness). A dir whose state.json is unreadable is uncertainty and waits; more than
    one candidate waits; the dir-vs-state id corroboration is `_bind_wire_path`'s, unchanged.
    """
    from chat_history import provider_adapters as _root
    from chat_history import provider_session_registry as _registry
    import glob

    def _wait(why):
        return {"wait": why, "pending": f"binding_pending:{why}"}

    minted = _epoch(record.get("minted_epoch"))
    if minted is None:
        minted = _epoch(record.get("minted_at"))
    cwd = str(record.get("cwd") or "")
    if minted is None or not cwd:
        return _wait("orchestrator_window_unscoped")
    try:
        claimed = {str(rec.get("session_uuid")) for pid, rec in _registry.pane_records().items()
                   if pid != pane_id and rec.get("cli") == "kimi" and rec.get("session_uuid")}
        dirs = glob.glob(os.path.expanduser(os.path.join(_root._KIMI_STORE, "*", "session_*")))
    except Exception:  # noqa: BLE001 — unreadable evidence is uncertainty, never permission
        return _wait("orchestrator_window_unreadable")
    free = []
    for d in dirs:
        try:
            st = os.stat(d)
        except OSError:
            continue
        if not os.path.isdir(d) or st.st_ctime < minted - 2.0:
            continue
        state_cwd = _kimi_state_cwd(d)
        if state_cwd is None:
            return _wait("session_state_not_readable_yet")
        if not _same_cwd(state_cwd, cwd) or os.path.basename(d) in claimed:
            continue
        free.append(d)
    if len(free) != 1:
        _KIMI_BIND_MEMO.pop(str(pane_id), None)
        return _wait("orchestrator_window_empty" if not free
                     else f"orchestrator_window_ambiguous:{len(free)}")
    path = _wire_path_for(free[0])
    if not path:
        return _wait("wire_not_written_yet")
    token = ("window", path)
    if _KIMI_BIND_MEMO.get(str(pane_id)) != token:
        _KIMI_BIND_MEMO[str(pane_id)] = token
        return _wait("orchestrator_window_confirming")
    return _bind_wire_path(path, via="window", conflict="window_bind_conflict:dir_vs_state")


def _session_dir_of_wire(path: str) -> str:
    """The session dir a wire path lives under (`<dir>/agents/main/wire.jsonl`)."""
    return os.path.dirname(os.path.dirname(os.path.dirname(str(path).rstrip("/"))))


def _kimi_state_cwd(session_dir: str):
    """state.json's ``cwd``, or None when the file is absent/unreadable/shapeless — a torn
    early write reads as 'unknown', and the caller treats unknown as fail-closed."""
    try:
        with open(os.path.join(session_dir, "state.json"), "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    cwd = state.get("cwd") if isinstance(state, dict) else None
    return cwd if isinstance(cwd, str) and cwd else None


def _same_cwd(a, b) -> bool:
    try:
        return os.path.realpath(str(a)) == os.path.realpath(str(b))
    except (OSError, ValueError):
        return False


def _overlapping_sibling_keys(pane_id: str, record: dict, since_epoch) -> list:
    """Other kimi panes in the SAME cwd whose lifetime overlaps this pane's bind window —
    the mis-bind card's first overlap source (registry mint times).

    Returns ``[(sibling_pane_id, usable_key_or_None)]``. A sibling counts when it is still
    UNBOUND (a live claimant, whenever minted — tonight's pane pair was minted 97s apart)
    or when its mint/bind falls inside our window. ``None`` for a key means the sibling's
    ledger could not be read: unknown, and unknown is a blocker (fail closed) — its session
    could hold exactly our prompts.
    """
    try:
        from .. import provider_session_registry as _psr
        rows = _psr.pane_records()
    except Exception:  # noqa: BLE001 — a registry read defect must never stall the tick
        return []
    out = []
    for pid, rec in rows.items():
        if pid == str(pane_id) or not isinstance(rec, dict) or rec.get("cli") != "kimi":
            continue
        if not _same_cwd(rec.get("cwd") or "", record.get("cwd") or ""):
            continue
        # A retired, never-bound row is forensic history, not a live claimant.  Keeping it in
        # ``pane_records`` is intentional, but treating it as perpetually pending means one
        # ordinary crash/close can block every later Kimi pane in this cwd forever.  Rows whose
        # mint/bind actually falls inside this pane's window still take the ``in_window`` path
        # below, so the cross-session overlap shield remains fail-closed for real overlap.
        pending = (rec.get("effective_source") == "provider"
                   and not rec.get("transcript_path")
                   and not rec.get("retired_at"))
        minted = _epoch(rec.get("minted_epoch"))
        if minted is None:
            minted = _epoch(rec.get("minted_at"))
        bound = _epoch(rec.get("bound_at"))
        in_window = since_epoch is not None and (
            (minted is not None and minted >= since_epoch)
            or (bound is not None and bound >= since_epoch))
        if not (pending or in_window):
            continue
        try:
            sib = vendor_ingest.ledger_sends(pid)
        except Exception:  # noqa: BLE001
            sib = None
        if sib is None:
            out.append((pid, None))
            continue
        try:
            out.append((pid, vendor_binding.usable_prompts(list(sib.sends), "kimi")))
        except ValueError:
            out.append((pid, None))
    return out


def _unflushed_same_cwd_dirs(record: dict, since_epoch, candidates: dict) -> list:
    """Same-cwd session dirs CREATED inside the bind window whose wire yields no usable
    prompt yet — the mis-bind card's second overlap source (session dir ctimes).

    Each is an INVISIBLE candidate: a session that exists but whose lazily-flushed wire the
    candidate scan cannot read yet — tonight's `5eb465df`, whose unflushed `hi` made the
    WRONG session look unique. A dir whose state.json is unreadable counts as same-cwd
    (a write still in flight is exactly the mid-creation shape being guarded against).
    """
    from chat_history import provider_adapters as _root
    if since_epoch is None:
        return []
    import glob
    visible = set()
    for path, prompts in candidates.items():
        try:
            if vendor_binding.usable_prompts(list(prompts), "kimi"):
                visible.add(_session_dir_of_wire(path))
        except (TypeError, ValueError):
            continue
    out = []
    pattern = os.path.expanduser(os.path.join(_root._KIMI_STORE, "*", "session_*"))
    try:
        dirs = glob.glob(pattern)
    except Exception:  # noqa: BLE001
        return []
    for d in dirs:
        try:
            st = os.stat(d)
        except OSError:
            continue
        if not os.path.isdir(d) or st.st_ctime < since_epoch or d in visible:
            continue
        cwd = _kimi_state_cwd(d)
        if cwd is not None and not _same_cwd(cwd, record.get("cwd") or ""):
            continue
        out.append(d)
    return out


#: pane_id -> (session wire path, usable key tuple) from the PREVIOUS tick's unique-candidate
#: evaluation — the mis-bind card's stability requirement: a ledger bind commits only when two
#: consecutive coordinator ticks produce the SAME unique candidate, because a one-tick snapshot
#: of a lazily-flushed store is not evidence of uniqueness (tonight's bind committed on exactly
#: such a snapshot). Process-local by design: a restart simply re-confirms over two fresh ticks.
_KIMI_BIND_MEMO: dict = {}


def _ledger_decide_kimi(pane_id: str, record: dict, paths, *, via: str, prefix: str,
                        final: bool) -> dict:
    """Run `vendor_binding.bind` over ``paths`` (or the mtime-windowed filesystem set when
    ``paths`` is None) and translate its verdict into a discovery outcome.

    THE MIS-BIND GATES (2026-08-15 live-leak card), in front of the binder's own verdict:

      1. DISTINCTIVENESS — the bind must never commit while any overlapping same-cwd session
         could hold exactly our prompt sequence: a sibling pane whose usable ledger key our
         own key is a prefix of (or equal to) means the sibling's session — WHEREVER its
         lazily-flushed wire is — matches our key too; a same-cwd session dir created in the
         window with no readable prompts is an invisible candidate outright. Both WAIT with a
         visible reason and never terminalize: a distinctive prompt (or the flush) resolves
         them, which is exactly what the timeout-terminal AMBIGUOUS could not offer tonight.
      2. STABILITY — a unique BOUND commits only when two consecutive ticks name the same
         candidate under the same key (`_KIMI_BIND_MEMO`).

    Every wait carries a ``pending`` reason the coordinator persists — the card's
    visible-pending mandate: tonight's blank panel with empty diagnostics is a bug even when
    the refusal itself is right.
    """
    from chat_history import provider_adapters as _root
    try:
        key = vendor_ingest.ledger_sends(pane_id)
    except Exception:  # noqa: BLE001 — a binding defect must never stall the coordinator tick
        log.exception("kimi ledger key read failed for pane %s", pane_id)
        key = None
    if key is None:
        _KIMI_BIND_MEMO.pop(str(pane_id), None)
        return {"fallback": f"{prefix}:ledger_unreadable"} if final else {
            "wait": "ledger_unreadable", "pending": "binding_pending:ledger_unreadable"}
    sends = list(key.sends)
    try:
        usable = vendor_binding.usable_prompts(sends, "kimi")
    except ValueError:
        usable = []
    if not usable:
        # No key, no verdict: a pane with nothing typed (or only wrappers) must not be
        # condemned by a binder that was given nothing to match. ``final`` makes it terminal.
        _KIMI_BIND_MEMO.pop(str(pane_id), None)
        return {"fallback": f"{prefix}:{vendor_binding.UNBINDABLE}"} if final else {
            "wait": "no_usable_prompts_yet",
            "pending": "binding_pending:no_usable_prompts_yet"}
    since = _epoch(getattr(key, "since", None))
    if since is None:
        since = _epoch(record.get("minted_epoch"))
    if since is None:
        since = _epoch(record.get("minted_at"))
    if paths is None:
        paths = _root._windowed_wire_candidates(since)
    candidates = {p: _kimi_prompts_of(p) for p in paths}
    blockers = [pid for pid, sib_key in _overlapping_sibling_keys(pane_id, record, since)
                if sib_key is None or usable == sib_key[:len(usable)]]
    unflushed = _unflushed_same_cwd_dirs(record, since, candidates)
    if blockers or unflushed:
        _KIMI_BIND_MEMO.pop(str(pane_id), None)
        parts = [f"candidates={len(candidates) + len(unflushed)}"]
        if blockers:
            parts.append(f"same_cwd_siblings={len(blockers)}")
        if unflushed:
            parts.append(f"unflushed_same_cwd_sessions={len(unflushed)}")
        return {"wait": "binding_not_distinctive",
                "pending": "binding_pending:" + ",".join(parts)
                           + ",awaiting distinctive prompt"}
    verdict = vendor_binding.bind(candidates, sends, cli="kimi", corroborated=list(paths))
    if verdict.status == vendor_binding.BOUND:
        token = (verdict.session, tuple(usable))
        if _KIMI_BIND_MEMO.get(str(pane_id)) != token:
            _KIMI_BIND_MEMO[str(pane_id)] = token
            return {"wait": "binding_candidate_unconfirmed",
                    "pending": "binding_pending:candidates=1,awaiting confirmation tick"}
        out = _bind_wire_path(verdict.session, via=via,
                              conflict=f"{prefix}:state_conflict:dir_vs_state")
        if "bind" in out or "fallback" in out:
            _KIMI_BIND_MEMO.pop(str(pane_id), None)
        return out
    _KIMI_BIND_MEMO.pop(str(pane_id), None)
    return {"fallback": f"{prefix}:{verdict.status}"}


def _wire_prompt_matches_send(wire_prompt: str, send: str) -> bool:
    """Does a wire user prompt correspond to a ledger send? Both sides are already
    usable-normalized (whitespace-folded, wrappers gone), so equality is the ordinary case;
    the containment fallback is DIRECTIONAL, the coordinator's `_prompt_matches_ledger` rule:
    a delivery envelope can only ADD bytes on the provider side, and a short fragment must
    not vouch for an unrelated prompt."""
    if not wire_prompt or not send:
        return False
    if wire_prompt == send:
        return True
    return len(send) >= 16 and len(wire_prompt) > len(send) and send in wire_prompt


def wire_diverges_kimi(pane_id: str, records) -> str:
    """The mis-bind detector (the 2026-08-15 card's belt and braces): "" while the bound
    wire's user prompts are, in order, prompts THIS pane's ledger sent; a diagnostic the
    moment the wire shows one the ledger never sent — the reverse of alignment, a foreign
    prompt in "our" session, positive evidence the binding names someone else's session.

    Fail-open on OUR OWN read failures only: an unreadable ledger, or one with a retention
    hole (`complete=False` — a wire prompt from the discarded head would read foreign),
    proves nothing and condemns nothing. Machine-origin and wrapper prompts count for
    nothing on either side (`_usable_prompt_kimi` / `usable_prompts`), so kimi writing to
    itself can never trip this.
    """
    wire = [t for t in (_usable_prompt_kimi(rec) for rec in records
                        if isinstance(rec, dict) and rec.get("type") == "turn.prompt") if t]
    if not wire:
        return ""
    try:
        key = vendor_ingest.ledger_sends(pane_id)
    except Exception:  # noqa: BLE001 — never condemn a lane on our own read failing
        return ""
    if key is None or not getattr(key, "complete", True):
        return ""
    try:
        sends = vendor_binding.usable_prompts(list(key.sends), "kimi")
    except ValueError:
        return ""
    pos = 0
    for prompt in wire:
        for j in range(pos, len(sends)):
            if _wire_prompt_matches_send(prompt, sends[j]):
                pos = j + 1
                break
        else:
            return f"bound_session_diverged:foreign_prompt:{prompt[:60]!r}"
    return ""


KIMI = Adapter(
    cli="kimi",
    provenance="provider_kimi",
    group_turns=group_turns_kimi,
    format_health=format_health_kimi,
    tail_ends_on_text=tail_ends_on_text_kimi,
    record_when=record_when_kimi,
    discover=discover_kimi_binding,
    open_transcripts=held_session_ids_kimi,
    ledger_divergence=wire_diverges_kimi,
    # kimi's wire ALWAYS closes a turn with `turn.ended` (protocol 1.5, measured: every
    # completed session fully closed), so the generic stall release would only ever publish a
    # pre-close partial that the next flush then rewrites in place — the card's forbidden
    # shape. The tail waits for its close (or stops being the tail); a crashed turn's partial
    # is simply never released.
    tail_stall_settles=False,
    # The wire is append-only and a `content.part` text event is final when written: a
    # record-by-record replay of the 72 newest real wires (165 turns, 7,352 snapshots,
    # 2026-10-02) found NO snapshot whose earlier texts or ids changed or reordered. So the
    # open turn's text is shown as it lands and grows through the extend door — which is what
    # the stall release above could not do safely: it would publish a partial as a SETTLED
    # turn. A kimi turn runs long (median 516 s, first text on record 509 s before its close),
    # so without this the pane shows only its briefing for minutes. UNMEASURED LIVE: the
    # account could not run kimi on the day; if kimi buffers its wire the view lags the
    # terminal by that buffer, it cannot go wrong.
    tail_streams=True,
)
