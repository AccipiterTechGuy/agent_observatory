"""The antigravity provider Conversation adapter."""
from __future__ import annotations

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde, antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# ----------------------------------------------------------------- antigravity records
#
# THE ANTIGRAVITY ADAPTER — the eighth lane, the sixth file one (agy 1.1.12/1.1.13, measured on
# this box 2026-08-15: the row census is `vendor_antigravity`'s docstring; the binding claims
# below are THIS CARD'S live probes, run against real TUI sessions in a scratch tree):
#
#   * BINDING — THE CARD'S PROBE ORDER, WHAT HOLDS, AND THE REWORK. (a) open-fd discovery:
#     does the pane's agy hold transcript_full.jsonl or its brain dir open? NO — measured on
#     live TUIs: at boot the process holds the cli log, a crash log and
#     `conversation_summaries.db`; after the first turn it holds NONE of the brain files. So
#     the card's (b) is the channel, MECHANISED HERE: a SessionStart-class hook (merged into
#     `~/.gemini/config/hooks.json` at plan time by `antigravity_hook.ensure_hook_installed` —
#     merge-only, never clobbers, an unparseable existing file is left untouched and reported)
#     whose payload carries `conversationId` + `transcriptPath` VERBATIM (proved by the
#     2026-08-11 research §4 and the 2026-08-12 smoke test; RE-VERIFIED live on this box's
#     1.1.13 TUI with the real HOME for this rework — the captured payload is in the run's
#     evidence). The handler (`bin/agy_sessionstart_hook.sh`) appends the payload to THIS
#     pane's ledger, named by `AGY_HOOK_LEDGER` in the spawn env (a scrub-safe name —
#     OBSERVATORY_* is stripped by both layers; a pane without the variable is a perfect
#     no-op, so the operator's own agy runs are never recorded). THE SHAPE-TRAP DEFENCE is
#     the launch-time canary (`antigravity_hook.run_canary` — agy's own free, zero-quota
#     `agy -p "/hooks" --output-format json`, verified live: num_turns 0, total_tokens 0):
#     a malformed hook config loads with exit 0 and ZERO hooks, silently, so the probe must
#     list OUR hook from OUR config with a SessionStart action on OUR handler, or the pane
#     falls back VISIBLY at the bind timeout. What the pane's process tree DOES hold from
#     the first turn until exit — the PRESENCE LOCK,
#     `~/.gemini/antigravity-cli/presence/<conversationId>.lock` (two concurrent panes
#     proven, released on exit, absent at the idle composer, stale files on disk don't
#     count) — is CORROBORATION (a held lock must agree with the hook's id; contradiction
#     refused, never averaged) and the restart re-attach re-verification surface, never a
#     binding path by itself. (c) AMBIGUITY — more than one DISTINCT conversationId in the
#     pane's ledger — waits while the bind window is open and is a permanent, VISIBLE
#     screen fallback at the timeout, never a guess.
#   * SESSION IDENTITY IS THE HOOK PAYLOAD'S OWN `conversationId`; the transcript path is the
#     payload's own `transcriptPath` (must exist — corroboration, not derivation). agy has NO
#     mint flag (probed on 1.1.13's `--help`: `-c/--continue` resumes the most recent
#     conversation, `--conversation <id>` resumes by id — both resume-only), so the pane is
#     planned PENDING like codex.
#   * PER-RECORD IDENTITY IS step_index. There is no per-record uuid (the card); every row
#     carries an int `step_index` (10,189/10,189 measured), unique within its file (0
#     collisions across 174 files) but NOT monotone in write order (40 files carry a small
#     inversion — a CHECKPOINT or PLANNER_RESPONSE landing a few steps low). So grouping is
#     SEQUENTIAL over USER_INPUT boundaries, the fragments of a reply are emitted in
#     step_index ORDER (the card's exact prescription), and the coordinator's own
#     consumed-prefix byte digest (unchanged) covers content integrity — the card's "file
#     identity + step_index + content digest" cursor, literally.
#   * GROUPING. A USER_INPUT row opens a turn; its envelope-stripped text is the alignment
#     surface (`vendor_antigravity.user_request_text` — greedy, quoting-safe; user turns in
#     the store stay ledger-owned). The following PLANNER_RESPONSE rows' `content` strings
#     join it until the next USER_INPUT = ONE logical reply, emitted in step_index order. A
#     PLANNER_RESPONSE carrying both content and tool_calls contributes its CONTENT only;
#     RUN_COMMAND, CHECKPOINT, CONVERSATION_HISTORY and every other row type open nothing and
#     join nothing (vendor_antigravity's ownership table, one level down). A content row
#     arriving before ANY USER_INPUT is left out rather than guessed in — claude's
#     unknown-parent rule, flattened to "no open group".
#   * THE SETTLE SHAPE. A finished turn ends on a content-carrying PLANNER_RESPONSE (measured:
#     content rows are DONE when written — RUNNING rides only GENERIC/RUN_COMMAND tool rows).
#     tail_stall_settles=True: antigravity writes NO close record for an interrupted turn (an
#     Esc mid-reply leaves the file ending on whatever landed last), so the generic stall
#     release is the only door an interrupted reply has — claude, codex, qwen, grok, opencode
#     and hermes' position, the opposite of kimi's always-closing wire.
#   * THE BIND WINDOW BELONGS TO THE EVIDENCE, NOT THE PANE (2026-08-16, the reply-loss card).
#     The hook payload is written when agy CREATES the conversation, which is the pane's FIRST
#     PROMPT — so a window running from the spawn condemned ordinary idle panes before their
#     binding could exist. `antigravity_bind_age` carries the live measurement and the fail
#     directions; every terminal door in `discover_antigravity_binding` is otherwise unchanged.

