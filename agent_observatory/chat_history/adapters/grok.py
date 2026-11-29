"""The grok provider Conversation adapter."""
from __future__ import annotations

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _held_dir_re, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde,
    antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# --------------------------------------------------------------------------- grok records
#
# THE GROK ADAPTER, AND THE MEASUREMENTS IT STANDS ON (this box, 2026-08-14, grok 0.2.103 —
# `/home/user/.local/bin/grok`, which the suite spawns as `grok --always-approve`). Every
# figure below was re-measured for this card over ALL 132
# `~/.grok/sessions/<url-encoded-cwd>/<uuidv7>/chat_history.jsonl` (70 cwd buckets) — the
# gated card's Phase-0 citations, verified against the live build rather than carried:
#
#   * A MINT FLAG EXISTS — AND THE GATE STILL CHOSE DISCOVERY. `-s/--session-id <UUID>`
#     names a NEW conversation (verified on `grok --help`, 0.2.103), but the gated card's
#     binding prescription is the discovery track — open-fd first, the ledger binder as
#     fallback, ambiguity refused, never newest-wins — codex/kimi/qwen's shape, taken here.
#     The identity-owning argv tokens (`-c/--continue`, `-r/--resume`, `-s/--session-id`,
#     `--fork-session`) make a pane out of scope, permanent visible screen — the registry's
#     rule, on grok's vocabulary.
#   * THE ENCRYPTED QUARTER IS THE REASONING AND NOTHING BUT — the card's headline gate,
#     verified with zero exceptions: `encrypted_content` rides ONLY `reasoning` records
#     (2,731 of them; 0 on any other type). user content is a plaintext parts LIST (969/969
#     — {type,text} parts, plus 37 {type,url} attachment references riding BESIDE a text
#     part), assistant content a plaintext str (2,557/2,557), tool_result content a str.
#     Reasoning never reaches the Conversation BY TYPE — `reasoning` has been in
#     `vendor_turns.HIDDEN_KINDS` since vendor step 6.
#   * SESSION IDENTITY IS THE DIRECTORY NAME — a uuidv7, 132/132. NO chat record carries a
#     session id, a uuid, or a timestamp (zero measured — kimi's position). The bind-time
#     corroboration is the sibling events.jsonl's first `turn_started.session_id`, which must
#     EQUAL the dir name: 123 match / 0 mismatch / 9 pre-first-turn sessions with none yet,
#     `schema_version: "1.0"` on every one. Per tick, the gate is the per-record identity
#     fields below plus the consumed-prefix byte digest.
#   * RECORD IDENTITY IS POSITIONAL; PROMPT IDENTITY IS ORDINAL. user/assistant records
#     carry no id, so group keys and member ids are `index:<n>` — kimi's rule, safe because
#     a rewritten file trips the byte digest. What user records DO carry is `prompt_index`:
#     the operator-prompt ordinal, exactly 0..n-1 in stream order over the records that carry
#     it, in EVERY file (132/132) — the card's "alignment gift", mechanised as a health-gate
#     invariant below. And since every prompt_index-carrying record opens a group, group seq
#     == grok's own ordinal BY CONSTRUCTION — ordinal-checked alignment, stronger than the
#     text match alone.
#   * SYNTHETIC user records (`synthetic_reason`: system_reminder 348 / project_instructions
#     10 / task_completed 21) are NOT the operator. The two kinds WITHOUT prompt_index open
#     NOTHING and break nothing: they sit mid-stream (287 measured between two user records)
#     and assistant text following them belongs to the OPEN turn (38 measured) — a hard
#     boundary there would steal those reply chunks. The one kind WITH prompt_index
#     (task_completed, 21) opens a WRAPPER group: grok itself numbered the turn, so its reply
#     must not attach to the previous operator turn — kimi's machine-turn rule — and the
#     group is never aligned nor written. User records with NEITHER field (113) are
#     `<user_info>`/`<image_files>` scaffolding — zero survive the measured
#     BOILERPLATE["grok"] filter — and open nothing. `prior_turn_interrupt` (12) rides
#     NON-synthetic prompt_index records: real operator prompts (an Esc-interrupting new
#     submission), ordinary groups.
#   * AND WHAT THAT MACHINE TURN COSTS (the 2026-08-16 reply-loss card, re-measured over all
#     140 chat files on this box): grok ANSWERS its own `task_completed` turn, out loud and on
#     screen — 21 wrapper groups carry 3,430 characters of assistant prose, up to a whole run's
#     closing report. Never writing it is right (no ledger turn authorises it); dropping it in
#     SILENCE was not. `unowned_replies_grok` below counts it, and the orphan case with it.
#     RE-MEASURED 2026-08-16 by the verification pass, through this shipped hook, over all 155
#     chat files this box then held (its own two live probe panes included): 27 unowned
#     replies, 0 orphans, 16 of them at stream index >= 100 and the deepest at index:374 —
#     which is why the visible locator's cap has to outlive the NUMBER rather than match a
#     uuid's width (`_HOLD_RECORD_CAP`, pinned in this lane since).
#   * THE SETTLE SHAPE: measured tails are assistant 116 / user 16 — grok writes NO close
#     record to chat_history (an interrupted turn is the completed shape minus its final
#     text). The tail settles only when the last non-`system` record is an assistant record
#     with visible text and NO tool_calls: a call-carrying assistant record is mid-turn
#     (1,573 text-less, 525 with narration text — narration before the call is not an
#     ending); reasoning / tool_result / backend_tool_call tails are work in flight; a user
#     tail is a reply not yet arrived. grok KEEPS the generic stall release
#     (tail_stall_settles=True) — claude/codex/qwen's position, the opposite of kimi's
#     always-closing wire.
#   * FD EVIDENCE IS HELD AND STABLE, NOT TRANSIENT — measured live on 0.2.103 during this
#     card's own two-mode proof (0.1–0.25s /proc poll over two panes, spawn through a 14k-char
#     streaming story): the pane's grok process holds its session dir's `events.jsonl` open
#     CONTINUOUSLY from the first exchange (the session dir itself is created on the first
#     turn — a composer-idle pane holds NOTHING, which is the pre-exchange steady state, not
#     a verdict), and `chat_history.jsonl` is appended in whole-record writes, never held.
#     So discovery matches any fd target under `*/.grok/sessions/*/<uuidv7>/`: exactly one
#     session dir = binding evidence (corroborated by that very events.jsonl's own
#     `turn_started.session_id` equalling the dir name); zero matches = the pane has not
#     exchanged yet — never a verdict; the ledger binder owns the timeout, and ambiguity is a
#     permanent visible fallback, never a guess.

