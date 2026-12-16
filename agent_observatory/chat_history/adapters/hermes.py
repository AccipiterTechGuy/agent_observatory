"""The hermes provider Conversation adapter."""
from __future__ import annotations

from ._shared import (
    Adapter, _DELETED_SUFFIX, _SID_RE, _UNKNOWN_FRACTION, _UNKNOWN_MIN,
    _epoch, _ordered_subsequence, _held_paths, _process_tree_pids, _tilde, antigravity_hook,
    datetime, fnmatch, hashlib, json, log, os, re, time, timezone,
    vendor_antigravity, vendor_binding, vendor_codex, vendor_grok, vendor_hermes,
    vendor_ingest, vendor_opencode,
)

# ------------------------------------------------------------------------- hermes records
#
# THE HERMES ADAPTER — the seventh lane, the second DB-backed one — AND THE MEASUREMENTS IT
# STANDS ON (this box, 2026-08-15, hermes v0.16.0 (2026.6.5) upstream f51aa6a9, spawned by the
# suite as bare `hermes`; store probed read-only: `~/.hermes/state.db`, 130 MB WAL, 114 sessions
# / 12,870 messages — the full census is `vendor_hermes`' docstring):
#
#   * NO MINT FLAG — probed live: `hermes --help` offers `--resume/-r SESSION` (by ID or title)
#     and `--continue/-c [name]`, both resume-only; session ids are auto-minted
#     (`YYYYMMDD_HHMMSS_uuid6`). Same position as codex/kimi/qwen/opencode: pending record,
#     post-spawn discovery binding.
#   * THE STORE IS ONE DB FOR EVERY SESSION, and hermes holds it open on a persistent connection
#     (`SessionDB._conn` lives for the process). So open-fd discovery proves WHICH STORE — and,
#     like opencode, the fd CANNOT NAME THE SESSION. Unlike opencode, the session-level decision
#     needs NO prompts (the card's prescription): the `sessions` row carries the pane's launch
#     cwd (`run_agent._launch_cwd_for_session` — every August cli session measured has one) and
#     `started_at` (the row is created on the pane's FIRST TURN — `_ensure_db_session` — so it
#     necessarily lands inside the pane's lifetime), and `parent_session_id` chains (subagent and
#     compression-continuation sessions — 10 measured) are excluded by construction. The
#     candidates are the store's own narrowed rows; ONE unclaimed candidate binds, ZERO waits
#     (the pane has not typed yet) until the timeout makes the absence terminal, and MORE THAN
#     ONE is UNBINDABLE — permanent, visible, never newest-wins. `open_transcripts` is None for
#     opencode's reason: no fd re-verification can name a session, so the per-tick gates below
#     own re-proving the binding.
#   * THE CLAIMED EXCLUSION, stated because it ADDS to the card's letter: a session this registry
#     has durably bound to ANOTHER pane is not a candidate. Two hermes panes in one worktree are
#     this suite's norm, not an edge case, and without the exclusion the second pane either
#     cross-binds the first pane's session (when it is the only candidate) or goes permanently
#     UNBINDABLE on it (once both exist). The registry's own durable bindings are out-of-band
#     fact, not a guess — same standing as opencode's windowed corroboration. Multiplicity among
#     UNCLAIMED candidates still waits (another pane's claim may resolve it next tick) and falls
#     back visibly at the timeout.
#   * THE REWRITE GATE, per the card, is rethought for THIS store — see this module's docstring
#     for the CAN/CANNOT honesty. Rows are complete at INSERT and never UPDATEd in place (the
#     only `UPDATE messages` in the whole hermes source flips `active`), so every ACTIVE row
#     seals on sight; a sealed row whose digest changes, that vanishes, or that flips `active=0`
#     (a `/rewind` — semantics from hermes' own source, zero rewound rows live to measure) STOPS
#     the lane. A rewound message is never served as live conversation: the reader carries
#     inactive rows so the gate can tell `rewound` from `vanished`, and every conversation
#     surface filters `active=1`.
#   * GROUPING IS SEQUENTIAL, the card's prescription (codex's shape, not opencode's parent hop —
#     hermes rows carry no parent link): an active, non-observed user row OPENS a group — the
#     operator's prompt (wrapper=False) or this system's own wrapper traffic (wrapper=True — the
#     measured-empty BOILERPLATE["hermes"] drop; hermes itself wraps nothing, 698/698 plain heads
#     measured) — and every following assistant row's visible `content` joins the reply until the
#     next user row. tool/session_meta/observed rows are transparent (they open nothing and close
#     nothing — a tool result sits BETWEEN a tool_calls assistant row and its continuation).
#     Member identity is THE STORE'S ROW IDS (the card's prescription), safe for growth detection
#     because hermes continues a turn in NEW rows (a tool_calls row is followed by its tool row
#     and the next assistant row) — within-row growth does not exist (no streaming updates).
#   * THE SETTLE SHAPE: the tail is done when its last conversational active row is an assistant
#     carrying visible content whose `finish_reason` is not 'tool_calls' (5,285 tool_calls rows
#     go ON to call tools — mid-loop; a content-carrying one is narration before the call,
#     qwen's rule). A user tail = the reply has not arrived; a tool tail = mid-loop. hermes
#     writes NO close record for an interrupted turn (an Esc partial is simply never INSERTed —
#     or stands with a NULL finish_reason, the 4 measured), so the generic stall release stays ON
#     (claude/codex/qwen/grok/opencode's position, the opposite of kimi's always-closing wire).
#   * `messages_fts*` are search mirrors, `compression_locks` is a lock table, `event` does not
#     exist here — this lane reads `messages` + `sessions` only.
#
# WHAT THE 2026-08-15 PASS ABOVE GOT WRONG, AND THIS CARD FIXED (2026-08-16, the hermes
# reply-loss card — re-measured over the whole live store, 123 sessions / 12,902 messages, and
# reproduced on scratch panes):
#
#   * THE BOUND SESSION IS NOT THE PANE'S WHOLE CONVERSATION. hermes ROTATES THE SESSION ID when
#     the context is compressed (`agent/conversation_compression.py`): `end_session(old,
#     'compression')`, then a fresh session carrying `parent_session_id=old` — same process, same
#     pane, same conversation, and the child's own `cwd` is NULL so the binder can never reach
#     it. Reading the bound session alone made the lane go permanently quiet at that boundary
#     while the CLI kept answering ON SCREEN, with `effective_source=provider`, no hold and no
#     health stop: 6 boundaries in the live store, 1,415 assistant rows / 557,811 characters, and
#     a live repro on pane 52325554a841 (`/compress` at 15:15, the 15:17 reply lost). The read
#     follows hermes' own link now — see `read_transcript_hermes` and
#     `vendor_ingest.hermes_session_chain`, which narrows it twice (the parent must have ENDED by
#     compression, the child must be the same `source`) so a SUBAGENT child is never mistaken for
#     a continuation, and refuses a fork — or a chain deeper than its own runaway bound — rather
#     than guessing or truncating. What the split RE-FLUSHES into the continuation is identified
#     by `_mark_compression_replays` and competes for nothing: see its docstring for why leaving
#     it in the ledger scan LOSES a reply rather than merely repeating one.
#   * HERMES WRITES MACHINE TEXT INTO THE USER ROLE, with no flag on it — it injects the text
#     into the same pending-input queue a typed prompt arrives on (`cli.py:12935`/`13073`), so it
#     becomes an ordinary user row that hermes then ANSWERS out loud. The four measured literals
#     (background-process completion, the compaction handoff, the preserved task list, the
#     tool-iteration cap) are quoted in `BOILERPLATE["hermes"]`; they open WRAPPER groups now,
#     and `unowned_replies_hermes` counts what that strands — 58 rows stranding 744 assistant
#     rows / 334,253 characters, live-proven on pane b838c395e2cb at 15:36.
#   * A COMPRESSION SPLIT WHOSE SECOND WRITE FAILED indexes no continuation at all ("Session DB
#     compression split failed — new session will NOT be indexed", hermes' own log line). No
#     reader can recover that, so it is the lane's `source_note` — a visible, self-retiring
#     clause in `hold_reason`, never a health stop.