#: The fd evidence shape: the presence lock, named by the conversation it keeps alive.
_ANTIGRAVITY_LOCK_ABS = "*/.gemini/antigravity-cli/presence/*.lock"

#: A conversationId is a lowercase uuid (the brain dir and the lock share the name).
_CONVERSATION_ID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

#: The row types this build knows — the full census of transcript_full as shipped by agy
#: 1.1.12/1.1.13 (18 types; `vendor_antigravity`'s docstring carries the counts). Anything else
#: trips the shared count-and-fraction threshold: one novel sidecar must not freeze the lane
#: (agy self-updates — 1.1.13 landed ON this box the day this was written), a format shift must.
_KNOWN_ROW_TYPES_ANTIGRAVITY = frozenset({
    "USER_INPUT", "PLANNER_RESPONSE", "RUN_COMMAND", "CHECKPOINT", "CONVERSATION_HISTORY",
    "EPHEMERAL_MESSAGE", "SYSTEM_MESSAGE", "ERROR_MESSAGE", "VIEW_FILE", "CODE_ACTION",
    "GENERIC", "GREP_SEARCH", "LIST_DIRECTORY", "SEARCH_WEB", "READ_URL_CONTENT",
    "GENERATE_IMAGE", "INVOKE_SUBAGENT", "ASK_QUESTION",
})


def _content_text_agy(rec) -> str:
    return rec.get("content") if isinstance(rec.get("content"), str) else ""