#: The whole record-type census, restated as a set (the health gate needs membership, not
#: counts — codex's `_KNOWN_PAYLOAD_TYPES` rule). vendor_grok's own census list, verbatim.
#: Anything else counts toward the shared unknown threshold: one novel sidecar must not
#: freeze the lane, a format shift must.
_KNOWN_RECORD_TYPES_GROK = frozenset({
    "user", "assistant", "reasoning", "tool_result", "system", "backend_tool_call",
})


def _user_text_grok(rec) -> str:
    """The joined text parts of a user record — `vendor_grok._user_text`, so the body-shape
    knowledge (the {type,url} attachment shape carries no typed text) stays in the measured
    module (codex's `_message_text` rule)."""
    return vendor_grok._user_text(rec)


def _usable_prompt_grok(rec) -> str:
    """The operator's own words out of a user record, or "" for machine/wrapper traffic.

    TYPED FIRST, and grok is the CLI that MARKS its machine traffic — twice. A
    `synthetic_reason` (system_reminder / project_instructions / task_completed — 379
    measured) is grok's own word for "not the operator" (qwen's subtype door, grok's field).
    And `prompt_index` is the operator-prompt ordinal: EVERY real prompt carries one and the
    carriers tile 0..n-1 with no gaps (132/132 files) — a user record WITHOUT it
    (`<user_info>` scaffolding, system_reminder) is not a prompt whatever its text says
    (kimi's origin-kind door, grok's field). THEN the vendor lane's measured text filter
    (BOILERPLATE["grok"]: unwrap `<user_query>` — 388 of 858 openers, correctness for grok,
    without which the stored prompts never equal the ledger's sends — and drop our wrappers
    plus user_info/image_files), exactly the filter the binder's grok row was measured
    against.
    """
    if rec.get("type") != "user" or rec.get("synthetic_reason"):
        return ""
    if type(rec.get("prompt_index")) is not int:
        return ""
    usable = vendor_binding.usable_prompts([_user_text_grok(rec)], "grok")
    return usable[0] if usable else ""


