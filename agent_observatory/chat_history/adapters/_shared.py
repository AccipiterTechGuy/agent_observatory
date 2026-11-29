"""The provider adapter seam — what a provider must supply for its JSONL to BE the Conversation.

WHY THIS MODULE EXISTS. The claude lane shipped with every per-CLI decision inside
`provider_coordinator` (the parentUuid walk, the sessionId gate, the minted spawn). The
2026-08-14 operator extension adds codex to the SAME setting with a DIFFERENT binding mechanism
(codex has no mint flag — `codex --help` offers resume/fork by id, nothing to assign a fresh
session id at spawn; verified on 0.147.0), and the kimi card adds kimi on the same track (no
mint flag either — `kimi -S <fresh-id>` exits 1 "Session not found", probed live on 0.34.0).
The qwen card adds qwen next (goal doc order #5; no mint flag either — `qwen --help` on 0.21.10
offers `-c/--continue` and `-r/--resume`, both resume-only, probed live 2026-08-14), and the
gated grok card adds grok last (goal doc's GROK-last order; grok 0.2.103 HAS a mint flag —
`-s/--session-id` for a NEW conversation, verified on `--help` — and the gate still prescribes
the discovery track: open-fd first, ledger binder fallback, ambiguity refused). opencode and
hermes join on 2026-08-15 (the two DB-backed lanes, below) and antigravity the same day —
the eighth lane, back on a plain JSONL and the byte-prefix cursor, bound by the pane's held
`presence/<conversationId>.lock` (its own section at the end of this module).
This module is the seam: an `Adapter` is the bundle
of per-CLI knowledge the coordinator dispatches on — transcript discovery/binding, the record
reader's shape contract, prompt/reply grouping, and identity fields. The coordinator keeps
owning the cursor, the settle rule, ledger alignment, the store doors and the fallback/health
machinery, none of which is per-CLI.

WHY NOT A vendor_* MODULE. The vendor family is AST-frozen read-only
(`tests/test_vendor_is_binding_only.py` globs ``vendor_*.py``) and nothing in it may learn a
writer exists. This module is the writer-side consumer of that family — it READS through
`vendor_ingest`/`vendor_binding`/`vendor_codex` and writes nothing itself; the registry and the
coordinator remain the only writers. Same seam rule as the coordinator, one level down.

THE CODEX ADAPTER, AND THE MEASUREMENTS IT STANDS ON (this box, 2026-08-14, codex 0.147.0):

  * BINDING IS POST-SPAWN DISCOVERY, NOT A MINT. codex 0.147.0 holds two session-shaped fds in
    the pane's process tree (the ptyd-spawned node wrapper holds NOTHING; the native child
    holds the evidence — hence enumerating `/proc/<pane_pid>/fd` AND ITS CHILDREN): the rollout
    file itself, from the FIRST EXCHANGE on, and `thread-writer-locks/<session-id>.lock`, held
    from SPAWN. Verified live on 2026-08-14 against three running codex processes: an active
    session holds both and the names agree (rollout filename uuid == lock basename ==
    `session_meta.id`); a fresh pane before its first message holds only the lock; an idle
    corpse holds neither. Either shape alone is a binding; together they must agree.
  * ZERO EVIDENCE IS A REAL STATE, NOT EVIDENCE OF ABSENCE. This box has a codex process
    (started 2026-08-03) holding NO rollout and NO lock. So an empty enumeration never condemns
    by itself: the pane waits, and only the bind timeout (shared with claude) may end the
    wait — via the ledger prompt binder, whose AMBIGUOUS/UNBINDABLE verdict becomes a
    permanent, visible screen fallback. Never guess, never pick newest.
  * SESSION IDENTITY LIVES IN `session_meta.payload.id` (the file's first record) and equals
    the filename's uuid — verified on the fd-held file. That is codex's answer to claude's
    per-record sessionId gate: checked at bind and re-checked EVERY tick by the health gate.
  * CONVERSATIONAL RECORD IDS: every `response_item/message` payload carries a string `id`
    (47/47 on the newest file). The health gate REQUIRES it, so grouping keys turns on codex's
    own ids and never on content. A record class lacking a stable id stops the lane instead of
    being content-hash deduped — the cursor's contract (persisted file identity + consumed
    byte-prefix length + digest, in `provider_coordinator`'s state) is what makes replay
    impossible even so.
  * GROUPING IS SEQUENTIAL. codex has no parentUuid chain: a real wire `user` message opens a
    turn, and `assistant` message texts append to it until the next real user message.
    Synthetic user-role injections (`vendor_binding.BOILERPLATE["codex"]` — measured over all
    481 rollout files) open NOTHING and align NOTHING; `reasoning`/hidden kinds
    (`vendor_turns.HIDDEN_KINDS`) and tool/code records never reach the Conversation. The
    `event_msg` stream is the TUI's MIRROR of the wire stream (`vendor_codex`'s defining
    finding) and is never read here.

THE OPENCODE ADAPTER — the sixth lane, the first DB-backed one (opencode 1.18.16, measured
2026-08-15 on the live 247 MB store; the full census is `vendor_opencode`'s docstring, the
adapter's own section head carries the binding/settle detail). The one card-mandated honesty
that must live in THIS docstring: THE DB REWRITE GATE'S LIMITS. SQLite is not append-only, so
the byte-prefix gate has no meaning here; the cursor is instead a set of SEALS — (message id,
content digest) per CONSUMED (complete) message, `seal_check_opencode` below — and the gate
STOPS the lane on any consumed message whose digest changed, vanished, or un-sealed. What it
CAN and CANNOT detect, stated rather than pretended into JSONL semantics:

  * CAN detect: a content edit of any consumed message or its parts (tool inputs included —
    the seal covers every part row, the prefix gate's "excluded bytes" rule one row over);
    a deletion of a consumed message (opencode's undo/`revert` rewrites history by deleting);
    an un-seal (`time.completed` unset after the fact).
  * CANNOT detect, and does not need to: edits to OTHER sessions' rows (never read —
    irrelevant by construction); a whole-DB swap in which the bound session's sealed rows are
    byte-identical (the Conversation is the same — benign); digest collisions (theoretical).
    A fabricated mid-stream INSERT collides with the store's own refusal: group seqs are
    positional in the session's stream, and the store refuses a different turn under an
    already-written `provider_opencode#seq`.
  * IN-FLIGHT messages are not consumed and cannot trip the gate: opencode streams by
    UPDATEing part rows in place (48,609 `message.part.updated.1` events measured), so a
    pre-seal message legitimately changes between ticks; it is judged by the settle rule, and
    once WRITTEN the coordinator's per-group text_sha/prompt_sha guard it until it seals.

THE HERMES ADAPTER — the seventh lane, the second DB-backed one (hermes v0.16.0, measured
2026-08-15 on the live 130 MB store `~/.hermes/state.db`; the full census is `vendor_hermes`'s
docstring, the adapter's own section head carries the binding/settle detail). hermes' rewrite
surface is DIFFERENT from opencode's, and the card's mandated honesty for THIS lane: content is
never updated in place — the only `UPDATE messages` statements in the entire hermes source flip
the `active` flag (the migration reconciler, `/rewind`'s soft-delete, and the undo
`restore_rewound`) — so the cursor is again a set of SEALS, (message id, content digest) per
CONSUMED row, and "consumed" is simpler here than opencode's: every row is complete at INSERT
(`append_message` writes content+finish_reason in one transaction; there are no streaming row
updates), so every ACTIVE row seals on sight, all roles included (a tool call's arguments are as
much rewrite surface as a visible text — the prefix gate's "excluded bytes" rule, one store
over). `seal_check_hermes` STOPS the lane on any sealed row whose digest changed, that vanished,
or that flipped `active=0` (rewound) — three diagnostics, because a rewind is a different
operator fact from a deletion. What it CAN and CANNOT detect, stated rather than pretended into
JSONL semantics:

  * CAN detect: a content edit of any consumed row (hermes has no such write path today — the
    gate is armed for the day one lands, and for manual DB edits); a deletion of a consumed row
    (the subagent cascade-delete, or manual); a `/rewind` of any consumed row (active flip — the
    Conversation already written from it is no longer the session's live truth, and the lane
    stops rather than serve a rewound reply as live conversation).
  * CANNOT detect, and does not need to: edits to OTHER sessions' rows (never read — irrelevant
    by construction); a whole-DB swap in which the bound session's sealed rows are byte-identical
    (the Conversation is the same — benign); digest collisions (theoretical); a rewind CONSUMED
    AND RESTORED between two ticks (the final state matches what was written — benign);
    rewinds of rows never consumed (nothing was served from them — correctly invisible).
    A fabricated mid-stream INSERT collides with the store's own refusal: group seqs are
    positional in the session's stream, and the store refuses a different turn under an
    already-written `provider_hermes#seq`.
  * ROWS NEVER STREAM: a turn in flight is a row not yet INSERTED, so there is no pre-seal
    message that legitimately changes between ticks (opencode's in-flight exception has no
    hermes analogue); the settle rule, not the seal gate, owns the wait.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .. import antigravity_hook, vendor_antigravity, vendor_binding, vendor_codex, vendor_grok
from .. import vendor_hermes, vendor_ingest, vendor_opencode
from observatory.platform import make_process_sensor

_SENSOR = make_process_sensor()

log = logging.getLogger(__package__.rsplit(".", 1)[0] + ".provider_adapters")


@dataclass(frozen=True)
class Adapter:
    """The per-CLI bundle the provider coordinator dispatches on.

    ``group_turns``/``format_health``/``tail_ends_on_text``/``record_when`` are the coordinator's
    own claude functions for claude (assembled there, where the shipped tests pin them) and the
    codex/kimi shapes below for those two (qwen's and grok's join them at the end of this module —
    qwen's envelope is claude's own: uuid/parentUuid/sessionId/timestamp on every record; grok's
    chat records carry NO ids or timestamps at all — the identity is the uuidv7 DIRECTORY name,
    and the per-record key is the stream index beside grok's own `prompt_index` ordinal).
    ``discover``
    is the post-spawn binding step — None for claude,
    whose transcript path the mint fully determines at spawn. ``open_transcripts`` re-enumerates
    the session ids the pane's process tree advertises (held rollout filenames and
    thread-writer locks for codex; the transiently-held session dir for kimi; the transiently-held
    chat JSONL for qwen; the held session dir for grok — the chat file, its `.lock` sidecar,
    events.jsonl all name the same one dir) for the restart
    re-attach re-verification (None for claude). ``tail_stall_settles`` keeps the coordinator's
    generic stall release (a text-carrying tail written after `_STALL_TICKS` quiet ticks even
    without a clean ending) — True for claude, codex, qwen and grok, whose interrupted turns have
    no
    close record; False for kimi, whose append-only wire ALWAYS closes a turn with `turn.ended`
    (30/31 completed protocol-1.5 sessions fully closed on this box — the one exception is a
    session live mid-turn right now), so a kimi tail released early would be a partial the
    later flush rewrites in place: the exact shape the kimi card forbids.

    THE TWO DB-SHAPED FIELDS (opencode, the sixth lane — a SQLite store, not a JSONL):
    ``read_transcript`` (None for the five file lanes) replaces the coordinator's own line
    reader for a source that is queried, not tailed — it returns ``(records, diagnostic,
    marker)`` where ``marker`` is an opaque int feeding ONLY the quiet detector (WAL
    checkpoints make file size non-monotonic, so the JSONL shrink gate has no meaning here).
    ``seal_check`` (None likewise) replaces the byte-prefix rewrite gate with the card's DB
    prescription: a cursor of (message id, content digest) seals, STOP on any consumed message
    whose digest changes. Both default to None so the five shipped lanes run byte-identical
    code paths.
    """
    cli: str
    provenance: str
    group_turns: object
    format_health: object
    tail_ends_on_text: object
    record_when: object
    discover: object = None
    open_transcripts: object = None
    tail_stall_settles: bool = True
    #: The OPEN turn's finished text records are published as they land, instead of waiting for
    #: the turn to settle. True only for a source that writes a text record ONCE, complete, and
    #: never rewrites it (claude: one record per finished block). Default False — a lane whose
    #: tail is rewritten at turn close (kimi) must keep the wait.
    tail_streams: bool = False
    #: With `tail_streams`: ``(records, group) -> set`` of the member ids whose text is FINAL.
    #: None = every written record is final (claude, codex). A lane that streams by updating a
    #: row in place (opencode) names its sealed messages here; the early write then carries only
    #: the group's leading run of final blocks, never the in-flight one.
    stream_final: object = None
    read_transcript: object = None
    seal_check: object = None
    #: The post-bind mis-bind detector (kimi's 2026-08-15 live-leak card, requirement 4):
    #: ``(pane_id, records) -> diagnostic-or-""``. The REVERSE of ledger alignment — alignment
    #: proves each provider prompt has a ledger turn behind it; this proves the bound file
    #: holds NO prompt the pane's ledger never sent (a foreign prompt in "our" session is
    #: positive evidence the binding names someone ELSE's session). None for the seven other
    #: lanes — byte-identical code paths, the seal_check/read_transcript rule.
    ledger_divergence: object = None
    #: The DROP census (claude's 2026-08-16 reply-loss card): ``(records, groups) -> [(uuid,
    #: text)]`` for reply text the grouping owns NOWHERE. Grouping is fail-closed by design — a
    #: record whose chain reaches no prompt is left out rather than guessed onto a neighbour —
    #: and this is how that refusal becomes an operator-visible `hold_reason` instead of a
    #: Conversation with a hole in it. Claimed so far by claude, qwen, grok, opencode and hermes,
    #: each on its own card against its own measured store; None (byte-identical code paths) for
    #: the lanes that have measured nothing yet.
    unowned_replies: object = None
    #: The lane's own operator-visible note for this tick (2026-08-16, the hermes reply-loss
    #: card): ``(transcript path, session uuid) -> clause-or-""``, folded into `hold_reason`
    #: beside `reply_held:`/`reply_unowned:`. Those two speak for a reply that EXISTS in the
    #: source; this speaks for the case where the SOURCE ITSELF moved out from under the cursor
    #: and the lane can no longer see what the CLI is saying — hermes' compression split, whose
    #: second write can fail. Not a health stop: a stopped lane cannot recover on its own, and
    #: this state does (the note is recomputed and retires itself every tick). None for the seven
    #: other lanes — byte-identical code paths, the seal_check/read_transcript rule.
    source_note: object = None



#: Unknown record/payload types tolerated before the health gate stops writing — the same
#: tolerance as the coordinator's claude gate: one novel sidecar type must not freeze the lane
#: (codex self-updates too), a format shift must. The codex extractor rotted once before when
#: record shapes changed; this gate is not optional.
_UNKNOWN_MIN, _UNKNOWN_FRACTION = 5, 0.10

#: A codex session id is a uuid — in the rollout filename (`rollout-<local-ts>-<uuid>.jsonl`)
#: and in the lock basename alike. Loose on version/variant nibble on purpose: the shape gate
#: is "is this a session identifier", not "which uuid kind".
_SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

#: Linux `/proc/<pid>/fd` symlink targets for a deleted-but-held file carry this suffix. A held file
#: that was unlinked is no binding target — the coordinator could never re-read it after a
#: restart — so such matches are dropped here rather than failing later.
_DELETED_SUFFIX = " (deleted)"

def _process_tree_pids(pid: int) -> set:
    """pid + every descendant, from the platform process sensor (``/proc`` ppid links on
    Linux, psutil on macOS/Windows). Empty when the process table is unreadable or the pid is
    gone — the caller treats that as 'cannot enumerate', never 'nothing held'."""
    if _SENSOR.ppid(pid) is None:
        return set()
    return {pid, *_SENSOR.descendants(pid)}


def _held_paths(pid: int) -> list:
    """Every path ``pid`` holds open (``/proc/<pid>/fd`` targets on Linux, psutil's open files
    elsewhere). Empty when its handles cannot be enumerated — another user's process, or one
    that exited mid-walk."""
    return _SENSOR.open_paths(pid) or []

#: The OS path module behind `_tilde`/`_untilde`/`_held_dir_re` — a seam, so the persisted form
#: is pinned for a Windows-shaped home on every OS (the tests swap in ``ntpath``).
_path = os.path


def _tilde(path: str) -> str:
    r"""Collapse the leading $HOME to ``~`` — the registry never persists the username (the
    item-11 house rule claude's minted path already follows).

    ONE persisted form on every OS: ``~/`` + the home-relative rest with FORWARD slashes —
    claude's minted ``~/.claude/projects/…`` form, which `_untilde` (and plain
    ``os.path.expanduser``) reads back on every OS. On POSIX that is byte-identical to what
    this always produced; on Windows it replaces the ``~\AppData\…`` the OS separator gave.
    The home match is case- and separator-insensitive where the OS is (``normcase``: identity
    on POSIX), since Windows hands out ``C:\Users\x\…`` and ``C:\Users\x/…`` alike. A path
    outside the home is persisted as given."""
    home = _path.expanduser("~")
    if _path.normcase(path).startswith(_path.normcase(home) + _path.sep):
        return "~/" + path[len(home) + 1:].replace(_path.sep, "/")
    return path


def _untilde(path: str) -> str:
    """The registry's persisted path back to a NATIVE absolute path — `_tilde`'s inverse.
    Exactly ``os.path.expanduser`` on POSIX; on Windows the ``~/`` form's forward slashes
    become the OS separator too, so a re-read path compares equal to the one discovery
    found."""
    path = str(path or "")
    if path.startswith("~/"):
        path = "~" + path[1:].replace("/", _path.sep)
    return _path.expanduser(path)


def _held_dir_re(store: tuple, session: str, pathmod=None) -> "re.Pattern":
    r"""The declared on-disk shape of a per-session store dir as a matchable absolute-path
    piece: ``<abs>/<store…>/<bucket>/<session>`` followed by a separator or the end — group 1
    the session dir, group 2 its name. ``store`` is the literal path components, ``session``
    a regex in which ``<N>`` stands for "any character but a separator".

    Separators are the OS path module's own (``/`` alone on POSIX; ``\`` and ``/`` on Windows,
    where psutil reports ``C:\Users\…``), and a drive letter may lead only where the path
    module has drives — so on POSIX the pattern matches exactly what kimi's and grok's
    ``^/…`` literals always did."""
    pathmod = pathmod or _path
    seps = re.escape(pathmod.sep + (pathmod.altsep or ""))
    sep, not_sep = f"[{seps}]", f"[^{seps}]"
    drive = "(?:[A-Za-z]:)?" if pathmod.splitdrive("C:" + pathmod.sep)[0] else ""
    root = sep.join(re.escape(part) for part in store)
    return re.compile(rf"^({drive}{sep}.*{sep}{root}{sep}{not_sep}+{sep}"
                      rf"({session.replace('<N>', not_sep)}))(?:{sep}|$)")


def _epoch(value):
    """Best-effort epoch seconds out of a local ISO string or an already-numeric stamp."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None

def _ordered_subsequence(needle, haystack) -> bool:
    """Every needle item found in the haystack in order — the coordinator's own
    ledger-alignment relation, at bind time. An unrelated haystack entry (a mid-turn steer
    the file recorded as subtyped, or any send the file does not carry) is scanned past; a
    needle entry with no counterpart fails the whole check."""
    it = iter(haystack)
    return all(any(want == have for have in it) for want in needle)