def group_turns_antigravity(records) -> list:
    """antigravity transcript_full records → ordered logical turns, same group shape as
    claude's grouper.

    SEQUENTIAL over USER_INPUT boundaries (codex's shape — there is no parent chain): a
    USER_INPUT opens a group on its own `step:<n>` identity with the envelope-stripped prompt
    as the alignment text, and every following PLANNER_RESPONSE that carries non-empty
    `content` joins it under its own `step:<n>` identity until the next USER_INPUT. Everything
    else — tool_calls payloads, RUN_COMMAND, CHECKPOINT, CONVERSATION_HISTORY, the whole tool
    zoo — opens nothing and joins nothing, so zero tool/code rows ever reach the Conversation.

    THE REPLY'S FRAGMENTS ARE EMITTED IN step_index ORDER — the card's exact prescription, and
    NOT the file's iteration order: step_index is unique per file (0 collisions measured) but
    NOT monotone in the stream (40/174 live files carry a local inversion, a PLANNER_RESPONSE
    landing steps low — measured 12→10 and 34→32), so a turn's fragments are sorted by their
    own step before they join the one logical reply. A fragment without an int step (the
    health gate stops the lane on those rows anyway) keeps its stream position after every
    int-stepped fragment.
    """
    groups: list = []
    current = None
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "USER_INPUT":
            step = rec.get("step_index")
            current = {"prompt_uuid": f"step:{step}" if isinstance(step, int)
                       else f"index:{index}",
                       "seq": len(groups), "texts": [], "uuids": [], "blocks": [],
                       "last_index": index, "frags": [],
                       "prompt_text": vendor_antigravity.user_request_text(rec.get("content")),
                       "wrapper": False}
            groups.append(current)
            continue
        if rtype != "PLANNER_RESPONSE" or current is None:
            continue
        text = _content_text_agy(rec)
        if not text.strip():
            continue                      # a tool_calls step — tool lane, never conversation
        current["last_index"] = index
        step = rec.get("step_index")
        key = f"step:{step}" if isinstance(step, int) else f"index:{index}"
        current["frags"].append((step if isinstance(step, int) and not isinstance(step, bool)
                                 else None, index, key, text))
    for group in groups:
        frags = group.pop("frags")
        frags.sort(key=lambda frag: (frag[0] is None,
                                     frag[0] if frag[0] is not None else frag[1]))
        for _step, _pos, key, text in frags:
            group["texts"].append(text)
            group["blocks"].append((key, text))
            if key not in group["uuids"]:
                group["uuids"].append(key)
    return groups


def tail_ends_on_text_antigravity(records) -> bool:
    """True when the file's last conversational row is a PLANNER_RESPONSE carrying content —
    the shape a finished antigravity turn ends on.

    USER_INPUT and PLANNER_RESPONSE are the only conversational row types; everything else is
    transparent to the check (a trailing RUN_COMMAND mid-loop changes nothing about what the
    reply has done). A tail whose last conversational row is a USER_INPUT (the reply has not
    arrived) or a bare tool_calls step (mid-loop) reads False and the settle rule keeps
    waiting."""
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "USER_INPUT":
            return False
        if rtype == "PLANNER_RESPONSE":
            return bool(_content_text_agy(rec).strip())
    return False


def format_health_antigravity(records, session_id: str) -> str:
    """"" when the shape is the one this build knows; otherwise the diagnostic string.

    antigravity's analog of claude's per-record gate, on this format's own identity field:
    `step_index` — an int on EVERY row (10,189/10,189 measured; bool excluded — it subclasses
    int), because it is the only per-record identity this format has and the cursor keys on it.
    There is no per-row session field (measured: zero), so the bound conversationId cannot be
    re-proven per row — kimi and grok's position; the fd binding and the consumed-prefix digest
    own that instead. Unknown row types trip the shared count-and-fraction threshold (5 and
    10%): a NEW unknown row type over the threshold is a health stop, never a guess (the card).
    """
    total = unknown = 0
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        step = rec.get("step_index")
        if not isinstance(step, int) or isinstance(step, bool):
            return "required_identifier_missing:step_index"
        if rec.get("type") not in _KNOWN_ROW_TYPES_ANTIGRAVITY:
            unknown += 1
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def unowned_replies_antigravity(records, groups) -> list:
    """``[(step key, text)]`` for the PLANNER_RESPONSE content rows no group carries — this
    lane's one silent drop, made countable (2026-08-16, the antigravity reply-loss card).

    `group_turns_antigravity` is fail-closed by design: a content row arriving before ANY
    USER_INPUT opens nothing and joins nothing (claude's unknown-parent rule, flattened to "no
    open group"). The refusal is right — a reply whose prompt the file does not carry may not be
    guessed onto a neighbouring turn — but being unable to SAY it is exactly the defect this
    card's family names, so the census turns it into the payload's `reply_unowned:` clause.

    MEASURED READ-ONLY OVER THE WHOLE LIVE CORPUS on 2026-08-16 (188 transcript_full files,
    10,258 rows, run through the SHIPPED grouper): 71 rows / 21,125 characters of assistant
    prose across 8 conversations that no Conversation could ever show — every one of them a
    reply standing above the file's first prompt, because agy's transcript can begin mid-stream
    (measured: 962057e6…'s file opens at `step_index` 14, and 5 of the 8 also carry a
    partially-overwritten head). A clean conversation measures ZERO, so the clause stays retired
    on the ordinary pane — a reason that cries wolf is worth no more than the silence it
    replaced.

    Keyed the way the grouper keys its own blocks (`step:<n>`, or `index:<i>` for a row with no
    int step — the health gate stops the lane on those anyway), so "owned" is answered by the
    same identity the writer uses. ``groups`` must be `group_turns_antigravity(records)` over
    THIS list.
    """
    owned = {key for group in groups for key, _text in group["blocks"]}
    out: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("type") != "PLANNER_RESPONSE":
            continue
        text = _content_text_agy(rec)
        if not text.strip():
            continue                      # a tool_calls step — tool lane, never conversation
        step = rec.get("step_index")
        key = f"step:{step}" if isinstance(step, int) and not isinstance(step, bool) \
            else f"index:{index}"
        if key in owned:
            continue
        out.append((key, text))
    return out