def group_turns_grok(records) -> list:
    """grok chat records → ordered logical turns, same group shape as claude's grouper.

    Sequential over grok's own ordinals, not a parent walk (there is no parentUuid here):
    a user record CARRYING `prompt_index` opens a group — an operator prompt
    (``wrapper=False``), or grok's numbered machine turn (`task_completed`), or a textless /
    wrapper-text prompt (``wrapper=True`` — kimi's machine-turn rule: grok numbered the
    turn, so its reply must not attach to the previous operator turn; never aligned, never
    written, cursor-tracked). A user record WITHOUT prompt_index (system_reminder /
    project_instructions / `<user_info>` scaffolding) opens NOTHING — it sits INSIDE the
    stream (287 measured between two user records) and assistant text after it stays with
    the open group (38 measured), which is the whole reason the boundary is the ordinal and
    not the record type. The reply is the open group's assistant `content` strings in stream
    order, each keyed on its record's stream index — grok records carry no conversational id
    (zero measured), so index keys are kimi's answer, safe because the consumed-prefix byte
    digest makes a rewritten file a health stop. An assistant record with no open group is
    orphaned and left out rather than guessed in — claude's unknown-parent rule, reached
    sequentially. reasoning (the hidden kind — the encrypted quarter), tool_result,
    backend_tool_call and system records are not conversation and touch nothing.
    """
    groups: list = []
    current = None
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "user":
            if type(rec.get("prompt_index")) is not int:
                continue                    # scaffolding: no ordinal, no boundary, no group
            usable = _usable_prompt_grok(rec)
            current = {"prompt_uuid": f"index:{index}", "seq": len(groups),
                       "texts": [], "uuids": [], "blocks": [], "last_index": index,
                       "prompt_text": usable, "wrapper": not bool(usable)}
            groups.append(current)
            continue
        if rtype != "assistant" or current is None:
            continue
        text = rec.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        uid = f"index:{index}"
        current["last_index"] = index
        current["texts"].append(text)
        current["blocks"].append((uid, text))
        current["uuids"].append(uid)
    return groups


def unowned_replies_grok(records, groups) -> list:
    """``[(index key, text)]`` for the visible reply text NO WRITABLE TURN carries — this
    lane's silent drops, made countable (claude's `unowned_replies` hook, grok's rows).
    ``groups`` must be `group_turns_grok(records)` over THIS record list.

    Two exclusions are correct and stay; what was wrong is that neither could be SEEN — the
    2026-08-16 grok reply-loss card's own drop point:

      * A WRAPPER group's reply. grok's numbered machine turn (`synthetic_reason:
        task_completed` on a `prompt_index`-carrying user record) is grok reporting its OWN
        background task, monitor or subagent finishing — nobody typed it, it aligns to no
        ledger turn, and its reply may never be quoted as the answer to one. But the CLI DID
        say it and DID render it: measured over all 140 chat files on this box, 21 such turns
        carry 3,430 characters of assistant prose — one of them a whole train run's closing
        report, the last thing that session ever said — that the Conversation simply did not
        have, with `effective_source=provider`, `fallback_reason=""` and nothing held anywhere.
        The refusal is kept; the silence is not.
      * An assistant record that reaches NO open group — text before the file's first
        `prompt_index` record (the grouper's orphan rule). Zero occurrences over those same 140
        files, 2026-08-16: grok's stream opens with `system` + scaffolding and no reply
        precedes the first ordinal. Counted anyway — what makes it safe to leave the grouper's
        single forward pass alone is that it can no longer fail quietly.

    Reply text a WRITABLE turn carries is excluded whether it was written or HELD — the hold
    half of `hold_reason` already speaks for those, and a reason that cries wolf is worth no
    more than the silence it replaced. The key is the record's stream index (grok records carry
    no conversational id — zero measured), which is the same key the grouper uses.
    """
    owned = {uid for g in groups if not g["wrapper"] for uid in g["uuids"]}
    out: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        text = rec.get("content")
        if not (isinstance(text, str) and text.strip()):
            continue
        uid = f"index:{index}"
        if uid in owned:
            continue
        out.append((uid, text))
    return out