#: The role census, restated as a set (the health gate needs membership, not counts — codex's
#: `_KNOWN_PAYLOAD_TYPES` rule). Anything else counts toward the shared unknown threshold: one
#: novel sidecar must not freeze the lane, a format shift must.
_KNOWN_ROLES_HERMES = frozenset({"user", "assistant", "tool", "session_meta"})

#: The declared on-disk shape as a matchable absolute-path pattern — an fd target that IS the
#: store or its WAL/SHM siblings names exactly one DB. Measured under $HOME; an HERMES_HOME
#: override still ends in the profile dir (the override points AT the `.hermes` dir), and the
#: pattern is anchored on the suffix.
_DB_ABS_HERMES = "*/" + vendor_ingest._HERMES_DB_PATTERN

#: hermes' own finish word for "this message ends by calling tools" — the turn continues in a
#: LATER row, so a tool_calls tail is never settled.
_TOOLCALLS_FINISH_HERMES = "tool_calls"


def _usable_prompt_hermes(rec) -> str:
    """The operator's own words out of a user row, or "" for machine traffic.

    hermes wraps NOTHING (698/698 cli prompts measured plain) and has no synthetic flag on the
    user role, so the filter is exactly the vendor lane's measured `_OURS` drop
    (`BOILERPLATE["hermes"]`). An `observed=1` user row is gateway group chatter (0 live; hermes
    itself withholds it from replay) — never the operator addressing this pane.
    """
    if str(rec.get("role") or "") != "user" or rec.get("observed"):
        return ""
    text = rec.get("content")
    usable = vendor_binding.usable_prompts([text if isinstance(text, str) else ""], "hermes")
    return usable[0] if usable else ""


#: THE ONE REWRITE THE COMPRESSION MAKES TO TEXT IT KEEPS, both literals quoted from hermes'
#: own source: an image part is persisted as `[screenshot]` (`run_agent.py`,
#: `agent/tool_dispatch_helpers.py`) and the compressor replaces it with
#: `[Attached image — stripped after compression]` (`agent/context_compressor.py:407`) when the
#: turn is carried into the continuation. Measured on the operator's own store: it is why the
#: re-flush of one image-bearing prompt (message 2979) is 325 characters where its original is
#: 259. Folded to ONE token for the re-flush key ALONE — nothing that is written, sealed or
#: aligned ever sees this — so a row hermes carried over is recognised as the row it carries.
_REFLUSH_IMAGE_TOKENS = ("[Attached image — stripped after compression]", "[screenshot]")


def _reflush_key(rec) -> tuple:
    """One row's conversational identity, the way hermes RE-WRITES it: the flush copies the
    message dict verbatim, so every one of these columns comes back byte-identical apart from the
    image placeholder above. `id`, `session_id` and `timestamp` are the ones that necessarily
    differ and are deliberately out."""
    content = rec.get("content")
    if isinstance(content, str):
        for token in _REFLUSH_IMAGE_TOKENS:
            content = content.replace(token, "\x00image")
    else:
        content = None
    return (str(rec.get("role") or ""), content,
            rec.get("tool_call_id"), rec.get("tool_name"), rec.get("finish_reason"))