def record_when_antigravity(records, group):
    """The turn's own moment: the newest `created_at` (ISO Z, antigravity's own stamp) among
    the group's member rows, localised — so a reply written a tick late is stamped when it was
    SAID, not noticed (claude's rule, on this format's own stamps)."""
    if not group["uuids"]:
        return None
    members = set()
    for key in group["uuids"]:
        try:
            members.add(int(str(key).split(":", 1)[1]))
        except (ValueError, IndexError):
            continue
    newest = None
    for rec in records:
        if not isinstance(rec, dict) or rec.get("step_index") not in members:
            continue
        stamp = rec.get("created_at")
        if isinstance(stamp, str) and stamp:
            newest = stamp if newest is None else max(newest, stamp)
    if not newest:
        return None
    try:
        return datetime.fromisoformat(newest.replace("Z", "+00:00")).astimezone()
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------- antigravity binding


def antigravity_session_fds(pid) -> dict | None:
    """The antigravity conversation evidence held open in the pane's process tree:
    ``{"lock_ids": [conversation ids]}``, de-duplicated.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from an
    empty list, which means the tree was walked and holds no presence lock RIGHT NOW: the pane
    is sitting at its composer before the first turn, or its agy has exited. Both are real
    states, never verdicts (codex's rule, measured live for agy on this card's probes).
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
    lock_ids = []
    for member in tree:
        for target in _held_paths(member):
            if target.endswith(_DELETED_SUFFIX):
                continue
            if fnmatch.fnmatch(target, _ANTIGRAVITY_LOCK_ABS):
                cid = os.path.basename(target)[:-len(".lock")]
                if _CONVERSATION_ID_RE.search(cid) and cid not in lock_ids:
                    lock_ids.append(cid)
    return {"lock_ids": lock_ids}


def held_conversation_ids_antigravity(pane: dict):
    """The conversation ids the pane's process tree advertises RIGHT NOW — the held presence
    locks. The restart re-attach re-verification surface: ``None`` = could not enumerate; an
    empty set = enumerated, nothing held (a real state, no verdict); a non-empty set that
    excludes the recorded conversation id is positive evidence the pane's live conversation
    moved (codex's semantics, verbatim)."""
    from chat_history import provider_adapters as _root
    held = _root.antigravity_session_fds(pane.get("pid"))
    if held is None:
        return None
    return set(held["lock_ids"])


#: The wait an unprompted antigravity pane reports, and the operator-visible reason behind it.
#: Its own name because it is a different fact from `hook_ledger_empty` (the hook COULD have
#: fired and has not): here the hook cannot possibly have fired yet.
_AGY_NO_PROMPT_WAIT = "hook_awaiting_first_prompt"
_AGY_NO_PROMPT_PENDING = ("binding_pending:hook_awaiting_first_prompt,the SessionStart payload "
                          "cannot exist before this pane's first prompt")


def antigravity_bind_age(pane_id, age_s: float, *, now=None):
    """How long antigravity's binding evidence has had to appear — NOT how long the pane has
    been alive. ``(age_seconds, prompted)``; ``prompted=False`` means no window is open yet.

    THE DEFECT THIS EXISTS FOR (measured live 2026-08-16 on scratch pane 233d3b96a9eb). agy's
    SessionStart hook fires when agy CREATES THE CONVERSATION, and agy creates it at the pane's
    FIRST PROMPT — not at process start: the pane spawned at 17:43:50 and its hook payload was
    stamped 17:46:10, the same second the operator's first prompt crossed the ledger. The bind
    window ran from the SPAWN, so at 17:45:50 the pane was condemned `hook_ledger_silent` — a
    PERMANENT screen fallback — twenty seconds before the correct, unambiguous binding landed in
    its ledger. Every antigravity pane an operator leaves at its composer for two minutes was
    demoted that way, and the demotion is not cosmetic: the same pane's 6,804-character story
    came back through the screen sweep as 6,755 characters with all 37 paragraph breaks and its
    markdown emphasis gone, while the payload read `hold_reason` absent and health clean. Panes
    prompted immediately (17:47:53, 17:51:48) bound through the hook within seconds.

    So the window measures the time the EVIDENCE has had, from the moment the evidence became
    POSSIBLE. Waiting costs the operator nothing here and cannot hide a reply: a pane that has
    sent no prompt has no conversation, no reply and nothing to show in any source — while the
    fallback it replaces is irreversible.

    FAIL DIRECTION — our own read failing must not extend the window forever, and the ONLY
    direction this function may err in is "condemn on time". Three keys measure nothing and all
    three keep TODAY'S spawn clock and today's verdict:

      * ptyd could not answer at all (``ledger_sends`` -> None, which is NOT "the pane typed
        nothing" — that module's own three-facts rule);
      * an INCOMPLETE key (audit rework #1). ``complete`` is the field `LedgerKey` says its
        contents are only meaningful together with: under retention (``gap > 0``, or
        ``first_seq > 1`` on a from-the-top read) ``first_at`` is the first SURVIVING send, which
        is LATER than the first committed one — so measuring from it makes the age too SMALL and
        the window too LONG, and a ledger that keeps rolling could push the terminal
        `hook_ledger_silent` out indefinitely. An old pane must reach its visible fallback, so an
        incomplete key is unmeasurable even when it carries sends, and even when retention has
        discarded them ALL: prompts that were dropped still happened, so an incomplete EMPTY
        ledger is never read as "this pane has not typed yet";
      * a key whose rows carry no ``at`` stamp.

    COST: one ptyd ledger read per UNBOUND antigravity pane per tick — the same call kimi's
    binder already makes on the same cadence, and it stops the moment the pane binds (discovery
    runs only while `transcript_path` is empty). Nothing else in the lane changes.
    """
    try:
        key = vendor_ingest.ledger_sends(str(pane_id or ""))
    except Exception:  # noqa: BLE001 — a ledger read defect must never condemn a lane
        return age_s, True
    if key is None:
        return age_s, True                      # ptyd could not answer: today's clock, verbatim
    if not getattr(key, "complete", True):
        return age_s, True                      # retention: the first send is not the first one
    if not key.sends:
        return 0.0, False                       # no prompt -> no conversation -> no hook, yet
    first = key.first_at
    if not isinstance(first, (int, float)) or isinstance(first, bool):
        return age_s, True                      # an unstamped ledger measures nothing
    return max(0.0, float(now if now is not None else time.time()) - float(first)), True


def discover_antigravity_binding(pane: dict, record: dict, *, age_s: float,
                                 timeout_s: float) -> dict:
    """The antigravity binding decision for one unbound pane. Never raises; never guesses.

    Same door shapes as the other discovery lanes: ``{"bind": …}`` persisted durably,
    ``{"fallback": reason}`` permanent and visible, ``{"wait": why}`` costs a report line.

    THE CARD'S PRESCRIPTION (b), MECHANISED — canary first, then the hook ledger:

    1. THE LAUNCH-TIME CANARY, retried while the bind window is open and terminal at the
       timeout: agy's own free probe (`agy -p "/hooks" --output-format json`) must list OUR
       named hook, enabled, sourced from OUR config, with a SessionStart action on OUR
       handler. A malformed hook config loads with exit 0 and ZERO hooks silently — the shape
       trap this exists to catch — so a probe that cannot prove the set means the hook will
       NEVER fire, and the pane falls back VISIBLY rather than wait 120 s to say nothing.
    2. THE HOOK LEDGER, read fail-closed (a malformed row is a fallback, not a skip):
       exactly one DISTINCT `conversationId` across the pane's SessionStart payloads binds —
       the payload's own `transcriptPath` (which must name the SAME conversation — id A
       riding a brain/B path is refused on sight: this format has no per-row session field
       to catch a cross-session bind downstream — and must exist: corroboration, not
       derivation),
       corroborated further: `workspacePaths` must contain the pane's cwd AS A SET MEMBER
       when it is non-empty (the order is unstable — measured in the research), and a HELD
       presence lock must AGREE with the hook's id when one is held (contradictory evidence
       is refused, never averaged). Zero rows is a pane before its first turn: it waits, and
       the timeout makes the silence terminal (`hook_ledger_silent` — the canary passed but
       the hook never fired: the trap's runtime twin). More than one distinct id is
       ambiguity: it waits while the window is open (a conversation switch can append a
       second) and is a permanent, VISIBLE screen fallback at the timeout, never a guess.

    THE WINDOW IS THE EVIDENCE'S, NOT THE PANE'S (2026-08-16, the antigravity reply-loss card).
    Every refusal below is terminal only once the evidence has HAD its window, and this lane's
    evidence cannot exist before the pane's first prompt — see `antigravity_bind_age` for the
    live measurement. While the pane has sent nothing, discovery waits and SAYS so
    (`binding_pending:hook_awaiting_first_prompt`); the moment a prompt is committed the shipped
    120 s runs from there, and every terminal door below is unchanged.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    if "_binding_window_opened" in record:
        # The coordinator owns the durable all-lanes clock. It still calls discovery before the
        # clock opens because a hook payload is provider birth and must bind immediately.
        prompted = bool(record.get("_binding_window_opened"))
        if (prompted and record.get("bind_anchor") == "direct_terminal_ledger"
                and record.get("bind_input_seq") is None):
            # A pre-upgrade row migrated from LedgerKey has no durable seq/source. Keep the
            # existing Antigravity measurement live for that one compatibility shape: the old
            # retention tests replace their synthetic first_at between ticks, while real complete
            # ledgers report the same first event. Current accepted/direct anchors always carry a
            # seq and never re-open from an earlier failed sendbox attempt.
            measured, measured_prompted = antigravity_bind_age(pane_id, age_s)
            if measured_prompted:
                age_s = max(age_s, measured)
    else:
        # Direct adapter callers and pre-card tests retain the original conservative helper.
        age_s, prompted = antigravity_bind_age(pane_id, age_s)
    final = prompted and age_s >= timeout_s
    if pane_id not in _CANARY_PASSED:
        ok, detail = antigravity_hook.run_canary()
        if not ok:
            # The shape trap: retry while the window is open (a transient probe failure must
            # not condemn), terminal and visible at the timeout — never bind past it.
            if not prompted:
                return {"wait": _AGY_NO_PROMPT_WAIT, "pending": _AGY_NO_PROMPT_PENDING}
            return {"fallback": f"hook_canary_failed:{detail}"} if final else {
                "wait": f"hook_canary_pending:{detail}"}
        _CANARY_PASSED.add(pane_id)
    token = str(record.get("hook_token") or "")
    if not token:
        # A record without a hook token was never planned by this build — nothing to read,
        # and no ledger path may be guessed.
        return {"fallback": "hook_ledger_unplanned_record"}
    payloads, diagnostic = antigravity_hook.read_ledger(
        antigravity_hook.ledger_path_for(token))
    if diagnostic:
        return {"fallback": diagnostic}             # fail-closed: a malformed row is a shape change
    convos = {}
    for payload in payloads:
        cid = payload.get("conversationId")
        if isinstance(cid, str) and _CONVERSATION_ID_RE.search(cid):
            convos.setdefault(cid, payload)
    if not convos:
        if not prompted:
            return {"wait": _AGY_NO_PROMPT_WAIT, "pending": _AGY_NO_PROMPT_PENDING}
        return {"fallback": "hook_ledger_silent"} if final else {"wait": "hook_ledger_empty"}
    if len(convos) > 1:
        return {"fallback": "hook_ledger_ambiguous"} if final else {
            "wait": "hook_ledger_ambiguous"}
    cid, payload = next(iter(convos.items()))
    tpath = payload.get("transcriptPath")
    if not (isinstance(tpath, str) and tpath):
        return {"fallback": "hook_ledger_payload_missing_transcript_path"}
    path = os.path.expanduser(tpath)
    # ID AND PATH MUST NAME THE SAME CONVERSATION (rework #2): the payload's two halves are
    # only ever believed TOGETHER — a conversationId A riding a transcriptPath under brain/B
    # is a cross-session bind this format's per-row health gate can never catch (no per-row
    # session field exists), so it is refused on sight, visibly. The measured path shape is
    # the card's own: brain/<conversationId>/.system_generated/logs/transcript_full.jsonl.
    derived = os.path.expanduser(
        f"~/.gemini/antigravity-cli/brain/{cid}/.system_generated/logs/transcript_full.jsonl")
    if os.path.realpath(path) != os.path.realpath(derived):
        return {"fallback": "hook_ledger_identity_path_mismatch"}
    if not os.path.exists(path):
        return {"wait": "transcript_not_written_yet"}
    paths = payload.get("workspacePaths")
    cwd = str(record.get("cwd") or pane.get("cwd") or "")
    if isinstance(paths, list) and paths and cwd:
        # THE ORDER IS UNSTABLE (measured in the research): the set membership is the fact.
        if cwd not in {str(p) for p in paths}:
            return {"fallback": "hook_ledger_workspace_mismatch"}
    held = _root.antigravity_session_fds(pane.get("pid"))
    if held is not None and held["lock_ids"] and cid not in held["lock_ids"]:
        # The hook says one conversation, the pane's held lock names ANOTHER — positive
        # contradictory evidence (a conversation switch in flight is the benign reading;
        # nobody has measured one). Refused, never averaged — codex's rule.
        return {"fallback": "hook_ledger_vs_presence_lock"}
    return {"bind": {"transcript_path": _tilde(path), "session_uuid": cid, "via": "hook"}}


#: Pane ids whose launch-time canary already PASSED in THIS coordinator process — the probe is
#: evidence about "can agy load our hook", not a per-tick poll (`_FD_REVERIFIED`'s precedent,
#: one channel over). Failures are NOT memoized: they retry while the bind window is open.
_CANARY_PASSED: set = set()


ANTIGRAVITY = Adapter(
    cli="antigravity",
    provenance="provider_antigravity",
    group_turns=group_turns_antigravity,
    format_health=format_health_antigravity,
    tail_ends_on_text=tail_ends_on_text_antigravity,
    record_when=record_when_antigravity,
    discover=discover_antigravity_binding,
    open_transcripts=held_conversation_ids_antigravity,
    # No close record for an interrupted turn — the generic stall release is the only door an
    # interrupted reply has (claude/codex/qwen/grok/opencode/hermes' position; kimi opts out).
    tail_stall_settles=True,
    # Content rows are DONE when written (see THE SETTLE SHAPE above), so the open turn's
    # text is shown as it lands (enabled 2026-10-02); a late step sorting ahead of the stored
    # body is the extend door's `rewrite` mode, unchanged.
    tail_streams=True,
    # THE DROP CENSUS for this lane's one grouper exclusion: a content row standing above the
    # file's first prompt (measured read-only over the whole live corpus 2026-08-16: 71 rows /
    # 21,125 characters across 8 of 188 conversations). The census folds them into the
    # operator-visible `reply_unowned:` clause instead of dropping them without a word.
    unowned_replies=unowned_replies_antigravity,
)
