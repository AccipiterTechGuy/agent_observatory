"""wavefront_transcript.py — the dedicated Wavefront (local-LLM harness) terminal parser.

Wavefront (the Holo Army local-model soldier)'s Conversation is read straight off the rendered
terminal, isolated here so a wavefront-only fix can't blow up claude / codex / hermes (which keep
their own parsers). Its submit acceptance, status and spoken reply come from its own
``transcript.jsonl`` instead (``wavefront_session.py``) for a pane spawned with an Observatory root.

Its TUI format::

    ◆ model › [user text]     — user turn marker (the text typed after ›)
    <plain text lines>        — assistant content (NO ● prefix in wavefront)
    ▸ tool_name arg           — a tool call (since 2026-10-27 also "  ✓ 0.4s")
    ┊ …                       — a rendered diff row (chrome)
    ⊛ …                       — a thought / turn-footer note (chrome)
    ✓ done                    — turn complete

Since 2026-10-30 (Layout #2) everything after the ◆ prompt is drawn two columns in; every marker
is matched on the stripped line, so the indent changes nothing here.

parsed into the role-marker stream the browser's ``parseTranscriptLines`` consumes::

    ❯ user
    <text>

    ● assistant
    <plain text lines>
    [tool: ▸ …]      only when include_tools=True

It is the Wavefront grammar lifted verbatim from ``pty_transcript`` (the Claude/Codex `❯`/`●`
branches and the Hermes delegation dropped — Wavefront's own prose never uses those glyphs), and
is gated byte-identical against ``pty_transcript.parse`` for Wavefront input by
tests/test_wavefront_transcript.py. Routed by pane kind in app.py; the hermes-delegating default
and any unrouted/recorder fallback stay on ``pty_transcript``. Stdlib only, no I/O.
"""
import re
from typing import List

# ── Wavefront local-LLM markers ───────────────────────────────────────────────
_WAVEFRONT_PROMPT_RE = re.compile(r'^◆\s+\S.*›\s*(.*)')  # ◆ model › [user text]
_WAVEFRONT_TOOL_RE   = re.compile(r'^▸\s+(?!auto)(.+)')  # ▸ tool_name arg  (not ▸ auto)
# Layout #2 (2026-10-30) pads the verb to a column so consecutive arguments line up
# ("▸ ls         sessions"); the All-tab note collapses that padding back to one space so it reads
# the same whatever the alignment. A zero-arg call keeps its "  ✓" status gap.
_WAVEFRONT_TOOL_PAD_RE = re.compile(r'^(▸\s+\S+)\s+(?=[^\s✓✗])')
# ✓ done  <message> — the harness REQUIRES the model to end each turn via the `finish` tool, so the
# finish MESSAGE here IS the reply (capture it, don't discard it). The trailing-✓ form on the
# "▸ finish <msg>  ✓" tool line is handled separately as a tool line.
_WAVEFRONT_FINISH_RE = re.compile(r'^✓\s+done\b[ \t]*(.*)')
# The weak local model often ECHOES its tool call as a markdown ```tool fenced block (```tool /
# finish / message: <text> / ```) alongside the real tool_call. That echo is chrome, not prose —
# drop the fence + its body. (Code the model writes is captured by the code_history store, not here.)
_WAVEFRONT_FENCE_RE  = re.compile(r'^\s*```')
_WAVEFRONT_TOOLECHO_RE = re.compile(r'^(?:finish\s*$|message:\s)', re.IGNORECASE)
# ── Structural spawn-banner BLOCK filter (STRUCTURE, not token) ───────────────────────────────
# The Holo Army spawn banner is a FIXED 3-4 line block (holo_army/wavefront/tui/render.py):
#   ᛝ◢◣ᛝ HOLO ARMY                                          — wordmark (the line ALWAYS opens with ᛝ)
#   <model>  ·  tools: native|text  ·  workspace: …  ·  family=…  ·  http://127.0.0.1:8090/v1
#                                                           — model-info (wraps; url spills to next line)
#   Ready — type what you want built and press Enter · …    — the empty-state hint
#   ◆ <model> ›                                             — the waiting prompt (ends the block)
# It is CLI chrome, not conversation. The OLD filter matched the banner's WORDS anywhere on a line
# (``HOLO ARMY`` / ``Ready —`` / ``tools: native``), which wrongly ate a genuine reply that merely
# MENTIONED them. Instead we match the block STRUCTURALLY: the ``ᛝ`` wordmark (a line whose gutter
# column is the runic mask glyph — prose never starts a line with it) OPENS the block, and ONLY while
# the block is open do we drop its body lines (the ``· tools:`` / ``· workspace:`` / ``family=``
# model-info fields, the wrapped ``127.0.0.1:8090`` url, and the ``Ready — …`` hint). A restart that
# reprints the banner just re-opens the block, so EVERY copy is dropped — the "banner repeated per
# observatory restart" symptom — while the parser never emits any of it as a chat entry.
_WF_BANNER_WORDMARK_RE = re.compile(r'^ᛝ')          # ᛝ◢◣ᛝ HOLO ARMY — the block's opening line
_WF_BANNER_BODY_RE = re.compile(                    # dropped ONLY inside an open banner block
    r'·\s*tools:\s+(?:native|text)\b'               #   model-info: · tools: native|text
    r'|·\s*workspace:\s'                            #   model-info: · workspace: … (if tools wrapped off)
    r'|\bfamily\s*=\s*\S'                           #   model-info: family=<x>
    r'|^https?://\S+$'                              #   the wrapped endpoint url line (any port)
    r'|^Ready\s+[—–-]\s',                           #   the empty-state hint line
    re.IGNORECASE,
)
# A gated-bash approval prompt (render.approval_needed): "approval needed  $ <cmd>" — chrome, but
# anchored at line start so a genuine reply like "No approval needed for that read." SURVIVES.
_WF_APPROVAL_RE = re.compile(r'^approval needed\b')
# A refused bash (render.bash_refused): the " bash refused " badge then "$ <cmd>" — chrome, the same
# anchoring. Live 2026-10-25 it was filed into the reply block ("bash refused $ echo …" + "hi").
_WF_REFUSED_RE = re.compile(r'^bash refused\s+\$\s')
# A rendered diff row (render.diff since 2026-10-27: "┊ <lineno> +…", "┊ --- a/x", "┊ @@ …") — the
# edit is shown on the pane under its ▸ tool line; it is chrome, not the model's prose. (Before
# the gutter, diff rows had no marker and leaked into the Conversation as assistant text.)
_WF_DIFF_RE = re.compile(r'^┊')

