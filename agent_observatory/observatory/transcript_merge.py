"""observatory.transcript_merge — turn-level transcript assembly, dedup + the Hermes cache.

ONE CATEGORY: "how does a sequence of terminal screen captures become a stable
conversation?" Split of the screen text into TURNS, the compatibility/merge rules
that collapse a repainted or re-wrapped reply into the turn it already is, the
grok/antigravity serve-time chrome cleaners, the Hermes transcript cache (memory +
recorder-store mirror, with its pollution guard) and the recorder salvage path.

Moved VERBATIM out of ``app.py`` (A9 of docs/archive/PLAN_ARCH_REFACTOR.md) — zero behavior
change, no routes moved. ``app.py`` re-exports every name below under its original
spelling, so ``app._merge_transcript_lines``, ``app._HERMES_TRANSCRIPT_CACHE`` & co.
keep resolving for existing call sites and tests.

READ-ONLY, like the rest of this package: the only persistence is delegated to the
recorder store (``recorder.store``, the sanctioned filesystem writer, a SIBLING
package that owns all of its own writes) exactly as it was from app.py — importing
it adds no write-AST to the scanned set.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from observatory import transcript as transcript_mod
from recorder import store as _recorder


_HERMES_TRANSCRIPT_CACHE_TTL_S = 6 * 60 * 60
_HERMES_TRANSCRIPT_CACHE: Dict[tuple, Dict[str, Any]] = {}
_HERMES_RECORDER_FOOTER_RE = re.compile(r'\bMiniMax(?:-M\d+)?\b', re.IGNORECASE)
_HERMES_RECORDER_BORDER_RE = re.compile(r'^[╭╮╰╯│┃├┤┬┴┼─━╌╍┄┅┈┉┊┋\s]+$')
_HERMES_RECORDER_CONTROL_RE = re.compile(
    r'\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]|'
    r'(?:\x1b\]|\^\[\]|\])1[0-9];rgb:[0-9A-Fa-f/]+(?:\x07|\x1b\\)?'
)
_HERMES_RECORDER_SPINNER_RE = re.compile(
    r'(deliberating|synthesizing|formulating|pondering|cogitating|musing|thinking|analyzing'
    r'|reasoning|crunching|noodling|mulling|ruminating|percolating|brewing|contemplating)\.\.\.',
    re.IGNORECASE,
)
_TRANSCRIPT_MARKER_RE = re.compile(r'^(?:❯|>)\s+user$|^(?:●|\*)\s+assistant$')


def _hermes_cache_key(addr: str, pid: Optional[int], include_tools: bool) -> tuple:
    return (str(addr), int(pid) if isinstance(pid, int) else None, bool(include_tools))


def _hermes_session_token(pid: Optional[int]) -> str:
    """A stable identity for THIS pane session = pid + process start-time. Stays constant across
    an obs restart (the agent process survives — ptyd owns it), but a NEW terminal is a new process
    with a new token. Persisted transcripts are stamped with it and only restored on a match, so a
    new pane is always a clean slate and a reused address never inherits old data. '' if unknown."""
    if not pid:
        return ""
    try:
        st = transcript_mod._proc_start_time(pid)
        return f"{int(pid)}:{int(st)}" if st else str(int(pid))
    except Exception:
        return ""


def _transcript_turns(lines: List[str]) -> List[List[str]]:
    turns: List[List[str]] = []
    cur: List[str] = []
    for raw in lines or []:
        line = str(raw)
        if _TRANSCRIPT_MARKER_RE.match(line):
            if cur:
                while cur and not cur[-1].strip():
                    cur.pop()
                if cur:
                    turns.append(cur)
            cur = [line]
            continue
        if cur:
            cur.append(line)
        elif line.strip():
            turns.append([line])
    if cur:
        while cur and not cur[-1].strip():
            cur.pop()
        if cur:
            turns.append(cur)
    return turns


def _turn_key(turn: List[str]) -> str:
    return "\n".join(str(line).rstrip() for line in (turn or []))


def _turn_marker(turn: List[str]) -> str:
    return str(turn[0]) if turn else ""


def _turn_body_key(turn: List[str]) -> str:
    return "\n".join(str(line).rstrip() for line in (turn or [])[1:]).strip()


_norm_ws_cache: dict = {}


def _norm_ws(body: str) -> str:
    """Whitespace-normalized body, memoized by content. _compact_turns compares each turn against the
    last N earlier turns, so without this the same (often large) reply body was re.sub'd dozens of
    times — that repeated normalization was a big share of the O(9s) dedup cost on a long transcript."""
    c = _norm_ws_cache.get(body)
    if c is None:
        if len(_norm_ws_cache) > 8192:
            _norm_ws_cache.clear()
        c = re.sub(r"\s+", " ", body).strip()
        _norm_ws_cache[body] = c
    return c


def _turn_compatible(prev_turn: List[str], new_turn: List[str]) -> bool:
    if _turn_key(prev_turn) == _turn_key(new_turn):
        return True
    # Hermes can repaint a reply as it grows. Collapse assistant partials into the
    # fuller assistant turn; keep user turns exact so "test" and "testing" stay distinct.
    if _turn_marker(prev_turn) != "● assistant" or _turn_marker(new_turn) != "● assistant":
        return False
    prev_body = _turn_body_key(prev_turn)
    new_body = _turn_body_key(new_turn)
    if not prev_body or not new_body:
        return False
    # Compare with whitespace normalized: the SAME reply captured at different PTY widths between
    # sweeps re-wraps at different newline positions (identical text, different \n offsets — observed
    # as a grok story stored 5× and shown 5× in the Conversation). Without this, the exact/prefix/
    # suffix checks below see them as distinct and never merge. Two genuinely-different replies differ
    # in WORDS, so they stay distinct after normalization — only re-wrapping collapses.
    pn = _norm_ws(prev_body)
    nn = _norm_ws(new_body)
    if pn == nn:
        return True
    if nn.startswith(pn) or pn.startswith(nn):
        return True
    # The visible screen can show only the TAIL of a reply whose top has scrolled off — recognise
    # that suffix as the SAME (fuller) turn, not a brand-new one (the duplicated-reply bug). Require
    # a substantial overlap so two genuinely-different short replies aren't wrongly collapsed.
    if nn.endswith(pn) or pn.endswith(nn):
        return min(len(pn), len(nn)) >= 16
    return False


def _merge_compatible_turn(prev_turn: List[str], new_turn: List[str]) -> List[str]:
    if _turn_key(prev_turn) == _turn_key(new_turn):
        return prev_turn
    return new_turn if len(_turn_body_key(new_turn)) >= len(_turn_body_key(prev_turn)) else prev_turn


def _flatten_turns(turns: List[List[str]]) -> List[str]:
    out: List[str] = []
    for turn in turns:
        if not turn:
            continue
        out.extend(turn)
        out.append("")
    return out


# A re-wrapped duplicate of a reply is stored within a FEW sweeps of the original (same reply,
# re-captured at a different PTY width), so the merge-into-an-earlier-turn scan only needs to look
# back this far. The old scan walked ALL compacted turns for every assistant turn — O(n^2) — which
# pinned obs at ~9s on a 768-turn crew pane (each compare re-normalizes both bodies). Bounded = O(n).
_COMPACT_SCAN_BACK = 32


def _stable_turn_identity(meta: Optional[dict]) -> "str | None":
    """The durable ``source#seq`` identity beside one stored turn, when it has one.

    Provider replies use ``provider_<cli>#<seq>``; user turns use the corresponding ingress
    identity.  Screen-swept assistant turns deliberately have neither.  Keep this generic because
    the compactor also sees user metadata while tracking prompt ownership, but never invent an
    identity from text or position.
    """
    if not isinstance(meta, dict):
        return None
    source = str(meta.get("source") or "")
    seq = meta.get("input_seq")
    if not source or seq is None:
        return None
    try:
        return f"{source}#{int(seq)}"
    except (TypeError, ValueError):
        return None


def _record_compaction(stats: Optional[dict], reason: str) -> None:
    if stats is None:
        return
    stats["count"] = int(stats.get("count") or 0) + 1
    reasons = stats.setdefault("reasons", {})
    reasons[reason] = int(reasons.get(reason) or 0) + 1


def _compact_turns(turns: List[List[str]], *, drop_prompt_echo: bool = False,
                   turn_meta: Optional[List[dict]] = None,
                   suppression_stats: Optional[dict] = None) -> List[List[str]]:
    """Merge re-wrapped duplicate turns. ``drop_prompt_echo`` is HERMES-ONLY — see below.

    ``turn_meta`` is the serve path's parallel durable metadata.  A stable identity is a hard
    boundary: two distinct ``provider_<cli>#<seq>`` replies are two turns whatever their bytes,
    and a provenanced turn never text-merges with an unprovenanced one.  Screen-swept assistant
    turns (no identity) remain eligible only while they belong to the same preceding user marker.
    This keeps the repaint protection aimed at several captures of ONE reply instead of scanning
    across later prompts and deleting a genuinely repeated answer.

    The metadata argument is optional so the Hermes screen-cache merger retains its established
    cross-snapshot behaviour.  ``suppression_stats``, when supplied, receives the exact number and
    reasons for removed turns so the HTTP payload can make every serve-time suppression visible.

    ``drop_prompt_echo`` deletes an assistant turn whose body matches a user turn's, on the theory
    that it's the TUI echoing the prompt back rather than a real reply. That is a HERMES repaint
    behaviour and it CANNOT tell an echo from a genuine short reply by text alone: it defaults OFF
    because when A9 extracted this module the rule silently went cross-cutting and ate real replies
    on every other kind (opencode answering "hi" to the prompt "hi" rendered as no reply at all).
    Structural per-CLI rules belong in that CLI's parser — never in this shared merge.
    """
    compacted: List[List[str]] = []
    compacted_meta: List[dict] = []
    metadata_armed = turn_meta is not None
    supplied_meta = list(turn_meta or [])
    current_owner = None

    def _meta_for(pos: int, turn: List[str]) -> dict:
        nonlocal current_owner
        meta = dict(supplied_meta[pos]) if pos < len(supplied_meta) else {}
        if _turn_marker(turn) == "❯ user":
            # Position is intentionally structural, not text-derived: two byte-identical prompts
            # are still two prompt owners.  A durable source#seq remains attached separately.
            current_owner = ("user", pos)
            meta["_compact_owner"] = current_owner
        elif _turn_marker(turn) == "● assistant":
            meta["_compact_owner"] = current_owner
        return meta

    def _eligible(prev_meta: dict, new_meta: dict, marker: str) -> bool:
        if not metadata_armed:
            return True
        prev_id = _stable_turn_identity(prev_meta)
        new_id = _stable_turn_identity(new_meta)
        if prev_id is not None or new_id is not None:
            # Same identity may be two compatible renders/sections of ONE logical turn.  Distinct
            # identities, or identity on only one side, are never judged by text.
            return prev_id is not None and prev_id == new_id
        if marker == "● assistant":
            return prev_meta.get("_compact_owner") == new_meta.get("_compact_owner")
        # Two adjacent user markers are two structurally distinct sends unless their durable
        # identity already proved sameness above.
        return False

    user_bodies = {
        _turn_body_key(turn)
        for turn in turns
        if _turn_marker(turn) == "❯ user" and _turn_body_key(turn)
    } if drop_prompt_echo else set()
    for pos, turn in enumerate(turns):
        meta = _meta_for(pos, turn)
        if (
            drop_prompt_echo
            and _turn_marker(turn) == "● assistant"
            and _turn_body_key(turn) in user_bodies
            and len(_turn_body_key(turn)) <= 200
        ):
            _record_compaction(suppression_stats, "prompt_echo")
            continue
        if _turn_marker(turn) == "● assistant":
            matched = False
            for idx in range(len(compacted) - 1, max(-1, len(compacted) - 1 - _COMPACT_SCAN_BACK), -1):
                if (_turn_marker(compacted[idx]) == "● assistant"
                        and _eligible(compacted_meta[idx], meta, "● assistant")
                        and _turn_compatible(compacted[idx], turn)):
                    merged = _merge_compatible_turn(compacted[idx], turn)
                    if merged is turn:
                        compacted_meta[idx] = meta
                    compacted[idx] = merged
                    _record_compaction(suppression_stats, "repaint_compaction")
                    matched = True
                    break
            if matched:
                continue
        marker = _turn_marker(turn)
        if (compacted and _eligible(compacted_meta[-1], meta, marker)
                and _turn_compatible(compacted[-1], turn)):
            merged = _merge_compatible_turn(compacted[-1], turn)
            if merged is turn:
                compacted_meta[-1] = meta
            compacted[-1] = merged
            _record_compaction(suppression_stats, "repaint_compaction")
        else:
            compacted.append(turn)
            compacted_meta.append(meta)
    return compacted


def _grok_clean_convo(lines: List[str], *, suppression_stats: Optional[dict] = None) -> List[str]:
    """Strip grok chrome from the STORED conversation at serve time + drop now-empty turns.

    grok's parser cleans chrome at sweep time, but a chat stored BEFORE a parser rule existed still
    carries it (e.g. the "Changelog / Composer 2.5 is here! / worktree" startup-menu turn). Re-run the
    grok chrome predicate over each assistant turn's body here so the history view is clean without a
    rewrite of the .md; user turns are never touched. grok-only (called from its serve branch)."""
    from observatory import grok_transcript as _gx
    kept: List[List[str]] = []
    for turn in _transcript_turns(lines):
        if not turn:
            continue
        if _turn_marker(turn) == "● assistant":
            body = [ln for ln in turn[1:]
                    if not (str(ln).strip() and _gx._is_chrome(str(ln).strip()))]
            if not any(str(ln).strip() for ln in body):
                _record_compaction(suppression_stats, "grok_chrome_turn_cleanup")
                continue   # the whole turn was chrome → drop it
            kept.append([turn[0], *body])
        else:
            kept.append(turn)
    return _flatten_turns(kept)


def _antigravity_clean_convo(lines: List[str], *,
                             suppression_stats: Optional[dict] = None) -> List[str]:
    """Strip antigravity chrome from the STORED conversation at serve time (mirrors the grok clean).

    A chat stored before a chrome rule existed still carries it — e.g. collapsed "○ Read(…) (ctrl+o
    to expand)" tool rows and the "/" command-palette block (/hooks, /fork, …). Re-run the antigravity
    chrome predicate over each assistant turn's body so the history view is clean without rewriting the
    .md; USER turns (which legitimately start with a pasted /path) are never touched."""
    from observatory import antigravity_transcript as _ag
    kept: List[List[str]] = []
    for turn in _transcript_turns(lines):
        if not turn:
            continue
        if _turn_marker(turn) == "● assistant":
            body = [ln for ln in turn[1:]
                    if not (str(ln).strip() and _ag._is_chrome(str(ln).strip()))]
            if not any(str(ln).strip() for ln in body):
                _record_compaction(suppression_stats, "antigravity_chrome_turn_cleanup")
                continue   # the whole turn was chrome → drop it
            kept.append([turn[0], *body])
        else:
            kept.append(turn)
    return _flatten_turns(kept)


def _merge_transcript_lines(prev_lines: List[str], new_lines: List[str]) -> List[str]:
    prev_turns = _compact_turns(_transcript_turns(prev_lines), drop_prompt_echo=True)
    new_turns = _compact_turns(_transcript_turns(new_lines), drop_prompt_echo=True)
    if not prev_turns:
        return _flatten_turns(new_turns)
    if not new_turns:
        return _flatten_turns(prev_turns)

    prev_keys = [_turn_key(turn) for turn in prev_turns]
    new_keys = [_turn_key(turn) for turn in new_turns]
    max_overlap = min(len(prev_keys), len(new_keys))
    overlap = 0
    for n in range(max_overlap, 0, -1):
        if all(_turn_compatible(a, b) for a, b in zip(prev_turns[-n:], new_turns[:n])):
            overlap = n
            break
    if overlap:
        merged_overlap = [
            _merge_compatible_turn(a, b)
            for a, b in zip(prev_turns[-overlap:], new_turns[:overlap])
        ]
        return _flatten_turns(prev_turns[:-overlap] + merged_overlap + new_turns[overlap:])

    # No visible overlap means Hermes likely redrew only the latest box. Append it, but
    # avoid duplicating the immediately previous turn on repeated polling.
    merged = list(prev_turns)
    for turn, key in zip(new_turns, new_keys):
        if merged and _turn_compatible(merged[-1], turn):
            merged[-1] = _merge_compatible_turn(merged[-1], turn)
        elif not merged or _turn_key(merged[-1]) != key:
            merged.append(turn)
    return _flatten_turns(merged)


def _hermes_cache_polluted(lines: List[str]) -> bool:
    """Reject Hermes cache built from full-screen repaint history instead of clean turns."""
    if not lines:
        return False
    if any(("]11;" in str(line) or "rgb:" in str(line)) for line in lines):
        return True
    if any(_HERMES_RECORDER_SPINNER_RE.search(str(line)) for line in lines):
        return True
    # A star-bulleted "✦ Tip:" hint (HERMES_CHECKPOINT_TIMEOUT …, "names your session", etc.) is
    # hermes's STARTUP decoration, never reply prose — the live parser drops it, so a cache that
    # still carries it is a stale pre-fix snapshot. Reject it (structural: the ✦/star bullet + Tip:,
    # not a bare "Tip:" a real reply might use) so it rebuilds from the clean live parse.
    if any(re.match(r'^[✦✧❉❊✸✹✺∗*]\s*Tip:', str(line).strip()) for line in lines):
        return True
    if any(any(tok in str(line) for tok in (
        "NOUS HERMES", "Hermes Agent v", "provider: minimax", "MCPs you can install",
        "Welcome to Hermes Agent", "hermes dashboard embeds", "Type your message or /help",
        "HERMES_AGENT_NOTIFY_INTERVAL", "sets how often the gateway pings",
        "gateway pings with progress",
        "code_execution,", "delegation,", "session_search,",
    )) for line in lines):
        return True
    # The version banner's double-line box border (╔══╗ / ╚══╝) — pure startup chrome, and the
    # signature that lets us reject a stale pre-fix cache of the startup screen WITHOUT matching
    # any prose token (so a real reply that happens to mention skills / .well-known is untouched).
    if any(re.match(r'^[╔╗╚╝═║╠╣╦╩╬╪╫]{3,}\s*$', str(line).strip()) for line in lines):
        return True
    if len(lines) > 600:
        return True
    turns = _compact_turns(_transcript_turns(lines), drop_prompt_echo=True)
    user_bodies = [
        _turn_body_key(turn)
        for turn in turns
        if _turn_marker(turn) == "❯ user" and _turn_body_key(turn)
    ]
    if len(user_bodies) > 12:
        counts: Dict[str, int] = {}
        for body in user_bodies:
            counts[body] = counts.get(body, 0) + 1
        if max(counts.values(), default=0) >= 4 or len(set(user_bodies)) <= len(user_bodies) // 2:
            return True
    if not user_bodies and any("Welcome to Hermes Agent" in str(line) for line in lines):
        return True
    return False


def _remember_hermes_transcript(addr: str, pid: Optional[int], include_tools: bool,
                                lines: List[str], now: float) -> List[str]:
    if not lines:
        return []
    if _hermes_cache_polluted(lines):
        return []
    key = _hermes_cache_key(addr, pid, include_tools)
    token = _hermes_session_token(pid)
    prev = _HERMES_TRANSCRIPT_CACHE.get(key)
    prev_lines = list(prev.get("lines") or []) if prev else []
    if not prev_lines:
        try:
            disk = _recorder.load_hermes_transcript(addr, include_tools, token)
        except Exception:
            disk = None
        # Only continue accumulating from disk if it's THIS pane's session (else a reused address
        # would inherit a dead pane's transcript — a new terminal must start clean).
        if (disk and disk.get("session") == token
                and (now - float(disk.get("ts") or 0) <= _HERMES_TRANSCRIPT_CACHE_TTL_S)):
            disk_lines = _flatten_turns(_compact_turns(_transcript_turns(list(disk.get("lines") or [])),
                                                       drop_prompt_echo=True))
            if not _hermes_cache_polluted(disk_lines):
                prev_lines = disk_lines
    merged = _merge_transcript_lines(prev_lines, list(lines))
    _HERMES_TRANSCRIPT_CACHE[key] = {"lines": merged, "ts": now}
    # Persist through the recorder store (the sanctioned filesystem writer) so the transcript
    # survives an obs restart — but only when the content changed, to avoid per-poll writes.
    if prev is None or prev.get("lines") != merged:
        try:
            _recorder.save_hermes_transcript(addr, include_tools, merged, now, token)
        except Exception:  # persistence is best-effort; never break the response
            pass
    return merged


def _cached_hermes_transcript(addr: str, pid: Optional[int], include_tools: bool,
                              now: float) -> List[str]:
    key = _hermes_cache_key(addr, pid, include_tools)
    token = _hermes_session_token(pid)
    rec = _HERMES_TRANSCRIPT_CACHE.get(key)
    if rec and _hermes_cache_polluted(list(rec.get("lines") or [])):
        _HERMES_TRANSCRIPT_CACHE.pop(key, None)
        rec = None
    if not rec:
        # Memory miss (e.g. right after an obs restart) → recover from the recorder-store mirror,
        # but ONLY if it's this pane's own session (a new terminal reusing the address stays clean).
        try:
            disk = _recorder.load_hermes_transcript(addr, include_tools, token)
        except Exception:
            disk = None
        if (disk and disk.get("session") == token
                and (now - float(disk.get("ts") or 0) <= _HERMES_TRANSCRIPT_CACHE_TTL_S)):
            compacted = _flatten_turns(_compact_turns(_transcript_turns(list(disk.get("lines") or [])),
                                                      drop_prompt_echo=True))
            if not _hermes_cache_polluted(compacted):
                rec = {"lines": compacted, "ts": float(disk.get("ts") or 0)}
                _HERMES_TRANSCRIPT_CACHE[key] = rec   # warm the in-memory cache
    if not rec:
        return []
    if now - float(rec.get("ts") or 0) > _HERMES_TRANSCRIPT_CACHE_TTL_S:
        _HERMES_TRANSCRIPT_CACHE.pop(key, None)
        return []
    return list(rec.get("lines") or [])


def _hermes_recorder_salvage(lines: List[str]) -> List[str]:
    """Recover the last clean Hermes model reply from recorder noise.

    This is intentionally narrower than the normal PTY parser: use it only after
    the visible screen has no parseable reply and the in-memory cache is empty.
    The recorder stream can contain whole startup panels and repaint fragments,
    so we only accept plain prose immediately before a MiniMax footer.
    """
    def clean(raw: str) -> str:
        return _HERMES_RECORDER_CONTROL_RE.sub("", str(raw or "")).strip()

    def is_boundary(s: str) -> bool:
        if not s:
            return False
        return (
            _HERMES_RECORDER_BORDER_RE.match(s)
            or "msg=interrupt" in s
            or "/queue" in s
            or s.startswith(("┊", "╭", "╰", "☤", "⚕", "✻", "●", "❯", "›"))
        )

    def is_prose(s: str) -> bool:
        if not s or len(s) < 8 or not any(ch.isalpha() for ch in s):
            return False
        if "│" in s or _HERMES_RECORDER_FOOTER_RE.search(s):
            return False
        if any(tok in s for tok in (
            "Available Tools", "Available Skills", "browser:", "code_execution:",
            "computer_use:", "autonomous-ai-agents:", "data-science:", "email:",
            "Welcome to Hermes Agent", "hermes dashboard embeds", "Type your message or /help",
            "Initializing agent", "Auxiliary title generation failed",
            "HERMES_AGENT_NOTIFY_INTERVAL", "sets how often the gateway pings",
            "gateway pings with progress",
            "code_execution,", "delegation,", "session_search,",
        )):
            return False
        if _HERMES_RECORDER_SPINNER_RE.search(s):
            return False
        if re.match(r'^(?:diff --git|@@|---\s|\+\+\+\s|[+\-]\S)', s):
            return False
        return True

    cleaned = [clean(ln) for ln in lines or []]
    for i in range(len(cleaned) - 1, -1, -1):
        if not _HERMES_RECORDER_FOOTER_RE.search(cleaned[i]):
            continue
        chunk: List[str] = []
        seen = False
        blanks = 0
        for j in range(i - 1, -1, -1):
            s = cleaned[j]
            if not s:
                if seen:
                    blanks += 1
                    if blanks > 2:
                        break
                    chunk.append("")
                continue
            if is_boundary(s):
                if seen:
                    break
                continue
            if is_prose(s):
                chunk.append(s)
                seen = True
                blanks = 0
                continue
            if seen:
                break
        while chunk and not chunk[-1]:
            chunk.pop()
        while chunk and not chunk[0]:
            chunk.pop(0)
        text_len = sum(len(x) for x in chunk)
        if text_len >= 20:
            return ["● assistant", *reversed(chunk), ""]
    return []