def _opens_a_group_hermes(rec) -> bool:
    """Does this row open a turn in `group_turns_hermes`? The candidate list below names TURNS,
    so a user row hermes' own gateway marked `observed` — which opens nothing — is not one."""
    return str(rec.get("role") or "") == "user" and not rec.get("observed")


def _split_bookkeeping_hermes(rec) -> bool:
    """Does this row belong to the split itself rather than to the conversation resuming?

    Inside the re-flush burst hermes writes a few rows that are NOT copies of anything: its own
    machine-injected user text (the `[CONTEXT COMPACTION …]` handoff summary and the
    `[Your active task list …]` snapshot — see `BOILERPLATE["hermes"]`), the tool rows that ride
    with the replayed assistant rows (including its own `[Duplicate tool output …]` placeholder),
    and the gateway's `session_meta` header. None of them can resume a conversation, so none of
    them ends the burst. The two things that DO end it are the two that mean live traffic: the
    operator's own typed prompt, and assistant prose that is not a copy."""
    role = str(rec.get("role") or "")
    if role in ("tool", "session_meta"):
        return True
    return role == "user" and not _usable_prompt_hermes(rec)


def _compression_reflush_rows(records) -> dict:
    """``{stream index: (the ancestor row it copies, every ancestor row it COULD have copied)}``
    for the rows hermes wrote as a compression RE-FLUSH — ``(None, ())`` for the split's own
    bookkeeping, which copies nothing. Membership in this mapping IS "this row is part of the
    burst".

    THE DEFECT THIS EXISTS FOR (audit 2026-08-16, rework #1 finding 1 and rework #2). hermes'
    compression split re-flushes part of the retained history into the continuation session as
    FRESH rows (129..691 duplicate rows per live boundary; on the scratch panes, with no
    auxiliary summariser configured, the child opened as a byte-identical copy of every parent
    row). Letting those groups into the ledger scan was not merely noisy, it LOST a reply: when
    the operator genuinely repeats a pre-compression prompt after the split, the RE-FLUSHED copy
    claims that later ledger turn first — the ordered subsequence has no reason to prefer the
    newer group — so the OLD answer is published a second time and the REAL new answer is held
    for the life of the pane.

    THE EVIDENCE IS POSITIONAL, and it is hermes' own writing behaviour (rework #2): the re-flush
    is ONE flush call made as the continuation session is created, so it is a LEADING RUN of that
    session's rows, and everything after it is live traffic. So this walks each continuation
    session from its FIRST row and stops at the first row that is not part of the burst — a row
    is part of it when it replays the chain before this session (in order, by
    `_reflush_key`), or when it is the split's own bookkeeping
    (`_split_bookkeeping_hermes`). Equality LATER in the session proves nothing and is never
    consulted: a prompt the operator repeats after the burst has ended is ordinary conversation,
    however familiar it looks, and is aligned and written like any other.

    The ancestor pool is the rows of EARLIER sessions only — never this session's own rows, which
    is what stops a re-flushed copy from vouching for the genuine repeat that follows it. Matching
    is an in-order subsequence walk because compression DROPS middle turns: what survives into the
    child is a subsequence of what came before, not a slice of it.

    WHICH ancestor rows a copy could have come from is carried out with it (audit reworks #3 and
    #4): a re-written prompt inherits its twin's ledger authorization, so the coordinator must be
    able to ask about THOSE occurrences — by row identity, never by looking at the text itself.
    Two facts go out because they answer two different questions: the row the subsequence walk
    BOUND (the twin), and EVERY row it could have bound instead. Where one row occurs more than
    once upstream the binding is a guess between equals, so the coordinator refuses to inherit
    unless all of them were authorized: a copy may never manufacture an authorization the original
    never had. Both are row identities on purpose — hermes REWRITES the image placeholder in a
    carried prompt (`_REFLUSH_IMAGE_TOKENS`), so a coordinator comparing the prompt TEXT of a
    copy against the text of its own authorized original finds two different strings and holds a
    turn that was owned all along (rework #4's blocker).
    """
    blocks: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("active") == 0:
            continue                      # a rewound row is not live conversation, either way
        sid = str(rec.get("session_id") or "")
        if not blocks or blocks[-1][0] != sid:
            blocks.append((sid, []))
        blocks[-1][1].append(index)
    out: dict = {}
    pool_keys: list = []
    pool_indexes: list = []
    pool_by_key: dict = {}                # key -> every pool index carrying it, in order
    seen_sessions: set = set()
    for position, (sid, indexes) in enumerate(blocks):
        continuation = position > 0 and sid not in seen_sessions
        seen_sessions.add(sid)
        if continuation:
            cursor = 0
            for index in indexes:
                rec = records[index]
                key = _reflush_key(rec)
                try:
                    at = pool_keys.index(key, cursor)
                except ValueError:
                    if not _split_bookkeeping_hermes(rec):
                        break             # live traffic: the burst is over, and stays over
                    out[index] = (None, ())   # hermes' own split bookkeeping copies nothing
                else:
                    # The row the walk BOUND, and EVERY ancestor row this copy could have come
                    # from instead: where the same row occurs more than once upstream the binding
                    # is a guess between equals, and the coordinator refuses to inherit an
                    # authorization unless ALL of them had one.
                    out[index] = (pool_indexes[at], tuple(pool_by_key.get(key, ())))
                    cursor = at + 1
        for i in indexes:
            key = _reflush_key(records[i])
            pool_keys.append(key)
            pool_indexes.append(i)
            pool_by_key.setdefault(key, []).append(i)
    return out


