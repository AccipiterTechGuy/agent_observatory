"""Pane → minted provider session, durably — the identity half of the provider transcript source.

THE CARD THIS SERVES. The 2026-08-07 operator decision orders claude's Conversation to come from
the vendor JSONL with the screen kept as a control; the 2026-08-14 extension adds codex to the
same setting. The measured blocker was BINDING: nothing in any vendor file names a pty, and
prompt-matching leaves ~15% of sessions unbindable — this system manufactures its own worst case
(`hi` to every CLI, by design). For claude this module is the other way around the problem: we
MINT the session id at spawn (`claude --session-id <uuid4>`), so the transcript path is fully
determined before the first byte is exchanged and the binder is never asked to guess.
`vendor_binding` stays untouched for everything that was not spawned this way.

CODEX, KIMI AND QWEN HAVE NO MINT FLAG (codex verified 2026-08-14 on 0.147.0: resume/fork by id,
nothing else; kimi probed the same day on 0.34.0: `-S <fresh-id>` exits 1 "Session not found";
qwen probed the same day on 0.21.10: `-c/--continue` and `-r/--resume` are resume-only, nothing
assigns a fresh id at spawn). OPENCODE IS THE SAME POSITION (probed 2026-08-15 on 1.18.16:
`-c/--continue`, `-s/--session <id>` and `--fork` all name a PRE-EXISTING session; `opencode run
--session <fresh-id>` exits "Session not found" and creates nothing) — with one twist: its store
is ONE SQLite DB for every session, so open-fd discovery names the STORE (the pane's process
holds `opencode.db` open from start, measured) and the ledger prompt binder names the SESSION,
over the DB's own narrowed rows (cwd, pane-lifetime, no subagents). HERMES IS THE SAME POSITION
A STORE FURTHER (probed 2026-08-15 on v0.16.0: `--resume/-r SESSION` and `--continue/-c [name]`
are resume-only, ids auto-minted timestamps): one `state.db` for every session too, but its
session rows carry the launch cwd and a first-turn `started_at`, so the fd names the STORE and
the cwd+window narrowing names the SESSION — no prompts (the card's prescription), with child
sessions (`parent_session_id`) and sessions already bound to another pane excluded.
ANTIGRAVITY IS BOUND BY ITS OWN HOOK CHANNEL (re-audit rework #1: the card's probe found agy
holds NEITHER transcript_full.jsonl NOR its brain dir open — so prescription (b) is the
channel: a SessionStart-class hook, merged into `~/.gemini/config/hooks.json` at plan time by
`antigravity_hook.ensure_hook_installed`, whose payload carries `conversationId` +
`transcriptPath` verbatim and is appended to THIS pane's ledger (named by `AGY_HOOK_LEDGER` in
the spawn env, minted below) — with the launch-time `/hooks` canary that must pass, else a
visible screen fallback. The presence lock it holds from the first turn
(`presence/<conversationId>.lock`, measured live) corroborates the hook's id and re-verifies
the binding at restart; agy has NO mint flag (probed 2026-08-15 on 1.1.13: `-c/--continue` and
`--conversation <id>` are resume-only, nothing mints).
GROK HAS ONE —
`-s/--session-id <UUID>` starts a NEW conversation
(verified on 0.2.103's `--help`) — and the gated grok card's binding prescription is STILL the
discovery track (open-fd first, ledger binder fallback, ambiguity refused, never newest-wins),
so grok is planned PENDING like the other four,
so their records are planned PENDING here — empty session_uuid/transcript_path — and BOUND
after spawn by
the coordinator's discovery branch: the transcript the pane's own process tree advertises
(codex's held rollout file / thread-writer lock; kimi's session dir, held transiently while it
writes; qwen's chat JSONL, held transiently while it flushes; grok's session dir — the chat
JSONL, its `.lock` sidecar and events.jsonl all naming the one uuidv7 dir; opencode's held
`opencode.db`, which names the STORE — the session inside it is the ledger binder's call over
the DB's narrowed rows; hermes' held `state.db` — the STORE, the session inside it named by the
cwd+window narrowing), or the ledger
prompt binder as
fallback (AMBIGUOUS/UNBINDABLE = permanent
visible screen fallback, never a guess). `mark_bound` persists the verdict; from then on the
record is indistinguishable from a minted one.

WHY A SEPARATE FILE FROM `pane_registry.json`. That registry maps live-pane identity → chat id and
THINS itself against the live pane set (`_thin_and_prune` drops unknown keys and stale entries on
every save). This record must do neither: the pane→uuid binding must survive an observatory
restart unchanged (the coordinator re-reads it to find its files), and its fields are this card's,
not that schema's. Same directory, same atomic writer, different lifecycle.

NOT a vendor_*.py module — deliberately. The vendor family is AST-frozen read-only
(`tests/test_vendor_is_binding_only.py` globs `vendor_*.py`); this module writes a file, so it
lives outside that namespace and the family's contract is untouched.

WHO WRITES. `observatory/actions.spawn_agent_pane` calls `plan_spawn` (decide, pure) before the
ptyd spawn and `record_spawn` (persist) after it — actions.py itself is banned from filesystem
mutation by `runtime/guard.py`, so the write lives here, in a writer package. The coordinator
later flips `effective_source`/`fallback_reason`/`health` through the mark_* doors below.

THE NO-SWITCHING RULE, MECHANISED. The operator setting is read ONCE, inside `plan_spawn`. A
pane's record never re-reads it: a pane spawned under "screen" is simply absent here (byte-for-
byte today's behaviour), and a pane spawned under "provider" keeps its record even if the setting
flips back a second later.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid as _uuid

from common.atomic import atomic_write_text

from . import store as _store
from .timekeeper import now_local_iso
from .vendor_ingest import FORMATS

log = logging.getLogger(__name__)

_REGISTRY_NAME = "provider_sessions.json"

#: RETIRED ROWS LIVE IN THEIR OWN APPEND-ONLY FILE (capacity card 2, train run 2026-11-21_0001).
#: ``provider_sessions.json`` held every pane ever spawned — on the live box 1,553 of 1,580 rows
#: were retired — and every ``mark_*`` transition rewrote the whole file with fsync, while every
#: GC sweep walked all of it. A retired row never changes again (first retirement wins; nothing
#: un-retires a row in place — a recycled pane id gets a fresh ACTIVE row), so it moves here, one
#: JSON object per line, the moment it retires. The active file then holds only live provider
#: panes and stays small however many panes have ever run.
#:
#: EVERY READER OF A RETIRED ROW READS BOTH FILES through the doors below: ``lookup`` (closed
#: sessions, the close/crash lifecycle's "already retired?" resurrection check, the provider-source
#: payload) answers from the active file first and the retired file second; ``pane_records`` (the
#: kimi/qwen/opencode binders' claimed-session sets — a retired session must never be re-bound to a
#: new pane) is the union. ``provider_panes`` and the GC sweep only ever wanted live rows.
#:
#: CRASH ORDER: a retirement APPENDS the retired row (fsynced) before it rewrites the active file
#: without it. A crash between the two leaves the row in both files, identical; readers prefer the
#: active copy (which is the same retired row), and the next registry write notices the retired
#: copy already on disk and only drops it from the active file. Nothing is ever lost or duplicated.
#: A file written before this card still carries retired rows inline; they read exactly as before
#: and migrate on the next registry write.
_RETIRED_NAME = "provider_sessions_retired.jsonl"

# Every writer below performs a load -> mutate -> atomic replace transaction. Atomic replacement
# protects readers from a torn FILE, but it does not protect two observatory worker threads from
# both loading revision N and letting the later save erase the earlier transition. Close and the
# archiver genuinely run in separate ``asyncio.to_thread`` workers, so this lock is the terminal
# retirement guarantee inside one service process. RLock keeps the small shared ``_update`` helper
# composable without creating a second lock order.
_REGISTRY_LOCK = threading.RLock()

#: Spawn-argv flags that mean the session identity is NOT ours to mint: an operator spawn-command
#: override (Settings → Agent spawn commands) can legitimately carry any of these, and appending a
#: second identity flag to such an argv would either crash the CLI or silently fork its history.
#: Such a pane is OUT OF SCOPE by the card's own rule: it uses screen, labelled, not silently.
_IDENTITY_FLAGS = ("--session-id", "--resume", "--continue", "-r", "-c")

#: codex's identity-owning SUBCOMMANDS (there is no identity FLAG to detect — `codex --help`,
#: 0.147.0, offers `resume`/`fork` by id and no way to assign a fresh session id at spawn, which
#: is also why codex gets NO mint below). An argv carrying one resumes or forks a PRE-EXISTING
#: session: the pane is out of scope, permanently screen, labelled — same rule as claude's flags.
_CODEX_IDENTITY_TOKENS = ("resume", "fork")

#: kimi's identity-owning FLAGS (there is no mint: `kimi -S <fresh-id>` exits 1 "Session not
#: found" — probed live 2026-08-14 on 0.34.0; `-S/--session [id]`, `-c/--continue` and the
#: undocumented `-r` alias the resume hint prints all name a PRE-EXISTING session). An argv
#: carrying one owns the pane's session identity: out of scope, permanently screen, labelled —
#: same rule as claude's flags and codex's subcommands.
_KIMI_IDENTITY_TOKENS = ("-S", "--session", "-c", "--continue", "-r", "--resume")

#: qwen's identity-owning FLAGS (there is no mint: `qwen --help` on 0.21.10 — the FULL option
#: list, `qwen sessions --help` included — offers nothing to assign a fresh session id at
#: spawn; `-c/--continue` resumes the project's most recent session and `-r/--resume [id]`
#: names a specific PRE-EXISTING one — probed live 2026-08-14). An argv carrying one owns the
#: pane's session identity: out of scope, permanently screen, labelled — same rule as the
#: other three CLIs' tokens.
_QWEN_IDENTITY_TOKENS = ("-c", "--continue", "-r", "--resume")

#: grok's identity-owning FLAGS. grok 0.2.103 DOES have a mint (`-s/--session-id <UUID>`
#: starts a NEW conversation under that id — verified on `grok --help` 2026-08-14), and the
#: gated grok card still prescribes the DISCOVERY track (open-fd first, ledger binder
#: fallback, ambiguity refused — never a mint): the flag's existence changes nothing here,
#: but an argv CARRYING one of these owns the pane's session identity — `-c/--continue` and
#: `-r/--resume` name pre-existing sessions, `-s/--session-id` pins a new one,
#: `--fork-session` renames a resumed one. Out of scope, permanently screen, labelled — same
#: rule as the other four CLIs' tokens.
_GROK_IDENTITY_TOKENS = ("-c", "--continue", "-r", "--resume", "-s", "--session-id",
                         "--fork-session")

#: grok's value-taking SHORT flags also parse in the ATTACHED spelling — verified live on
#: 0.2.103 (2026-08-14, this card's rework #1): `-s<uuid>` and `-r<id>` run (exit 0), an
#: unknown attached short exits 2, and `-c` takes no value so `-cfoo` is invalid there. An
#: operator override can legitimately use the attached spelling, and it owns the session
#: identity exactly like the spaced one — the out-of-scope gate must see all three
#: spellings: exact (`-s <uuid>`), `=`-joined (`--session-id=<uuid>`), attached (`-s<uuid>`).
#: (codex/kimi/qwen's attached-short behaviour is unprobed — not this card's scope.)
_GROK_ATTACHED_SHORT = ("-r", "-s")

#: opencode's identity-owning FLAGS (there is no mint: `opencode --help` on 1.18.16 offers
#: `-c/--continue` — the last session, `-s/--session <id>` — a PRE-EXISTING one, and
#: `--fork` — fork on continue; probed live 2026-08-15: `opencode run --session <fresh-id>`
#: exits `Session not found` and creates nothing). An argv carrying one owns the pane's session
#: identity: out of scope, permanently screen, labelled — same rule as the other five CLIs'
#: tokens. (`opencode attach <url>`/`run`/`import` are subcommands, not plain-TUI spawns — the
#: pane kinds this registry governs never carry them; the attached-short spelling is unprobed,
#: same position as codex/kimi/qwen.)
_OPENCODE_IDENTITY_TOKENS = ("-c", "--continue", "-s", "--session", "--fork")

#: hermes' identity-owning FLAGS (there is no mint: `hermes --help` on v0.16.0 offers
#: `--resume/-r SESSION` — a PRE-EXISTING session by ID or title — and `--continue/-c [name]` —
#: by name, or the most recent; session ids are auto-minted `YYYYMMDD_HHMMSS_uuid6`). An argv
#: carrying one owns the pane's session identity: out of scope, permanently screen, labelled —
#: same rule as the other five CLIs' tokens.
_HERMES_IDENTITY_TOKENS = ("-c", "--continue", "-r", "--resume")

#: hermes' value-taking SHORT flags also parse in the ATTACHED spelling — argparse mechanics on
#: v0.16.0's own parser (`hermes_cli/_parser.py`): `-r/--resume` takes a value, so `-r<id>`
#: parses as `-r <id>`; `-c/--continue` is `nargs="?"`, so `-c<name>` parses as `-c <name>` (and
#: a bare `-c` is the most-recent resume — owned identity either way). No other hermes short flag
#: begins with `c` or `r` (`-z -m -t -r -c -w -s -V` is the full set), so the attached-prefix
#: match has no false positive. grok's rework rule on hermes' parser: the out-of-scope gate must
#: see all three spellings — exact, `=`-joined, attached.
_HERMES_ATTACHED_SHORT = ("-c", "-r")

#: antigravity's identity-owning FLAGS (there is no mint: `agy --help` on 1.1.13 — probed
#: 2026-08-15 — offers `-c`/`--continue`, the MOST RECENT conversation, and `--conversation <id>`,
#: a PRE-EXISTING one by id; nothing assigns a fresh conversation id at spawn). An argv carrying
#: one owns the pane's conversation identity: out of scope, permanently screen, labelled — same
#: rule as the other six CLIs' tokens. (`-c` takes no value, so there is no attached spelling;
#: `--conversation=<id>` is covered by the `=`-joined branch.)
_ANTIGRAVITY_IDENTITY_TOKENS = ("-c", "--continue", "--conversation")

#: Sources the `chat_history.transcript_source` setting governs. claude gets a MINTED session id
#: (the flag exists); codex, kimi, qwen, grok, opencode, hermes and antigravity get
#: pending-fd-discovery
#: records (the first
#: three have no mint — kimi's
#: wire store moved to ~/.kimi-code/sessions with the 2026-07-21 CLI migration, measured; grok
#: HAS one and the gated card prescribes discovery anyway; opencode 1.18.16 has none either —
#: probed 2026-08-15 — and its store is one SQLite DB for every session, so its fd discovery
#: names the STORE and the ledger prompt binder names the session; hermes v0.16.0 has none —
#: probed 2026-08-15 — and its store is also one SQLite DB for every session, but its session
#: rows carry the launch cwd and a first-turn `started_at`, so the fd names the STORE and the
#: cwd+window narrowing names the session, no prompts needed; agy 1.1.13 has none — probed
#: 2026-08-15 — and its fd evidence names the CONVERSATION directly: the pane's agy holds
#: `~/.gemini/antigravity-cli/presence/<conversationId>.lock` from the first turn until exit,
#: measured live on this card's two-pane probe) — hermes joined the track
#: on 2026-08-15, antigravity the same day, on the same card family. Every other CLI: untouched,
#: screen
#: forever.
_GOVERNED = ("claude", "codex", "kimi", "qwen", "grok", "opencode", "hermes", "antigravity")

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def registry_path():
    return _store._safe(_REGISTRY_NAME)


def retired_path():
    """The append-only retired-row file (see ``_RETIRED_NAME``)."""
    return _store._safe(_RETIRED_NAME)


def transcript_path_for(cwd: str, session_uuid: str) -> str:
    """The fully-determined vendor transcript path for a minted session.

    ``~/.claude/projects/<slug>/<uuid>.jsonl`` — the slug transform is `vendor_ingest`'s, measured
    exact for all 243 (cwd, dirname) pairs on this box, NOT re-derived here. Returned with ``~``
    UNEXPANDED so the record never persists the username (item-11 house rule); expand at read time.
    """
    fmt = FORMATS["claude"]
    scoped = fmt.scoped(cwd)          # ".claude/projects/<slug>/*.jsonl" or None
    if not scoped:
        return ""
    return "~/" + scoped.replace("*.jsonl", f"{session_uuid}.jsonl")


def _transcript_source() -> str:
    """The operator setting, read fail-safe: any hiccup reads as "screen" (today's behaviour)."""
    try:
        from operator_settings import store as _settings
        return _settings.chat_transcript_source()
    except Exception:  # noqa: BLE001 — a settings problem must never break a spawn
        return "screen"


def plan_spawn(agent: str, argv: list, cwd: str) -> dict | None:
    """Decide, BEFORE the ptyd spawn, whether this pane is governed by the provider source.

    Returns ``None`` for the do-nothing case (not a governed CLI, or the setting is "screen" at
    this moment) — the spawn proceeds byte-for-byte as today. Otherwise returns::

        {"extra_argv": [...], "record": {...}}

    where ``extra_argv`` is appended to the spawn argv (empty when the argv already carries an
    identity flag — that pane is out of scope and its record SAYS so) and ``record`` is what
    `record_spawn` persists once the pane id exists. Never raises.

    claude's identity is MINTED here (`--session-id <uuid4>`): the transcript path is fully
    determined before the first byte. codex, kimi, qwen, opencode, hermes and antigravity HAVE
    no mint flag (codex
    verified 2026-08-14 on 0.147.0; kimi probed the same day on 0.34.0 — `-S` is resume-only;
    qwen probed the same day on 0.21.10 — `-c`/`-r` are resume-only; opencode probed 2026-08-15
    on 1.18.16 — `-c`/`-s`/`--fork` resume-only; hermes probed 2026-08-15 on v0.16.0 —
    `-r`/`--resume` and `-c`/`--continue` resume-only; agy probed 2026-08-15 on 1.1.13 —
    `-c`/`--continue` and `--conversation` resume-only); grok HAS one
    (`-s/--session-id`, 0.2.103) and the gated card prescribes discovery anyway,
    so their plan appends NOTHING and records a PENDING binding — empty
    session_uuid/transcript_path
    — which the coordinator's discovery branch resolves after spawn (open-fd enumeration of the
    pane's process tree, ledger prompt binder as the fallback), persisting the outcome through
    `mark_bound`. The record exists from spawn so the sweep demotes the screen writer
    immediately and the no-switching rule holds in both directions.
    """
    try:
        agent = str(agent or "").strip().lower()
        if agent not in _GOVERNED:
            return None
        if _transcript_source() != "provider":
            return None
        record = {
            "cli": agent,
            "requested_source": "provider",
            "cwd": str(cwd or ""),
            "minted_at": now_local_iso(),
            # The SUB-SECOND mint, epoch seconds (`time.time()` — the same clock hermes stamps
            # session `started_at` from). `minted_at` above is second-precision display
            # (`now_local_iso` truncates); hermes' binding window reads THIS field so a session
            # created earlier in the same displayed second is still correctly BEFORE the pane's
            # lifetime (audit rework #2). Additive: the other lanes keep reading `minted_at`.
            "minted_epoch": time.time(),
            "health": {"stopped": False, "diagnostic": ""},
            "first_reply_written": False,
        }
        if agent in ("codex", "kimi", "qwen", "grok", "opencode", "hermes", "antigravity"):
            tokens = {"codex": _CODEX_IDENTITY_TOKENS, "kimi": _KIMI_IDENTITY_TOKENS,
                      "qwen": _QWEN_IDENTITY_TOKENS, "grok": _GROK_IDENTITY_TOKENS,
                      "opencode": _OPENCODE_IDENTITY_TOKENS,
                      "hermes": _HERMES_IDENTITY_TOKENS,
                      "antigravity": _ANTIGRAVITY_IDENTITY_TOKENS}[agent]
            attached = {"grok": _GROK_ATTACHED_SHORT,
                        "hermes": _HERMES_ATTACHED_SHORT}.get(agent, ())
            carried = sorted({tok for tok in tokens for a in argv
                              if a == tok or str(a).startswith(tok + "=")
                              or (tok in attached
                                  and str(a).startswith(tok) and len(str(a)) > len(tok))})
            if carried:
                # `codex resume`/`fork`, kimi's `-S`/`-c`/`-r`, qwen's `-c`/`-r`, grok's
                # `-c`/`-r`/`-s`/`--fork-session` (attached spellings `-r<id>`/`-s<uuid>`
                # included — grok's parser accepts them, measured), hermes' `-r`/`-c`
                # (attached spellings `-r<id>`/`-c<name>` included — argparse accepts them
                # on v0.16.0's own parser), agy's `-c`/`--continue`/`--conversation`
                # (probed on 1.1.13's `--help` — all resume-only): the argv owns
                # this pane's
                # session identity. PERMANENT screen, visibly — claude's identity-flag rule,
                # on each CLI's own vocabulary.
                record.update({"session_uuid": "", "transcript_path": "",
                               "effective_source": "screen",
                               "fallback_reason": "spawn_argv_carries_identity_flag:"
                                                  + ",".join(carried)})
            else:
                # Pending discovery: the coordinator binds the transcript the pane's own
                # process tree advertises (codex's held rollout/lock; kimi's session dir, held
                # transiently mid-write; qwen's chat JSONL, held transiently mid-flush;
                # grok's session dir — the chat JSONL, its `.lock` sidecar, events.jsonl all
                # name the one dir; opencode's held `opencode.db` — the STORE, with the session
                # named by the ledger binder over the DB's narrowed rows; hermes' held
                # `state.db` — the STORE, with the session named by the store's own
                # cwd+first-turn-window narrowing, no prompts needed) or, for antigravity, the
                # SessionStart HOOK payload's own conversationId + transcriptPath, written to
                # this pane's hook ledger (the card's channel; the pane's held
                # `presence/<id>.lock` corroborates), or the
                # ledger binder's verdict, and marks it durably.
                record.update({"session_uuid": "", "transcript_path": "",
                               "effective_source": "provider", "fallback_reason": "",
                               "binding": "pending", "binding_clock_version": 1})
            if agent == "antigravity" and not carried:
                # ANTIGRAVITY'S BINDING CHANNEL IS THE HOOK (the card's prescription (b),
                # re-audit rework #1): the SessionStart hook writes conversationId +
                # transcriptPath to THIS pane's ledger, named by AGY_HOOK_LEDGER in the pane's
                # spawn env (a scrub-safe name — OBSERVATORY_* is stripped by both layers).
                # Install FIRST (merge-only, idempotent, never clobbers — a defect here reads
                # as "not installed" and the discovery canary fails VISIBLY), then mint the
                # token the ledger file is named by; the record carries the token, the env
                # carries the path, and discovery joins them.
                from . import antigravity_hook
                antigravity_hook.ensure_hook_installed()
                token = _uuid.uuid4().hex
                record["hook_token"] = token
                return {"extra_argv": [], "record": record,
                        "extra_env": {antigravity_hook.LEDGER_ENV_VAR:
                                      str(antigravity_hook.ledger_path_for(token))}}
            return {"extra_argv": [], "record": record}
        carried = sorted({flag for flag in _IDENTITY_FLAGS for a in argv
                          if a == flag or str(a).startswith(flag + "=")})
        if carried:
            # An operator override owns this pane's session identity (--resume / --session-id /
            # …). PERMANENT screen, visibly: requested provider, got screen, and here is why.
            record.update({"session_uuid": "", "transcript_path": "",
                           "effective_source": "screen",
                           "fallback_reason": "spawn_argv_carries_identity_flag:"
                                              + ",".join(carried)})
            return {"extra_argv": [], "record": record}
        minted = str(_uuid.uuid4())
        record.update({"session_uuid": minted,
                       "transcript_path": transcript_path_for(cwd, minted),
                       "effective_source": "provider",
                       "fallback_reason": "", "binding_clock_version": 1})
        return {"extra_argv": ["--session-id", minted], "record": record}
    except Exception:  # noqa: BLE001 — the spawn must survive any defect here
        log.exception("provider plan_spawn failed — spawning without a minted session")
        return None


# STAT-KEYED PARSE CACHE (capacity card 2026-11-20_0001). The file is ~1.8 MB with ~1,500 retired
# rows, and ``lookup`` runs once per pane on every /api/terminals call (the status lane's provider
# fact), so re-parsing it each time cost ~11 ms of GIL per pane per request. The parse is now
# reused while the file is unchanged.
#
# THE KEY IS READ FROM THE SAME FILE DESCRIPTOR THE BYTES COME FROM (``os.fstat`` on the open
# handle), so the cached parse always belongs to exactly the stat it is filed under: a replace that
# lands between the stat and the read cannot pin old bytes under a new key or new bytes under an
# old one. Every writer here replaces the file atomically (a new inode), and the inode is part of
# the key, so a rewrite is always seen even when size and coarse mtime repeat. The path is part of
# the key too: the chat-history directory is configuration (tests repoint it per test).
#
# THE SNAPSHOT IS SHARED AND NEVER MUTATED. Readers below copy the rows they return; writers get a
# private deep copy from ``_load()`` exactly as they used to get a private fresh parse.
_PARSE_CACHE: dict = {"key": None, "data": None}
_PARSE_CACHE_LOCK = threading.Lock()


def _copy_json(value):
    """Deep copy of a JSON-shaped value (dict/list/scalars) — ~3x faster than copy.deepcopy."""
    if isinstance(value, dict):
        return {k: _copy_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy_json(v) for v in value]
    return value


def _load_shared() -> dict:
    """The parsed registry, served from the stat-keyed cache. READ-ONLY: never mutate it.

    Same answers as the historical fresh parse: a missing/unreadable file or invalid JSON is
    ``{"panes": {}}``; a non-dict ``panes`` value reads as no panes."""
    path = registry_path()
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            key = (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            with _PARSE_CACHE_LOCK:
                if _PARSE_CACHE["key"] == key:
                    return _PARSE_CACHE["data"]
            raw_bytes = fh.read()
    except OSError:
        return {"panes": {}}
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except ValueError:            # invalid JSON or UTF-8 (UnicodeDecodeError is a ValueError)
        data = {"panes": {}}
    else:
        panes = raw.get("panes")
        data = {"panes": panes if isinstance(panes, dict) else {}}
    with _PARSE_CACHE_LOCK:
        _PARSE_CACHE["key"], _PARSE_CACHE["data"] = key, data
    return data


def _load() -> dict:
    """A PRIVATE, mutable copy of the registry (the writers' load -> mutate -> save input)."""
    return {"panes": _copy_json(_load_shared()["panes"])}


def _clear_parse_cache() -> None:
    """Forget the cached parse (tests; never needed for correctness — the key tracks the file)."""
    with _PARSE_CACHE_LOCK:
        _PARSE_CACHE["key"], _PARSE_CACHE["data"] = None, None


# THE RETIRED-ROW INDEX: pane id -> retired row, parsed INCREMENTALLY. The file only ever grows by
# whole appended lines, so the index remembers how far it has read (``offset``, always just after a
# newline) and parses only what was appended since. A different inode or a shorter file (rotated,
# replaced, truncated by hand) is read again from the start. A line that does not parse — a torn
# final append from a crash — is skipped; ``_append_retired`` starts its next write on a fresh line.
# The last line for a pane id wins (a recycled id retired twice). Shared and read-only, like the
# active parse: readers copy what they return.
_RETIRED_CACHE: dict = {"key": None, "offset": 0, "rows": {}}
_RETIRED_CACHE_LOCK = threading.Lock()


def _retired_rows() -> dict:
    """pane id -> retired row from the append-only file. READ-ONLY: never mutate it."""
    path = retired_path()
    with _RETIRED_CACHE_LOCK:
        try:
            fh = open(path, "rb")
        except OSError:
            _RETIRED_CACHE.update(key=None, offset=0, rows={})
            return _RETIRED_CACHE["rows"]
        with fh:
            st = os.fstat(fh.fileno())
            key = (str(path), st.st_dev, st.st_ino)
            if _RETIRED_CACHE["key"] != key or st.st_size < _RETIRED_CACHE["offset"]:
                _RETIRED_CACHE.update(key=key, offset=0, rows={})
            offset = _RETIRED_CACHE["offset"]
            if st.st_size == offset:
                return _RETIRED_CACHE["rows"]
            fh.seek(offset)
            chunk = fh.read(st.st_size - offset)
        end = chunk.rfind(b"\n")
        if end < 0:
            return _RETIRED_CACHE["rows"]        # only a partial line so far: nothing complete
        # Copy-on-write: a reader still holding the previous dict keeps a consistent snapshot.
        rows = dict(_RETIRED_CACHE["rows"])
        for raw in chunk[:end].split(b"\n"):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(row, dict) and str(row.get("pane_id") or "").strip():
                rows[str(row["pane_id"]).strip()] = row
        _RETIRED_CACHE.update(offset=offset + end + 1, rows=rows)
        return rows


def _clear_retired_cache() -> None:
    """Forget the retired index (tests; the key tracks the file, so never needed otherwise)."""
    with _RETIRED_CACHE_LOCK:
        _RETIRED_CACHE.update(key=None, offset=0, rows={})


def _append_retired(rows: list) -> None:
    """Append retired rows, one compact JSON line each, in ONE write + fsync. Caller holds
    ``_REGISTRY_LOCK``."""
    if not rows:
        return
    path = retired_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")) + "\n" for row in rows).encode("utf-8")
    with open(path, "ab") as fh:
        if fh.tell() > 0:
            # A torn last line (a crash mid-append) must not swallow this write's first row.
            with open(path, "rb") as rd:
                rd.seek(-1, os.SEEK_END)
                if rd.read(1) != b"\n":
                    payload = b"\n" + payload
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def _save(data: dict) -> None:
    """Persist a writer's private registry copy: retired rows go to the append-only file (only the
    ones it does not already hold, in one append), then the active file is replaced without them.

    COMPACT JSON (capacity card 2026-11-20_0001): the indented form took ~38 ms to serialise and
    ~25% more bytes to fsync on every mark_* transition, all of it holding the GIL; compact takes
    ~16 ms. Same keys, same order (sorted), same atomic replace — only the whitespace is gone.
    Nothing reads this file as text except to search for a value."""
    panes = data.get("panes") or {}
    retiring = {pid: entry for pid, entry in panes.items()
                if isinstance(entry, dict) and entry.get("retired_at")}
    if retiring:
        held = _retired_rows()
        fresh = []
        for pid, entry in retiring.items():
            row = dict(entry)
            row.setdefault("pane_id", pid)
            if held.get(pid) != row:
                fresh.append(row)
        _append_retired(fresh)
        panes = {pid: entry for pid, entry in panes.items() if pid not in retiring}
    atomic_write_text(registry_path(), json.dumps(
        {"panes": panes}, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def record_spawn(pane_id: str, record: dict, *, session_started_at=None) -> None:
    """Persist a planned record under the freshly-minted pane id. Never raises (a registry write
    failure must not kill a spawn that already succeeded — the pane simply stays screen-sourced,
    which is the fail-safe direction)."""
    try:
        pane_id = str(pane_id or "").strip()
        if not pane_id or not isinstance(record, dict):
            return
        with _REGISTRY_LOCK:
            data = _load()
            entry = dict(record, pane_id=pane_id)
            if session_started_at not in (None, ""):
                # ptyd's created_at is the concrete session-instance identity.  New records carry it
                # from spawn so GC can distinguish a genuinely live row from a (defensive) recycled
                # pane id.  Old records remain compatible and compare by pane id alone.
                entry["session_started_at"] = session_started_at
            for key in ("retired_at", "retire_reason", "gc_missing_since",
                        "gc_missing_sweeps"):
                entry.pop(key, None)
            data["panes"][pane_id] = entry
            _save(data)
    except Exception:  # noqa: BLE001
        log.exception("provider record_spawn(%s) failed — pane stays on the screen path", pane_id)


def lookup(pane_id: str) -> dict | None:
    """The durable record for a pane, or None. None means SCREEN — hand-started panes, other
    CLIs, and every pane spawned while the setting was "screen" are simply not here.

    Reads BOTH files: the active row first, then the retired one (closed panes, the lifecycle's
    "already retired?" check). An active row wins — it is the newer instance of a recycled id."""
    pane_id = str(pane_id or "").strip()
    entry = _load_shared()["panes"].get(pane_id)       # active FIRST (see ``pane_records``)
    if not isinstance(entry, dict):
        entry = _retired_rows().get(pane_id)
    return _copy_json(entry) if isinstance(entry, dict) else None


def provider_panes() -> dict:
    """pane_id -> record for every pane whose effective source is still "provider"."""
    return {pid: _copy_json(rec) for pid, rec in _load_shared()["panes"].items()
            if isinstance(rec, dict) and rec.get("effective_source") == "provider"
            and not rec.get("retired_at")}


def pane_records() -> dict:
    """pane_id -> record for EVERY governed pane, any effective source — the kimi binder's
    sibling-overlap surface (the 2026-08-15 mis-bind card: a bind must see the other same-cwd
    panes minted in its window, bound and fallen-back ones included, because their sessions'
    lazily-flushed wires are exactly what a one-tick candidate scan cannot)."""
    # READ ORDER IS LOAD-BEARING: the active file FIRST, then the retired file. A retirement
    # appends the row to the retired file before it rewrites the active file without it, so a
    # row moving between the two reads is in the active snapshot (read before the rewrite) or in
    # the retired one (read after the append) — never in neither. Reading the retired file first
    # could miss a row retired in between, and a binder would treat that pane's vendor session as
    # unclaimed (audit, rework #1). ``lookup`` keeps the same order.
    active = _load_shared()["panes"]
    retired = _retired_rows()
    out = {pid: _copy_json(rec) for pid, rec in retired.items() if isinstance(rec, dict)}
    out.update({pid: _copy_json(rec) for pid, rec in active.items() if isinstance(rec, dict)})
    return out


def mark_retired(pane_id: str, reason: str, *, session_started_at=None) -> dict | None:
    """Durably stop provider scheduling while retaining the full forensic record.

    Retirement is deliberately orthogonal to ``effective_source``: closed-session readers still
    need to know that the preserved Markdown came from the provider lane, and bind/collision
    forensics still need the original path and session UUID.  The scheduler alone interprets
    ``retired_at`` as terminal.  First transition wins, so a close/GC race logs once and cannot
    replace the more specific reason later.
    """
    return mark_retired_many([(pane_id, reason, session_started_at)]).get(
        str(pane_id or "").strip())


# GROUP COMMIT. Concurrent retirements — K panes closed by K requests at once, each from its own
# worker thread — queue here, and whoever reaches the registry lock first retires EVERY queued pane
# in one write; the others find their answer ready when the lock reaches them. No caller waits
# longer than it would have for its own write, and K closes cost one rewrite instead of K.
_RETIRE_QUEUE: list = []
_RETIRE_QUEUE_LOCK = threading.Lock()


def mark_retired_many(items) -> dict:
    """Retire several panes in ONE registry transaction: one append of the retired rows and one
    rewrite of the active file, however many panes (a bulk close or a GC sweep retiring K panes
    used to pay K full rewrites + fsyncs). Concurrent calls are group-committed (see above).

    ``items``: ``(pane_id, reason, session_started_at)`` tuples. Returns ``{pane_id: row or
    None}`` with exactly ``mark_retired``'s per-pane answer: the retired row (an already retired
    pane keeps its first row — first transition wins), or None for a pane with no record."""
    items = list(items or ())
    slot = {"items": items, "done": False, "result": None, "error": None}
    with _RETIRE_QUEUE_LOCK:
        _RETIRE_QUEUE.append(slot)
    with _REGISTRY_LOCK:
        if not slot["done"]:
            with _RETIRE_QUEUE_LOCK:
                batch, _RETIRE_QUEUE[:] = list(_RETIRE_QUEUE), []
            try:
                results = _retire_locked([item for entry in batch for item in entry["items"]])
            except Exception as exc:  # noqa: BLE001 — every caller in the batch sees the failure
                for entry in batch:
                    entry["error"], entry["done"] = exc, True
            else:
                for entry in batch:
                    entry["result"] = {
                        key: results.get(key) for key in
                        (str(pane_id or "").strip() for pane_id, _r, _s in entry["items"])}
                    entry["done"] = True
    if slot["error"] is not None:
        raise slot["error"]
    return slot["result"]


def _retire_locked(items) -> dict:
    """The retirement transaction itself (one load, one append, one rewrite)."""
    out: dict = {}
    newly = []
    with _REGISTRY_LOCK:
        data = _load()
        held = None
        changed = False
        for pane_id, reason, session_started_at in items or ():
            pane_id = str(pane_id or "").strip()
            reason = str(reason or "provider_retired")
            entry = data["panes"].get(pane_id)
            if not isinstance(entry, dict):
                if held is None:
                    held = _retired_rows()
                row = held.get(pane_id)
                out[pane_id] = dict(row) if isinstance(row, dict) else None
                continue
            if entry.get("retired_at"):
                out[pane_id] = dict(entry)
                continue
            if session_started_at not in (None, "") \
                    and entry.get("session_started_at") in (None, ""):
                entry["session_started_at"] = session_started_at
            entry["retired_at"] = now_local_iso()
            entry["retire_reason"] = reason
            entry.pop("gc_missing_since", None)
            entry.pop("gc_missing_sweeps", None)
            out[pane_id] = dict(entry)
            newly.append((pane_id, reason))
            changed = True
        if changed:
            _save(data)
    for pane_id, reason in newly:
        log.info("provider pane %s RETIRED: %s", pane_id, reason)
    return out


def _record_age_seconds(record: dict, now_epoch: float) -> float:
    """Best available record age, fail-safe for old rows without a sub-second mint."""
    minted_epoch = record.get("minted_epoch")
    if isinstance(minted_epoch, (int, float)) and not isinstance(minted_epoch, bool):
        return max(0.0, float(now_epoch) - float(minted_epoch))
    for key in ("minted_at", "session_started_at"):
        value = record.get(key)
        if value in (None, ""):
            continue
        try:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                stamp = float(value)
            else:
                from datetime import datetime
                stamp = datetime.fromisoformat(str(value)).timestamp()
            return max(0.0, float(now_epoch) - stamp)
        except (TypeError, ValueError, OSError):
            continue
    # A legacy row with no usable birth stamp cannot be proven 30 seconds old.  It remains a
    # candidate until another lifecycle door supplies identity rather than being retired on doubt.
    return 0.0


def reconcile_live_panes(panes, *, now_epoch=None, min_age_s: float = 30.0) -> dict:
    """Advance the durable two-sweep missing-pane candidates.

    This function does not retire rows itself: the lifecycle orchestrator must perform the final
    provider-source read/hold park first.  It returns pane ids that have earned that finalization.
    A caller must invoke it only after a positively successful ptyd enumeration; an unreadable
    enumeration is not an empty one.
    """
    now_epoch = time.time() if now_epoch is None else float(now_epoch)
    live = {}
    for row in panes or []:
        if not isinstance(row, dict):
            continue
        pane_id = str(row.get("pane_id") or row.get("addr") or "").strip()
        if pane_id:
            live[pane_id] = row
    with _REGISTRY_LOCK:
        data = _load()
        changed = False
        retire = []
        candidates = []
        for pane_id, entry in data["panes"].items():
            if not isinstance(entry, dict) or entry.get("effective_source") != "provider" \
                    or entry.get("retired_at"):
                continue
            row = live.get(pane_id)
            record_started = entry.get("session_started_at")
            row_started = (row or {}).get("created_at")
            same_instance = row is not None and (
                record_started in (None, "") or row_started in (None, "")
                or str(record_started) == str(row_started))
            if same_instance:
                if "gc_missing_sweeps" in entry or "gc_missing_since" in entry:
                    entry.pop("gc_missing_sweeps", None)
                    entry.pop("gc_missing_since", None)
                    changed = True
                continue
            sweeps = max(0, int(entry.get("gc_missing_sweeps") or 0)) + 1
            entry["gc_missing_sweeps"] = sweeps
            if not entry.get("gc_missing_since"):
                entry["gc_missing_since"] = now_local_iso()
            changed = True
            candidates.append(pane_id)
            if sweeps >= 2 and _record_age_seconds(entry, now_epoch) >= float(min_age_s):
                retire.append(pane_id)
        if changed:
            _save(data)
    return {"candidates": candidates, "retire": retire}


def _update(pane_id: str, mutate) -> dict | None:
    with _REGISTRY_LOCK:
        data = _load()
        entry = data["panes"].get(str(pane_id or "").strip())
        if not isinstance(entry, dict) or entry.get("retired_at"):
            return None
        mutate(entry)
        _save(data)
        return dict(entry)


def mark_fallback(pane_id: str, reason: str) -> dict | None:
    """Binding failed BEFORE the first reply was written: this pane is screen, permanently.

    The record survives (requested_source stays "provider") so the payload can say what was
    asked for, what it got, and why — visibility is the card's own acceptance line.
    """
    def _mutate(entry):
        entry["effective_source"] = "screen"
        entry["fallback_reason"] = str(reason or "binding_failed")
        entry.pop("binding_pending_reason", None)   # the terminal reason supersedes the wait
        entry.pop("hold_reason", None)              # screen owns the Conversation now
    out = _update(pane_id, _mutate)
    if out is not None:
        log.warning("provider pane %s FELL BACK to screen: %s", pane_id, reason)
    return out


def mark_health_stop(pane_id: str, diagnostic: str) -> dict | None:
    """The format-health gate tripped AFTER replies were written: stop writing, keep what is
    there, surface the diagnostic. The pane stays "provider" (its written turns are still the
    Conversation); it just stops growing — never guess past a shape change."""
    def _mutate(entry):
        entry["health"] = {"stopped": True, "diagnostic": str(diagnostic or "")}
    out = _update(pane_id, _mutate)
    if out is not None:
        log.warning("provider pane %s HEALTH-STOPPED: %s", pane_id, diagnostic)
    return out


def mark_binding_pending(pane_id: str, reason: str) -> None:
    """Persist WHY an unbound pane is still unbound — the 2026-08-15 mis-bind card's
    visible-pending mandate (`binding_pending:candidates=2,awaiting distinctive prompt`).

    A blank panel with empty diagnostics is a bug even when the refusal itself is right, so
    the coordinator writes the wait's reason here every tick it changes — and ONLY when it
    changes: a steady wait re-asserting the same reason costs no registry write. Applies only
    to a record that is still an unbound provider claimant; bound and fallen-back panes carry
    their own terminal fields and this door leaves them alone. Never raises."""
    try:
        pane_id = str(pane_id or "").strip()
        reason = str(reason or "")
        with _REGISTRY_LOCK:
            data = _load()
            entry = data["panes"].get(pane_id)
            if not isinstance(entry, dict) or entry.get("effective_source") != "provider" \
                    or entry.get("retired_at"):
                return
            # Discovery panes carry no path until they bind. Claude is different: its exact minted
            # path is known at spawn but may not exist until the first accepted turn, so that path
            # must not suppress the same visible-pending contract. A bound discovery pane has its
            # pending reason retired by `mark_bound` and may not acquire another one here.
            if entry.get("transcript_path") and entry.get("cli") != "claude":
                return
            if not reason:
                if "binding_pending_reason" not in entry:
                    return
                entry.pop("binding_pending_reason", None)
                _save(data)
                return
            if entry.get("binding_pending_reason") == reason:
                return
            entry["binding_pending_reason"] = reason
            _save(data)
    except Exception:  # noqa: BLE001 — a visibility write must never stall the tick
        log.exception("provider mark_binding_pending(%s) failed", pane_id)


_BIND_ANCHORS = frozenset(("accepted_submit", "direct_terminal_ledger", "provider_birth"))


def mark_binding_started(pane_id: str, *, started_at: str, anchor: str,
                         input_seq=None) -> dict | None:
    """Open one pane's durable binding window, once.

    ``minted_at`` remains spawn provenance. This timestamp is the first moment binding evidence
    could have existed: a positively accepted sendbox submit, a committed direct-terminal turn,
    or provider birth. First observation wins and survives restart; later doors cannot move the
    clock. The write is skip-if-unchanged, so an idle coordinator sweep costs no registry I/O.
    """
    try:
        pane_id = str(pane_id or "").strip()
        started_at = str(started_at or "").strip()
        anchor = str(anchor or "").strip()
        if not pane_id or not started_at or anchor not in _BIND_ANCHORS:
            return None
        if input_seq is not None and (not isinstance(input_seq, int)
                                      or isinstance(input_seq, bool) or input_seq < 1):
            return None
        with _REGISTRY_LOCK:
            data = _load()
            entry = data["panes"].get(pane_id)
            if not isinstance(entry, dict) or entry.get("effective_source") != "provider" \
                    or entry.get("retired_at"):
                return None
            if entry.get("bind_started_at"):
                return dict(entry)
            entry["bind_started_at"] = started_at
            entry["bind_anchor"] = anchor
            if input_seq is not None:
                entry["bind_input_seq"] = input_seq
            else:
                entry.pop("bind_input_seq", None)
            entry["binding_clock_version"] = 1
            _save(data)
            return dict(entry)
    except Exception:  # noqa: BLE001 — binding visibility must never stall a send/tick
        log.exception("provider mark_binding_started(%s) failed", pane_id)
        return None


def mark_reply_hold(pane_id: str, reason: str) -> None:
    """Persist WHY a SETTLED provider reply is not in the Conversation — the 2026-08-16 codex
    reply-loss card's visible-hold mandate, the kimi visible-pending door one step later in the
    lane's life.

    `binding_pending_reason` covers the pane that never bound. THIS covers the pane that bound
    fine and is nonetheless serving less than the provider records hold: a reply whose prompt has
    no ledger-owned user turn to attach to (a quarantined mixed-provenance submission is the
    measured case), or one the store door refused. Both are correct refusals — a reply may not be
    written without its own durable user turn, and a refused write must not be counted as durable
    — but before this card each was a `log.info` and nothing else, so the operator saw a
    Conversation that simply skipped a turn, with every visible field saying "healthy". Silence
    about a hold IS the defect.

    `reason=""` retires the field (the hold cleared: the ledger turn landed, or the store took the
    write). Applies only to a BOUND provider record; the unbound and fallen-back panes carry their
    own terminal fields and this door leaves them alone. Skip-if-unchanged, so a steady hold costs
    no registry write per tick. Never raises — a visibility write must not stall the lane."""
    try:
        pane_id = str(pane_id or "").strip()
        reason = str(reason or "")
        with _REGISTRY_LOCK:
            data = _load()
            entry = data["panes"].get(pane_id)
            if not isinstance(entry, dict) or not entry.get("transcript_path") \
                    or entry.get("effective_source") != "provider" or entry.get("retired_at"):
                return
            if (entry.get("hold_reason") or "") == reason:
                return
            if reason:
                entry["hold_reason"] = reason
            else:
                entry.pop("hold_reason", None)
            _save(data)
        # The coordinator owns first-observation / parked-transition / 128th-tick cadence.
        # Logging here as well would duplicate every transition and make this low-level payload
        # door impossible to use without defeating that throttle.
    except Exception:  # noqa: BLE001 — a visibility write must never stall the tick
        log.exception("provider mark_reply_hold(%s) failed", pane_id)


def mark_first_reply_written(pane_id: str) -> dict | None:
    """Once true, binding trouble becomes a health stop rather than a screen fallback — the
    permanent-fallback door closes with the first durable provider reply."""
    return _update(pane_id, lambda entry: entry.__setitem__("first_reply_written", True))


def mark_provider_turn_recorded(
        pane_id: str, *, input_seq: int, input_source: str, provider: str,
        turn_seq: int, record_uuids, provider_recorded_at: str,
        published_at: str = "") -> dict | None:
    """Publish the latest durable provider reply as a plain per-pane fact.

    This is deliberately status-agnostic.  The provider coordinator knows only that a reply
    aligned to one committed ledger turn is durable; readers on the other side of the dependency
    boundary decide what that fact means.  ``input_seq`` is the join key, never prompt text or a
    timing guess.  The provider timestamp and publication timestamp are both retained so live
    probes can measure record-to-status latency directly.  A timestamp-less provider records the
    coordinator's first observation time in ``provider_recorded_at``; its source file must be
    polled independently when exact vendor-write timing matters.

    The latest provider ordinal wins.  Replaying an older group after restart cannot roll the
    fact backwards, while replaying the current group repairs a crash between the Conversation
    write and this registry publication without producing another transition.
    """
    try:
        pane_id = str(pane_id or "").strip()
        input_source = str(input_source or "").strip()
        provider = str(provider or "").strip()
        provider_recorded_at = str(provider_recorded_at or "").strip()
        if not pane_id or input_source not in ("observatory_sendbox", "direct_terminal") \
                or not provider or not provider_recorded_at:
            return None
        if not isinstance(input_seq, int) or isinstance(input_seq, bool) or input_seq < 1:
            return None
        if not isinstance(turn_seq, int) or isinstance(turn_seq, bool) or turn_seq < 0:
            return None
        uuids = list(dict.fromkeys(
            str(value) for value in (record_uuids or ()) if isinstance(value, str) and value
        ))
        if not uuids:
            return None
        with _REGISTRY_LOCK:
            data = _load()
            entry = data["panes"].get(pane_id)
            if not isinstance(entry, dict) or entry.get("effective_source") != "provider" \
                    or entry.get("retired_at"):
                return None
            previous = entry.get("last_provider_turn_recorded")
            if isinstance(previous, dict):
                previous_seq = previous.get("turn_seq")
                if isinstance(previous_seq, int) and previous_seq > turn_seq:
                    return dict(entry)
                if previous_seq == turn_seq and previous.get("input_seq") != input_seq:
                    log.error(
                        "provider pane %s turn %s mapped to conflicting ledger seqs %s/%s; "
                        "keeping the first durable fact",
                        pane_id, turn_seq, previous.get("input_seq"), input_seq)
                    return dict(entry)
            fact = {
                "input_seq": input_seq,
                "input_source": input_source,
                "provider": provider,
                "turn_seq": turn_seq,
                "record_uuids": uuids,
                "provider_recorded_at": provider_recorded_at,
                "published_at": str(published_at or now_local_iso()),
            }
            if previous == fact:
                return dict(entry)
            # Exact replay should not manufacture a fresh publication timestamp.  It is the same
            # durable fact, merely rediscovered after a cursor/process restart.
            if isinstance(previous, dict) and all(
                    previous.get(key) == fact.get(key)
                    for key in ("input_seq", "input_source", "provider", "turn_seq",
                                "record_uuids", "provider_recorded_at")):
                return dict(entry)
            entry["last_provider_turn_recorded"] = fact
            _save(data)
            return dict(entry)
    except Exception:  # noqa: BLE001 — a status fact must never stall Conversation durability
        log.exception("provider mark_provider_turn_recorded(%s) failed", pane_id)
        return None


def mark_bound(pane_id: str, *, transcript_path: str, session_uuid: str, via: str) -> dict | None:
    """Persist a DISCOVERED binding (codex, kimi, qwen, grok, opencode, hermes, antigravity —
    the CLIs on the
    discovery track;
    claude's path is minted before the pane exists).

    Called by the coordinator when discovery reaches a verdict: the open-fd enumeration's one
    advertised session (``via="fd"``), the ledger binder's BOUND (``via="ledger"``/
    ``"fd+ledger"``), or the cwd+window narrowing's one unclaimed session (hermes'
    ``via="fd+window"``/``"window"``).
    From this write on, the pane's transcript source survives an observatory restart exactly like
    a minted one — and the health gate re-proves the file's own identity fields on every tick
    (codex's `session_meta.id` against the bound id; qwen's per-record `sessionId` the same way;
    kimi carries no per-record session field —
    measured — so its gate is the per-event identity fields, and grok is the same position — no
    chat record carries a session identifier — its gate is the per-record identity fields plus
    the `prompt_index` ordinal invariant; opencode's is the row's own `session_id` on every
    message plus the per-message seal digests, its rewrite gate; hermes' is the same pair on its
    own columns — per-row `session_id` plus per-row seal digests, with the rewind (`active`)
    branch), so the path is never believed
    on
    the registry's word alone.
    Only fills a PENDING record: a pane that already carries a path is never re-bound (no
    mid-session switching, in either direction).
    """
    def _mutate(entry):
        if entry.get("transcript_path"):
            return
        entry["transcript_path"] = str(transcript_path or "")
        entry["session_uuid"] = str(session_uuid or "")
        entry["binding"] = str(via or "discovery")
        entry["bound_at"] = now_local_iso()
        entry.pop("binding_pending_reason", None)   # bound: the wait is over, its reason too
    out = _update(pane_id, _mutate)
    if out is not None:
        log.info("provider pane %s BOUND via %s: %s", pane_id, via, transcript_path)
    return out


def session_uuid_ok(value: str) -> bool:
    return bool(_UUID_RE.match(str(value or "")))
