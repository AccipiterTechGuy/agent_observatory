"""The provider coordinator — the CLI's own JSONL becomes the Conversation, one pane at a time.

WHAT THIS OWNS, per the card: reading the bound JSONL, the durable cursor, turn grouping, and the
calls into the store writer. The `vendor_*` family stays read-only parsers (AST-enforced); this
module is the sanctioned writer-side consumer that USES them — `vendor_ingest.read_records` for
the tolerant file read, `vendor_claude._blocks` for the block shapes, and nothing in the family
ever learns this module exists.

THE ADAPTER SEAM (2026-08-14, the codex extension; kimi and qwen join the same track on their
own cards, and grok last on its gated card — the discovery track even though 0.2.103 HAS a
mint flag, per the gate's prescription; opencode joins on 2026-08-15 as the first DB-backed
lane — a read-only SQLite store whose rewrite gate is rethought as per-message seals, not a
byte prefix; hermes joins the same day as the second DB-backed lane — `~/.hermes/state.db`,
the same seal discipline over a store whose only in-place mutation is the rewind `active`
flag, and a binding that needs no prompts: the session row's own cwd + first-turn window;
antigravity joins the same day as the eighth lane — agy's `transcript_full.jsonl`, a plain
JSONL back on the byte-prefix cursor, bound by the pane's held
`presence/<conversationId>.lock` — the fd evidence names the conversation, not a store).
Everything per-CLI — transcript
discovery/binding, record shapes for grouping, the health gate's identity fields, the settle
shape, timestamps, the provenance tag — is an `Adapter` (`chat_history/provider_adapters.py`)
dispatched on the registry record's `cli`. claude's adapter is THIS module's own shipped
functions, assembled below with zero behavioural change (its tests pin them by name); codex's,
kimi's, qwen's, grok's, opencode's, hermes' and antigravity's add post-spawn binding (open-fd
discovery, ledger prompt binder
fallback). The cursor, the settle/stall rule, ledger alignment,
the rewrite/digest gates and the fallback/health doors below are per-CLI BLIND.

WHY IDENTITY, NOT CONTENT. The screen path is ambiguous by construction — a reply QUOTING
`● Bash(git status)` and the CLI RENDERING one are byte-identical after stripping, so every screen
rule either leaks tool text into prose or eats real prose (both shipped; both pinned in
`tests/test_cli_corpus_replay.py`). Here ownership is the vendor's own typing: a `tool_use` block
is a tool call because claude wrote it down as one, and a text block quoting a tool row is prose
for the same reason. The write path is keyed on record identity (`store.
append_provider_assistant_message`), never content — two genuinely identical replies are two
turns, and a replay after a lost cursor is refused by the `provider#seq` heading marker.

TURN GROUPING (the parentUuid walk). One prompt produces MANY records: `user` prompt →
`thinking` / `tool_use` / `text` assistant records interleaved with `tool_result`-carrying `user`
records and `attachment` rows, all one linked list via `parentUuid` (verified on this box's own
transcripts). Ownership propagates down that chain in one pass: a record whose parent belongs to
prompt P belongs to P. The logical reply is the concatenation of the chain's assistant `text`
blocks in stream order. Excluded ALWAYS: `isSidechain: true` records (subagent traffic),
`thinking`, `tool_use`, `tool_result`. Provider `user` records are alignment only — the ledger
consumer owns user turns, exactly as today.

WHEN A REPLY IS WRITTEN (the settle rule). A turn followed by a later prompt is over — write it.
The TAIL turn is written when the file has gone quiet for a tick AND its last conversational
record is an assistant text block (the shape a finished turn ends on), or — for CLIs whose
interrupted turns leave no close record — unconditionally after
`_STALL_TICKS` quiet ticks (an interrupted turn is still a reply). kimi opts out of that stall
branch (`Adapter.tail_stall_settles`): its wire ALWAYS writes `turn.ended` at a turn's close
(measured: every completed protocol-1.5 session on this box), so a stall-released kimi tail
would be a partial the next flush rewrites in place — the exact shape the kimi card forbids.
A kimi tail settles on its close, on a following prompt, or never. A settled turn that later
grows more text records (a reply resuming behind a long tool run) goes through the store's
extend door, which keeps it ONE reply whenever it is still the chat's last section.

THE CURSOR. One JSON per (pane, session) under `_provider_coordinator/`, modelled on the ledger
consumer's: written groups (prompt uuid → seq, member record uuids, written length), the last
seen file size, quiet-tick count. Written AFTER the store write is durable, never before — a
crash between the two replays into the store's `provider#seq` refusal, not a duplicate. A
re-created coordinator over the same JSONL + cursor re-appends ZERO turns; that is the restart
acceptance, and `turn_seq` being the group's ordinal IN THE FILE makes the refusal hold even if
this cursor is lost entirely.

FALLBACK AND HEALTH — never guess past a shape change. Before the first written reply, any
binding failure (file never appears within the timeout, `sessionId` mismatch, unreadable records)
makes the pane PERMANENTLY screen-sourced, visibly (`fallback_reason`). After the first written
reply, the same evidence stops provider writes and surfaces a diagnostic instead — what was
written stays. Required identifiers disappearing, unknown record types past a small threshold,
or the file shrinking under the cursor all trip the same gate.

A HELD REPLY IS NEVER SILENT (2026-08-16, the codex reply-loss card). The two doors below can
decline to write a SETTLED reply — ledger alignment finds no user turn carrying its prompt, or
the store refuses the write — and both refusals are correct: a reply may not enter the
Conversation without its own durable user turn, and a refused write has made nothing durable.
What was wrong was the SILENCE around them. Measured live on codex (2026-08-15 23:35, re-measured
2026-08-16 03:50 on a scratch pair): a MIXED-provenance submission — a machine's text left in the
CLI's line editor, the operator typing the rest and pressing Enter — is quarantined by the ledger
consumer, so no user turn is ever written for it; the CLI answers the merged prompt perfectly
well, and the reply was then held forever behind one `log.info` while `/api/session_log` reported
a healthy provider lane and simply skipped a turn. Every such refusal now writes an operator-
visible reason (`registry.mark_reply_hold` → the payload's `hold_reason`), naming how many turns
are withheld, which provider seq each is, why, and the prompt that identifies it on screen. The
field is measured per tick and retires itself the moment the turn is written.

AND THIS LANE'S OWN DROP (2026-08-16, the claude reply-loss card). The card's exact sequence —
greeting, `tell me a long story about a lighthouse`, short follow-up, run through BOTH ingress
doors — does NOT lose a reply here (live-proven on two scratch claude 2.1.233 panes, every
reply byte-identical to the transcript's own records). What DOES is `group_turns`' ownership
pass: claude may write a record BEFORE the record it names as its parent. Measured over the 586
of this box's 591 claude transcripts the reader above will consume, EVERY such record is a
``system``/``scheduled_task_fire`` — 19 of them, in 4 sessions — because a scheduled task fires
the moment the REPL goes idle, so one whose time falls inside a streaming turn is delivered at
the turn's close and races the `turn_duration` sidecar out of order. The shipped single forward
pass could not own a record whose parent it had not seen yet, so it never entered the map — and
since claude threads ONE linked list through a whole session, ANYTHING after it was orphaned
too. One scheduled task firing silently ended the Conversation for the rest of that session
while the CLI kept answering on screen: 62 assistant `text` records lost across those same 4
sessions, with `effective_source=provider`, `fallback_reason=""` and no hold anywhere.
Ownership now resolves through a full-file uuid index (`_owning_group`) — 62 becomes 0 — and
whatever STILL reaches no prompt is counted by `unowned_replies` into the same visible field,
as its own `reply_unowned:` clause. Fail-closed both ways: the grouping never guesses a reply
onto a neighbouring turn, and it can no longer drop one quietly.

A UUID IS NOT A UNIQUE KEY, AND AN EXCLUSION IS NOT A DROP (the same card, rework #1). Two
corrections the audit found in the census above. (1) It asked "is this UUID owned?", and claude's
own files repeat uuids — so an ORPHAN occurrence of an already-owned uuid was suppressed by its
own twin and dropped in silence, the very defect one layer up. Ownership is now recorded per
FILE ROW (`text_indexes`), and the ambiguity is additionally stopped at its root by
`format_health`, which refuses a repeat whose CONVERSATIONAL identity conflicts (metadata-only
repeats, the only kind live transcripts contain, keep working). (2) It counted subagent traffic:
a record below an `isSidechain` ancestor is excluded from the Conversation BY DESIGN, so
reporting it was a false "you are missing a reply" — and a hold reason that cries wolf is worth
no more than the silence it replaced. `_sidechain_lineage` keeps the census and the grouping
saying the same thing.

AND THE QWEN LANE'S OWN DROP (2026-08-16, the qwen reply-loss card). The card's exact sequence
does not lose a reply here either — live-proven on two scratch qwen 0.21.12 panes, both doors
each way round, every reply byte-identical to the chat file's own records. What DOES is a
prompt that arrives while a turn is still RUNNING: qwen records it as a `mid_turn_user_message`,
the adapter counted that subtype as a machine injection, its group became a WRAPPER, and a
wrapper group's reply is never written. Live repro (pane 142b0a3f1a5e, 10:53): the send-box
prompt "also, in one sentence, what is a lighthouse for?" landed during a `run_shell_command`,
qwen answered it on screen and in the file, and the served Conversation held three prompts and
two replies with `effective_source=provider`, `fallback_reason=""` and nothing held. The type
now decides only that the boundary is real (`_turn_prompt_qwen`); the LEDGER decides the reply,
as it does for every other prompt. What stays excluded — an unowned chain, a `notification`
wrapper's reply — is counted by `unowned_replies_qwen` into the same visible field. The one
change on this side of the fence is the cursor guard below: an entry recorded as "settled,
nothing to write" may no longer outrank a group that carries text, or an upgraded coordinator
would hide exactly the replies this card recovered.

AND THE GROK LANE'S OWN DROP (2026-08-16, the grok reply-loss card). The card's exact sequence
does not lose a reply here either — live-proven on two scratch grok 0.2.103 panes, both doors
each way round: greeting, `tell me a long story about a lighthouse`, short follow-up, three
prompts and three replies byte-identical to the chat file's own records, under
`provider_grok#0..#2` (13,309- and 16,191-character stories). grok flushes a turn's assistant
record at turn COMPLETION, so the story streamed to the screen for ~75 s with only its prompt on
disk — the measured shape behind "the long one never appeared". What DOES lose one is grok's own
NUMBERED MACHINE TURN: a background command, monitor or subagent finishing is recorded as a
`user` record carrying BOTH `synthetic_reason: task_completed` AND a `prompt_index`, so its group
is a wrapper — correctly, nobody typed it and it aligns to no ledger turn — and grok's answer to
it was then dropped in silence. Live repro (pane 821d934cce80, 12:10:24): the pane's screen
carried "The background command finished: `LIGHTHOUSE-BEACON-DONE`.", the chat file held it at
record 20, and `/api/session_log` served four turns with `effective_source=provider`,
`fallback_reason=""` and no hold. 21 such turns and 3,430 characters of assistant prose sit in
this box's own 140-file grok corpus. The refusal stays; `unowned_replies_grok` now counts it —
together with an assistant record that reaches no open group at all (zero measured) — into the
same visible `reply_unowned:` clause. No writing behaviour changes in any lane.

AND THE OPENCODE LANE'S OWN DROP (2026-08-16, the opencode reply-loss card). The card's exact
sequence does not lose a reply here either — live-proven on two scratch opencode 1.18.18 panes,
both doors each way round: pane 0376a3cace21 (send-box greeting, direct-terminal story and
follow-up, a 19,009-character story) and pane 6617d4af90aa (direct greeting, send-box story and
follow-up, 9,932 characters) each served three prompts and three replies byte-identical to their
own `message`/`part` rows, under `provider_opencode#0..#2`, with `hold_reason` absent throughout.
What DOES lose one is COMPACTION — the only turn opencode writes into its own conversation. The
context overflowing (or the operator typing `/compact`) writes a `user` message carrying a
`compaction` part; the model answers it with the SUMMARY; and on the auto path opencode then
re-injects that summary as a `synthetic` user text (`compaction_continue`) and the model picks
the work back up, tool calls and all. Every one of those user messages opens a WRAPPER group —
correctly, nobody typed them and they align to no ledger turn — and every reply hanging off them
was then dropped in silence. Measured over the whole live store on 2026-08-16 (398 sessions /
7,331 messages / 30,286 parts): 4 wrapper groups, 3 of them carrying 18,763 characters of
assistant prose the Conversation did not have, with `effective_source=provider`,
`fallback_reason=""` and no hold anywhere. The refusal stays; `unowned_replies_opencode` now
counts it — together with an assistant message whose `parentID` reaches no group at all (zero
measured over those 398 sessions, which is why the one-hop walk is left alone) — into the same
visible `reply_unowned:` clause. No writing behaviour changes in any lane.

AND THE BIGGER ONE THE SAME SHAPE WAS HIDING (2026-08-16, the opencode card, second defect).
The compaction `user` row is INSERTed HALF WRITTEN — `{role, model, agent, time}` — and gains
`summary: {"diffs": []}` **2.8 seconds later** (measured to 200 ms on scratch pane 0376a3cace21,
13:50:08 → 13:50:11; an ordinary prompt through either door is INSERTed carrying the key
already, 875/886 over the whole store). `_sealed_opencode` sealed a user row ON SIGHT, so a tick
landing in that window consumed the half-written row and the NEXT tick read a different digest:
`seal_check` reported `store_rewritten_under_cursor`, which HEALTH-STOPS the lane permanently.
It hit BOTH scratch panes — 6617d4af90aa at 13:42:42 and 0376a3cace21 at 13:50:11 — and on the
first of them the following turn's reply (`provider_opencode#7`, 111 characters, on screen and
in the store) was lost with no tick able to recover it. A user row is now consumed only once
opencode has FINISHED it; the gate still stops on a real rewrite, and the ordinary prompt's
behaviour is byte-identical.

AND THE HERMES LANE'S OWN DROP (2026-08-16, the hermes reply-loss card). The card's exact
sequence does not lose a reply here either — live-proven on two scratch hermes v0.16.0 panes,
both doors each way round: pane 52325554a841 (send-box greeting, direct-terminal story and
follow-up, 4,972 characters) and pane b838c395e2cb (the doors reversed, 12,658 characters) each
served three prompts and three replies byte-identical to their own `messages` rows, under
`provider_hermes#0..#2`, with `hold_reason` absent throughout. hermes appends a turn's assistant
row only at turn COMPLETION, so pane B's story streamed to the screen for ~2.5 minutes with only
its prompt on disk (15:20:58 -> 15:23:25) — the measured shape behind "the long one never
appeared". What DOES lose one — everything, permanently — is THE COMPRESSION SPLIT: hermes does
not keep one session id for the life of a pane. When the context fills, or `/compress` is typed,
`agent/conversation_compression.py` ends the session `end_reason='compression'` and MINTS A NEW
ONE carrying `parent_session_id=<the old id>` and NO cwd, in the same process and pane, and the
conversation continues there. A lane reading the bound session alone goes quiet at that boundary
for good: reproduced on pane 52325554a841 at 15:15, where the reply to a send-box prompt at
15:17 stood on screen and in the store while `/api/session_log` served `effective_source=
provider`, `fallback_reason=""`, no hold, no health stop and simply no reply. 6 boundaries in the
operator's own store hold 1,415 assistant rows / 557,811 characters behind it. The read now
follows hermes' OWN parent link (`vendor_ingest.hermes_session_chain`, ambiguity refused rather
than guessed, and a chain still continuing at the walk's runaway bound named rather than
truncated). The rows the split RE-FLUSHES into the continuation are identified from the store's
own session boundary (`_mark_compression_replays`) and compete for nothing: leaving them in the
ledger scan let a re-flushed copy claim the ledger turn of a genuine LATER repeat of the same
prompt, which published the old answer twice and held the real one for good (audit rework #1).
A replay is never written, never held and never counted as missing. hermes' OTHER machine text
riding the user role (a background command finishing, the compaction handoff, the task list,
the iteration cap — 58 rows / 334,253 characters measured) now opens a WRAPPER group whose reply
`unowned_replies_hermes` counts into the same visible `reply_unowned:` clause; and the one
silence no reader can fix — a compression split whose second write failed, so no continuation is
indexed at all — is the adapter's own `source_note` clause. No writing behaviour changes in any
other lane.

AND THE ANTIGRAVITY LANE'S OWN LOSS (2026-08-16, the antigravity reply-loss card). The card's
sequence does not lose a reply on a BOUND agy pane either — live-proven on two scratch agy 1.1.13
panes, both doors each way round: pane 3191d150f404 (send-box greeting, direct-terminal story of
15,226 characters, direct-terminal follow-up) and pane 36c28f313ea0 (the doors reversed, 5,648
characters) each served three prompts and three replies byte-identical to their own
transcript_full rows, under `provider_antigravity#0..#2`, `hold_reason` absent, health clean.
WHAT LOSES ONE IS GETTING BOUND AT ALL. This lane's binding evidence is a SessionStart hook
payload, and agy writes it when it CREATES THE CONVERSATION — at the pane's first prompt, not at
process start (measured: pane 233d3b96a9eb spawned 17:43:50, hook payload stamped 17:46:10, the
same second as the operator's first prompt). The bind window ran from the SPAWN, so that pane was
condemned `hook_ledger_silent` at 17:45:50 — permanently demoted to the screen sweep — twenty
seconds before its correct, unambiguous binding arrived. The demotion is not cosmetic: the same
pane's 6,804-character story came back through the screen sweep as 6,755 characters with all 37
paragraph breaks and its markdown emphasis gone, `hold_reason` absent and health clean, which is
the operator's "the long one never appeared" in its measurable form. The window now measures the
time the EVIDENCE has had (`provider_adapters.antigravity_bind_age`): an unprompted pane waits
and says so, and the shipped 120 s runs from the first committed send. This lane's one grouper
exclusion — a content row standing above the file's first prompt, 71 rows / 21,125 characters
over the live corpus — is counted by `unowned_replies_antigravity` into the same visible
`reply_unowned:` clause. No writing behaviour changes in any other lane.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import weakref
from datetime import datetime, timedelta, timezone

from . import store as _store
from . import timekeeper
from . import delivery_status as _delivery_status
from . import provider_binding_clock as _binding_clock
from . import provider_session_registry as registry
from .provider_adapters import CODEX as _CODEX_ADAPTER, KIMI as _KIMI_ADAPTER
from .provider_adapters import GROK as _GROK_ADAPTER, QWEN as _QWEN_ADAPTER
from .provider_adapters import OPENCODE as _OPENCODE_ADAPTER, HERMES as _HERMES_ADAPTER
from .provider_adapters import ANTIGRAVITY as _ANTIGRAVITY_ADAPTER
from .provider_adapters import Adapter as _Adapter, _untilde
from .vendor_binding import _WRAPPER
from .vendor_claude import _blocks, _NO_CONVERSATION

log = logging.getLogger(__name__)

#: The provenance recorded per turn, the way ingress doors are recorded today: in the durable
#: section heading, as ``[provider_claude#<seq>]``. Distinct from ledger-derived and
#: screen-derived by the operator's own 2026-08-06 condition.
PROVIDER = "provider_claude"

_STATE_DIR = "_provider_coordinator"

#: str(state path) -> the cursor's canonical serialization as last LOADED from disk or WRITTEN
#: by this process. PROCESS-LOCAL by design — the same idiom as `_FD_REVERIFIED` below and the
#: ledger consumer's `_activity_memo`: no durable state changes shape, so there is no cursor
#: migration that could fail open (the only fail-open the audits ever found near here was a
#: cursor-shape migration), and a restart simply re-seeds from disk on the first `_load_state`.
#: `_save_state` consults it to skip a write whose bytes would be identical to the bytes already
#: on disk — that removes an I/O (two fsyncs through the atomic door), never a fact.
_STATE_MEMO: dict = {}

# A provider cursor is another load -> mutate -> atomic-replace transaction, and the ordinary
# archive sweep and destructive-close finalizer run in distinct worker threads.  Serializing the
# WHOLE pane pass keeps those cursor transactions ordered; the registry has its own lock for
# callers that do not touch a cursor.  ``after_close`` holds this same re-entrant guard across its
# final pass and registry retirement, making retirement the terminal transition rather than a
# state a stale archive tick can overwrite or schedule past.
#
# PER PANE (capacity card 2, train run 2026-11-21_0001). The cursor, the hold state and the
# retirement edge all belong to ONE pane, so the guard is one re-entrant lock per pane id. It used
# to be one process-wide lock that the archive sweep held for its WHOLE fleet tick — every close
# of every pane queued behind the whole fleet, and K concurrent closes ran one at a time. Now a
# close waits only for its own pane's pass. The fleet tick re-reads each pane's record UNDER that
# pane's lock (``tick``), so a pane retired after the sweep's snapshot is never ticked past its
# retirement — the same terminal-edge guarantee the global lock gave.
#
# BINDING STAYS FLEET-WIDE. Discovery (codex/kimi/qwen/opencode/hermes…) decides which vendor
# session belongs to which pane by excluding sessions other panes already claim, so two binds must
# never interleave: ``_bind_pane`` runs under ``_BIND_LOCK`` (always taken INSIDE a pane lock, never
# the other way round, so the two cannot deadlock).
#
# The map holds each lock weakly: a lock exists while some thread holds or waits on it (they keep a
# reference), and a pane nobody is working on costs nothing — so a long-lived process that has seen
# thousands of panes does not keep thousands of locks.
_PANE_LOCKS: "weakref.WeakValueDictionary[str, threading.RLock]" = weakref.WeakValueDictionary()
_PANE_LOCKS_GUARD = threading.Lock()
_BIND_LOCK = threading.RLock()


def _pane_lock(pane_id) -> "threading.RLock":
    key = str(pane_id or "").strip()
    with _PANE_LOCKS_GUARD:
        lock = _PANE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PANE_LOCKS[key] = lock
        return lock


def lifecycle_guard(pane_id):
    """Return ``pane_id``'s guard for a final provider-pass/retirement transaction."""
    return _pane_lock(pane_id)


