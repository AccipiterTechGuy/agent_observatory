"""HA-T-P1 / HA-T-P2 — the wavefront-TUI presentation polish (POLISH_PLAN P1, BRAND v3).

Pure-rendering contracts — NO model, NO network, NO pane. We drive the :class:`Renderer` through a
captured ``rich`` Console and assert the branded surface a human sees:

  * **HA-T-P1** — the branded BANNER carries the ``HOLO ARMY`` wordmark (STRONG) behind the BLUE
    horned mask + the model-name headline + ``tools:`` (native|text from caps, amber) +
    ``workspace:`` — on the Option C (Tokyo Night) palette, never "claude"; ``family=`` only when
    the family is actually known.
  * **HA-T-P2** — the interactive INPUT AFFORDANCE emits the one-time empty-state hint + the branded
    amber ``◆ <model> ›`` prompt glyph (so the pane is never a bare cursor), and ``/help`` lists
    commands.

These guard the look-and-feel contract so a palette/wordmark regression can't slip in silently. The
agent loop / tools / gate / transcripts are untouched (presentation-only).
"""
from __future__ import annotations

import io

from rich.console import Console

from holo_army.wavefront.tui import Renderer

# The Option C truecolors that MUST appear in the rendered SGR (2026-10-30).
_STRONG_SGR = "38;2;226;232;240"  # #E2E8F0 — wordmark + model headline
_PROMPT_SGR = "38;2;224;175;104"  # #E0AF68 — prompt glyph, tools route, /help
_BLUE_SGR = "38;2;122;162;247"    # #7AA2F7 — the horned mask
# The superseded v3 bone/gold palette must not survive the switch.
_BONE_SGR = "38;2;233;227;213"  # #E9E3D5
_GOLD_SGR = "38;2;230;184;74"   # #E6B84A
# v1 cyan must never reappear from an aborted run.
_CYAN_SGR = "38;2;34;224;255"   # #22E0FF — the superseded v1 primary


def _console(buf: io.StringIO) -> Console:
    # force_terminal + color_system so rich emits truecolor SGR regardless of COLORTERM in env.
    # no_color=False is load-bearing too: rich honours a NO_COLOR=1 in the RUNNER's environment even
    # under force_terminal, stripping every SGR but bold — which silently turned this brand contract
    # into a false failure when the suite ran from a pane that exports it. Pinned, not env-dependent.
    return Console(file=buf, force_terminal=True, color_system="truecolor", no_color=False, width=100)


# --------------------------------------------------------------------------- HA-T-P1: branded banner
def test_ha_t_p1_banner_is_branded_with_model_tools_workspace():
    buf = io.StringIO()
    r = Renderer("gemma3-e4b", console=_console(buf))
    r.banner(endpoint="http://127.0.0.1:8090/v1", family="gemma",
             native_tools=True, workspace="/tmp/wavefront-ws")
    out = buf.getvalue()

    assert "HOLO ARMY" in out                 # the wordmark line
    assert "gemma3-e4b" in out                # the model-name headline (the grid label)
    assert "tools:" in out and "native" in out  # caps-driven tools chip
    assert "workspace:" in out and "/tmp/wavefront-ws" in out
    assert _STRONG_SGR in out                 # the wordmark / headline ink is actually emitted
    assert _PROMPT_SGR in out                 # amber on the tools route
    assert _BLUE_SGR in out                   # the blue horned mask
    assert _BONE_SGR not in out and _GOLD_SGR not in out   # the v3 palette is gone
    assert "family=gemma" in out              # a known family is still shown
    # off-brand / forbidden strings never reach the rendered surface.
    assert _CYAN_SGR not in out               # the superseded v1 cyan is gone
    assert "dark_green" not in out
    assert "claude" not in out.lower()


def test_ha_t_p1_banner_text_route_when_no_native_tools():
    buf = io.StringIO()
    r = Renderer("deepseek-coder", console=_console(buf))
    r.banner(native_tools=False, workspace="/srv/app")
    out = buf.getvalue()

    assert "HOLO ARMY" in out
    assert "deepseek-coder" in out
    assert "tools:" in out and "text" in out   # the FLOOR route reads "text", not "native"


def test_ha_t_p1_banner_omits_an_unknown_family():
    """The probe reports ``family=unknown`` for most served models — noise on the info line."""
    for family in ("unknown", "Unknown", "none", " unknown "):
        buf = io.StringIO()
        r = Renderer("qwen3.8", console=_console(buf))
        r.banner(endpoint="http://127.0.0.1:8700/v1", family=family, native_tools=False,
                 workspace="/srv/app")
        assert "family=" not in buf.getvalue(), family


# ---------------------------------------------------------------- HA-T-P2: interactive input affordance
def test_ha_t_p2_prompt_and_hint_are_emitted():
    buf = io.StringIO()
    r = Renderer("qwen3-coder", console=_console(buf))
    r.empty_state_hint()
    r.prompt()
    out = buf.getvalue()

    # the empty-state hint tells a human the pane is waiting for a goal.
    assert "Ready" in out and "press Enter" in out and "/help" in out
    # the branded amber prompt glyph + the model name — not a bare cursor.
    assert "◆" in out
    assert "qwen3-coder" in out
    assert "›" in out
    assert _PROMPT_SGR in out                  # the prompt is rendered in amber
    assert _GOLD_SGR not in out
    assert _CYAN_SGR not in out                # never the superseded v1 cyan


def test_ha_t_p2_help_lists_commands():
    buf = io.StringIO()
    r = Renderer("qwen3-coder", console=_console(buf))
    r.help()
    out = buf.getvalue()

    assert "/help" in out and "/quit" in out and "/exit" in out
    assert "claude" not in out.lower()
