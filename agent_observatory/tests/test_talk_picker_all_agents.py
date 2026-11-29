"""item 9 — /talk TALKING-TO must list EVERY coding agent (not the P1-era 2-agent whitelist).

The honest MATRIX this file backs (9 kinds × listed? · parser? · round-trip-serve-able?):

    kind         picker-listed via        parser (_screen_parser_for)     round-trip serve-able
    ----         -----------------        ---------------------------     ---------------------
    claude       talk_kind/command        claude_transcript.parse         covered (archived)
    codex        talk_kind (+node)        codex_transcript.parse          covered (archived)
    opencode     talk_kind=opencode       opencode_screen.parse           covered (archived)
    qwen         talk_kind=qwen           qwen_transcript.parse           covered (archived)
    antigravity  talk_kind=antigravity    antigravity_transcript.parse    covered (archived)
    hermes       talk_kind=hermes         hermes_transcript.parse         covered (archived)
    grok         agent_kind=grok*         grok_transcript.parse           covered (archived)
    kimi         talk_kind=kimi           kimi_transcript.parse           covered (archived)
    wavefront    talk_kind=wavefront      wavefront_transcript.parse      covered (archived)

    * grok is the only kind transcript._agent_process (/proc comm) does NOT detect, so its
      talk_kind is None; the roster's holo_terminal._agent_kind_of DOES detect it (argv[0]
      basename), and the reply lane resolves grok via _screen_parser_for's command fallback —
      so the round-trip already works; only the picker LISTING was missing. talkKindOf therefore
      resolves talk_kind -> agent_kind -> command, which lists grok via agent_kind.

Proven here (BACKEND, real Python execution): every listed kind routes to a real parser AND is
in the archive set, i.e. /api/session_log/.../latest_reply returns covered=True for it (the reply
round-trip contract). This is the authoritative "the reply lane can serve this kind" cell. (The
browser picker half retired on 2026-10-30 with the browser HologramChat.)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

import app
from observatory import config

_ROOT = app._PKG_ROOT

# The nine agent kinds the suite spawns, each with a dedicated stored-chat parser.
NINE_KINDS = ["claude", "codex", "opencode", "qwen", "antigravity",
              "hermes", "grok", "kimi", "wavefront"]

# The dedicated per-kind parser round-trip test that backs each kind's "parser" matrix cell
# (opencode's parser is the screen parser, tested in test_opencode_screen.py).
_PARSER_TEST_FOR = {
    "claude": "test_claude_transcript.py",
    "codex": "test_codex_transcript.py",
    "opencode": "test_opencode_screen.py",
    "qwen": "test_qwen_transcript.py",
    "antigravity": "test_antigravity_transcript.py",
    "hermes": "test_hermes_transcript.py",
    "grok": "test_grok_transcript.py",
    "kimi": "test_kimi_transcript.py",
    "wavefront": "test_wavefront_transcript.py",
}


# ============================================================= BACKEND: routing + coverage matrix
@pytest.mark.parametrize("kind", NINE_KINDS)
def test_every_agent_kind_routes_to_a_real_parser(kind):
    """Real execution: each of the nine kinds resolves to a callable stored-chat parser with its
    own source tag. This is the parser cell of the matrix — proven, not asserted by string."""
    parser, source = app._screen_parser_for(kind, kind)
    assert callable(parser), f"{kind}: _screen_parser_for returned no parser (would show as a shell)"
    assert source == kind, f"{kind}: expected source tag {kind!r}, got {source!r}"


@pytest.mark.parametrize("kind", NINE_KINDS)
def test_every_agent_kind_is_reply_lane_covered(kind):
    """Real execution: covered = (has a parser) AND (kind is archived) — the exact gate the reply
    lane (/api/session_log/.../latest_reply) uses. Proving it True for every listed kind is the
    round-trip-serve-able cell: the picker never lists a kind the reply lane can't voice."""
    parser, source = app._screen_parser_for(kind, kind)
    assert parser is not None and source in config.CHAT_HISTORY_ARCHIVE_KINDS, \
        f"{kind}: not reply-lane covered (parser={parser is not None}, archived={source in config.CHAT_HISTORY_ARCHIVE_KINDS})"


@pytest.mark.parametrize("kind", NINE_KINDS)
def test_every_agent_kind_has_a_dedicated_parser_test(kind):
    """Each parser cell is backed by a named, existing per-kind round-trip test (the briefing's
    'fixture parity + existing per-agent tests' path for the kinds not spawned live)."""
    t = _ROOT / "tests" / _PARSER_TEST_FOR[kind]
    assert t.is_file(), f"{kind}: backing parser test {t.name} missing"


# FRONTEND: the browser /talk picker (talkKindOf / renderPicker in startTalk) retired on 2026-10-30
# with the browser HologramChat. The backend matrix above is what the desktop app's session list and
# the latest_reply lane still rely on.