def _state_text(state: dict) -> str:
    """The cursor's canonical serialization — the byte-identical form
    `common.atomic.atomic_write_json` produces — so a string compare stands in for a file
    compare."""
    return json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)

#: How long a minted pane may run with NO transcript on disk before the bind is declared failed.
#: Generous on purpose: claude writes the file on its first exchange, not at process start, so
#: the clock only condemns panes whose CLI never wrote where the mint said it would.
BIND_TIMEOUT_S = 120.0

#: Quiet ticks (~8s each) after which the tail turn is written even without a text-shaped ending
#: — an interrupted turn (Esc mid-tool) is still a reply the operator saw.
_STALL_TICKS = 4

#: A complete, unchanged ledger has had four coordinator opportunities to acquire its own user
#: turn before an unowned settled reply becomes terminally parked.  The cadence is a module
#: invariant, not an operator setting: weakening it would change the fail-closed ownership rule.
_HOLD_PARK_TICKS = 4
_HOLD_LOG_EVERY = 128

#: The complete-ledger permanent-reason allowlist.  ``no_ledger_user_turn`` qualifies because a
#: fully consumed session-instance ledger can never acquire another historical event: future text
#: has a new input_seq and must retain its own authorization slot.  ``store_refused:*`` is
#: deliberately absent — rotation/cap relief can still make that exact write durable while live.
_PERMANENT_HOLD_REASONS = frozenset({"no_ledger_user_turn"})

#: Unknown record types tolerated before the health gate stops writing: more than this many AND
#: more than this fraction of all records. The claude binary self-updates; one novel sidecar
#: record type must not freeze the lane, a format shift must.
_UNKNOWN_MIN, _UNKNOWN_FRACTION = 5, 0.10

#: Record types this build KNOWS (conversational + enumerated sidecars + the legacy summary).
#: Anything else counts toward the unknown-type threshold.
_KNOWN_TYPES = frozenset(_NO_CONVERSATION) | {
    "user", "assistant", "file-history-snapshot", "file-history-delta", "summary",
}

_FNAME_RE = re.compile(r"[^A-Za-z0-9._-]")

#: How much FOLDED reply text the cursor keeps per turn for the divergence control. Live-proven
#: on 2026-08-14: a 13k-char story against a 4k head made every scrolled screen window read as
#: divergence — the control must hold the whole reply for any real turn, so the cap is a
#: runaway bound, not a working size.
_FOLD_CAP = 64_000

#: How much of a held turn's prompt goes into the operator-visible hold reason, and how many
#: held turns are named before the reason says "and N more". The reason is a diagnostic line in
#: an API payload, not a transcript: it must identify WHICH turns are missing without becoming a
#: second copy of the conversation (a held long-story turn's prompt can be a paste).
_HOLD_PROMPT_CAP = 60
_HOLD_NAMED_MAX = 3

#: How much of an unowned record's KEY the reason prints. Widened from 8 on 2026-08-16 (the
#: opencode card) because 8 was a claude-uuid width and this family's keys are not all uuids:
#: opencode's message ids are `msg_` + a DESCENDING time prefix, so two different messages of
#: the SAME session both render as `msg_00a1` at 8 — a key that cannot tell the operator WHICH
#: record is missing is no better than not printing one. Measured on the live pair
#: (msg_00a162e9c001… / msg_00a162ebd001…) 16 separates them, and it still prints claude's and
#: qwen's uuid heads and grok's `index:N` whole.
_HOLD_RECORD_CAP = 16


def _hold_reason(holds: list) -> str:
    """The operator-visible reason string for the settled replies this tick could NOT write.

    Shape follows the kimi card's `binding_pending:…` line — one flat string, the count first so
    a glance answers "how much am I missing", then the per-turn detail: the provider turn seq,
    the refusal, and the prompt head that names the turn on screen. Empty when nothing is held,
    which is what retires the field."""
    if not holds:
        return ""
    named = "; ".join(holds[:_HOLD_NAMED_MAX])
    if len(holds) > _HOLD_NAMED_MAX:
        named += f"; and {len(holds) - _HOLD_NAMED_MAX} more"
    return f"reply_held:{len(holds)} settled turn(s) not written; {named}"


def _parked_reason(holds: list) -> str:
    """The terminal counterpart of :func:`_hold_reason` (content remains withheld)."""
    if not holds:
        return ""
    named = "; ".join(holds[:_HOLD_NAMED_MAX])
    if len(holds) > _HOLD_NAMED_MAX:
        named += f"; and {len(holds) - _HOLD_NAMED_MAX} more"
    return f"reply_parked:{len(holds)} settled turn(s) permanently withheld; {named}"


def _hold_entry(group, why: str) -> str:
    return f"turn={group['seq']},reason={why},prompt={_head(group['prompt_text'])!r}"


def _head(text: str) -> str:
    folded = _fold(text)
    return folded[:_HOLD_PROMPT_CAP] + ("…" if len(folded) > _HOLD_PROMPT_CAP else "")


def _record_key(uid) -> str:
    """The unowned record's key, capped — enough of it to name WHICH record, never the whole
    identifier. Elided visibly, the way `_head` elides a prompt."""
    key = str(uid)
    return key[:_HOLD_RECORD_CAP] + ("…" if len(key) > _HOLD_RECORD_CAP else "")


def _unowned_reason(stray: list) -> str:
    """The operator-visible reason for reply text that belongs to NO turn (2026-08-16, the
    claude reply-loss card's own drop point).

    Its own clause, not a `reply_held` entry: a held turn is a whole exchange this tick could
    not write and may write next tick, while this is prose whose prompt the grouping cannot
    name at all — a different question for the operator, and one the count alone answers
    ("how much of what I watched is missing"). Empty when nothing is stray, which retires it."""
    if not stray:
        return ""
    named = "; ".join(f"record={_record_key(uid)},text={_head(text)!r}"
                      for uid, text in stray[:_HOLD_NAMED_MAX])
    if len(stray) > _HOLD_NAMED_MAX:
        named += f"; and {len(stray) - _HOLD_NAMED_MAX} more"
    return f"reply_unowned:{len(stray)} reply record(s) belong to no turn; {named}"


def _visible_hold(holds: list, stray: list, note: str = "", parked=None) -> str:
    """The whole `hold_reason` field: every clause this tick has, joined — so one glance
    answers "is the Conversation showing me everything the CLI said, and if not, why not".

    ``note`` is the ADAPTER's own clause (2026-08-16, the hermes card): the two clauses above
    describe replies that exist in the bound source, and a lane may also know that the source
    itself moved out from under the cursor — a fact neither of them can express."""
    return " · ".join(c for c in (
        _hold_reason(holds), _parked_reason(list(parked or [])),
        _unowned_reason(stray), note) if c)


# --------------------------------------------------------------------- record shapes (pure)

def _is_sidechain(rec) -> bool:
    return bool(rec.get("isSidechain"))