def group_turns_hermes(records) -> list:
    """hermes message records → ordered logical turns, same group shape as claude's grouper.

    The card's prescription, codex's sequential shape: every active, non-observed user row opens
    a group (an operator prompt ``wrapper=False``; wrapper traffic ``wrapper=True`` — the
    boundary is real, the content is not conversation), and each following ACTIVE assistant row's
    visible content joins it until the next user row. An assistant row arriving before ANY user
    row is left out rather than guessed into a turn — claude's unknown-parent rule, flattened to
    "no open group". tool/session_meta/observed/inactive rows open nothing and close nothing.

    TWO KEYS COME OUT OF THE COMPRESSION RE-FLUSH (`_compression_reflush_rows`), and they are not
    the same question:

      * ``carried_prompt`` — this turn's PROMPT ROW is part of the burst, i.e. hermes re-wrote a
        prompt the chain already carried. Such a turn is not a new turn and claims no new ledger
        turn; it inherits the authorization its own twin already established. ``carried_from``
        names that twin and ``carried_candidates`` names every ancestor turn it could have been
        copied from — both as ``prompt_uuid``s, so the coordinator asks about TURNS and never
        about text (hermes rewrites the image placeholder in a carried prompt, so the copy's text
        and its own original's text are not the same string).
      * ``replay`` — the whole turn is inside the burst: its prompt row AND every reply row it
        carries. That one is a pure copy — it is never written and never counted as missing,
        because the Conversation carries it from the session before.

    The difference is the operator's IN-FLIGHT turn at an automatic compression, measured on the
    operator's own store (chain 5a878d -> 8940c7): its prompt is re-flushed into the continuation
    and the model's answer to it arrives afterwards, live. That turn carries prose the burst never
    did, so it is `carried_prompt` but NOT a `replay`, and it must be written. Every other lane's
    groups carry neither key, so the shared writer is byte-identical for them.
    """
    reflush = _compression_reflush_rows(records)

    def _row_key(index) -> str:
        """The `prompt_uuid` shape a group built from this row would carry."""
        rid = records[index].get("id")
        return str(rid) if isinstance(rid, int) else f"index:{index}"

    groups: list = []
    current = None
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("active") == 0:
            continue
        role = str(rec.get("role") or "")
        if role == "user":
            if rec.get("observed"):
                continue                      # gateway chatter opens no turn
            rid = rec.get("id")
            usable = _usable_prompt_hermes(rec)
            twin, candidates = reflush.get(index, (None, ()))
            current = {"prompt_uuid": str(rid) if isinstance(rid, int) else f"index:{index}",
                       "seq": len(groups), "texts": [], "uuids": [], "blocks": [],
                       "last_index": index, "prompt_text": usable, "wrapper": not bool(usable),
                       "carried_prompt": index in reflush, "replay": index in reflush,
                       "carried_from": _row_key(twin) if twin is not None else None,
                       "carried_candidates": tuple(_row_key(c) for c in candidates
                                                   if _opens_a_group_hermes(records[c]))}
            groups.append(current)
            continue
        if role != "assistant" or current is None:
            continue
        current["last_index"] = index
        text = rec.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        rid = rec.get("id")
        key = str(rid) if isinstance(rid, int) else f"index:{index}"
        current["texts"].append(text)
        current["blocks"].append((key, text))
        if key not in current["uuids"]:
            current["uuids"].append(key)
        if index not in reflush:
            # The turn gained prose the burst never carried, so it is no longer a copy of
            # anything: it aligns and is written like any other turn.
            current["replay"] = False
    return groups


def unowned_replies_hermes(records, groups) -> list:
    """``[(message id, text)]`` for the visible reply text NO WRITABLE TURN carries — this
    lane's silent drops, made countable (claude's `unowned_replies` hook, hermes' rows).
    ``groups`` must be `group_turns_hermes(records)` over THIS record list.

    Two exclusions are correct and stay; what was wrong is that neither could be SEEN — the
    2026-08-16 hermes reply-loss card's own drop point:

      * A WRAPPER group's reply, and on this store that is hermes' OWN MACHINE TEXT RIDING THE
        USER ROLE (the four measured literals are quoted in `BOILERPLATE["hermes"]`): a
        background command or watch finishing while the REPL is idle, the compaction handoff
        summary, the preserved task list, the tool-iteration cap. hermes injects each one into
        the same pending-input queue a typed prompt arrives on, so it becomes an ordinary `user`
        row — and hermes ANSWERS it, on screen and in the store. Nobody typed those prompts and
        they align to no ledger turn, so their replies may never be quoted as the answer to one;
        but the CLI said them out loud. Measured over the whole live store on 2026-08-16 (123
        sessions / 12,902 messages): 58 such rows carrying 744 assistant rows / 334,253
        characters of prose the Conversation did not have.
      * An assistant row arriving before ANY user row opens a group (the grouper's
        no-open-group rule — claude's unknown-parent rule flattened). ZERO occurrences over the
        same sweep, every session on this box opening on a user row, which is why the single
        sequential pass is left exactly as it is. Counted anyway: what makes a fail-closed
        exclusion safe to keep is that it can no longer fail QUIETLY.

    Reply text a WRITABLE turn carries is excluded whether it was written or HELD — the hold half
    of `hold_reason` already speaks for those, and a reason that cries wolf is worth no more than
    the silence it replaced. That is also what keeps the COMPRESSION RE-FLUSH out of this count:
    the rows hermes re-writes into a continuation session open ordinary (non-wrapper) groups,
    they simply have no second ledger turn to align to, and `reply_held:` is their clause.

    The key is the store's own `messages.id` (the grouper's member identity); a row without an
    integer id cannot reach the writer path at all (`format_health_hermes` fails closed on it),
    and is keyed by stream index here so a census run straight over raw records still names it.
    INACTIVE (rewound) rows are never counted: they are not live conversation by hermes' own
    rule, and reporting them would cry wolf about text the operator themself withdrew. Neither
    is a REPLAY (`_mark_compression_replays`) — including a replayed WRAPPER group, whose reply
    is already counted once under its own twin; counting the re-flushed copy again would report
    a machine turn's answer as missing twice over.
    """
    owned = {uid for g in groups
             if not g["wrapper"] or g.get("replay")
             for uid in g["uuids"]}
    out: list = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("active") == 0:
            continue
        if str(rec.get("role") or "") != "assistant":
            continue
        text = rec.get("content")
        if not (isinstance(text, str) and text.strip()):
            continue
        rid = rec.get("id")
        if isinstance(rid, int) and not isinstance(rid, bool):
            key = str(rid)
            if key in owned:
                continue
        else:
            key = f"index:{index}"
        out.append((key, text))
    return out


