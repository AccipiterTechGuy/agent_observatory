"""hermes' SQLite session records -> owned turns. The seventh vendor reader, the second DB one.

WHAT THIS MODULE DOES NOT DO. It does not touch the disk, and it does not open the database —
same seam as `vendor_opencode` and `vendor_binding`: the records door and the store are different
concerns, and `vendor_ingest` owns the second (`read_hermes_session`, read-only `mode=ro`). What
arrives here is one dict per `messages` row, columns carried flat::

    {"id": 12871, "session_id": "20260815_…", "role": "assistant", "content": "…",
     "tool_call_id": …, "tool_calls": […parsed…], "tool_name": …, "timestamp": 1786…,
     "finish_reason": "stop"|"tool_calls"|None, "reasoning": …, "reasoning_content": …,
     "reasoning_details": […parsed…], "codex_reasoning_items": …, "codex_message_items": …,
     "observed": 0, "active": 1}

MEASURED ACROSS THE WHOLE LIVE STORE, NOT A SAMPLE — this family's standing trap. The one
semantics question the rows cannot answer (`active`'s meaning — zero rewound rows exist here) is
answered from hermes' OWN SOURCE and labelled as such below. Probed read-only on 2026-08-15
against `~/.hermes/state.db` (130 MB, WAL) written by
hermes v0.16.0 (2026.6.5, upstream f51aa6a9): 114 sessions, 12,870 messages. Every count below is
that sweep.

THE STORE IS THE SCHEMA, NOT A JSON COLUMN. Unlike opencode's thin `data` envelope, every
conversational fact here is a TYPED COLUMN on the `messages` row, so ownership is BY COLUMN, the
card's exact prescription: `role='assistant'` AND `content` is Conversation-owned; `role='tool'`,
any `tool_calls`/`tool_call_id` payload, all `reasoning*` and `codex_*` columns, and
`role='session_meta'` are never Conversation. The role census: user 707 / assistant 5,870 /
tool 6,292 / session_meta 1.

ROWS ARE COMPLETE AT INSERT — the fact the whole lane stands on, and the difference from
opencode's store. The ONLY `UPDATE messages` statements in the entire hermes source
(`~/.hermes/hermes-agent`, dependencies excluded) flip the `active` flag: the migration
reconciler, `rewind_to_message`, and `restore_rewound`. `append_message` is ONE complete INSERT
with `finish_reason` set at insert; there is no streaming row UPDATE (opencode's in-place part
UPDATEs — 48,609 `message.part.updated.1` events there — have NO hermes analogue). So every row
seals on sight, and an "in-flight message" does not exist at the row level: a turn in flight is a
row that has not been INSERTED yet.

THE ROLE/COLUMN CENSUS (12,870 rows):

    user        707   the operator's prompt in `content`, verbatim — 698 of them in cli sessions,
                      all plain heads: zero `<tag`/`#` openers measured (3 slash-leading rows are
                      file paths, not commands — `/rewind` and friends are NOT persisted as user
                      rows). `observed=1` marks gateway-platform group chatter hermes itself
                      withholds from replayable history (gateway/run.py) — 0 live, all platform
                      sessions; an observed user row is never the operator addressing the CLI.
                      NOT ALL OF THEM ARE THE OPERATOR, and this pass said so too loosely: 58 of
                      them (re-measured 2026-08-16 over 12,902 rows) are HERMES' OWN TEXT, which
                      it injects into the same pending-input queue a typed prompt arrives on
                      (`cli.py:12935`/`13073`) — a background command finishing, the compaction
                      handoff summary, the preserved task list, the tool-iteration cap. There is
                      no column that marks them; the four literals are quoted in
                      `vendor_binding.BOILERPLATE["hermes"]`, which is where the Conversation
                      lane filters them. This module still kinds every non-observed user row
                      `user` BY DESIGN — `census` counts what the store holds, and dropping rows
                      from a census is how a shortfall becomes invisible.
    assistant   5,870 `content` is the visible reply. 1,513 rows carry `content=''` and EVERY one
                      carries `tool_calls` (3,774 carry both — narration before the call, qwen's
                      shape; 3,774+1,513=5,287 = every tool_calls row). `finish_reason`:
                      'tool_calls' 5,285 (mid-loop — the turn continues in a LATER row), 'stop'
                      581 (the turn's end), NULL 4 (all in compression-chain sessions). The
                      reasoning columns ride 237 rows: `reasoning` and `reasoning_content` carry
                      the same PLAINTEXT thinking; `reasoning_details` (231) is the structured
                      form (a JSON list of {signature, thinking}). Nothing here is encrypted —
                      grok's quarter has no hermes analogue — and it is hidden BY KIND all the
                      same: rendering it as a reply is qwen's `thought` defect with a fourth
                      vendor's vocabulary.
    tool        6,292 the tool RESULT: `tool_call_id` on 6,292/6,292 (the replay pairing key),
                      `tool_name`, and the output in `content`. Never conversation.
    session_meta 1    the gateway's self-describing transcript header (tool definitions), written
                      once per fresh gateway session; cli.py filters it out of every restore path.
                      Never conversation.

`active` — THE REWIND FLAG, SEMANTICS FROM HERMES' OWN SOURCE (zero rewound rows exist on this box
to measure, so this is labelled provenance, not measurement): `/rewind` calls
`rewind_to_message(session_id, target_user_message_id)`, which sets `active=0` on every row of the
session with id >= the target (the target user row included) and bumps `sessions.rewind_count`;
rewound rows stay on disk for audit, and hermes' own readers default to `active = 1`.
`restore_rewound` flips rows back (undo; "not wired to a slash command in v1"). So `active=0` IS
the rewound/dead marker the card asks about: a rewound message must not be served as live
conversation, and this module respects the flag mechanically — `turns()` skips inactive rows and
`unread()` counts them, so the surface a format change lands on keeps showing them.

THE `observed` FLAG, same treatment: 0 rows live; hermes' own gateway withholds observed rows from
replayable history (they are group chatter the platform saw, not prompts the agent answered). An
observed user row is kept, kinded `observed`, owned UNKNOWN — never the operator, never dropped.

THE CODE AXIS IS OUT OF SCOPE FOR THIS CARD (the tool_calls/code_history lanes are another card's).
Tool rows and tool_calls payloads are still OWNED — TOOL, by the tool's own name — but no paths
are extracted: `terminal`/`shell` command strings are not files this turn wrote (codex's rule),
and hermes' writing tools are unmeasured here.

WHY NO `vendor_ingest.FORMATS` ENTRY. FORMATS models one-file-is-one-session; hermes is one SQLite
file holding ALL sessions (`~/.hermes/state.db`) — opencode's position exactly, and the same
reason: a per-file candidate would be the whole store. hermes' binding surface is the provider
adapter's per-SESSION query over `cwd`/`started_at`/`parent_session_id`/`source` narrowing, and
the operator report keeps saying `unsupported_cli` for hermes panes rather than answer a
wrong-shaped question confidently. The census/diagnostic tooling this module feeds is
`vendor_turns.census` over `turns()`, exactly as the card asks.
"""
from __future__ import annotations

