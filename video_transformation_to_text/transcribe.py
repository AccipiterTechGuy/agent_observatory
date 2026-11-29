#!/usr/bin/env python3
"""Entry point for video_transformation_to_text.

The implementation lives in the `vtt/` package (util, sources, stt, writers,
summarize, cli). This shim just wires the project root onto sys.path so the
package imports cleanly whether invoked as `./run.sh`, `python transcribe.py`,
or from another directory.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vtt.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