def _message_content(rec):
    message = rec.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _read_transcript(path, limit: int = 200_000):
    """``(records, diagnostic, consumed_bytes)`` — the coordinator's OWN line reader,
    fail-closed on purpose and RAW-BYTE exact.

    `vendor_ingest.read_records` tolerates malformed lines ANYWHERE because its callers only
    census; a WRITER consuming a file with a malformed middle line would be guessing past a
    shape change, which the card forbids (audit 2026-08-14 rework #1, finding 2). The ONLY
    forgivable failure is an UNTERMINATED final line — a JSONL writer emits record+newline in
    one go, so bytes after the last newline are a write still in flight and simply not read
    yet. A newline-TERMINATED line that fails to parse is a COMPLETE record this build cannot
    read (re-audit finding 2: a final ``[]\\n`` is not a partial), and so is any non-object row
    or a bad line with valid records after it — all become the diagnostic the caller turns into
    fallback or health stop BEFORE any write. OSError reads as "no records yet" — the
    bind-timeout path owns that clock.

    READ AS BYTES, DECODED STRICTLY (codex-card audit, rework #1): the first version opened the
    file with ``errors="replace"`` and fingerprinted the DECODED text, which defeated the
    rewrite gate twice over — a complete record holding an invalid UTF-8 byte parsed silently
    as U+FFFD (no diagnostic at all), and two different byte sequences (FF vs FE at the same
    offset) produced the SAME replacement text, the same character count and the same digest.
    So: the file is read as bytes; every complete line must decode as STRICT UTF-8 before JSON
    is attempted (a line that cannot decode is ``malformed_record_line`` — a writer must not
    guess what the bytes meant); and the consumed prefix is measured and digested as RAW BYTES.

    The third return value is the CONSUMED PREFIX — the file BYTES up to and including the
    last parsed line's newline. It exists for the rewrite gate (re-audit #2 finding 2): the
    cursor digests these exact bytes, so a later change to ANY consumed byte — a tool_use's
    input as much as a visible text block — reads as a rewrite, whether or not the changed
    record ever reaches the Conversation.
    """
    try:
        with open(path, "rb") as handle:
            blob = handle.read()
    except OSError:
        return [], "", b""
    unterminated_tail = bool(blob) and not blob.endswith(b"\n")
    lines = blob.split(b"\n")
    last_row_index = max((i for i, line in enumerate(lines) if line.strip()), default=-1)
    records = []
    offset = consumed_end = 0
    for i, raw in enumerate(lines):
        line_span = len(raw) + (1 if i < len(lines) - 1 else 0)   # the split-away newline byte
        stripped = raw.strip()
        if not stripped:
            offset += line_span
            continue
        if len(records) >= limit:
            break
        parsed = None
        try:
            decoded = stripped.decode("utf-8")          # STRICT — never replacement-normalized
        except UnicodeDecodeError:
            decoded = None
        if decoded is not None:
            try:
                parsed = json.loads(decoded)
            except ValueError:
                parsed = None
        if not isinstance(parsed, dict):
            if i == last_row_index and i == len(lines) - 1 and unterminated_tail:
                break                      # the in-flight tail: unread, not wrong
            return records, f"malformed_record_line:{i + 1}", blob[:consumed_end]
        offset += line_span
        consumed_end = offset
        records.append(parsed)
    return records, "", blob[:consumed_end]


def _is_prompt(rec) -> bool:
    """A REAL operator prompt: typed ``user``, main chain, not meta, and its content is text.

    The 23x trap (`vendor_claude`'s docstring) lives here: most ``user``-typed records are tool
    results travelling in the user direction. A prompt is a bare-string body or a block list
    that carries ``text`` and no ``tool_result``.
    """
    if not isinstance(rec, dict) or rec.get("type") != "user":
        return False
    if _is_sidechain(rec) or rec.get("isMeta"):
        return False
    content = _message_content(rec)
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        kinds = {b.get("type") for b in content if isinstance(b, dict)}
        return "text" in kinds and "tool_result" not in kinds
    return False


def _prompt_text(rec) -> str:
    """The prompt's own text: a bare-string body, or the joined ``text`` blocks."""
    content = _message_content(rec)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _absorbed_human_prompt(rec) -> str:
    """The text of an operator message claude absorbed into a running turn — its
    ``queued_command`` attachment with ``humanTurn: true`` — or "". Measured over this box's last
    300 claude transcripts: every such attachment is an ``absorbed_mid_turn`` message (none was
    dequeued into a turn of its own; the only text mismatches were image payloads)."""
    if not isinstance(rec, dict) or rec.get("type") != "attachment" or _is_sidechain(rec):
        return ""
    att = rec.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command" \
            or att.get("commandMode") != "prompt" or att.get("humanTurn") is not True:
        return ""
    return _prompt_text({"message": {"content": att.get("prompt")}}).strip()


def _is_wrapper_prompt(rec) -> bool:
    """True for this system's OWN wrapper prompts (`<command-name>`, `<local-command-stdout>`,
    …) — records typed ``user`` that no operator typed. `vendor_binding._WRAPPER` is the
    measured filter; re-deriving it here would be the format-knowledge duplication this module
    family already paid for twice."""
    return bool(_WRAPPER.match(_prompt_text(rec) or ""))


def _assistant_texts(rec) -> list:
    """The visible ``text`` blocks of one assistant record — never thinking, never tool_use.

    Uses `vendor_claude._blocks` so the body-shape knowledge (bare string vs typed blocks vs
    absent) stays in the one module that measured it.
    """
    if not isinstance(rec, dict) or rec.get("type") != "assistant":
        return []
    return [text for btype, text, _paths in _blocks(rec)
            if btype == "text" and isinstance(text, str) and text.strip()]


#: The memo's answer for "walked, and belongs to no turn" — distinct from "not walked yet"
#: (absent) so an unowned chain is resolved once, not re-walked per descendant.
_UNOWNED = object()


def _owning_group(rec, by_uuid: dict, owner: dict):
    """The turn ``rec`` belongs to, following ``parentUuid`` through the WHOLE file.

    Walks up until it meets a uuid already resolved — every prompt is pre-registered, and every
    record resolved before this one is memoised — then writes the answer back for each uuid on
    the way, so the whole file costs one pass however deep the tool chains run. Returns None
    (and memoises `_UNOWNED`) when the chain leaves the file, reaches the root without a prompt,
    meets a SIDECHAIN ancestor (subagent traffic never joins a main turn), or closes a cycle.
    """
    path: list = []
    seen: set = set()
    group = None
    cur = rec
    while True:
        parent = cur.get("parentUuid") if isinstance(cur.get("parentUuid"), str) else None
        if parent is None:
            break
        resolved = owner.get(parent)
        if resolved is not None:
            group = None if resolved is _UNOWNED else resolved
            break
        if parent in seen:
            break                      # a cycle in the links: own nothing, never spin
        seen.add(parent)
        nxt = by_uuid.get(parent)
        if nxt is None or _is_sidechain(nxt):
            break
        path.append(parent)
        cur = nxt
    for uid in path:
        owner[uid] = group if group is not None else _UNOWNED
    return group


def group_turns(records) -> list:
    """The parentUuid walk: records → ordered logical turns.

    Returns ``[{prompt_uuid, seq, texts, uuids, last_index}]`` where ``texts`` are the chain's
    assistant text blocks in stream order and ``uuids`` the assistant record uuids backing them
    (the identity the card keys the write on). Sidechain records never join a group; a record
    whose chain reaches no prompt (pre-prompt boilerplate, orphaned branches) is left out rather
    than guessed in — and `unowned_replies` below makes that exclusion VISIBLE when it costs a
    reply.

    RESOLVED AGAINST THE WHOLE FILE, NOT IN ONE FORWARD PASS (2026-08-16, the claude reply-loss
    card). claude does not guarantee a record is written after the record it names as its
    parent: across the 586 consumable transcripts on this box, 19 records name a later parent
    and all 19 are ``system``/``scheduled_task_fire`` sidecars, each landing ONE LINE before
    the ``turn_duration`` record it points at (the two are flushed together, ~3 ms apart, in
    the other order). The shipped pass built its ownership map incrementally, so such a record
    found no owner in the map, never entered it, and — because claude threads ONE linked list
    through the whole session — every descendant after it was orphaned for the rest of the run:
    62 assistant ``text`` records across 4 sessions, replies the CLI generated, recorded and
    rendered that no turn could ever carry, with `/api/session_log` reporting a healthy
    provider lane. Ownership is therefore resolved through a full-file uuid index: prompts
    first (pass 1, which also fixes each turn's file ordinal — the `seq` the write refusal is
    keyed on), then every other record by the chain walk above (pass 2, still in FILE order, so
    reply text keeps stream order). A well-ordered file groups byte-identically to before; only
    an out-of-order link changes answer, from "dropped" to "its own turn"; box-wide the drop
    count goes 62 -> 0.
    """
    by_uuid: dict = {}
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("uuid"), str):
            by_uuid.setdefault(rec["uuid"], rec)
    owner: dict = {}
    groups: list = []
    # PASS 1 — the prompts. Registered before any walk so a record may reach its prompt even
    # when the prompt is written after it.
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or _is_sidechain(rec) or not _is_prompt(rec):
            continue
        uid = rec.get("uuid") if isinstance(rec.get("uuid"), str) else None
        group = {"prompt_uuid": uid or f"index:{index}", "seq": len(groups),
                 "texts": [], "uuids": [], "blocks": [], "last_index": index,
                 "text_indexes": [], "prompt_text": _prompt_text(rec),
                 "wrapper": _is_wrapper_prompt(rec)}
        groups.append(group)
        if uid:
            owner[uid] = group
    # PASS 2 — everything else inherits its prompt's turn, in FILE order.
    for index, rec in enumerate(records):
        if not isinstance(rec, dict) or _is_sidechain(rec) or _is_prompt(rec):
            continue
        uid = rec.get("uuid") if isinstance(rec.get("uuid"), str) else None
        group = _owning_group(rec, by_uuid, owner)
        if uid:
            owner[uid] = group if group is not None else _UNOWNED
        if group is None:
            continue
        group["last_index"] = index
        absorbed = _absorbed_human_prompt(rec) if group["wrapper"] else ""
        if absorbed:
            # A WRAPPER TURN THAT ABSORBED AN OPERATOR MESSAGE IS THAT MESSAGE'S TURN (2026-10-25,
            # claude 2.1.306). A background task's `<task-notification>` opens a turn by itself;
            # a message the operator sends while it runs is folded in (queued_command,
            # `humanTurn: true`), and the turn's reply answers it. As a wrapper the reply was
            # never written — HologramChat stayed silent. The first absorbed message becomes the
            # prompt, so the ordinary ledger alignment below authorizes the write.
            group["wrapper"] = False
            group["prompt_text"] = absorbed
        for text in _assistant_texts(rec):
            group["texts"].append(text)
            group["blocks"].append((uid, text))
            if uid and uid not in group["uuids"]:
                group["uuids"].append(uid)
            # `text_indexes` records the OCCURRENCE, not the identity (2026-08-16 audit, rework
            # #1 finding 1). `uuids` is the WRITE key and must stay one-per-identity; the drop
            # census needs the opposite — which rows of THIS file the Conversation carries —
            # because a uuid can repeat, and asking "is this uuid owned?" answers yes for an
            # orphan occurrence of an owned identity and hides it.
            if not group["text_indexes"] or group["text_indexes"][-1] != index:
                group["text_indexes"].append(index)
    return groups


def _sidechain_lineage(rec, by_uuid: dict, memo: dict) -> bool:
    """True when ``rec`` hangs below an ``isSidechain`` record — subagent traffic.

    `group_turns` excludes that whole lineage ON PURPOSE (this module's docstring: "Excluded
    ALWAYS: isSidechain: true records"), and it excludes the descendants too, because the walk
    stops at a sidechain ancestor rather than climbing through it. The census must therefore
    agree with it (2026-08-16 audit, rework #1 finding 2): counting a deliberately excluded
    subagent record as a missing reply is a FALSE alarm in the operator's payload, and a hold
    reason that cries wolf is worth no more than the silence it replaced. Memoised per call.
    """
    path: list = []
    seen: set = set()
    answer = False
    cur = rec
    while True:
        uid = cur.get("uuid") if isinstance(cur.get("uuid"), str) else None
        if uid is not None and uid in memo:
            answer = memo[uid]
            break
        if _is_sidechain(cur):
            answer = True
            break
        if uid is not None:
            if uid in seen:
                break                  # a cycle: not evidence of subagent traffic
            seen.add(uid)
            path.append(uid)
        parent = cur.get("parentUuid") if isinstance(cur.get("parentUuid"), str) else None
        if parent is None:
            break
        nxt = by_uuid.get(parent)
        if nxt is None:
            break
        cur = nxt
    for uid in path:
        memo[uid] = answer
    return answer


def unowned_replies(records, groups) -> list:
    """``[(uuid, text)]`` for the assistant TEXT records no turn carries — this lane's last
    silent drop, made countable. ``groups`` must be `group_turns(records)` over THIS list: the
    census is keyed on the file's own row numbers, not on uuids (see `text_indexes`).

    The grouping above is deliberately fail-closed: a record whose chain reaches no prompt is
    left out rather than guessed onto a neighbouring turn. That refusal is right; being unable
    to SAY it was the defect the reply-loss card names. Anything here is prose the CLI wrote
    down and the Conversation will never show, so the tick turns it into an operator-visible
    reason exactly as it does a held settled turn.

    What is NOT counted: subagent traffic. A record marked `isSidechain`, and any record hanging
    below one, is excluded from the Conversation by design — not dropped — so reporting it would
    be a false missing-reply alert (2026-08-16 audit, rework #1 finding 2).
    """
    owned = {i for g in groups for i in g["text_indexes"]}
    by_uuid: dict = {}
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("uuid"), str):
            by_uuid.setdefault(rec["uuid"], rec)
    memo: dict = {}
    out: list = []
    for index, rec in enumerate(records):
        if index in owned or not isinstance(rec, dict) or _is_sidechain(rec):
            continue
        texts = _assistant_texts(rec)
        if not texts or _sidechain_lineage(rec, by_uuid, memo):
            continue
        uid = rec.get("uuid") if isinstance(rec.get("uuid"), str) else None
        out.append((uid, "\n\n".join(texts)))
    return out


def _tail_ends_on_text(records) -> bool:
    """True when the file's last main-chain conversational record is an assistant TEXT record —
    the shape a finished turn ends on. A tail still mid-tool (tool_use waiting on its result,
    a tool_result just in) reads False and the settle rule keeps waiting."""
    for rec in reversed(records):
        if not isinstance(rec, dict) or _is_sidechain(rec):
            continue
        if rec.get("type") not in ("user", "assistant"):
            continue
        return bool(_assistant_texts(rec))
    return False


#: What makes a record a NODE IN THE OWNERSHIP GRAPH: what kind of thing it is, where it hangs,
#: and which side of the sidechain fence it is on. `group_turns` resolves a parent link by uuid
#: ALONE, so two records sharing a uuid must agree on all of these or every child naming that
#: uuid is attributed by a coin flip. Checked for EVERY uuid-bearing record (2026-08-16 re-audit,
#: rework #2): the `system` sidecars are links in the same single chain as the message rows —
#: `scheduled_task_fire`, the very record class behind this card's out-of-order race, is one of
#: them — and a gate that skipped them left the graph ambiguous exactly where it is most fragile.
_LINK_IDENTITY_FIELDS = ("type", "parentUuid", "isSidechain")