from .chain import ASSISTANT, TOOL, UNKNOWN, USER
from .vendor_turns import Turn, mapping
from .vendor_turns import records as vendor_records
from .vendor_turns import sequence

#: hermes' own role words, measured over the live store. Anything else is a format change and is
#: surfaced (unknown turn + `unread` count), never skipped past.
_KNOWN_ROLES = ("user", "assistant", "tool", "session_meta")

#: hermes' word for a reasoning payload is shared with codex, grok and opencode — already in
#: `vendor_turns.HIDDEN_KINDS`, so a consumer excludes it BY KIND. The `reasoning_details` /
#: `codex_*` columns carry the same hidden class under different column names; one turn per row
#: covers whatever combination arrived.
_REASONING_KIND = "reasoning"


def _text(value) -> str:
    """A column's string body, or "" — the records-door guard, one column in."""
    return value if isinstance(value, str) else ""


def _reasoning_text(rec: dict) -> str:
    """The row's hidden thinking, from whichever column carries a string. `reasoning` and
    `reasoning_content` carry the SAME text (237/237 measured); `reasoning_details` is the
    structured form and is marked present with an empty body — an absence that is recorded is
    recoverable (opencode's rule), and extracting prose from the structure would be guessing."""
    for column in ("reasoning", "reasoning_content"):
        text = _text(rec.get(column))
        if text:
            return text
    return ""


