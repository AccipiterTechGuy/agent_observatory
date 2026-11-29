"""Reply cleanup + a small markdown renderer for the wavefront pane.

Two jobs, both pure (string in, rich ``Text`` out):

* :func:`clean_reply` removes what a model's reply carries that is NOT for a human to read: the
  TEXT-floor tool fence (```` ```tool … ``` ````, already parsed into an action by
  ``tools/parse.py``), Qwen-family XML tool markup (``<tool_call>``, ``<function=…>``,
  ``<parameter=…>`` and stray closers such as ``</parameter>``), and ``<think>…</think>``
  reasoning (counted, so the pane can say a thought happened without printing it).
* :func:`render_markdown` draws headings, lists, quotes, rules, fenced code and inline
  ``**bold**`` / ``*italic*`` / ```code``` in the brand palette, line by line. Deliberately NOT
  ``rich.markdown``: that draws boxes around headings and code, and the observatory reads this
  pane's screen (``observatory/wavefront_transcript.py``) — every line here stays plain text that
  parser already understands.
"""
from __future__ import annotations

import re

from rich.text import Text

# The TEXT-floor tool fence, same shape tools/parse.py consumes (name may trail ```tool), anchored
# at line starts so prose mentioning ```toolbar is left alone. (The loop already cuts each parsed
# call's exact span out of the reply; this catches a fence the parser rejected.)
_TOOL_FENCE = re.compile(r"^[ \t]*```tool\b[^\n]*\n.*?^[ \t]*```[ \t]*$\n?", re.DOTALL | re.MULTILINE)
# Stray Qwen-family tool tags: closers, and openers that carry a name (never a bare word in prose).
_STRAY_TAG = re.compile(r"</(?:tool_call|function|parameter)>|<tool_call>|<(?:function|parameter)=[^>\n]*>")
_BLANK_RUN = re.compile(r"\n{3,}")


def _cut_blocks(text: str, opener: str, closer: str) -> str:
    """Remove every ``opener … closer`` span (an unclosed opener runs to the end). Linear: a
    regex ``.*?`` here goes quadratic on a reply full of unclosed openers."""
    out, pos = [], 0
    while True:
        i = text.find(opener, pos)
        if i < 0:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos:i])
        j = text.find(closer, i + len(opener))
        if j < 0:
            return "".join(out)
        pos = j + len(closer)


def _cut_thinking(text: str) -> tuple[str, int]:
    """``<think>…</think>`` removed and counted. A lone ``</think>`` (Qwen3 templates open the
    block in the PROMPT, so the reply starts inside it) ends a block that began at the start."""
    words = 0
    if "</think>" in text and "<think>" not in text.split("</think>", 1)[0]:
        head, text = text.split("</think>", 1)
        words += len(head.split())
    out, pos = [], 0
    while True:
        i = text.find("<think>", pos)
        if i < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:i])
        j = text.find("</think>", i + 7)
        words += len(text[i + 7:(j if j >= 0 else len(text))].split())
        if j < 0:
            break
        pos = j + 8
    return "".join(out), words


def clean_reply(text: str) -> tuple[str, int]:
    """``(prose, thought_words)``: the reply with tool markup and reasoning removed."""
    text, thought_words = _cut_thinking(text or "")
    text = _TOOL_FENCE.sub("", text)
    text = _cut_blocks(text, "<tool_call>", "</tool_call>")
    text = _cut_blocks(text, "<function=", "</function>")
    text = _STRAY_TAG.sub("", text)
    text = _BLANK_RUN.sub("\n\n", text)
    return text.strip(), thought_words


_HEADING = re.compile(r"^(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^(\s*)(\d+)([.)])\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
# A fence line is ONLY a fence (``` plus an optional language) — "```print('hi')```" on one
# line is inline code, not an opener that swallows the rest of the reply.
_FENCE = re.compile(r"^\s*```[^`]*$")
# Inline spans, tried left to right: `code`, **bold**, *italic*. Spans are bounded (a reply with
# one stray `*` must not cost a quadratic scan of an 18K-character line). No underscore emphasis:
# agents write __init__ and snake_case_names far more than _emphasis_.
_INLINE = re.compile(r"`([^`\n]{1,400})`|\*\*([^*\n]{1,400}?)\*\*"
                     r"|(?<![\w*])\*(?![\s*])([^*\n]{1,400}?)(?<!\s)\*(?!\w)")


def _inline(text: str, base: str, palette: dict) -> Text:
    out = Text()
    pos = 0
    for m in _INLINE.finditer(text):
        out.append(text[pos:m.start()], style=base)
        code, bold, ital = m.groups()
        if code is not None:
            out.append(code, style=palette["code"])
        elif bold is not None:
            out.append(bold, style=f"bold {palette['strong']}")
        else:
            out.append(ital, style=f"italic {base}".strip())
        pos = m.end()
    out.append(text[pos:], style=base)
    return out


def render_markdown(text: str, palette: dict, width: int = 80) -> Text:
    """The reply as styled lines. ``palette`` keys: ink, strong, accent, code, dim, quote — and,
    optionally, code_block (fenced body; defaults to code, so a chip-styled ``code`` with a
    background can leave fenced lines unboxed) and bullet (list markers; defaults to accent)."""
    out = Text()
    in_code = False
    for line in text.splitlines():
        if _FENCE.match(line):
            # The fence stays on screen (dim): the observatory's Conversation parser drops a
            # fenced block whole, so code lines are never misread as its ▸ / ⊛ / ◆ markers.
            in_code = not in_code
            out.append(line.strip() + "\n", style=palette["dim"])
            continue
        if in_code:
            out.append("  " + line + "\n", style=palette.get("code_block", palette["code"]))
            continue
        m = _HEADING.match(line)
        if m:
            level, title = len(m.group(1)), m.group(2)
            style = f"bold {palette['accent'] if level <= 2 else palette['strong']}"
            out.append_text(_inline(title, style, palette))
            out.append("\n")
            continue
        if _RULE.match(line):
            out.append("─" * max(8, min(width, 60)) + "\n", style=palette["dim"])
            continue
        m = _BULLET.match(line)
        if m:
            out.append(m.group(1) + "  • ", style=palette.get("bullet", palette["accent"]))
            out.append_text(_inline(m.group(2), palette["ink"], palette))
            out.append("\n")
            continue
        m = _NUMBERED.match(line)
        if m:
            out.append(f"{m.group(1)}  {m.group(2)}{m.group(3)} ",
                       style=palette.get("bullet", palette["accent"]))
            out.append_text(_inline(m.group(4), palette["ink"], palette))
            out.append("\n")
            continue
        m = _QUOTE.match(line)
        if m:
            out.append("│ ", style=palette["accent"])
            out.append_text(_inline(m.group(1), f"italic {palette['quote']}", palette))
            out.append("\n")
            continue
        out.append_text(_inline(line, palette["ink"], palette))
        out.append("\n")
    out.rstrip()
    return out