def tail_ends_on_text_grok(records) -> bool:
    """True when the file's last MEANINGFUL record is an assistant record with visible text
    and NO tool_calls — the shape a finished grok turn ends on (116 of 132 measured tails).

    `system` records answer nothing and are skipped (one per file — grok's own preamble).
    A trailing user record means the reply has not arrived (16 measured tails — interrupted
    or abandoned turns); trailing reasoning (the hidden kind), tool_result or
    backend_tool_call records are work in flight; an assistant record WITH tool_calls is
    mid-tool — narration before the call is not an ending (525 measured turn tails carry
    both, qwen's (functionCall, text, thought) rule on grok's flat calls)."""
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "system":
            continue
        if rtype != "assistant":
            return False                    # user: reply pending; the rest: in flight
        if rec.get("tool_calls"):
            return False                    # narrated or not, a tool call is in flight
        text = rec.get("content")
        return bool(isinstance(text, str) and text.strip())
    return False


def format_health_grok(records, session_id: str) -> str:
    """"" when the chat file is the shape this build knows; otherwise the diagnostic string.

    claude's per-record gate on grok's own identity fields, every requirement measured at
    100% over the 132-file corpus: `content` is a LIST on user (969/969) and a str on
    assistant (2,557/2,557), tool_result (4,586/4,586) and system (132/132); every tool call
    carries a non-empty `id` AND `name` (4,587/4,587 — the toolCallId correlation identity
    the card names); every reasoning record carries a non-empty `id` (2,731/2,731); and a
    present `prompt_index` is an int. AND THE ORDINAL INVARIANT — the card's alignment gift
    mechanised: the `prompt_index` values over the records carrying one are exactly 0..n-1
    in stream order (132/132 files), so a gap, a duplicate or a reorder is format drift,
    never a session to guess past. An EMPTY or wrong-typed field is exactly as unbindable
    as a mismatch — claude's fail-closed rule. Unknown record types trip the shared
    count-and-fraction threshold.

    ``session_id`` is unused: NO grok record carries a session identifier (zero measured —
    kimi's position). grok's session identity is the bound directory name, corroborated by
    the session's own events stream at bind; per tick, the identity fields above plus the
    consumed-prefix byte digest are the gate. Kept in the signature because the
    coordinator's adapter seam passes it.
    """
    del session_id
    total = unknown = 0
    expected_pi = 0
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        rtype = rec.get("type")
        if rtype not in _KNOWN_RECORD_TYPES_GROK:
            unknown += 1
            continue
        if rtype == "user":
            if not isinstance(rec.get("content"), list):
                return "required_identifier_missing:user.content"
            if "prompt_index" not in rec:
                continue                    # scaffolding carries none — measured
            if type(rec.get("prompt_index")) is not int:
                return "required_identifier_missing:prompt_index"
            if rec["prompt_index"] != expected_pi:
                # THE ORDINAL GATE: grok numbers its operator turns 0..n-1 with no gaps
                # (132/132 files). A broken sequence is the file saying its own alignment
                # key no longer means what this build measured it to mean.
                return (f"prompt_index_sequence_broken:"
                        f"{rec['prompt_index']}!={expected_pi}")
            expected_pi += 1
            continue
        if rtype == "assistant":
            if not isinstance(rec.get("content"), str):
                return "required_identifier_missing:assistant.content"
            calls = rec.get("tool_calls")
            if calls is None:
                continue
            if not isinstance(calls, list):
                return "required_identifier_missing:tool_calls"
            for call in calls:
                if not isinstance(call, dict):
                    return "required_identifier_missing:tool_call"
                for key in ("id", "name"):
                    value = call.get(key)
                    if not (isinstance(value, str) and value):
                        return f"required_identifier_missing:tool_calls.{key}"
            continue
        if rtype == "reasoning":
            rid = rec.get("id")
            if not (isinstance(rid, str) and rid):
                return "required_identifier_missing:reasoning.id"
            continue
        if rtype == "tool_result":
            tid = rec.get("tool_call_id")
            if not (isinstance(tid, str) and tid):
                return "required_identifier_missing:tool_call_id"
            continue
        if rtype == "system":
            if not isinstance(rec.get("content"), str):
                return "required_identifier_missing:system.content"
            continue
        # backend_tool_call: excluded from conversation by type; no per-record identifier
        # required (168 measured) — type membership above is its gate.
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def record_when_grok(records, group):
    """None, always: NO chat_history record carries a timestamp (zero measured over the
    132-file corpus — the monotonic ISO stamps of the card's ordering citation live on
    events.jsonl/updates.jsonl, not here). The store stamps arrival time, and the turn's
    ORDER is grok's own prompt_index ordinal — the stronger half of what a timestamp would
    have supplied."""
    return None