def _has_hidden_payload(rec: dict) -> bool:
    """Any reasoning*/codex_* column populated — the never-Conversation set, by column."""
    for column in ("reasoning", "reasoning_content"):
        if _text(rec.get(column)):
            return True
    for column in ("reasoning_details", "codex_reasoning_items", "codex_message_items"):
        if sequence(rec.get(column)):
            return True
    return False


def _tool_call_turns(rec: dict, index: int) -> list:
    """One turn per entry of the parsed `tool_calls` payload — TOOL, by the call's own function
    name; never a path extraction (the code axis is this card's out-of-scope)."""
    out = []
    for call in sequence(rec.get("tool_calls")):
        call = mapping(call)
        name = str(mapping(call.get("function")).get("name") or call.get("name") or "")
        out.append(Turn(owner=TOOL, kind=name or "tool", text=name, index=index))
    return out


def turns(records) -> list:
    """hermes' message rows -> ``Turn``s, in stream (id) order.

    THE UNIT IS THE ROW, AND OWNERSHIP IS BY COLUMN — one assistant row legitimately carries a
    visible reply (`content`), its hidden thinking (`reasoning*`), and its tool calls
    (`tool_calls`) at once, so a row yields one turn per owned column class. INACTIVE rows are
    skipped BY DESIGN (rewound — never live conversation, the card's exact rule) and counted by
    ``unread``.
    """
    out = []
    for index, record in enumerate(vendor_records(records)):
        rec = mapping(record)
        if rec.get("active") == 0:
            continue
        role = str(rec.get("role") or "")
        content = _text(rec.get("content"))
        if role == "user":
            if rec.get("observed"):
                # Gateway group chatter the platform observed but never addressed — hermes itself
                # withholds these from replay. Kept, kinded, owned UNKNOWN: never the operator.
                out.append(Turn(owner=UNKNOWN, kind="observed", text=content, index=index))
            else:
                out.append(Turn(owner=USER, kind="user", text=content, index=index))
            continue
        if role == "assistant":
            if content:
                out.append(Turn(owner=ASSISTANT, kind="assistant", text=content, index=index))
            if _has_hidden_payload(rec):
                out.append(Turn(owner=ASSISTANT, kind=_REASONING_KIND,
                                text=_reasoning_text(rec), index=index))
            out.extend(_tool_call_turns(rec, index))
            continue
        if role == "tool":
            name = str(rec.get("tool_name") or "")
            out.append(Turn(owner=TOOL, kind=name or "tool", text=name, index=index))
            continue
        if role == "session_meta":
            out.append(Turn(owner=UNKNOWN, kind="session_meta", text="", index=index))
            continue
        # A role this module has not met — visible, never dropped. That is how a format change
        # becomes a row instead of a shortfall.
        out.append(Turn(owner=UNKNOWN, kind=f"message:{role or '?'}", text="", index=index))
    return out


def model_of(records):
    """``None``, always — hermes records the model on the SESSION row (`sessions.model`), and no
    message row carries any model column (measured across the live store's schema). The bind-time
    session-row read (`vendor_ingest.hermes_session_row`) is where the model survives."""
    return None


def unread(records) -> dict:
    """What this module did NOT turn into a turn, so a format change is visible rather than silent.

    ``inactive_rows`` is the one that matters and it is not an error count: rewound rows are
    skipped BY DESIGN (the card's "a rewound message must not be served as live conversation"),
    and this is the number that lets an operator check that claim rather than trust it — a rising
    count under a session means a `/rewind` ran. An unknown role shows up here by name.
    """
    inactive, unknown_roles = {}, {}
    for record in vendor_records(records):
        rec = mapping(record)
        role = str(rec.get("role") or "")
        if rec.get("active") == 0:
            inactive[role or "?"] = inactive.get(role or "?", 0) + 1
        elif role not in _KNOWN_ROLES:
            unknown_roles[role or "?"] = unknown_roles.get(role or "?", 0) + 1
    return {"inactive_rows": inactive, "unknown_message_roles": unknown_roles}