#: What a CONVERSATIONAL record additionally IS — the fields the Conversation itself reads. A
#: link may repeat harmlessly; a `user`/`assistant` row that repeats must also still say the same
#: thing, or the reply written under that identity depends on which occurrence was read.
_MESSAGE_IDENTITY_FIELDS = ("isMeta", "message")

#: NOT in either set, deliberately: `cwd`, `promptId`, `slug`, `timestamp` — where and when a
#: record was written, never what it is. Measured 2026-08-16 over the 586 consumable claude
#: transcripts on this box: exactly four uuids repeat, all on `user` rows, and every one of them
#: differs ONLY in `cwd` / `promptId` / `slug` (a resumed prompt re-stamped with the new
#: session's metadata). Those are legitimate and must keep working. `system.subtype` is out too:
#: it changes neither where a record hangs nor what the Conversation reads, so a re-stamp of it
#: would be the same benign class — widen the sets only with a fresh corpus census behind you.


def _identity_conflict(first, again) -> bool:
    """Are two records that share a uuid NOT the same thing?

    Compares references, never digests: the gate must cost nothing on the overwhelmingly common
    tick where no uuid repeats at all, so `format_health` remembers the first record it saw for
    each uuid and only reaches here when a second one turns up.
    """
    for key in _LINK_IDENTITY_FIELDS:
        if first.get(key) != again.get(key):
            return True
    if first.get("type") in ("user", "assistant"):
        for key in _MESSAGE_IDENTITY_FIELDS:
            if first.get(key) != again.get(key):
                return True
    return False


def format_health(records, session_uuid: str) -> str:
    """"" when the shape is the one this build knows; otherwise the diagnostic string.

    Checked EVERY tick, not once: the claude binary self-updates mid-flight and record shapes
    will drift. Never guess past a shape change — the caller stops writing on any non-empty
    return.

    UUID UNIQUENESS IS CHECKED, NOT ASSUMED (2026-08-16 audit, rework #1 finding 1; widened to
    every uuid-bearing record by rework #2). Everything downstream — the parent index the
    grouping walks, the cursor's member uuids, the rewrite gate's per-group digest — reads a
    uuid as an identity, and claude's own files show uuids DO repeat. A repeat whose identity
    agrees is harmless (both occurrences resolve the same way) and is let through, because live
    transcripts contain them. A repeat that CONFLICTS is a shape this build cannot read: the
    ownership walk would silently pick one occurrence for every child that names it, and the
    reply hanging off the other one lands under the wrong human turn with nothing anywhere
    saying so. That is exactly the "never guess past a shape change" case, so it stops the lane
    visibly, with what was written intact.

    CHECKED FOR EVERY UUID-BEARING RECORD, not only the message rows. `group_turns` indexes the
    whole file — `system`, `attachment`, `ai-title`, anything carrying a uuid — because claude
    threads ONE chain through all of them, and the sidecars are the fragile part: this card
    exists because a `system`/`scheduled_task_fire` is written out of order. A gate that read
    only `user`/`assistant` rows left precisely those links ambiguous. Records the type census
    does not know are gated too — an unknown type is still a node in the graph.
    """
    total = unknown = 0
    identities: dict = {}
    for rec in records:
        if not isinstance(rec, dict):
            unknown += 1
            continue
        total += 1
        # THE IDENTITY GATE, first and for everyone: a link is a link whatever its type, and an
        # ambiguous link poisons the ownership walk for every child below it.
        uid = rec.get("uuid")
        if isinstance(uid, str) and uid:
            first = identities.get(uid)
            if first is None:
                identities[uid] = rec
            elif _identity_conflict(first, rec):
                return f"duplicate_record_identity:{uid[:8]}"
        rtype = rec.get("type")
        if rtype not in _KNOWN_TYPES:
            unknown += 1
            continue
        if rtype in ("user", "assistant"):
            # FAIL-CLOSED, not key-presence (audit 2026-08-14 rework #1, finding 2): an EMPTY
            # sessionId is exactly as unbindable as a missing one, and a non-string uuid is not
            # an identity. parentUuid alone may be null — the first record's legitimately is —
            # but the KEY must exist.
            for key in ("uuid", "sessionId"):
                value = rec.get(key)
                if not (isinstance(value, str) and value):
                    return f"required_identifier_missing:{key}"
            if "parentUuid" not in rec:
                return "required_identifier_missing:parentUuid"
            sid = rec["sessionId"]
            if session_uuid and sid != session_uuid:
                return f"session_id_mismatch:{sid[:8]}!={session_uuid[:8]}"
    if unknown > _UNKNOWN_MIN and total and unknown / max(total, 1) > _UNKNOWN_FRACTION:
        return f"unknown_record_types:{unknown}/{total}"
    return ""


# --------------------------------------------------------------------------- durable cursor

def _state_path(pane_id: str, session_uuid: str):
    name = _FNAME_RE.sub("-", f"{pane_id}__{session_uuid}") + ".json"
    return _store._safe(_STATE_DIR, name)


def _fresh_state(pane_id: str, session_uuid: str) -> dict:
    # tail_pending starts True: until the first tick has compared the file against the cursor,
    # the screen is assumed to be AHEAD of the store (it always is mid-turn), and the
    # divergence control stays quiet rather than crying wolf on an in-flight reply.
    # prefix_kind marks the unit the prefix seal is measured in — "bytes" since the codex-card
    # rework (before it the seal counted REPLACEMENT-DECODED CHARACTERS, the defect rework #1
    # removed). A cursor without the marker loads as "chars" and its seal is VALIDATED in that
    # unit against the current file before it is converted — never dropped (rework #2).
    # seals is the DB lanes' cursor (opencode, hermes): per-consumed-message (id, content digest),
    # empty for the five file lanes — the byte-prefix gate and the seal gate never share a pane.
    return {"pane_id": pane_id, "session_uuid": session_uuid,
            "written": {}, "last_size": -1, "quiet_ticks": 0, "tail_pending": True,
            "prefix_len": 0, "prefix_sha": "", "prefix_kind": "bytes", "seals": {},
            # Per-prompt refusal state.  Parked entries are terminal publication tombstones:
            # they are never represented as zero-length `written` turns and never reconsidered
            # against future ledger text.
            "holds": {},
            # prompt_uuid -> True for every prompt whose user turn THIS coordinator wrote on an
            # orchestrator-driven pane (see `_orchestrator_user_turn`). Empty for every pane
            # whose prompts are ledger-owned — i.e. all of them before 2026-10-02.
            "orchestrator_prompts": {}}


def _memo_loaded(path, state: dict) -> dict:
    """Seed the no-op-save memo from what the cursor on disk MEANS (the salvaged state) and hand
    the state back — every `_load_state` exit goes through here, so the memo always tracks this
    process's own view of the file."""
    _STATE_MEMO[str(path)] = _state_text(state)
    return state


def _load_state(pane_id: str, session_uuid: str) -> dict:
    """The cursor, salvaged field-by-field (the ledger consumer's rule: a bad field degrades to
    its zero, the fields beside it survive). A session mismatch reads as fresh — a recycled
    pane id never inherits a cursor."""
    fresh = _fresh_state(pane_id, session_uuid)
    path = _state_path(pane_id, session_uuid)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _memo_loaded(path, fresh)
    if not isinstance(raw, dict) or raw.get("session_uuid") != session_uuid:
        return _memo_loaded(path, fresh)
    written = raw.get("written")
    if isinstance(written, dict):
        fresh["written"] = {str(k): dict(v) for k, v in written.items() if isinstance(v, dict)}
    try:
        fresh["last_size"] = int(raw.get("last_size"))
    except (TypeError, ValueError):
        pass
    try:
        fresh["quiet_ticks"] = max(0, int(raw.get("quiet_ticks")))
    except (TypeError, ValueError):
        pass
    fresh["tail_pending"] = bool(raw.get("tail_pending", True))
    try:
        fresh["prefix_len"] = max(0, int(raw.get("prefix_len")))
    except (TypeError, ValueError):
        pass
    if isinstance(raw.get("prefix_sha"), str):
        fresh["prefix_sha"] = raw["prefix_sha"]
    kind = raw.get("prefix_kind")
    if not (isinstance(kind, str) and kind):
        # A pre-rework cursor: its seal counts characters, not bytes. It is kept AS IS and
        # validated against the current file in `_tick_pane` before any byte conversion.
        kind = "chars"
    fresh["prefix_kind"] = kind
    seals = raw.get("seals")
    if isinstance(seals, dict):
        fresh["seals"] = {str(k): str(v) for k, v in seals.items()
                          if isinstance(k, str) and isinstance(v, str)}
    orch = raw.get("orchestrator_prompts")
    if isinstance(orch, dict):
        fresh["orchestrator_prompts"] = {str(k): True for k, v in orch.items() if v}
    holds = raw.get("holds")
    if isinstance(holds, dict):
        for prompt_uuid, value in holds.items():
            if not isinstance(prompt_uuid, str) or not isinstance(value, dict):
                continue
            reason = str(value.get("reason") or "")
            status = str(value.get("state") or "pending")
            if not reason or status not in ("pending", "parked"):
                continue
            entry = dict(value, reason=reason, state=status)
            try:
                entry["unchanged_ticks"] = max(0, int(value.get("unchanged_ticks") or 0))
            except (TypeError, ValueError):
                entry["unchanged_ticks"] = 0
            try:
                entry["observed_ticks"] = max(0, int(value.get("observed_ticks") or 0))
            except (TypeError, ValueError):
                entry["observed_ticks"] = 0
            entry["uuids"] = [str(v) for v in (value.get("uuids") or []) if str(v)]
            fresh["holds"][prompt_uuid] = entry
    return _memo_loaded(path, fresh)


def _save_state(state: dict) -> None:
    """Persist the cursor — UNLESS this process already holds its exact bytes. An unchanged
    cursor rewritten through the atomic door costs two fsyncs (file + parent dir) and changes
    nothing on disk; measured on the live pane 2026-08-14 that write was 90% of every quiet
    tick. The memo is seeded by `_load_state` from the bytes on disk and cleared by `_fail`,
    so a skip can only ever decline to rewrite bytes this process itself just read or wrote."""
    path = _state_path(state["pane_id"], state["session_uuid"])
    text = _state_text(state)
    if _STATE_MEMO.get(str(path)) == text:
        return
    _store._atomic_write_json(path, state)
    _STATE_MEMO[str(path)] = text


# ----------------------------------------------------------------------------------- ticks

def _age_seconds(minted_at: str, now=None) -> float:
    try:
        minted = datetime.fromisoformat(str(minted_at))
    except (TypeError, ValueError):
        return float("inf")
    current = now or timekeeper.now_local()
    if minted.tzinfo is None:
        minted = minted.replace(tzinfo=current.tzinfo or timezone.utc)
    try:
        return (current - minted).total_seconds()
    except TypeError:
        return float("inf")