#: The columns a seal digests — every conversational column of the row (a tool call's arguments
#: are as much rewrite surface as a visible text, the excluded-bytes rule one store over), MINUS
#: `active`, which the gate's rewound branch checks separately (a flipped flag must say `rewound`,
#: not `digest`). `observed` rides along: a platform flag flipping on a consumed row is a rewrite.
_SEAL_COLUMNS_HERMES = ("id", "session_id", "role", "content", "tool_call_id", "tool_calls",
                        "tool_name", "timestamp", "finish_reason", "reasoning",
                        "reasoning_content", "reasoning_details", "codex_reasoning_items",
                        "codex_message_items", "observed")


def _seal_digest_hermes(rec) -> str:
    """The content fingerprint of one consumed row: every conversational column, canonically
    serialised, so a byte-level rewrite of ANY of it is a different digest."""
    blob = json.dumps({column: rec.get(column) for column in _SEAL_COLUMNS_HERMES},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()


def seal_check_hermes(records, seals: dict):
    """The DB rewrite gate: ``(diagnostic, updated_seals)``.

    THE CARD'S PRESCRIPTION, MECHANISED for a store whose only in-place mutation is the `active`
    flag: the cursor holds (message id, content digest) per CONSUMED (active-on-sight) row; any
    already-consumed row whose digest changes — or vanishes, or is rewound under us — STOPS the
    lane, with the three diagnostics kept distinct because a `/rewind` is a different operator
    fact from a deletion. New active rows seal as they arrive; inactive rows are never sealed
    (nothing was ever served from them), so a rewind of unconsumed rows is correctly invisible.
    What this can and cannot detect is written down in this module's docstring, not pretended
    into JSONL semantics.
    """
    by_id = {}
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("id"), int):
            by_id[str(rec["id"])] = rec
    for rid, digest in seals.items():
        rec = by_id.get(rid)
        if rec is None:
            return f"store_rewritten_under_cursor:vanished:{rid}", seals
        if rec.get("active") == 0:
            return f"store_rewritten_under_cursor:rewound:{rid}", seals
        if _seal_digest_hermes(rec) != digest:
            return f"store_rewritten_under_cursor:digest:{rid}", seals
    updated = dict(seals)
    for rid, rec in by_id.items():
        if rec.get("active") != 0:
            updated[rid] = _seal_digest_hermes(rec)
    return "", updated


def tail_ends_on_text_hermes(records) -> bool:
    """True when the session's last conversational ACTIVE row is an assistant carrying visible
    content whose `finish_reason` is not 'tool_calls' — the shape a finished hermes turn ends on.

    A trailing user row means the reply has not arrived (the row is INSERTed complete, so there
    is no in-flight partial to wait out — the reply simply is not there yet). A trailing tool row
    is mid-loop (its assistant answer has not been inserted). A 'tool_calls' assistant goes ON to
    call tools (5,285 measured) — narration before the call is not an ending (qwen's rule).
    session_meta and observed rows are transparent, inactive rows are not live conversation."""
    for rec in reversed(records):
        if not isinstance(rec, dict) or rec.get("active") == 0:
            continue
        role = str(rec.get("role") or "")
        if role == "session_meta" or (role == "user" and rec.get("observed")):
            continue
        if role != "assistant":
            return False
        text = rec.get("content")
        return bool(isinstance(text, str) and text.strip()) \
            and rec.get("finish_reason") != _TOOLCALLS_FINISH_HERMES
    return False


def format_health_hermes(records, session_id: str) -> str:
    """"" when the session's records are the shape this build knows; otherwise the diagnostic.

    claude's per-record gate on the store's own identity fields, every requirement measured at
    100% over the live store (12,870 messages, 2026-08-15): a non-null INTEGER `id` on every row
    (the AUTOINCREMENT primary key — the cursor); the row's `session_id` equal to the bound one
    (the reader filters, so a mismatch is a reader defect — fail closed); a numeric `timestamp`
    on every row; string `content` on every user row (707/707 — empty is fine, NULL is not) and
    every assistant row (5,870/5,870 — 1,513 are the empty string on pure tool_calls carriers);
    a non-empty string `tool_call_id` on every tool row (6,292/6,292 — the replay pairing key).
    `session_meta` is exempt from the content rule (its single live row carries NULL). Unknown
    roles trip the shared count-and-fraction threshold: hermes self-updates too, one novel
    sidecar must not freeze the lane, a format shift must.
    """
    total = unknown = 0
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        rid = rec.get("id")
        if not isinstance(rid, int) or isinstance(rid, bool):
            return "required_identifier_missing:message.id"
        sid = rec.get("session_id")
        if session_id and sid != session_id and rec.get("continuation_root") != session_id:
            # A row of ANOTHER session with no statement from the reader that hermes' own
            # `parent_session_id` chain put it here (`read_hermes_session` stamps
            # `continuation_root` on every compression-continuation row it returns). That is a
            # reader defect — fail closed, exactly as before the chain existed.
            return f"session_id_mismatch:{str(sid)[:12]}!={session_id[:12]}"
        if not isinstance(rec.get("timestamp"), (int, float)):
            return "required_identifier_missing:timestamp"
        role = str(rec.get("role") or "")
        if role not in _KNOWN_ROLES_HERMES:
            unknown += 1
            continue
        if role in ("user", "assistant") and not isinstance(rec.get("content"), str):
            return "required_identifier_missing:content"
        if role == "tool":
            call_id = rec.get("tool_call_id")
            if not (isinstance(call_id, str) and call_id):
                return "required_identifier_missing:tool_call_id"
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


