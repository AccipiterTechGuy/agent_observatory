#!/usr/bin/env python3
"""classify_pane_colour.py — read a pane by COLOUR and show what the terminal actually said.

The entry point for ``observatory.colour_transcript``, and the counterpart to
``calibrate_cli_colours.py``: that one MEASURES a CLI's colour vocabulary, this one USES it to
classify a capture into message / prose / code / diff / chrome, and — with ``--parse`` — runs the
real parser over the same capture with the colours supplied, so the difference the colour path
makes to a transcript is visible rather than argued about.

It exists for the same reason the calibration script does: the colour path must be runnable and
checkable from a terminal, by a person or by a coding agent, without a UI. And it is the ONLY
sanctioned caller besides the tests — colour classification renders a full ring through pyte and
must never run on the ~8s archive sweep.

Usage::

    python3 scripts/classify_pane_colour.py --pane 75b90cc286ca
    python3 scripts/classify_pane_colour.py --pane <id> --cli opencode --parse
    python3 scripts/classify_pane_colour.py --file tests/fixtures/raw/opencode_live_probe.ansi \
        --cols 122 --rows 43 --cli opencode

Exit 0 = classified, 1 = the capture carried no colour (the caller would fall back to the shape
rules), 2 = setup error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

try:
    from observatory import colour_transcript as ct
except Exception as exc:  # pragma: no cover - setup failure
    print(f"classify: cannot import the colour modules ({exc})", file=sys.stderr)
    raise SystemExit(2)


def _parser_for(cli: str):
    if cli == "opencode":
        from observatory import opencode_screen
        return opencode_screen.parse
    from observatory import claude_transcript
    return claude_transcript.parse


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pane", help="ptyd pane id — renders the LIVE ring (read-only)")
    src.add_argument("--file", help="a raw capture on disk (a .ansi fixture)")
    ap.add_argument("--cli", default="claude", help="runtime name (claude, opencode, …)")
    ap.add_argument("--cols", type=int, default=122)
    ap.add_argument("--rows", type=int, default=43)
    ap.add_argument("--parse", action="store_true",
                    help="also run the CLI's parser twice — with and without the colours")
    ap.add_argument("--ptyd", default=os.environ.get("PTYD_BASE", "http://127.0.0.1:8132"))
    args = ap.parse_args()

    if args.pane:
        try:
            pane = ct.render_pane(args.pane, args.ptyd)
        except Exception as exc:
            print(f"classify: cannot render pane {args.pane} ({exc})", file=sys.stderr)
            return 2
    else:
        path = Path(args.file)
        geom = path.with_suffix(".geom.json")
        cols, rows = args.cols, args.rows
        if geom.is_file():
            g = json.loads(geom.read_text(encoding="utf-8"))
            cols, rows = int(g.get("cols", cols)), int(g.get("rows", rows))
        # newline="" is not optional: a raw capture positions text with CARRIAGE RETURNS, and
        # Python's universal-newline translation turns every one of them into a line feed. Read
        # with translation on and the fixture renders as shredded text — one prose row interleaved
        # with the row it was meant to overwrite.
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            pane = ct.render(fh.read(), cols, rows)

    marked = args.cli in ct.GUTTER_MARKED
    rows_out = ct.classify(pane, gutter_marker=marked)
    if rows_out is None:
        print("classify: this capture carries NO colour — a caller would fall back to the shape "
              "rules (NO_COLOR, a pipe, a dumb terminal, or an already-stripped capture)")
        return 1

    print(f"pane default: fg {ct.baseline(pane).fg} · bg {ct.baseline(pane).bg}"
          + ("  (gutter-marked CLI)" if marked else ""))
    print()
    for row in rows_out:
        if not row.text.strip():
            continue
        print(f"{row.kind:8} {row.confidence:.1f}  {row.text[:100]}")

    if args.parse:
        parse = _parser_for(args.cli)
        lines = pane.text_lines()
        print("\n── parsed WITHOUT colour (today's rules) ──")
        for line in parse(lines):
            print("  " + line)
        print("\n── parsed WITH colour ──")
        for line in parse(lines, colours=rows_out):
            print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