# ------------------------------------------------------------------ grok binding: discovery

#: The declared on-disk shape as a matchable absolute-path piece — a held fd target that IS
#: the session dir or anything under it (the chat JSONL mid-flush, its `.lock` sidecar,
#: events.jsonl, the terminal/ dir) names exactly one session. The bucket component is
#: grok's URL-encoded cwd (never a `/`), the session component its uuidv7 (132/132 measured)
#: — kimi's `_SESSION_DIR_RE` shape on grok's measured layout, built by the same
#: `_held_dir_re` on the OS's own separators (``^/…`` on POSIX, ``C:\…`` on Windows).
_SESSION_DIR_RE_GROK = _held_dir_re(
    (".grok", "sessions"),
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def grok_session_fds(pid) -> dict | None:
    """The grok session evidence held open in the pane's process tree:
    ``{"session_dirs": [abs session dir paths]}``, de-duplicated.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from
    an empty list, which means the tree was walked and holds nothing RIGHT NOW. Measured
    live on 0.2.103 for this card: grok holds the session's `events.jsonl` CONTINUOUSLY from
    the first exchange on, so a post-exchange pane advertises exactly one session dir — and
    a composer-idle pane holds NOTHING (grok creates the session dir on the first turn, not
    at spawn), so empty is the pre-exchange steady state, never a verdict. Only the bind
    timeout may end the wait, via the ledger prompt binder; ambiguity is a permanent visible
    fallback, never a guess.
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
            match = _SESSION_DIR_RE_GROK.match(target)
            if match and match.group(1) not in session_dirs:
                session_dirs.append(match.group(1))
    return {"session_dirs": session_dirs}


def held_session_ids_grok(pane: dict):
    """The session ids (dir names) the pane's process tree advertises RIGHT NOW — the
    restart re-attach re-verification surface. ``None`` = could not enumerate; empty set =
    enumerated, nothing held (a real state, no verdict); a non-empty set that excludes the
    recorded session id is positive evidence the pane's live session moved."""
    from chat_history import provider_adapters as _root
    held = _root.grok_session_fds(pane.get("pid"))
    if held is None:
        return None
    return {os.path.basename(d) for d in held["session_dirs"]}


def _chat_path_for_grok(session_dir: str):
    """The chat history under a session dir — grok writes it from the first exchange, not
    at spawn (kimi's wire rule). ``None`` until the file exists."""
    path = os.path.join(session_dir, "chat_history.jsonl")
    return path if os.path.isfile(path) else None


def _events_session_id(session_dir: str):
    """The session id the session's OWN events stream names: the first `turn_started`
    record's `session_id` — grok's bind-time corroboration axis, measured over all 132
    sessions: 123 equal the directory name, ZERO disagree, 9 pre-first-turn sessions hold
    none yet, and every one is stamped `schema_version: "1.0"` (the vendor versions this
    format). ``None`` when events.jsonl is absent, unreadable, or holds no turn_started
    YET — a torn early write reads as 'not yet bindable', never as a wrong name. Read
    through the family's tolerant reader: BINDING evidence, not the per-tick writer path."""
    for rec in vendor_ingest.read_records(os.path.join(session_dir, "events.jsonl")):
        if isinstance(rec, dict) and rec.get("type") == "turn_started":
            sid = rec.get("session_id")
            return sid if isinstance(sid, str) and sid else None
    return None


def _bind_chat_path_grok(path: str, via: str, *, conflict: str) -> dict:
    """The bind verdict for one chat_history file: the session id IS the directory name
    (uuidv7, 132/132 — no chat record carries one, measured), corroborated by the session's
    own events stream naming the SAME id — kimi's state.json rule (dir name == the file's
    own recorded identity) on grok's two shapes. A wait while the first turn_started is
    still in flight; a refusal when the directory name is not the declared uuid shape or
    the events stream names a DIFFERENT session — positive contradictory evidence, never an
    averaged guess."""
    session_dir = os.path.dirname(path.rstrip("/"))
    sid = os.path.basename(session_dir)
    if not _SID_RE.search(sid):
        return {"fallback": conflict}
    events_sid = _events_session_id(session_dir)
    if events_sid is None:
        return {"wait": "session_events_not_readable_yet"}
    if events_sid != sid:
        return {"fallback": conflict}
    return {"bind": {"transcript_path": _tilde(path), "session_uuid": sid, "via": via}}


def _grok_prompts_of(path: str) -> list:
    """A candidate chat file's user prompts, for the binder: the format's own measured
    extractor (`vendor_ingest._grok_prompts` — keyed on the RECORD type, text parts only,
    SYNTHETIC records yielded deliberately).

    THE BINDER'S CONTRACT, NOT THE LANE'S — qwen's flattened-extractor rule on grok's row:
    `vendor_binding`'s grok numbers (869 prompts, 858 openers, 339 system-reminders it
    drops with its own vocabulary, `<user_query>` unwrapped 388 times) were taken against
    exactly this input, and filtering here would silently move the ground they stand on.
    The machine-session refusal lives at the bind door: the fd gate asks
    `_usable_prompts_of_chat_grok` directly, and the ledger decide converts a BOUND on a
    lane-prompt-less file to UNBINDABLE."""
    try:
        return list(vendor_ingest.FORMATS["grok"].prompts(vendor_ingest.read_records(path)))
    except Exception:  # noqa: BLE001
        return []


def _usable_prompts_of_chat_grok(path: str) -> list:
    """A candidate chat file's LANE-usable operator prompts — `_usable_prompt_grok`'s typed
    rule per record (the synthetic door AND the prompt_index ordinal door, then the wrapper
    filter), which is exactly the set of prompts the grouper would open a non-wrapper group
    for. The fd gate's question is 'could this file ever align a ledger turn'; a file whose
    only user records are machine traffic is as unalignable as a prompt-less one. Read
    through the family's tolerant reader: binding evidence, not the per-tick writer path."""
    try:
        records = vendor_ingest.read_records(path)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        usable = _usable_prompt_grok(rec)
        if usable:
            out.append(usable)
    return out


def _lane_prompts_align_in_prefix_grok(path: str, usable_sends) -> bool:
    """The bind-door OCCURRENCE check, grok's row of qwen's `_lane_prompts_align_in_prefix` —
    one rule STRICTER than qwen's, and the reason is grok's own marker.

    The flattened binder's match is POSITIONAL over the FILTERED sequence:
    `vendor_binding.bind` runs `usable_prompts` over both the candidate's texts and the
    ledger's sends before matching — and grok's filter is the one that UNWRAPS
    `<user_query>`, which is what makes the stored prompts equal to the ledger's sends at
    all. This check rebuilds THAT sequence — every text part of every user record, in
    stream order, kept only when the binder's own filter keeps it (grok's per-part yields
    are the extractor's own unit) — with the record beside each surviving occurrence,
    windows it to the matched prefix (``min(len(filtered), len(key))``), and requires
    (a) EVERY occurrence inside the window to be a LANE-usable record and (b) the window's
    typed prompts aligning to the ledger as an ordered subsequence.

    WHY EVERY POSITION, NOT SOME (rework #1, the auditor's finding): qwen's guard asked only
    for typed evidence INSIDE the prefix, because qwen's `mid_turn_user_message` steer is
    genuinely operator-typed input riding a subtype — a ledger occurrence legitimately
    aligns to it. grok's `synthetic_reason` is the OPPOSITE shape: grok's own word for "the
    operator never typed this" (task_completed/system_reminder/project_instructions — 379
    measured, all machine). A genuine session of this pane records the operator's sends as
    NON-synthetic prompt_index records in order, so a matched prefix position backed only by
    a synthetic record — even when a later typed prompt gives the window real evidence — is
    grok itself proving that ledger occurrence belongs to someone else's session: a
    confident wrong bind, not path proof. Refused, permanently and visibly."""
    try:
        records = vendor_ingest.read_records(path)
    except Exception:  # noqa: BLE001
        return False
    occurrences = []          # [(record, folded_text)] — the binder's FILTERED candidate
    for rec in records:       # sequence, the record kept beside each surviving occurrence
        if not isinstance(rec, dict) or rec.get("type") != "user":
            continue
        for part in (rec.get("content") or []):
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if not isinstance(text, str):
                continue
            kept = vendor_binding.usable_prompts([text], "grok")
            if kept:
                occurrences.append((rec, kept[0]))
    window = occurrences[:min(len(occurrences), len(usable_sends))]
    if not window:
        return False
    typed = [_usable_prompt_grok(rec) for rec, _ in window]
    if not all(typed):
        # A matched prefix position supplied ONLY by machine traffic — the file's own
        # ordinal and synthetic markers say that ledger send never reached THIS session.
        return False
    return _ordered_subsequence(typed, usable_sends)


def _windowed_chat_candidates_grok(since_epoch) -> list:
    """grok chat files modified at or after ``since_epoch`` — the fallback binder's
    candidate set. Same honest narrowing as codex's and qwen's: the pane's own chat was
    necessarily written inside its lifetime; the corpus's stale same-`hi` stubs were not.
    Corroboration is then trivially the windowed set itself."""
    if since_epoch is None:
        return []
    try:
        paths = vendor_ingest.FORMATS["grok"].files()
    except Exception:  # noqa: BLE001
        return []
    return vendor_ingest.written_within(paths, since=since_epoch)


def discover_grok_binding(pane: dict, record: dict, *, age_s: float,
                          timeout_s: float) -> dict:
    """The grok binding decision for one unbound pane. Never raises; never guesses.

    Same door shapes as codex's, kimi's and qwen's: ``{"bind": …}`` persisted durably,
    ``{"fallback": reason}`` permanent and visible, ``{"wait": why}`` costs a report line.

    THE PRIORITY IS THE GATED CARD'S, mapped onto what 0.2.103 actually writes: (a) a mint
    EXISTS but the gate chose discovery (the card's prescription, taken); (b) open-fd
    discovery — a session dir the pane's process tree holds open (the chat JSONL mid-flush,
    its `.lock` sidecar, events.jsonl — anything under the dir names the same one session).
    Exactly one session dir binds, corroborated by the session's own events stream naming
    the directory's uuid — AND by the file yielding a LANE-usable prompt. THE MACHINE-
    SESSION REFUSAL APPLIES ON THIS PATH TOO (qwen's named risk, grok's corpus: headless
    and synthetic-only sessions carry no operator prompt): such a file is UNBINDABLE — the
    ledger alignment door could never match a provider prompt to a ledger turn, so binding
    it would hold every reply forever behind an empty Conversation. The file may still be
    mid-first-write (the first prompt_index record lands with the first exchange), so the
    absence WAITS; the bind timeout makes it terminal — a permanent visible screen
    fallback, never a bind on the fd evidence alone. More than one session dir is separated
    by the ledger binder or refused, never averaged; (c) the ledger prompt binder —
    `vendor_binding`'s own decision function — at the bind timeout over mtime-windowed chat
    candidates. AMBIGUOUS and UNBINDABLE are both permanent visible fallbacks. An empty
    ledger key is a pane nobody has typed into yet, and it waits until the timeout makes it
    terminal.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    held = _root.grok_session_fds(pane.get("pid"))
    if held is not None:
        session_dirs = held["session_dirs"]
        if len(session_dirs) == 1:
            path = _chat_path_for_grok(session_dirs[0])
            if not path:
                return {"wait": "chat_history_not_written_yet"}
            outcome = _bind_chat_path_grok(path, via="fd",
                                           conflict="fd_discovery_conflict:dir_vs_events")
            if "bind" not in outcome:
                return outcome
            # THE GATE USES THE LANE'S TYPED RULE, not the binder's flattened extractor:
            # `_usable_prompt_grok` refuses synthetic records by TYPE (a task_completed's
            # text passes the wrapper filter — it opens with no wrapper tag) and
            # ordinal-less scaffolding by the prompt_index door, which is exactly the set
            # of prompts the grouper would ever align to a ledger turn.
            usable = _usable_prompts_of_chat_grok(path)
            if usable:
                return outcome
            # The one held chat yields no usable prompt. Never a bind (above); a wait
            # while the first prompt_index record may still be in flight; terminal at the
            # timeout.
            if age_s >= timeout_s:
                return {"fallback": f"fd_bind:{vendor_binding.UNBINDABLE}"}
            return {"wait": "no_usable_prompts_yet"}
        if session_dirs:
            # More than one session advertised in ONE process tree — two groks in one
            # pane, a reused pid. The prompts decide if they can; the binder refuses ties,
            # and with no usable key yet there is nothing to decide with, so it waits for
            # one.
            candidates = [p for p in (_chat_path_for_grok(d) for d in session_dirs) if p]
            return _ledger_decide_grok(pane_id, record, candidates, via="fd+ledger",
                                       prefix="fd_discovery_ambiguous",
                                       final=age_s >= timeout_s)
    elif age_s < timeout_s:
        return {"wait": "proc_unreadable"}
    # No evidence held or, past the timeout, an unreadable /proc: the ledger binder owns
    # the verdict over the chats written inside this pane's lifetime.
    if age_s < timeout_s:
        return {"wait": "no_session_evidence_held_yet"}
    return _ledger_decide_grok(pane_id, record, None, via="ledger", prefix="ledger_bind",
                               final=True)


def _ledger_decide_grok(pane_id: str, record: dict, paths, *, via: str, prefix: str,
                        final: bool) -> dict:
    """Run `vendor_binding.bind` over ``paths`` (or the mtime-windowed filesystem set when
    ``paths`` is None) and translate its verdict into a discovery outcome.

    THE CANDIDATES STAY ON THE BINDER'S MEASURED CONTRACT (the flattened extractor —
    `vendor_binding`'s grok row was taken against it, synthetic records included). The
    machine-session refusal lives at the BIND door instead:
    `_lane_prompts_align_in_prefix_grok` replays the binder's own occurrence sequence with
    the records beside it and requires EVERY matched-prefix position to be LANE-usable —
    grok's `synthetic_reason` is authoritative "not the operator" (unlike qwen's
    operator-typed steer), so a synthetic-backed ledger occurrence is never path proof.
    A file with no typed evidence (a synthetic-only session), typed prompts that are
    someone else's, typed evidence only BEYOND the prefix (recycling a ledger occurrence a
    machine record already occupies), or a machine record supplying ANY position inside it
    all convert to UNBINDABLE — closed without moving the binder's measured input.
    qwen's rework-#3..#6 doors, on grok's typed rule, plus this card's rework-#1 sharpening.
    """
    from chat_history import provider_adapters as _root
    try:
        key = vendor_ingest.ledger_sends(pane_id)
    except Exception:  # noqa: BLE001 — a binding defect must never stall the coordinator tick
        log.exception("grok ledger key read failed for pane %s", pane_id)
        key = None
    if key is None:
        return {"fallback": f"{prefix}:ledger_unreadable"} if final else {
            "wait": "ledger_unreadable"}
    sends = list(key.sends)
    try:
        usable = vendor_binding.usable_prompts(sends, "grok")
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
        paths = _root._windowed_chat_candidates_grok(since)
    candidates = {p: _grok_prompts_of(p) for p in paths}
    verdict = vendor_binding.bind(candidates, sends, cli="grok", corroborated=list(paths))
    if verdict.status == vendor_binding.BOUND:
        outcome = _bind_chat_path_grok(verdict.session, via=via,
                                       conflict=f"{prefix}:record_conflict:dir_vs_events")
        if "bind" not in outcome:
            return outcome
        if _lane_prompts_align_in_prefix_grok(verdict.session, usable):
            return outcome
        # THE GUARD, ON OCCURRENCES INSIDE THE MATCHED PREFIX: the flattened binder's
        # match is positional, so the lane-usable evidence must live inside the prefix the
        # verdict actually rests on — a machine session, a file whose typed prompts are
        # someone else's, and a match that recycles a ledger occurrence already occupied by
        # a machine record all convert to UNBINDABLE — permanent and visible, never a bind
        # the alignment door would starve.
        return {"fallback": f"{prefix}:{vendor_binding.UNBINDABLE}"}
    return {"fallback": f"{prefix}:{verdict.status}"}


GROK = Adapter(
    cli="grok",
    provenance="provider_grok",
    group_turns=group_turns_grok,
    format_health=format_health_grok,
    tail_ends_on_text=tail_ends_on_text_grok,
    record_when=record_when_grok,
    discover=discover_grok_binding,
    open_transcripts=held_session_ids_grok,
    # THE DROP CENSUS, claimed for this lane by its own reply-loss card (2026-08-16): the two
    # exclusions the grouper makes — a numbered machine turn's reply and an orphaned assistant
    # record — are correct and now VISIBLE, in `/api/session_log`'s `hold_reason`, instead of
    # silent.
    unowned_replies=unowned_replies_grok,
    # grok writes NO close record to chat_history (measured tails: assistant 116, user 16 —
    # an interrupted turn is the completed shape minus its final text), so the generic stall
    # release is the only door an interrupted reply has: claude, codex and qwen's position,
    # the opposite of kimi's always-closing wire.
    tail_stall_settles=True,
    # `chat_history.jsonl` is appended in whole-record writes and never rewritten, so the
    # open turn's text is shown as it lands (enabled 2026-10-02 with the other JSONL lanes).
    tail_streams=True,
)