def record_when_hermes(records, group):
    """The turn's own moment: the newest `timestamp` (epoch SECONDS — hermes stamps
    `time.time()` at insert) among the group's member rows, localised — so a reply written a
    tick late is stamped when it was SAID, not noticed (claude's rule, on the store's own
    stamps)."""
    if not group["uuids"]:
        return None
    members = set(group["uuids"])
    newest = None
    for rec in records:
        if not isinstance(rec, dict) or str(rec.get("id")) not in members:
            continue
        stamp = rec.get("timestamp")
        if isinstance(stamp, (int, float)):
            newest = stamp if newest is None else max(newest, stamp)
    if newest is None:
        return None
    try:
        return datetime.fromtimestamp(newest, tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


#: (store path, bound session) -> True when the bound chain's last session ended by COMPRESSION
#: and no continuation is indexed yet. Written by the per-tick read below and read by
#: `source_note_hermes`, so the operator-visible clause costs the tick NO extra query.
#: PROCESS-LOCAL by design — the idiom of `_FD_REVERIFIED` and the coordinator's `_STATE_MEMO`:
#: it is a memo of something the store says, never a fact of its own, and a restart re-reads it.
_HERMES_CHAIN_NOTE: dict = {}

#: The operator-visible clause for that state. Named after what it IS — the pane's source moved
#: and the new one cannot be read — not after what it looks like ("no new replies").
_HERMES_ROTATED_NOTE = (
    "source_rotated:bound session ended by compression and no continuation session is indexed; "
    "the CLI's conversation continues off-cursor")


def source_note_hermes(path: str, session_uuid: str) -> str:
    """The lane's own operator-visible note for this tick, or "" (the coordinator folds it into
    `hold_reason` beside `reply_held:`/`reply_unowned:`).

    ONE STATE, and it is the one silence this lane can still keep: hermes' compression split is
    two writes, and when the second fails ("Session DB compression split failed — new session
    will NOT be indexed", its own log line) the pane goes on talking into a session that exists
    nowhere. The read below follows the chain whenever hermes indexed it; when it did not, the
    Conversation is knowingly incomplete and says so. Self-retiring: the note is recomputed every
    tick and vanishes the moment the continuation appears, so the ~1.5 ms window between hermes'
    two writes costs at most one tick of a true statement."""
    return _HERMES_ROTATED_NOTE if _HERMES_CHAIN_NOTE.get((str(path), str(session_uuid))) else ""


def read_transcript_hermes(path: str, session_uuid: str):
    """``(records, diagnostic, marker)`` — the per-tick read of the bound session AND ITS
    COMPRESSION CONTINUATIONS, through `vendor_ingest`'s read-only door (`mode=ro`, query_only,
    busy_timeout — never a write lock, never a block of the CLI's writer).

    WITHOUT A SESSION ID THIS REFUSES TO READ: the store holds EVERY session, and the writer
    path may only ever see the bound one (a missing id reads as "no records yet", the wait door
    — never a whole-store read).

    THE CHAIN IS PART OF THE BOUND SESSION, not a second binding (2026-08-16, the hermes
    reply-loss card). hermes rotates the session id when the context is compressed — the pane,
    the process and the conversation all continue, in a child session whose `parent_session_id`
    names the one this pane is bound to and whose own `cwd` is NULL (so no binder could ever
    reach it). Reading the bound session alone made the lane go permanently quiet at that
    boundary while the CLI kept answering on screen: reproduced live on pane 52325554a841 at
    15:15, and 1,415 assistant rows / 557,811 characters over the operator's own store.
    `vendor_ingest.hermes_session_chain` walks hermes' OWN link (parent ended by `compression`,
    child of the same `source`), refuses an ambiguous fork rather than guessing, and the store's
    `id` sequence is store-wide, so the concatenation is still the stream in order.

    NO ROW IS DROPPED OR MERGED HERE. hermes re-flushes part of the retained history into the
    child as fresh rows (129..691 duplicate rows per live boundary); the reader hands every one
    of them on, and the GROUPER decides which are re-writes of turns the Conversation already
    carries (`_mark_compression_replays`) — a decision that needs whole turns and their session
    boundaries, which a row-at-a-time reader does not have.

    The records carry ACTIVE AND INACTIVE rows — the seal gate can only tell a rewind from a
    deletion by seeing the flag; every conversation surface filters `active=1` itself.

    ``marker`` feeds ONLY the quiet detector: `max(id) * 1e6 + active_row_count` over the chain's
    rows. Rows never UPDATE in place (hermes' one mutation is the `active` flip), so a
    new row moves the first term and a rewind/restore moves the second; WAL checkpoints make FILE
    size meaningless here, so the JSONL shrink gate has no meaning — the seal gate owns rewrite
    detection.
    """
    if not session_uuid:
        return [], "", -1
    chain, chain_diag = vendor_ingest.hermes_session_chain(path, session_uuid)
    if chain_diag:
        # Two continuations of one compressed session: hermes writes one, so this store is a
        # shape this build must not guess past. Fail closed and name it (kimi's UNBINDABLE rule,
        # one table over) — never newest-wins.
        _HERMES_CHAIN_NOTE.pop((str(path), str(session_uuid)), None)
        return [], chain_diag, -1
    _HERMES_CHAIN_NOTE[(str(path), str(session_uuid))] = \
        vendor_ingest.hermes_continuation_pending(path, chain[-1]) if chain else False
    records, diagnostic = vendor_ingest.read_hermes_session(path, session_ids=chain)
    if diagnostic:
        return [], diagnostic, -1
    max_id = 0
    active = 0
    for rec in records:
        rid = rec.get("id")
        if isinstance(rid, int):
            max_id = max(max_id, rid)
            active += 1 if rec.get("active") != 0 else 0
    return records, "", max_id * 1_000_000 + (active % 1_000_000)


# ----------------------------------------------------------------- hermes binding: discovery


def hermes_session_fds(pid) -> dict | None:
    """The hermes store evidence held open in the pane's process tree:
    ``{"dbs": [abs db paths]}``, de-duplicated across the `-wal`/`-shm` siblings.

    ``None`` means the enumeration itself failed (no pid, no /proc) — a different fact from an
    empty list, which means the tree was walked and holds no store RIGHT NOW (the pane's CLI has
    not started, or has exited). hermes keeps one persistent `SessionDB` connection for the
    process's life, so a live pane that has touched its store advertises exactly one — but the
    held fd names the STORE, never the session (one DB holds every session), which is why the
    session-level decision below belongs to the cwd/window narrowing alone.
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
            if fnmatch.fnmatch(target, _DB_ABS_HERMES) and target not in dbs:
                dbs.append(target)
    return {"dbs": dbs}


def _default_hermes_db() -> str:
    return os.path.expanduser("~/" + vendor_ingest._HERMES_DB_PATTERN)


def _since_s_hermes(record: dict):
    """The pane-lifetime window's lower bound, in the store's own unit (epoch SECONDS): the
    pane's mint, EXACTLY — NO pre-spawn slack. The pane's own session row is created on its
    FIRST TURN (`run_agent._ensure_db_session`), necessarily AFTER the pane's mint was planned
    and recorded (same host clock, causality-ordered), so the exact bound never excludes it;
    and a same-cwd session created BEFORE the pane existed (a screen-mode or hand-started
    hermes, or another pane's) is not this pane's — admitting one would bind it on the fd's
    store-level evidence alone (audit reworks #1 and #2).

    THE PRECISION, because rework #2 is exactly this: the registry records the mint TWICE —
    `minted_epoch`, a sub-second float, is what this function reads; `minted_at` is
    second-precision display (`now_local_iso` truncates). A record carrying only the display
    stamp (pre-upgrade) asserts the true mint happened SOMEWHERE in [stamp, stamp+1), so the
    only bound guaranteed at-or-after it is stamp+1: the fallback ROUNDS UP, identity-safe
    refusal-first — the price is a false refusal of an own session whose first turn lands
    inside the same truncated second (a hermes process cannot boot and take a turn that fast;
    the refusal is the visible UNBINDABLE, never a wrong bind). A missing/unparseable mint
    reads as None — no window — and cwd-only candidates collide and refuse rather than bind."""
    epoch = record.get("minted_epoch")
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
        return float(epoch)
    parsed = _epoch(record.get("minted_at"))
    if parsed is None:
        return None
    # int() truncates the positive epoch toward zero — the displayed whole second — and the
    # bound is the NEXT whole second (see the docstring).
    return float(int(parsed) + 1)


def _claimed_hermes_sessions(pane_id: str) -> set:
    """Session ids this registry has durably bound to OTHER live provider panes — the claimed
    exclusion. A READ of the registry's own public door, never a write; an unreadable registry
    reads as no claims (the registry's `_load` already fails safe to empty)."""
    try:
        from .. import provider_session_registry
        return {str(rec.get("session_uuid"))
                for pid, rec in provider_session_registry.provider_panes().items()
                if str(pid) != str(pane_id) and rec.get("cli") == "hermes"
                and rec.get("session_uuid")}
    except Exception:  # noqa: BLE001 — a claims-read defect must not crash discovery
        log.exception("hermes claimed-session read failed for pane %s", pane_id)
        return set()


def _window_decide_hermes(pane_id: str, record: dict, pane: dict, db_paths, *, via: str,
                          prefix: str, final: bool) -> dict:
    """Select the pane's session row by the store's own narrowing and translate the outcome into
    a discovery verdict.

    THE SESSION-LEVEL DECISION IS THIS NARROWING, per the card — the fd evidence can only say
    WHICH store (and it does: ``db_paths`` are the held ones, or the declared default at the
    timeout). The candidates are the DB's own rows: cli source only, child sessions excluded by
    `parent_session_id`, the pane's cwd by `sessions.cwd`, the pane's lifetime by `started_at` —
    MINUS the sessions this registry has durably bound to other panes (the claimed exclusion,
    above). ZERO unclaimed candidates is a pane that has not typed yet: it waits, and the timeout
    makes the absence terminal. MORE THAN ONE is the card's UNBINDABLE: it waits while the window
    is open (another pane's claim may resolve the set next tick) and is a permanent, VISIBLE
    fallback at the timeout — never newest-wins, never a guess. A session id advertised by MORE
    THAN ONE held store is ambiguous by multiplicity — permanently (a third store never re-adds
    what the second removed, opencode's rework rule carried over). A BOUND is corroborated by the
    session's own row (it exists, is a cli session, and is no child) before it is persisted.
    """
    from chat_history import provider_adapters as _root
    if db_paths is None:
        default = _root._default_hermes_db()
        db_paths = [default] if os.path.exists(default) else []
    cwd = str(record.get("cwd") or pane.get("cwd") or "") or None
    since_s = _root._since_s_hermes(record)
    claimed = _claimed_hermes_sessions(pane_id)
    candidates = {}
    home_of = {}
    duplicated = []
    for db in db_paths:
        for row in vendor_ingest.hermes_session_candidates(db, cwd=cwd, since_s=since_s):
            sid = row["id"]
            if sid in candidates:
                # A session id advertised by MORE THAN ONE held store stays ambiguous no matter
                # how many stores advertise it — multiplicity is PERMANENT, never parity.
                duplicated.append(sid)
                candidates.pop(sid)
                home_of.pop(sid, None)
                continue
            if sid not in duplicated and sid not in claimed:
                candidates[sid] = row
                home_of[sid] = db
    if duplicated:
        reason = f"ambiguous_store_multiplicity:{str(duplicated[0])[:12]}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    if not candidates:
        # No key, no verdict: a pane nobody has typed into yet (its session row is created on
        # the FIRST TURN) must not be condemned early. ``final`` makes the absence terminal.
        return {"fallback": f"{prefix}:{vendor_binding.UNBINDABLE}"} if final else {
            "wait": "no_session_in_window_yet"}
    if len(candidates) > 1:
        # THE CARD'S UNBINDABLE — more than one in-window session is never separated by guessing
        # or newest-wins. While the window is open this WAITS: another pane's durable claim may
        # shrink the set to one next tick (the claimed exclusion); at the timeout the ambiguity
        # is terminal and visible.
        reason = f"ambiguous_window:{sorted(candidates)[0][:12]}"
        return {"fallback": f"{prefix}:{reason}"} if final else {"wait": reason}
    sid = next(iter(candidates))
    row = vendor_ingest.hermes_session_row(home_of[sid], sid)
    if row is None:
        return {"wait": "session_row_not_readable_yet"}
    if row.get("parent_session_id") or not vendor_ingest.hermes_row_is_cli(row):
        # The candidates query excludes child and non-cli sessions by construction; one
        # surfacing here anyway is contradictory evidence — refused, never averaged.
        return {"fallback": f"{prefix}:bound_session_is_a_child"}
    return {"bind": {"transcript_path": _tilde(home_of[sid]), "session_uuid": sid, "via": via}}


def discover_hermes_binding(pane: dict, record: dict, *, age_s: float,
                            timeout_s: float) -> dict:
    """The hermes binding decision for one unbound pane. Never raises; never guesses.

    Same door shapes as the five discovery lanes: ``{"bind": …}`` persisted durably,
    ``{"fallback": reason}`` permanent and visible, ``{"wait": why}`` costs a report line.

    THE PRIORITY IS THE CARD'S: (a) a mint is DEAD (probed: `--resume`/`--continue` are
    resume-only); (b) open-fd discovery — the store the pane's process tree holds open (hermes
    keeps one persistent connection from first use). One or more held DBs prove the store; the
    session inside it is the cwd+window narrowing's call over the DB's own rows (cli source,
    no children, the claimed exclusion); (c) no evidence held — the pane's CLI has not started
    or has exited — waits, and the bind timeout hands the verdict to the same narrowing over the
    declared default store path. UNBINDABLE and ambiguous-window are both permanent visible
    fallbacks; an empty candidate set is a pane nobody has typed into yet, and it waits until
    the timeout makes the absence terminal.
    """
    from chat_history import provider_adapters as _root
    pane_id = str(pane.get("pane_id") or pane.get("addr") or "")
    held = _root.hermes_session_fds(pane.get("pid"))
    if held is not None:
        dbs = held["dbs"]
        if dbs:
            return _window_decide_hermes(pane_id, record, pane, dbs, via="fd+window",
                                         prefix="fd_bind", final=age_s >= timeout_s)
    elif age_s < timeout_s:
        return {"wait": "proc_unreadable"}
    # No store held (the pane's hermes is not up, or is gone) or, past the timeout, an
    # unreadable /proc: the same narrowing owns the verdict over the default store's sessions
    # created inside this pane's lifetime.
    if age_s < timeout_s:
        return {"wait": "no_store_evidence_held_yet"}
    return _window_decide_hermes(pane_id, record, pane, None, via="window",
                                 prefix="window_bind", final=True)


HERMES = Adapter(
    cli="hermes",
    provenance="provider_hermes",
    group_turns=group_turns_hermes,
    format_health=format_health_hermes,
    tail_ends_on_text=tail_ends_on_text_hermes,
    record_when=record_when_hermes,
    discover=discover_hermes_binding,
    # No `open_transcripts`: the held fd names the STORE, never the session — a re-verification
    # that cannot name the recorded session would be a guess with extra steps (opencode's
    # position, verbatim). The per-tick seal gate and the session-scoped health gate own
    # re-proving the binding instead.
    open_transcripts=None,
    # hermes writes NO close record for an interrupted turn (an Esc partial is never INSERTed,
    # or stands with a NULL finish_reason), so the generic stall release is the only door an
    # interrupted reply has: claude, codex, qwen, grok and opencode's position, the opposite of
    # kimi's always-closing wire.
    tail_stall_settles=True,
    # Rows are complete at INSERT and never UPDATEd in place (see THE REWRITE GATE above), so
    # the open turn's text is shown as it lands (enabled 2026-10-02).
    tail_streams=True,
    read_transcript=read_transcript_hermes,
    seal_check=seal_check_hermes,
    # hermes' machine text rides the USER role with no flag on it, so a wrapper group's reply is
    # this lane's silent drop (58 rows / 334,253 characters measured over the live store). The
    # census folds them into the operator-visible `reply_unowned:` clause of `hold_reason`
    # instead of dropping them without a word.
    unowned_replies=unowned_replies_hermes,
    # And the one silence a reader cannot fix: hermes' compression split rotates the session id,
    # and when its second write fails there is no continuation to follow.
    source_note=source_note_hermes,
)