# ── Shared chrome / artifacts ─────────────────────────────────────────────────
_DONE_RE  = re.compile(r'^[✻⊛✱*]\s+')   # turn-complete spinner, never content
_RESULT_RE = re.compile(r'^[└⎿⌐]\s+|^\s+[└⎿⌐]\s+')
_BANNER_RE = re.compile(
    r'^Claude Code v\d|^Sonnet\s|^~/|^Feature of the week|'
    r'^▶▶|^⏵⏵|^▸\s+auto|^─{5,}|^━{5,}|^={5,}|^\-{5,}|'
    r'automodeon|shift\+tabtocycle|esctointerrupt|'
    r"You've used \d+%|weekly limit|resets |^\(B$",
    re.IGNORECASE,
)
_EMPTY_PROMPT_RE = re.compile(r'^[❯＞>]\s*$')

# Leaked terminal control sequences pyte doesn't consume (CPR ^[[11;1R, OSC 11 rgb color replies).
_ESC_ARTIFACT_RE = re.compile(r'\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]')
_OSC_RGB_ARTIFACT_RE = re.compile(
    r'(?:\x1b\]|\^\[\]|\])1[0-9];rgb:'
    r'[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}'
    r'(?:\x07|\x1b\\)?'
)


def parse(lines: List[str], include_tools: bool = True) -> List[str]:
    """Convert a Wavefront PTY capture into the transcript marker-line format.

    ``include_tools=False`` (Conversation tab) → user + assistant text only;
    ``include_tools=True`` (All tab) → also the ``▸`` tool calls as ``[tool: …]`` notes.
    """
    out: List[str] = []
    role = None        # "user" | "assistant" | None
    buf: List[str] = []
    in_tool = False
    in_fence = False   # inside a ```…``` fenced block (the model's leaked tool-call echo / code)
    in_banner = False  # inside the ᛝ-opened spawn-banner block (chrome — drop its body lines)

    raw_lines = [raw.rstrip() for raw in lines]
    osc_dirty = [bool(_OSC_RGB_ARTIFACT_RE.search(raw)) for raw in raw_lines]
    clean = [
        _OSC_RGB_ARTIFACT_RE.sub("", _ESC_ARTIFACT_RE.sub("", raw))
        for raw in raw_lines
    ]
    # Pre-scan: any ◆ prompt line (even the empty waiting prompt) means wavefront format, so
    # plain-text assistant content is captured even when the user's ◆ model › line scrolled off.
    wavefront_mode = any(_WAVEFRONT_PROMPT_RE.match(c.strip()) for c in clean)

    def flush():
        nonlocal role, buf
        if not role:
            buf = []
            return
        while buf and not buf[-1].strip():
            buf.pop()
        if buf:
            out.append("❯ user" if role == "user" else "● assistant")
            out.extend(buf)
            out.append("")
        role = None
        buf = []

    for line, raw_had_osc in zip(clean, osc_dirty):
        stripped = line.strip()

        # Empty line
        if not stripped:
            if role and buf:
                buf.append("")
            continue

        # OSC color replies are terminal-control artifacts; don't promote leftover text to chat.
        if raw_had_osc:
            continue

        # Fenced ```…``` block (the model's leaked tool-call echo / code) → drop fences + body.
        if _WAVEFRONT_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        # A bare leaked tool-call echo line (finish / message: …) outside a fence → chrome.
        if _WAVEFRONT_TOOLECHO_RE.match(stripped):
            continue
        if _WF_DIFF_RE.match(stripped):
            continue

        # Banner / status bar / separator → always discard
        if _BANNER_RE.match(stripped) or _EMPTY_PROMPT_RE.match(stripped):
            continue

        # Structural spawn-banner BLOCK filter (see the notes above): the ``ᛝ`` wordmark OPENS the
        # block; only INSIDE the open block are the model-info / url / Ready-hint body lines dropped,
        # so a real reply that merely mentions "HOLO ARMY" / "tools: native" / "Ready —" survives.
        if _WF_BANNER_WORDMARK_RE.match(stripped):
            in_banner = True
            continue
        if in_banner:
            if _WF_BANNER_BODY_RE.search(stripped):
                continue
            in_banner = False   # a non-body line closes the block; fall through to handle THIS line
        # A gated-bash approval prompt is chrome (anchored — "No approval needed…" prose survives).
        if _WF_APPROVAL_RE.match(stripped) or _WF_REFUSED_RE.match(stripped):
            continue

        # Wavefront finish: "✓ done  <message>" — the finish-tool MESSAGE is the model's reply. Emit
        # it as the assistant turn (append to any clean prose already buffered, else start the turn),
        # then commit. Without this the reply was flushed away → the "0 assistant turns" symptom.
        m_finish = _WAVEFRONT_FINISH_RE.match(stripped)
        if m_finish:
            msg = m_finish.group(1).strip()
            if msg:
                if role != "assistant":
                    flush()
                    role = "assistant"
                    buf = []
                if not (buf and buf[-1].strip() == msg):
                    buf.append(msg)
                flush()
            elif role == "user":
                flush()
            # A BARE "✓ done": the restyle draws a long finish message (a story, a summary with
            # a list) BELOW the mark, so the reply continues on the next lines — the assistant turn
            # stays open, and the ⊛ footer or the next ◆ prompt closes it. Flushing here split
            # "prose + finish body" into two assistant turns.
            in_tool = in_fence = False
            continue

        # Turn-complete spinner (✻ / ⊛ / *)
        if _DONE_RE.match(stripped):
            flush()
            in_tool = False
            continue

        # Tool-result line (└ prefix)
        if _RESULT_RE.match(line):
            if include_tools and in_tool:
                out.append(f"[result: {stripped}]")
            continue

        # ── Wavefront prompt: ◆ model › [user text] ──────────────────────────────
        m = _WAVEFRONT_PROMPT_RE.match(stripped)
        if m:
            wavefront_mode = True
            flush()
            in_tool = False
            text = m.group(1).strip()
            if text:
                role = "user"
                buf = [text]
            # empty ◆ prompt = waiting for input; no role set
            continue

        # ── Wavefront tool line: ▸ tool_name arg ─────────────────────────────────
        # tool results are NOT rendered to stdout, so after a ▸ line the next plain text IS the
        # assistant's prose response — don't set in_tool; let prose flow into a turn.
        m = _WAVEFRONT_TOOL_RE.match(stripped)
        if m:
            flush()
            in_tool = False
            if include_tools:
                out.append("● assistant")
                note = _WAVEFRONT_TOOL_PAD_RE.sub(r'\1 ', stripped, count=1)
                out.append(f"[tool: {note}]")
                out.append("")
            continue

        # Inside a tool block — capture as result or skip
        if in_tool:
            if include_tools and stripped:
                out.append(f"[result: {stripped}]")
            continue

        # ── Plain text content ────────────────────────────────────────────────
        if role == "user" and wavefront_mode:
            # first plain text after the user turn = start of the assistant response
            flush()
            role = "assistant"
            buf = [stripped]
        elif role:
            buf.append(stripped)
        elif wavefront_mode:
            # plain text with no active role = assistant content (recovers prose whose
            # ◆ prompt scrolled off)
            role = "assistant"
            buf = [stripped]
        # Unknown line outside any turn (no wavefront prompt seen) → discard

    flush()
    return out