def _iso_from_epoch(value) -> str:
    """An input-ledger epoch as a durable ISO timestamp, or ``""`` when unmeasurable."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone().isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _spawn_fail_window(record: dict, *, now=None) -> dict:
    """The legacy fail direction for a clock whose ledger cannot prove its own beginning."""
    return {"opened": True, "age_s": _age_seconds(record.get("minted_at"), now),
            "anchor": "spawn_fail_closed", "complete": False, "record": record}


def _open_binding_window(pane_id: str, record: dict, *, started_at: str,
                         anchor: str, input_seq=None, now=None) -> dict:
    updated = registry.mark_binding_started(
        pane_id, started_at=started_at, anchor=anchor, input_seq=input_seq)
    current = updated if isinstance(updated, dict) else record
    return {"opened": True, "age_s": _age_seconds(current.get("bind_started_at"), now),
            "anchor": current.get("bind_anchor") or anchor, "complete": True,
            "record": current}


def binding_window(record: dict, pane_id: str, adapter: _Adapter, *, now=None) -> dict:
    """Return and durably open the evidence clock for one pending provider pane.

    New panes use the accepted-traffic contract. A sendbox ledger row alone only proves that
    Enter crossed the PTY, so the API opens ``accepted_submit`` after its existing verifier says
    ``submitted:true``; a failed or still-unclassified sendbox row cannot burn the window.
    Direct-terminal traffic has no synchronous verifier, so its first complete committed event is
    the conservative anchor. Provider birth is recorded by the caller that actually observes it.

    Pre-upgrade rows carry no ``binding_clock_version``. They migrate from the first complete,
    timestamped ledger send regardless of door. Empty complete ledgers wait indefinitely; an
    unreadable/incomplete/unstamped ledger retains the old spawn-age fail direction so a damaged
    retention surface cannot extend the timeout forever. No quiet path writes per tick.
    """
    del adapter  # reserved adapter seam; every governed lane is lazy under this card's evidence
    if record.get("bind_started_at"):
        return {"opened": True,
                "age_s": _age_seconds(record.get("bind_started_at"), now),
                "anchor": record.get("bind_anchor") or "",
                "complete": True, "record": record}

    if record.get("binding_clock_version") == 1:
        # Current rows need the source + seq that LedgerKey intentionally does not expose. Read
        # ptyd's same committed ledger directly; this is read-only and preserves its gap contract.
        raw = _binding_clock.input_log(str(pane_id))
        if not isinstance(raw, dict):
            return _spawn_fail_window(record, now=now)
        events = raw.get("events")
        gap, first_seq = raw.get("gap"), raw.get("first_seq")
        if (not isinstance(events, list) or not isinstance(gap, int)
                or not isinstance(first_seq, int) or gap > 0 or first_seq > 1):
            return _spawn_fail_window(record, now=now)
        for event in events:
            if not isinstance(event, dict) or event.get("source") != "direct_terminal":
                continue
            started_at = _iso_from_epoch(event.get("at"))
            seq = event.get("seq")
            if not started_at or not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
                return _spawn_fail_window(record, now=now)
            return _open_binding_window(
                pane_id, record, started_at=started_at,
                anchor="direct_terminal_ledger", input_seq=seq, now=now)
        # A malformed timestamp/source cannot become an indefinite extension. Well-shaped
        # sendbox rows deliberately wait for the API's accepted verdict; failed submit attempts
        # remain visible user attempts but authorize neither a reply nor this clock.
        if any(not isinstance(e, dict) or not _iso_from_epoch(e.get("at"))
               or not isinstance(e.get("source"), str) for e in events):
            return _spawn_fail_window(record, now=now)
        return {"opened": False, "age_s": 0.0, "anchor": "", "complete": True,
                "record": record}

    # Migration for pre-upgrade pending rows: LedgerKey already owns complete-vs-retained and
    # first-event timestamp semantics. It lacks door/seq because old rows had no accepted-verdict
    # side of the contract; anchor conservatively and preserve the timestamp, never invent one.
    try:
        from . import vendor_ingest
        key = vendor_ingest.ledger_sends(str(pane_id))
    except Exception:  # noqa: BLE001
        key = None
    if key is None or not getattr(key, "complete", True):
        return _spawn_fail_window(record, now=now)
    if not getattr(key, "sends", ()):
        return {"opened": False, "age_s": 0.0, "anchor": "", "complete": True,
                "record": record}
    started_at = _iso_from_epoch(getattr(key, "first_at", None))
    if not started_at:
        return _spawn_fail_window(record, now=now)
    return _open_binding_window(pane_id, record, started_at=started_at,
                                anchor="direct_terminal_ledger", now=now)


def _record_when(records, group):
    """The turn's own moment: the newest timestamp inside the group, localised — so a reply
    written 12s after it finished is stamped when it was SAID, not when we noticed."""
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
        stamp = datetime.fromisoformat(newest.replace("Z", "+00:00"))
        return stamp.astimezone()
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- the adapter seam

_CLAUDE_ADAPTER = _Adapter(
    cli="claude",
    provenance=PROVIDER,
    group_turns=group_turns,
    format_health=format_health,
    tail_ends_on_text=_tail_ends_on_text,
    record_when=_record_when,
    unowned_replies=unowned_replies,
    # claude appends a text record only when that block is COMPLETE and never rewrites it, so
    # the open turn's text can be shown as it lands. Without this a crew/train pane — one long
    # turn per role — showed only its briefing until the role finished (live 2026-10-02, run
    # 2026-10-02_0008: six finished messages in the file, three lines served).
    tail_streams=True,
)

#: The dispatch table the tick consults. claude's adapter is THIS module's own shipped functions
#: (its tests pin them here); codex's, kimi's, qwen's, grok's, opencode's, hermes' and
#: antigravity's live with
#: the discovery machinery in
#: `provider_adapters`.
#: An unknown cli reads as claude only defensively — the registry never plans one, so this is
#: unreachable through the app.
_ADAPTERS = {"claude": _CLAUDE_ADAPTER, "codex": _CODEX_ADAPTER, "kimi": _KIMI_ADAPTER,
             "qwen": _QWEN_ADAPTER, "grok": _GROK_ADAPTER, "opencode": _OPENCODE_ADAPTER,
             "hermes": _HERMES_ADAPTER, "antigravity": _ANTIGRAVITY_ADAPTER}


def _adapter_for(cli) -> _Adapter:
    return _ADAPTERS.get(str(cli or "").strip().lower(), _CLAUDE_ADAPTER)


def _fail(pane_id: str, pane_record: dict, reason: str) -> None:
    """One evidence, two outcomes, per the card: before the first written reply this is a
    BINDING failure (permanent screen fallback); after it, a health stop (writes cease, the
    written turns stay, the payload says why)."""
    # A failed pane's next save must ALWAYS hit disk — drop the no-op-save memo.
    _STATE_MEMO.pop(str(_state_path(pane_id, pane_record.get("session_uuid") or "")), None)
    if pane_record.get("first_reply_written"):
        registry.mark_health_stop(pane_id, reason)
    else:
        registry.mark_fallback(pane_id, reason)


def _fold(text: str) -> str:
    return " ".join(str(text or "").split())


#: Markdown decoration the CLI RENDERS rather than prints: the provider text carries the
#: backticks/asterisks, the screen parser's output does not (live 2026-08-14: the hi reply's
#: `worktree` in backticks read as divergence). Stripped from BOTH sides at compare time only —
#: the stored fold stays verbatim.
_MD_DECOR = re.compile(r"[`*_~]")


def _match_fold(text: str) -> str:
    return _MD_DECOR.sub("", _fold(text))


def provider_pane_ids() -> list:
    """Pane ids whose Conversation is provider-owned RIGHT NOW — the sweep's demotion gate.

    Health-stopped panes are still in this list (their lane is frozen, not handed back to the
    screen); fallen-back panes are not (screen is their full writer again, permanently)."""
    return list(registry.provider_panes().keys())


def tick(panes=None, *, now=None, ledger_swept: bool = False) -> dict:
    """One coordinator pass over every provider-bound pane. Called from the archive sweep's
    tick (same thread, before the screen writers), and safe to call from anywhere — every
    failure is contained to its pane. Returns a small per-pane report for tests/operators."""
    report = {}
    rows = {str(p.get("pane_id") or ""): p for p in (panes or []) if isinstance(p, dict)}
    for pane_id, record in registry.provider_panes().items():
        if record.get("health", {}).get("stopped"):
            report[pane_id] = {"skipped": "health_stopped"}
            continue
        # Missing rows belong to the two-sweep GC lifecycle.  Treating `row=None` as a stored
        # pane and reading its provider source here is the closed-pane resurrection defect.
        if pane_id not in rows:
            report[pane_id] = {"skipped": "missing_live_pane"}
            continue
        with _pane_lock(pane_id):
            # The snapshot above was taken outside this pane's lock: a close or crash may have
            # retired (or health-stopped) the pane since. Re-read it here, where retirement
            # cannot move, exactly as ``tick_pane`` does.
            record = registry.lookup(pane_id)
            if not isinstance(record, dict) or record.get("effective_source") != "provider" \
                    or record.get("retired_at"):
                report[pane_id] = {"skipped": "not_active_provider"}
                continue
            if record.get("health", {}).get("stopped"):
                report[pane_id] = {"skipped": "health_stopped"}
                continue
            try:
                report[pane_id] = _tick_pane(
                    pane_id, record, rows[pane_id], now=now, ledger_swept=ledger_swept)
            except Exception:  # noqa: BLE001 — one pane's defect must not stall the lane
                log.exception("provider tick failed for pane %s", pane_id)
                report[pane_id] = {"error": "tick_failed"}
    return report


def tick_pane(row: dict, *, now=None, ledger_swept: bool = False, final: bool = False) -> dict:
    """One explicit pane pass for the close/GC lifecycle (never schedules sibling panes)."""
    pane_id = str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()
    with _pane_lock(pane_id):
        record = registry.lookup(pane_id)
        if not pane_id or not isinstance(record, dict) \
                or record.get("effective_source") != "provider" or record.get("retired_at"):
            return {"skipped": "not_active_provider"}
        if record.get("health", {}).get("stopped"):
            return {"skipped": "health_stopped"}
        return _tick_pane(pane_id, record, row, now=now, ledger_swept=ledger_swept,
                          final=final)


def _pane_for(pane_id: str, row):
    if isinstance(row, dict) and row.get("pane_id"):
        return row
    try:
        return _store.resolve_pane(pane_id)
    except Exception:  # noqa: BLE001
        return {"pane_id": pane_id}


#: The registry value `spawn_crew_agent` stamps on a crew/train pane's record. Such a pane is
#: PROMPTED BY THE ORCHESTRATOR — conveyor briefings, "your turn" nudges, crew role briefs — and
#: those sends deliberately name no human source, so ptyd's input ledger records nothing for
#: them (input_ledger.py rule 2). Under the ledger-alignment rule that left every reply
#: unowned: live 2026-10-02, train run 2026-10-02_0002, the coder's whole session parked as
#: `no_ledger_user_turn` after four ticks, the store empty, and the view back on the screen
#: parse. For these panes the provider transcript's OWN prompt record is the authority.
ORCHESTRATOR = "orchestrator"

#: A prompt longer than this, or carrying replacement characters (a pasted binary — measured:
#: a PNG pasted into a train pane), is not written as a user turn; its reply is still published.
_ORCH_PROMPT_CAP = 20_000


def _orchestrator_user_turn(pane, state: dict, group: dict, records, adapter=None) -> bool:
    """Make the prompt of an orchestrator-driven turn DURABLE; True when the reply may follow.

    The "no assistant-only Conversations" rule is kept, not waived: the reply still lands only
    after its own user turn is in the store — the turn is simply written from the provider's
    prompt record instead of from a ledger event that, for these panes, never exists. Written
    once per prompt uuid (remembered in the cursor, saved before returning so a crash cannot
    replay it into a second turn), stamped with the prompt record's own timestamp, and filed
    under the `direct_terminal` door: it arrived through the pane, with no cooperation from a
    composer. A ledger-owned prompt never reaches here — the ordered ledger match runs first,
    so a human typing into a train pane keeps the ledger's turn and gets no duplicate.
    """
    done = state.setdefault("orchestrator_prompts", {})
    prompt_uuid = str(group.get("prompt_uuid") or "")
    if done.get(prompt_uuid):
        return True
    text = str(group.get("prompt_text") or "").strip()
    if not text:
        return False
    if len(text) > _ORCH_PROMPT_CAP or "\ufffd" in text:
        done[prompt_uuid] = True          # unstorable prompt: publish the reply without it
        _save_state(state)
        return True
    when = None
    for rec in records:
        if isinstance(rec, dict) and rec.get("uuid") == prompt_uuid \
                and isinstance(rec.get("timestamp"), str):
            try:
                when = datetime.fromisoformat(
                    rec["timestamp"].replace("Z", "+00:00")).astimezone()
            except (TypeError, ValueError):
                when = None
            break
    if when is None and adapter is not None:
        # Only claude- and qwen-shaped records carry a prompt timestamp findable by uuid. For
        # the other lanes the turn would be stamped at tick time — AFTER its own reply's
        # record time (live 2026-10-02, codex: user 17:13:18, reply 17:13:16). Stamp it just
        # ahead of the first thing the reply recorded instead; order is what the view reads.
        try:
            replied = adapter.record_when(records, dict(group, uuids=list(group["uuids"][:1])))
        except Exception:  # noqa: BLE001 — a stamp is cosmetic; never block the turn on it
            replied = None
        if replied is not None:
            when = replied - timedelta(seconds=1)
    try:
        result = _store.append_user_message(pane, text, now=when, source="direct_terminal")
    except Exception:  # noqa: BLE001 — a store defect holds the reply, it never stalls the lane
        log.exception("orchestrator user turn failed for pane %s", state.get("pane_id"))
        return False
    if not (result.get("ok") and result.get("appended")):
        return False
    done[prompt_uuid] = True
    _save_state(state)
    return True


def _ledger_user_turns(pane) -> list:
    """The chat's ledger-owned user turn identities, in order — the alignment surface.

    Filtered on COMMITTED LEDGER IDENTITY (re-audit #2 finding 1): a section counts only when
    its heading carries BOTH an ingress door marker and a sequence number — ``input_seq`` is
    ptyd's committed delivery id, and `append_user_message`'s own contract says its absence
    means "no ledger behind it". A source-only section (an older chat, a degraded write) is
    not a ledger turn and authorizes nothing. Read-only (`lookup_chat_id` never mints;
    `_chain_turns` walks the durable .md including rolled segments). Empty on any failure:
    the fail direction is HOLD the reply, never write an assistant-only conversation."""
    try:
        chat_id = _store.lookup_chat_id(pane)
        if not chat_id:
            return []
        carried, own = _store._chain_turns(chat_id)
        session_started_at = _store._frontmatter_head(chat_id).get("session_started_at")
        return [{"text": t.get("text") or "", "source": t.get("source") or "",
                 "input_seq": t.get("input_seq"),
                 "session_started_at": session_started_at}
                for t in carried + own if t.get("role") == "user" and t.get("source")
                and t.get("input_seq") is not None]
    except Exception:  # noqa: BLE001
        return []


def _complete_ledger_snapshot(pane, user_turns: list, *, ledger_swept: bool) -> dict:
    """Prove that the consumer has durably covered one complete ptyd ledger snapshot.

    Parking must never be based on wall time or on an empty/unreadable response.  The proof joins
    the from-zero ptyd envelope (no retention gap, first seq at 0/1), the concrete session
    instance, and the consumer's durable cursor.  ``ledger_swept`` is supplied only by a caller
    that ran the consumer immediately before this coordinator pass.
    """
    try:
        from . import ledger_consumer
        return ledger_consumer.provider_hold_snapshot(
            pane, user_turns, consumer_ran=ledger_swept)
    except Exception:  # noqa: BLE001 — an unprovable snapshot keeps the hold pending
        return {"complete": False, "seq": -1, "digest": ""}


def _hold_signature(group: dict, reason: str, ledger: dict) -> str:
    material = {
        "reason": reason,
        "prompt_uuid": str(group.get("prompt_uuid") or ""),
        "uuids": [str(v) for v in (group.get("uuids") or [])],
        "prompt_sha": _sha(_fold(group.get("prompt_text") or "")),
        "text_sha": _group_text_sha(group.get("blocks") or [], group.get("uuids") or []),
        "ledger_seq": ledger.get("seq"),
        "ledger_digest": ledger.get("digest") or "",
    }
    return hashlib.sha1(json.dumps(
        material, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8", "replace")).hexdigest()


def _hold_detail_from_entry(entry: dict, group=None) -> str:
    seq = (group or {}).get("seq", entry.get("seq"))
    prompt = ((group or {}).get("prompt_text")
              if isinstance(group, dict) else entry.get("prompt_head"))
    return f"turn={seq},reason={entry.get('reason')},prompt={_head(prompt or '')!r}"


def _observe_hold(pane_id: str, state: dict, group: dict, reason: str, ledger: dict, *,
                  final: bool = False, ended: bool = False, now=None) -> dict:
    """Advance one settled refusal and return its durable pending/parked entry."""
    prompt_uuid = str(group.get("prompt_uuid") or "")
    current = state["holds"].get(prompt_uuid)
    signature = _hold_signature(group, reason, ledger)
    same = (isinstance(current, dict) and current.get("state") == "pending"
            and current.get("signature") == signature and current.get("reason") == reason)
    observed = int(current.get("observed_ticks") or 0) + 1 if same else 1
    complete_permanent = reason in _PERMANENT_HOLD_REASONS and bool(ledger.get("complete"))
    unchanged = (int(current.get("unchanged_ticks") or 0) + 1
                 if same and complete_permanent else (1 if complete_permanent else 0))
    stamp = (now or timekeeper.now_local()).isoformat()
    entry = {
        "reason": reason,
        "state": "pending",
        "first_seen_at": (current.get("first_seen_at") if same else stamp),
        "unchanged_ticks": unchanged,
        "observed_ticks": observed,
        "ledger_seq": ledger.get("seq", -1),
        "ledger_digest": ledger.get("digest") or "",
        "signature": signature,
        "seq": group.get("seq"),
        "prompt_head": _head(group.get("prompt_text") or ""),
        "prompt_sha": _sha(_fold(group.get("prompt_text") or "")),
        "text_sha": _group_text_sha(group.get("blocks") or [], group.get("uuids") or []),
        "uuids": [str(v) for v in (group.get("uuids") or [])],
    }
    should_park = bool(final or (ended and complete_permanent)
                       or (complete_permanent and unchanged >= _HOLD_PARK_TICKS))
    if should_park:
        entry["state"] = "parked"
        entry["parked_at"] = stamp
        log.info("provider pane %s: settled reply PARKED (turn=%s, reason=%s)",
                 pane_id, group.get("seq"), reason)
    elif not same or observed % _HOLD_LOG_EVERY == 0:
        log.info("provider pane %s: settled reply HOLD pending "
                 "(turn=%s, reason=%s, unchanged_complete_ticks=%d, observations=%d)",
                 pane_id, group.get("seq"), reason, unchanged, observed)
    state["holds"][prompt_uuid] = entry
    return entry


def _prompt_matches_ledger(prompt_text: str, ledger_text: str) -> bool:
    """Does the provider ``user`` record correspond to this ledger turn?

    WHITESPACE-fold only, characters preserved (re-audit #2 finding 1): both sides are
    durable INPUT bytes — what ptyd committed and what claude recorded receiving — so the
    screen-render tolerance (`_match_fold`'s markdown stripping) has no business here:
    ``alpha_beta_gamma`` and ``alphabetagamma`` are different submissions and must not
    compare equal.

    The containment fallback is DIRECTIONAL (re-audit #3): a delivery envelope can only ADD
    bytes on the provider side — the committed ledger text arriving wrapped inside a longer
    provider record. The other direction — a provider prompt that is a SUBSTRING of the
    committed submission — is a truncated or different prompt and authorizes nothing; and a
    short fragment must not authorize an unrelated turn either way."""
    provider, ledger = _fold(prompt_text), _fold(ledger_text)
    if not provider or not ledger:
        return False
    if provider == ledger:
        return True
    return len(ledger) >= 16 and len(provider) > len(ledger) and ledger in provider


def _group_text_sha(blocks, uuids) -> str:
    """The content fingerprint of the reply the given record uuids back — what the rewrite
    detector compares across ticks. Order comes from the file; membership from the cursor."""
    members = set(uuids or [])
    text = "\n\n".join(t for u, t in blocks if u in members).strip()
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def _sha(text: str) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8", "replace")).hexdigest()


def _sha_bytes(raw) -> str:
    """The consumed-prefix digest is over RAW FILE BYTES (rework #1): a digest of decoded text
    is blind to the bytes it came from — invalid UTF-8 replacement-normalizes distinct byte
    sequences into one text, and character counts are not byte offsets."""
    return hashlib.sha1(bytes(raw or b"")).hexdigest()


def _publish_recorded_turn(pane_id: str, adapter: _Adapter, group: dict,
                           matched_turn: dict | None, *, provider_when, now=None) -> None:
    """Publish a status-agnostic fact after the adapter names a complete provider reply.

    The coordinator does not import or name the status system.  It contributes the identity it
    alone can prove: provider turn ordinal/records joined to the exact committed ledger sequence.
    This publication does not move the Conversation cursor or alter its quiet/stall write gates;
    it reports the provider record itself, which is already durable and is the positive signal
    the screen side lacks.  Publication is repairable — later write/cursor replays call it again.
    """
    if not isinstance(matched_turn, dict):
        return
    try:
        observed = now or timekeeper.now_local()
        published_at = (observed.isoformat()
                        if hasattr(observed, "isoformat") else str(observed or ""))
        recorded_at = (provider_when.isoformat()
                       if hasattr(provider_when, "isoformat") else str(provider_when or ""))
        # Grok's chat_history rows deliberately carry no timestamps (the adapter's measured
        # contract), so there is no provider-authored instant to publish.  Use the coordinator's
        # first observation of the complete durable row in that lane.  Identity still comes from
        # the exact record indexes + ledger sequence; live probes time the file independently.
        if not recorded_at:
            recorded_at = published_at
        registry.mark_provider_turn_recorded(
            pane_id,
            input_seq=matched_turn.get("input_seq"),
            input_source=matched_turn.get("source") or "",
            provider=adapter.provenance,
            turn_seq=group.get("seq"),
            record_uuids=group.get("uuids") or (),
            provider_recorded_at=recorded_at,
            published_at=published_at,
        )
    except Exception as exc:  # a status fact must never stall provider Conversation writes
        log.warning("provider pane %s recorded-turn publication skipped (%s)", pane_id, exc)


#: Pane ids whose fd-held binding was already re-verified by THIS coordinator process (codex,
#: kimi, qwen, grok — the restart re-attach check). Once per process per pane: a re-verification
#: is evidence
#: about "did the pane's live session move while we were away", not a per-tick poll, and a live
#: CLI holding zero transcript fds is a real state that must not be re-judged every 8 seconds.
_FD_REVERIFIED: set = set()


def _bind_pane(pane_id: str, record: dict, row, adapter: _Adapter, *, now=None) -> dict:
    """The post-spawn discovery branch (codex, kimi, qwen, grok, opencode, hermes): resolve a
    pending binding, durably or visibly.

    Every outcome goes through the registry: a verdict is persisted by `mark_bound` (the lane
    starts reading next tick), a refusal by `_fail` (permanent screen fallback before the first
    reply, with the reason in the payload), and "wait" costs nothing but a report line. The
    adapter owns the discovery MECHANICS (fd enumeration, the ledger binder); this function owns
    the DOORS. Any defect inside discovery is contained to a wait — never a crash of the lane,
    never a guessed binding.
    """
    with _BIND_LOCK:     # binds never interleave across panes (see _PANE_LOCKS)
        return _bind_pane_locked(pane_id, record, row, adapter, now=now)


def _bind_pane_locked(pane_id: str, record: dict, row, adapter: _Adapter, *, now=None) -> dict:
    pane = _pane_for(pane_id, row)
    window = binding_window(record, pane_id, adapter, now=now)
    record = window["record"]
    age = window["age_s"]
    discover_record = dict(record, _binding_window_opened=bool(window["opened"]))
    try:
        outcome = adapter.discover(pane, discover_record, age_s=age,
                                   timeout_s=BIND_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — one pane's discovery defect must not stall the lane
        log.exception("%s binding discovery failed for pane %s", record.get("cli"), pane_id)
        return {"waiting": "discovery_error"}
    if not isinstance(outcome, dict):
        return {"waiting": "discovery_no_outcome"}
    bind = outcome.get("bind")
    if isinstance(bind, dict) and bind.get("transcript_path") and bind.get("session_uuid"):
        observed = now or timekeeper.now_local()
        registry.mark_binding_started(
            pane_id, started_at=observed.isoformat(), anchor="provider_birth")
        registry.mark_bound(pane_id, transcript_path=bind["transcript_path"],
                            session_uuid=bind["session_uuid"], via=str(bind.get("via") or ""))
        return {"bound": str(bind.get("via") or "discovery")}
    reason = outcome.get("fallback")
    if reason:
        _fail(pane_id, record, str(reason))
        return {"failed": str(reason)}
    pending = outcome.get("pending")
    if not window["opened"]:
        pending = pending or "binding_pending:binding_awaiting_first_accepted_turn"
    elif not pending and outcome.get("wait"):
        pending = "binding_pending:" + str(outcome["wait"])
    if pending:
        # THE VISIBLE-PENDING MANDATE (kimi mis-bind card, 2026-08-15): an unbound pane's
        # payload must say WHY it is unbound — tonight's operator stared at a blank panel with
        # empty diagnostics while the refusal itself was right. Only adapters that return a
        # ``pending`` reason pay this write (kimi today); the registry door skips the write
        # when the reason is unchanged, so a steady wait costs nothing per tick.
        registry.mark_binding_pending(pane_id, str(pending))
    return {"waiting": str(outcome.get("wait") or "binding")}


def _tick_pane(pane_id: str, record: dict, row, *, now=None,
               ledger_swept: bool = False, final: bool = False) -> dict:
    adapter = _adapter_for(record.get("cli"))
    path = _untilde(record.get("transcript_path") or "")
    if not path:
        if final:
            return {"waiting": "unbound_at_retirement"}
        if adapter.discover is not None:
            # codex/kimi/qwen/grok/opencode/hermes/antigravity: the binding is POST-SPAWN
            # discovery. grok HAS a
            # mint flag (`-s/--session-id`, 0.2.103) and the gated card still prescribes
            # discovery; opencode's store is one SQLite DB for every session, so its fd
            # discovery names the STORE and the ledger binder names the session; hermes' store
            # is the same shape, but its session rows carry the launch cwd and a first-turn
            # `started_at`, so the cwd+window narrowing names the session without prompts;
            # antigravity's fd evidence names the CONVERSATION directly — the pane's agy holds
            # `presence/<conversationId>.lock` from the first turn until exit (this card's
            # probe order's (a), measured live: transcript_full itself is never held).
            # Resolve it here, once per tick, until a verdict lands — every outcome is
            # durable or visible.
            return _bind_pane(pane_id, record, row, adapter, now=now)
        _fail(pane_id, record, "no_transcript_path")
        return {"failed": "no_transcript_path"}
    if not final and adapter.open_transcripts is not None and pane_id not in _FD_REVERIFIED:
        # RESTART RE-ATTACH RE-VERIFICATION (codex, kimi, qwen, grok): once per coordinator
        # process, prove
        # the recorded session is still one the pane's process tree ADVERTISES (a held rollout
        # filename or thread-writer lock names it; a transiently-held kimi session dir names
        # it; a transiently-held qwen chat JSONL names it; a held grok session dir names it).
        # Only positive evidence condemns: a
        # non-empty advertised set that excludes the recorded session id means the pane's live
        # session moved (or this pane id was recycled under us). An empty set or an unreadable
        # /proc says nothing — a live codex (or kimi: it holds per-session fds only mid-write)
        # can legitimately hold no evidence (seen on this box), so absence of evidence is
        # never a verdict.
        _FD_REVERIFIED.add(pane_id)
        pane_row = _pane_for(pane_id, row)
        try:
            advertised = adapter.open_transcripts(pane_row)
        except Exception:  # noqa: BLE001
            advertised = None
        if advertised and (record.get("session_uuid") or "") not in advertised:
            _fail(pane_id, record, "bound_transcript_not_held_by_pane")
            return {"failed": "bound_transcript_not_held_by_pane"}
    if not os.path.exists(path):
        if final:
            return {"waiting": "transcript_absent_at_retirement"}
        window = binding_window(record, pane_id, adapter, now=now)
        record = window["record"]
        if not window["opened"]:
            registry.mark_binding_pending(
                pane_id, "binding_pending:transcript_awaiting_first_accepted_turn")
            return {"waiting": "transcript_awaiting_first_accepted_turn"}
        if not record.get("first_reply_written") and window["age_s"] > BIND_TIMEOUT_S:
            _fail(pane_id, record, "transcript_never_appeared")
            return {"failed": "transcript_never_appeared"}
        registry.mark_binding_pending(pane_id, "binding_pending:transcript_not_yet_on_disk")
        return {"waiting": "transcript_not_yet_on_disk"}

    if record.get("cli") == "claude":
        # Claude's exact minted path is itself provider-birth evidence. Its late appearance
        # after a long idle is normal under Option B, not promotion from screen: the pane never
        # left provider mode. Preserve an earlier accepted/direct anchor when one already won.
        observed = now or timekeeper.now_local()
        updated = registry.mark_binding_started(
            pane_id, started_at=observed.isoformat(), anchor="provider_birth")
        if isinstance(updated, dict):
            record = updated

    state = _load_state(pane_id, record.get("session_uuid") or "")
    if adapter.read_transcript is not None:
        # A DB-SHAPED SOURCE (opencode): queried, not tailed. The adapter owns the read and the
        # quiet marker; the shrink gate below does not apply (WAL checkpoints make file size
        # non-monotonic) — the adapter's seal gate owns rewrite detection for this source.
        records, read_diag, marker = adapter.read_transcript(
            path, record.get("session_uuid") or "")
        consumed = None
    else:
        try:
            marker = os.path.getsize(path)
        except OSError:
            return {"waiting": "transcript_unreadable_stat"}
        if state["last_size"] >= 0 and marker < state["last_size"]:
            _fail(pane_id, record,
                  f"transcript_shrank_under_cursor:{marker}<{state['last_size']}")
            return {"failed": "transcript_shrank_under_cursor"}
        records, read_diag, consumed = _read_transcript(path)
    if read_diag:
        # A malformed NON-TAIL line (JSONL) or an unparseable ROW (DB): the source is not the
        # shape this build knows how to read, and a writer must not guess past it (fallback
        # before the first reply, health stop after — same evidence, same door as every other
        # shape failure).
        _fail(pane_id, record, read_diag)
        return {"failed": read_diag}
    if not records:
        window = binding_window(record, pane_id, adapter, now=now)
        record = window["record"]
        if not window["opened"]:
            registry.mark_binding_pending(
                pane_id, "binding_pending:transcript_awaiting_first_accepted_turn")
            return {"waiting": "transcript_awaiting_first_accepted_turn"}
        if not record.get("first_reply_written") and window["age_s"] > BIND_TIMEOUT_S:
            _fail(pane_id, record, "transcript_has_no_readable_records")
            return {"failed": "transcript_has_no_readable_records"}
        registry.mark_binding_pending(pane_id, "binding_pending:transcript_has_no_readable_records")
        return {"waiting": "no_records_yet"}

    diagnostic = adapter.format_health(records, record.get("session_uuid") or "")
    if diagnostic:
        _fail(pane_id, record, diagnostic)
        return {"failed": diagnostic}
    if record.get("cli") == "claude":
        registry.mark_binding_pending(pane_id, "")

    # An ORCHESTRATOR-driven pane has no ledger sends by construction (its prompts are crew/
    # train briefings), so "the bound file holds a prompt the ledger never sent" is true of its
    # very first turn and proves nothing: the detector is skipped, and the pane's own fd
    # evidence is what its binding rests on.
    if adapter.ledger_divergence is not None and marker != state["last_size"] \
            and record.get("prompt_authority") != ORCHESTRATOR:
        # THE MIS-BIND DETECTOR (kimi's 2026-08-15 card, requirement 4): a user prompt in the
        # bound source that THIS pane's ledger never sent is positive evidence the binding
        # names someone else's session — ALWAYS a health stop, never `_fail`'s pre-first-reply
        # screen fallback (audit rework #1 finding 2): divergence exists only AFTER a bind,
        # the card mandates `bound_session_diverged` with the lane FROZEN and any written
        # turns intact, and handing a mis-bound pane to the screen writer would be the one
        # door that can still serve the wrong session's traffic. Gated on the source having
        # CHANGED since the last look: a quiet file cannot have gained a foreign prompt, and
        # the check costs a ptyd ledger read.
        divergence = adapter.ledger_divergence(pane_id, records)
        if divergence:
            # The frozen pane's next save (if it is ever unfrozen) must hit disk — same
            # memo-drop `_fail` performs.
            _STATE_MEMO.pop(str(_state_path(pane_id, record.get("session_uuid") or "")), None)
            registry.mark_health_stop(pane_id, divergence)
            return {"failed": divergence}

    if adapter.seal_check is not None:
        # THE DB REWRITE GATE (opencode, hermes — the card's prescription for a non-append-only
        # source):
        # a cursor of (message id, content digest) per CONSUMED (complete) message; STOP on any
        # consumed message whose digest changed, vanished, or un-sealed (hermes: or rewound —
        # its one in-place mutation is the `active` flip). In-flight messages
        # legitimately change between ticks (opencode streams by UPDATEing part rows; hermes has
        # no in-flight rows at all) and are
        # judged by the settle rule, not here. What this gate can and cannot detect is written
        # down in `provider_adapters`' DB sections — it does not pretend JSONL semantics.
        seal_diag, seals = adapter.seal_check(records, state.get("seals") or {})
        if seal_diag:
            _fail(pane_id, record, seal_diag)
            return {"failed": "store_rewritten_under_cursor"}
        state["seals"] = seals
    else:
        # THE CONSUMED-PREFIX DIGEST (re-audit #2 finding 2; codex-audit rework #1 made it raw;
        # rework #2 armed the upgrade path): the file is append-only, so every BYTE this
        # coordinator has ever parsed must still be exactly where it was — a tool_use's input as
        # much as a visible text block, whether or not the changed record ever reaches the
        # Conversation. Compared BEFORE anything else believes the records.
        prev_len = int(state.get("prefix_len") or 0)
        prev_sha = state.get("prefix_sha")
        if prev_sha and prev_len:
            if state.get("prefix_kind") != "bytes":
                # A LEGACY (pre-rework) seal, measured in replacement-decoded CHARACTERS. Validate
                # it in ITS OWN unit against the current file's strictly-decoded consumed prefix —
                # every consumed line already decoded strictly above, so this decode cannot fail —
                # and only THEN convert the seal to bytes. Dropping the old seal before comparing
                # (rework #2's repro) would fail open: a same-size rewrite of an EXCLUDED record
                # (tool args are in no per-group digest) during the upgrade tick would be resealed
                # as healthy.
                decoded = consumed.decode("utf-8")
                if len(decoded) < prev_len or _sha(decoded[:prev_len]) != prev_sha:
                    _fail(pane_id, record, "transcript_rewritten_under_cursor:prefix")
                    return {"failed": "transcript_rewritten_under_cursor"}
            elif len(consumed) < prev_len or _sha_bytes(consumed[:prev_len]) != prev_sha:
                _fail(pane_id, record, "transcript_rewritten_under_cursor:prefix")
                return {"failed": "transcript_rewritten_under_cursor"}

    quiet = marker == state["last_size"]
    state["quiet_ticks"] = state["quiet_ticks"] + 1 if quiet else 0
    state["last_size"] = marker
    if consumed is not None:
        state["prefix_len"] = len(consumed)
        state["prefix_sha"] = _sha_bytes(consumed)
        state["prefix_kind"] = "bytes"

    groups = adapter.group_turns(records)
    # THE DROP CENSUS (claude's 2026-08-16 reply-loss card): reply text the grouping owns
    # nowhere — measured BEFORE the write loop, because it is a property of the file, not of a
    # settled turn, and it is the one loss this lane could make without any door refusing
    # anything. Only adapters that claim the hook pay the pass (claude, qwen, grok, opencode —
    # each on its own card, measured on its own store).
    stray: list = []
    if adapter.unowned_replies is not None:
        try:
            stray = list(adapter.unowned_replies(records, groups) or [])
        except Exception:  # noqa: BLE001 — a census defect must never stall the lane
            log.exception("unowned-reply census failed for pane %s", pane_id)
    # THE LANE'S OWN NOTE (hermes' 2026-08-16 card): the source itself moving out from under the
    # cursor — a fact about the BINDING, not about a settled turn, so it is measured here beside
    # the census and joined into the same visible field. Only adapters that claim the hook pay it.
    note = ""
    if adapter.source_note is not None:
        try:
            note = str(adapter.source_note(path, record.get("session_uuid") or "") or "")
        except Exception:  # noqa: BLE001 — a note defect must never stall the lane
            log.exception("source note failed for pane %s", pane_id)

    # REWRITE UNDER THE CURSOR, by CONTENT, not only by size (audit rework #1 finding 3, and
    # re-audit finding 3 for the same-uuid variant): a JSONL is append-only, so every prompt
    # and member uuid the cursor has seen must still be in the file — AND the bytes those
    # records carried must still be the bytes they carried. An equal-byte swap passes the size
    # check; a same-uuid content swap passes the uuid check; the digests fail both.
    by_prompt = {g["prompt_uuid"]: g for g in groups}
    for prompt_uuid, entry in state["written"].items():
        current = by_prompt.get(prompt_uuid)
        if current is None or not set(entry.get("uuids") or []).issubset(current["uuids"]):
            _fail(pane_id, record, "transcript_rewritten_under_cursor")
            return {"failed": "transcript_rewritten_under_cursor"}
        if entry.get("text_sha") is not None \
                and _group_text_sha(current["blocks"], entry.get("uuids")) != entry["text_sha"]:
            _fail(pane_id, record, "transcript_rewritten_under_cursor:content")
            return {"failed": "transcript_rewritten_under_cursor"}
        if entry.get("prompt_sha") is not None and entry.get("text_len") \
                and _sha(_fold(current["prompt_text"])) != entry["prompt_sha"]:
            _fail(pane_id, record, "transcript_rewritten_under_cursor:prompt")
            return {"failed": "transcript_rewritten_under_cursor"}
        # THE PROMPT SEAL GUARDS WHAT WAS PUBLISHED (2026-08-16, the qwen reply-loss card).
        # An entry with `text_len: 0` put nothing in the Conversation, so no quoted prompt
        # hangs off it and there is nothing for the seal to protect — while a build that reads
        # the SAME BYTES differently (this card: a mid-turn record, once a wrapper with no
        # prompt text, now a turn whose prompt is the sender's words) changes that sha without
        # anything on disk moving. Sealing it anyway froze the whole lane on the first tick
        # after the upgrade — `transcript_rewritten_under_cursor:prompt`, measured live on pane
        # 142b0a3f1a5e — which is far worse than the drop it was guarding. A real rewrite is
        # still caught, and caught harder: `prefix_sha` above digests every consumed BYTE, the
        # uuid and text seals above are untouched, and the entry re-seals from the current
        # group as soon as the turn is written.

    # PARKED GROUP SEALS.  Parking is a publication tombstone, not permission to stop checking
    # the source bytes/identity that justified it.  Appended members are allowed (the prefix/DB
    # seal owns their bytes and they remain withheld under the same prompt), but the sealed
    # prompt and every member observed at parking must still exist unchanged.
    for prompt_uuid, entry in state["holds"].items():
        if entry.get("state") != "parked":
            continue
        current = by_prompt.get(prompt_uuid)
        uuids = entry.get("uuids") or []
        if current is None or not set(uuids).issubset(current.get("uuids") or []):
            _fail(pane_id, record, "transcript_rewritten_under_parked_hold")
            return {"failed": "transcript_rewritten_under_cursor"}
        if entry.get("text_sha") and _group_text_sha(
                current.get("blocks") or [], uuids) != entry["text_sha"]:
            _fail(pane_id, record, "transcript_rewritten_under_parked_hold:content")
            return {"failed": "transcript_rewritten_under_cursor"}
        if entry.get("prompt_sha") and _sha(_fold(current.get("prompt_text") or "")) \
                != entry["prompt_sha"]:
            _fail(pane_id, record, "transcript_rewritten_under_parked_hold:prompt")
            return {"failed": "transcript_rewritten_under_cursor"}

    tail_done = adapter.tail_ends_on_text(records)
    pane = _pane_for(pane_id, row)
    # LEDGER ALIGNMENT (audit rework #1 finding 1; re-audit finding 1 sharpened it to
    # MATCHING): the ledger consumer owns user turns, and a reply may land only after its OWN
    # user turn is durable — each real provider prompt (wrappers excluded) must find a
    # ledger-owned user turn CARRYING ITS TEXT, in order (the subsequence scan below), or the
    # reply is HELD, not written. An unrelated user turn authorizes nothing. No assistant-only
    # Conversations, ever; the consumer runs before this coordinator in the same archiver
    # tick, so in the ordinary flow the matching turn is already there — and when it is NOT
    # (the quarantined mixed submission, measured live), the hold is now VISIBLE rather than
    # a log line nobody reads: see `_hold_reason` and `registry.mark_reply_hold` below.
    user_turns = _ledger_user_turns(pane)
    # Lazy: an all-parked quiet pane still checks source seals and may see new groups, but it does
    # not reread ptyd's ledger merely to reconfirm a terminal decision.
    ledger_snapshot = None
    wrote = extended = held = 0
    #: The operator-visible half of every refusal below (2026-08-16 codex reply-loss card): one
    #: entry per SETTLED turn whose reply this tick could not write. Both refusals are correct —
    #: a reply may not be written without its own durable user turn, and a store door that
    #: refuses has not made anything durable — but a correct refusal that says nothing serves a
    #: Conversation with a hole in it and every visible field reading "healthy".
    holds: list = []
    parked: list = []
    observed_holds: set = set()
    ledger_pos = 0
    #: THE AUTHORIZATION A RE-WRITTEN PROMPT MAY INHERIT: "did THAT turn have a ledger owner",
    #: keyed by the group's own prompt_uuid. Per-tick by construction — the scan restarts from
    #: the top of the ledger every tick, so no claim can carry across one. Every question asked
    #: of it is a TURN IDENTITY the adapter named; the coordinator never compares prompt text to
    #: decide inheritance, because a source may legitimately re-write the text it carries over
    #: (hermes rewrites the image placeholder), and a copy that reads differently is still the
    #: same turn.
    aligned_groups: dict = {}
    changed = False
    orchestrated = record.get("prompt_authority") == ORCHESTRATOR
    stream_open = False       # the tail was written early this tick (Adapter.tail_streams)
    for group in groups:
        prompt_uuid = str(group.get("prompt_uuid") or "")
        prior_hold = state["holds"].get(prompt_uuid)
        if orchestrated and isinstance(prior_hold, dict) \
                and prior_hold.get("reason") == "no_ledger_user_turn":
            # Parked (or pending) for want of a ledger turn this pane can never have: the
            # tombstone is the defect, not the decision. Drop it and let the turn align below.
            state["holds"].pop(prompt_uuid, None)
            prior_hold = None
        if isinstance(prior_hold, dict) and prior_hold.get("state") == "parked":
            # Terminal before alignment: in particular, do not consume a future ledger slot whose
            # text repeats this old prompt.  The reply stays withheld and visible forever.
            if not group.get("wrapper"):
                aligned_groups[prompt_uuid] = False
            observed_holds.add(prompt_uuid)
            parked.append(_hold_detail_from_entry(prior_hold, group))
            continue
        # ORDERED SUBSEQUENCE MATCH: each real provider prompt claims the first ledger turn AT
        # OR AFTER the previous claim whose text matches it. An unrelated ledger turn is
        # scanned past (it authorizes nothing — re-audit finding 1); a provider prompt with no
        # matching ledger turn leaves this group unaligned and its reply held. Order is
        # monotone by construction, so replies can never attach out of sequence.
        aligned = False
        matched_turn = None
        if group["wrapper"]:
            pass
        elif group.get("carried_prompt"):
            # A PROMPT THE SOURCE RE-WROTE claims NO ledger turn (2026-08-16, the hermes card,
            # reworks #1, #2 and #3). hermes' compression split re-flushes the retained history
            # into the continuation session as fresh rows; letting those copies into the scan
            # lets one CLAIM the ledger turn belonging to a genuine later repeat of the same
            # prompt, which publishes the old answer twice and holds the real one for good. It is
            # not a new turn at all — it is the same turn re-written — so it INHERITS, and the
            # scan position never moves. Inheritance runs on TURN IDENTITY, never on text: the
            # adapter names every ancestor turn this copy could have been made from
            # (`carried_candidates`, with `carried_from` the one its walk bound), and the copy is
            # authorized only if ALL of them were. Where a row occurs more than once upstream the
            # binding is a guess between equals, so one unowned candidate is enough to hold this
            # turn with `no_ledger_user_turn` like any other. Lanes whose adapter sets no such
            # key are byte-identical here.
            candidates = group.get("carried_candidates") or ()
            aligned = bool(candidates) and all(aligned_groups.get(u) for u in candidates)
        else:
            for j in range(ledger_pos, len(user_turns)):
                if _prompt_matches_ledger(group["prompt_text"], user_turns[j]["text"]):
                    aligned = True
                    matched_turn = user_turns[j]
                    ledger_pos = j + 1
                    break
        if not aligned and orchestrated and not group["wrapper"] \
                and not group.get("carried_prompt") \
                and (group["texts"] or group is groups[-1]):
            # No ledger turn carries this prompt, and on this pane none ever will. Authorized
            # by the provider's own prompt record once that prompt is durable as a user turn;
            # `matched_turn` stays None, exactly like a carried prompt, so no ledger sequence
            # is claimed and no delivery verdict is touched. A prompt with no reply that is no
            # longer the tail (an interrupt marker, a pasted blob) is left alone.
            aligned = _orchestrator_user_turn(pane, state, group, records, adapter)
        if not group["wrapper"]:
            aligned_groups[group["prompt_uuid"]] = aligned
        if aligned and matched_turn is not None:
            # A provider USER record aligned to this exact ledger-owned sequence is stronger,
            # later acceptance evidence than the send-door timeout.  Upgrade only an existing
            # failed row for this pane/session/seq; the sidecar refuses absence/source mismatch,
            # so prompt text similarity alone can never create or select a verdict.
            try:
                _delivery_status.mark_accepted_late(
                    pane_id, matched_turn.get("session_started_at"),
                    matched_turn.get("input_seq"), source=matched_turn.get("source") or "")
            except Exception as exc:  # metadata must never stall provider Conversation writes
                log.warning("provider pane %s delivery acceptance update skipped (%s)",
                            pane_id, exc)
        is_tail = group is groups[-1]
        text = "\n\n".join(group["texts"]).strip()
        when = adapter.record_when(records, group)
        provider_reply_complete = bool((not is_tail) or tail_done)
        if aligned and matched_turn is not None and text and not group["wrapper"] \
                and not group.get("replay") and provider_reply_complete:
            # The positive status fact follows the typed provider record immediately.  The
            # Conversation writer below deliberately keeps its existing quiet/stall policy,
            # which protects partial/rewrite cases but is not an end-of-turn sensor.
            _publish_recorded_turn(
                pane_id, adapter, group, matched_turn, provider_when=when, now=now)
        settled = ((not is_tail)
                   or (final and tail_done)
                   or (quiet and tail_done and state["quiet_ticks"] >= 1)
                   # The stall branch is the ADAPTER's call: claude/codex keep it (their
                   # interrupted turns leave no close record — the stall is the only door such
                   # a reply has); kimi refuses it (`tail_stall_settles=False`) because its
                   # wire always writes `turn.ended` at the close, so a stall release would
                   # publish a partial the next flush rewrites — the shape the kimi card bans.
                   or (adapter.tail_stall_settles
                       and state["quiet_ticks"] >= _STALL_TICKS))
        # STREAMING TAIL (`Adapter.tail_streams`): the open turn is not settled, but the text
        # records it already holds are final, so they are written now and the section grows
        # through the extend door as more land. It is a WRITE-ONLY early door: the
        # recorded-turn fact below is an end-of-reply signal and is not published from here,
        # and the turn stays "in flight" for the divergence control (`stream_open`).
        # ALIGNED ONLY: an open turn with no owner is not a hold yet — the hold machinery
        # (`_observe_hold`, the park clock) is defined over SETTLED turns and must not start
        # counting on one that is still being written.
        early = bool(not settled and adapter.tail_streams and is_tail and text and aligned)
        if not settled and not early:
            continue
        if early:
            stream_open = True
            if adapter.stream_final is not None:
                # Only the leading run of FINAL blocks is written early; the in-flight message
                # (still being updated in place) waits for its seal or for the turn to settle.
                try:
                    final = set(adapter.stream_final(records, group) or ())
                except Exception:  # noqa: BLE001 — a hook defect means "wait", never a guess
                    log.exception("stream_final failed for pane %s", pane_id)
                    final = set()
                lead = []
                for uid, block_text in group["blocks"]:
                    if uid not in final:
                        break
                    lead.append((uid, block_text))
                text = "\n\n".join(t for _, t in lead).strip()
                if not text:
                    continue
                group = dict(group, blocks=lead, texts=[t for _, t in lead],
                             uuids=list(dict.fromkeys(u for u, _ in lead)))
        entry = state["written"].get(group["prompt_uuid"])
        if entry and entry.get("uuids") == group["uuids"] and entry.get("text_len"):
            # Upgrade/restart repair: the Conversation cursor may predate the plain registry
            # fact.  Re-publish from the same exact ledger/provider identities; the registry
            # skips an identical fact and refuses ordinal rollback.
            if not early:
                _publish_recorded_turn(
                    pane_id, adapter, group, matched_turn, provider_when=when, now=now)
            continue
        if entry and entry.get("uuids") == group["uuids"] and not text:
            continue
        # A CURSOR ENTRY MAY NEVER OUTRANK REPLY TEXT (2026-08-16, the qwen reply-loss card).
        # The two guards above are the shipped identity skip, split so the one case they used to
        # cover jointly falls through: an entry recorded as "settled, nothing to write"
        # (`text_len: 0`) for a group that DOES carry text. Under the old build that could only
        # be a group this build no longer calls a wrapper — the exact turns whose replies were
        # dropped in silence — so an upgraded coordinator now writes them on its next tick over
        # the same file, instead of the stale cursor hiding them for the life of the pane. Every
        # other shape is byte-identical: a wrapper group re-enters the branch below and its inner
        # guard still refuses the rewrite, and a genuinely empty group cannot gain text without
        # gaining a record uuid with it (the file is append-only), so it never had the same uuids.
        if not text or group["wrapper"] or group.get("replay"):
            # No reply to carry (interrupted before any text), a wrapper prompt — this
            # system's own `<command-name>`/`<local-command-stdout>` traffic, which is not
            # conversation and aligns to no ledger turn — or a REPLAY: a turn the source
            # re-wrote whose prompt AND reply this Conversation already carries from an earlier
            # group, so writing it again could only duplicate. Remember the shape so it is not
            # re-inspected every tick; more text arriving later reopens it above.
            if entry is None or entry.get("uuids") != group["uuids"]:
                state["written"][group["prompt_uuid"]] = {
                    "seq": group["seq"], "uuids": list(group["uuids"]),
                    "text_len": 0, "fold_head": "",
                    "text_sha": _group_text_sha(group["blocks"], group["uuids"]),
                    "prompt_sha": _sha(_fold(group["prompt_text"]))}
                changed = True
            continue
        if not aligned:
            held += 1
            if ledger_snapshot is None:
                ledger_snapshot = _complete_ledger_snapshot(
                    pane, user_turns, ledger_swept=ledger_swept)
            hold = _observe_hold(
                pane_id, state, group, "no_ledger_user_turn", ledger_snapshot,
                final=final, ended=bool((row or {}).get("dead")), now=now)
            observed_holds.add(prompt_uuid)
            (parked if hold.get("state") == "parked" else holds).append(
                _hold_detail_from_entry(hold, group))
            continue
        if entry is None or not entry.get("text_len"):
            # Record the alignment this write was authorized by — the exact ledger turn the
            # ordered subsequence match above bound this group to. It lives in the store's
            # identity sidecar (the .md heading's bytes are unchanged), so the SERVED
            # conversation can pair the reply with ITS prompt rather than its write position:
            # a prompt whose reply is still settled-missing renders alone, and a later reply
            # never climbs onto it. A carried-prompt write inherits its authorization and has
            # no matched turn of its own — it records no alignment and the view leaves the
            # stream in durable order rather than guess.
            result = _store.append_provider_assistant_message(
                pane, text, provider=adapter.provenance, turn_seq=group["seq"],
                record_uuids=group["uuids"], now=when,
                aligned_seq=matched_turn.get("input_seq") if matched_turn else None,
                aligned_source=(matched_turn.get("source") or "") if matched_turn else "")
        else:
            result = _store.extend_provider_assistant_message(
                pane, text, provider=adapter.provenance, turn_seq=group["seq"],
                record_uuids=group["uuids"],
                previous_len=int(entry.get("text_len") or 0), now=when)
            if result.get("appended"):
                extended += 1
        if not result.get("ok"):
            log.warning("provider write refused for pane %s turn %s: %s",
                        pane_id, group["seq"], result)
            why = result.get("skipped") or result.get("error") or "refused"
            if ledger_snapshot is None:
                ledger_snapshot = _complete_ledger_snapshot(
                    pane, user_turns, ledger_swept=ledger_swept)
            hold = _observe_hold(
                pane_id, state, group, f"store_refused:{why}", ledger_snapshot,
                final=final, ended=bool((row or {}).get("dead")), now=now)
            observed_holds.add(prompt_uuid)
            (parked if hold.get("state") == "parked" else holds).append(
                _hold_detail_from_entry(hold, group))
            continue
        # Cursor advances on DURABILITY — appended, or the store already holds the identity
        # (replayed_seq / replayed_identity: the crash-window cases this ordering exists for).
        if result.get("appended") or result.get("skipped") in ("replayed_seq",
                                                               "replayed_identity",
                                                               "unchanged"):
            state["written"][group["prompt_uuid"]] = {
                "seq": group["seq"], "uuids": list(group["uuids"]),
                "text_len": len(text.rstrip("\n")), "fold_head": _fold(text)[:_FOLD_CAP],
                "text_sha": _group_text_sha(group["blocks"], group["uuids"]),
                "prompt_sha": _sha(_fold(group["prompt_text"]))}
            changed = True
            if result.get("appended"):
                wrote += 1
                if not record.get("first_reply_written"):
                    registry.mark_first_reply_written(pane_id)
                    record["first_reply_written"] = True
            if not early:
                _publish_recorded_turn(
                    pane_id, adapter, group, matched_turn, provider_when=when, now=now)
        else:
            # `ok` with no durable outcome — the size-cap refusal the chat could not roll past
            # is the measured one. Nothing was written and the cursor did not move, so the turn
            # is held exactly like an unaligned one, and says so.
            if ledger_snapshot is None:
                ledger_snapshot = _complete_ledger_snapshot(
                    pane, user_turns, ledger_swept=ledger_swept)
            hold = _observe_hold(
                pane_id, state, group,
                f"store_refused:{result.get('skipped') or 'not_durable'}",
                ledger_snapshot, final=final, ended=bool((row or {}).get("dead")), now=now)
            observed_holds.add(prompt_uuid)
            (parked if hold.get("state") == "parked" else holds).append(
                _hold_detail_from_entry(hold, group))
    # A pending refusal that disappeared or became writable is retired.  Parked tombstones are
    # never removed: their whole purpose is to keep a later repeated prompt from reopening them.
    for prompt_uuid, entry in list(state["holds"].items()):
        if entry.get("state") != "parked" and prompt_uuid not in observed_holds:
            state["holds"].pop(prompt_uuid, None)
    # THE VISIBLE-HOLD MANDATE (2026-08-16 codex reply-loss card): whatever the refusal was, the
    # payload must be able to say a settled reply is being withheld and why. Written only when
    # the reason CHANGES (the record in hand carries the persisted one), so a steady hold — and
    # the overwhelmingly common no-hold tick — costs no registry write.
    reason = _visible_hold(holds, stray, note, parked=parked)
    if (record.get("hold_reason") or "") != reason:
        registry.mark_reply_hold(pane_id, reason)
        record["hold_reason"] = reason
    del changed  # the cursor is saved unconditionally below; `_save_state` itself skips the
    # write when the bytes would be identical to the ones already on disk
    # The divergence control's timing gate: a group without a settled cursor entry means a turn
    # is (or may be) in flight — the screen legitimately shows what the store does not hold.
    # Live-proven THREE times on 2026-08-14: partials of a streaming reply; the reply absent
    # from the FILE entirely (claude appends a text record only when the block completes, so
    # mid-stream the file holds just the prompt — hence the bare-trailing-prompt coverage);
    # and finally a tail the STALL path settled as EMPTY while a 74s generation streamed to
    # the screen with zero file writes — an empty-settled tail is still an open question, so
    # it keeps the control off until it gains text or a later prompt closes it.
    parked_ids = {prompt_uuid for prompt_uuid, entry in state["holds"].items()
                  if entry.get("state") == "parked"}
    pending = any(
        g["prompt_uuid"] not in parked_ids and (
        state["written"].get(g["prompt_uuid"]) is None
        or state["written"][g["prompt_uuid"]].get("uuids") != g["uuids"])
        for g in groups)
    if not pending and groups:
        last_entry = state["written"].get(groups[-1]["prompt_uuid"])
        if last_entry is not None and not last_entry.get("text_len"):
            pending = True
    pending = pending or stream_open
    state["tail_pending"] = pending
    if not pending:
        # A quiet pane's cursor is genuinely byte-stable ONLY if this counter stops moving:
        # with no tail held, its exact value has no reader that can tell 5 from 5000 — the
        # settle tests above want >= 1 and >= _STALL_TICKS, the divergence control wants
        # >= 1 — so persist it CLAMPED, and `_save_state`'s memo then skips both fsyncs on
        # every quiet tick. While a tail IS held the count participates in settle behaviour
        # (kimi holds an unclosed tail for minutes and rewrites it at turn close) and keeps
        # counting, untouched.
        state["quiet_ticks"] = min(state["quiet_ticks"], _STALL_TICKS + 1)
    _save_state(state)
    return {"groups": len(groups), "written_total": len(state["written"]),
            "wrote": wrote, "extended": extended, "held_for_alignment": held,
            "parked": len(parked),
            "unowned_replies": len(stray),
            "hold_reason": reason, "quiet_ticks": state["quiet_ticks"]}


# ------------------------------------------------------------------- the screen-side control

#: Per-pane divergence incidents already warned about.  Each entry retains the longest folded
#: sample and an occurrence count so a screen artifact that shrinks on every repaint remains ONE
#: incident instead of acquiring a new digest every sweep.  Process-local by design: a restart
#: re-warning once is fine, and tests/fixtures can reset the cadence with ``clear()``.
_DIVERGENCE_WARNED: dict[str, list[dict]] = {}


def _matching_divergence_incident(pane_id: str, folded: str):
    """Return the prior exact/containment incident for a repainting screen block, if any."""
    for incident in _DIVERGENCE_WARNED.get(pane_id, []):
        sample = str(incident.get("sample") or "")
        # The measured kitty artifact lost about sixteen characters per sweep.  Containment is
        # intentionally required (not fuzzy similarity): genuinely different screen prose still
        # opens its own warning, while a strict prefix/suffix/interior shrink is rate-limited.
        if folded == sample or (min(len(folded), len(sample)) >= 40
                                and (folded in sample or sample in folded)):
            return incident
    return None


def screen_control_check(pane_id: str, parsed_lines) -> int:
    """The demoted screen path's one remaining Conversation job for provider panes: the CONTROL.

    The sweep keeps parsing the pane but writes nothing; this compares what the screen THINKS
    the assistant said against the provider turns already written, and logs a divergence
    warning when a material screen block (≥ 40 folded chars) has no provider counterpart —
    the direction that matters, because it is the one where the JSONL would be lying.
    Returns the number of NEW divergences (for tests)."""
    with _pane_lock(pane_id):
        return _screen_control_check(pane_id, parsed_lines)


def _screen_control_check(pane_id: str, parsed_lines) -> int:
    record = registry.lookup(pane_id)
    if not record or record.get("effective_source") != "provider" or record.get("retired_at"):
        return 0
    state = _load_state(pane_id, record.get("session_uuid") or "")
    stopped = bool(record.get("health", {}).get("stopped"))
    if not stopped and (state.get("tail_pending", True)
                        or state.get("quiet_ticks", 0) < 1):
        # A turn is in flight (or the coordinator has not caught up): the screen being ahead of
        # the store is the DESIGNED state, not a divergence — so the control runs only over a
        # settled tail AND a quiet file. A health-stopped pane keeps the control armed
        # unconditionally: there the screen pulling ahead of the frozen lane is exactly the
        # signal the operator needs.
        return 0
    folds = [_match_fold(entry.get("fold_head") or "") for entry in state["written"].values()]
    fresh = 0
    try:
        blocks = _store._extract_blocks(list(parsed_lines or []))
    except Exception:  # noqa: BLE001
        return 0
    for role, text in blocks:
        if role != "assistant":
            continue
        folded = _match_fold(text)
        if len(folded) < 40:
            continue
        # A screen block is routinely a WINDOW into a long reply — head-cut by scrollback or
        # tail-cut by the capture moment — so agreement is "some substantial edge of one lives
        # inside the other", probed from both ends before divergence is called.
        head, tail = folded[:120], folded[-120:]
        if any(fold and (head in fold or tail in fold or fold[:120] in folded)
               for fold in folds):
            continue
        incident = _matching_divergence_incident(pane_id, folded)
        if incident is not None:
            incident["count"] = int(incident.get("count") or 0) + 1
            if len(folded) > len(str(incident.get("sample") or "")):
                incident["sample"] = folded
            # Same operational shape as the ledger/hold stall surfaces: report the first
            # occurrence immediately, then only a bounded running count for a persistent issue.
            if incident["count"] % 100 == 0:
                log.warning("provider/screen DIVERGENCE on pane %s repeated %d times "
                            "(repaint variants rate-limited)", pane_id, incident["count"])
            continue
        _DIVERGENCE_WARNED.setdefault(pane_id, []).append(
            {"sample": folded, "count": 1})
        fresh += 1
        log.warning("provider/screen DIVERGENCE on pane %s: screen shows an assistant block "
                    "no provider turn contains (%d chars, occurrence 1; repeats rate-limited): "
                    "%r…", pane_id, len(folded), folded[:120])
    return fresh
