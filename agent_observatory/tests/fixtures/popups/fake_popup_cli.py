"""A tiny fake CLI for the pop-up guard's live test (tests/test_popup_guard_real_ptyd.py).

Usage: fake_popup_cli.py <mode> <record-file>

* ``upsell``  — draws claude 2.1.322's fullscreen-renderer upsell, word for word (the rows, the
  ``❯`` cursor, the footer), takes arrow keys and Enter the way claude does, and RECORDS the option
  Enter picked ("PICKED Not now" / "PICKED Yes, try it"). Then it draws an idle prompt and records
  every submitted line ("LINE /model opus") — and every byte typed WHILE the upsell was showing
  ("TYPED_INTO_POPUP …"), which is the defect.
* ``unknown`` — draws a menu no catalogue entry describes, in claude's shape and footer, and
  RECORDS EVERY BYTE IT RECEIVES ("BYTE …"). The guard's promise is that this file stays empty.
* ``tall`` — the same unknown menu drawn the way OpenCode draws a dialog: around row 140 of a
  300-row pane, with only cwd/version chrome on the bottom row. Every byte is recorded too.

The test spawns it under the name ``claude`` so the suite treats the pane as a claude pane.
"""
import os
import select
import sys
import termios
import time
import tty

MODE, RECORD = sys.argv[1], sys.argv[2]
BANNER = [" ▐▛███▛█  Claude Code v2.1.322",
          "▝▜██████▀  Sonnet 5.5 with medium effort · Claude Max",
          " ▝▝   ▝▝   /home/user/project", ""]
RULE = "─" * 100
UPSELL = ["  Try the new fullscreen renderer?", "",
          "  · Flicker-free output — fixes the flashing you see during long responses",
          "  · Mouse support — click to move your cursor or expand results",
          "  · Selected text auto-copies to your clipboard", ""]
UPSELL_ROWS = ["Yes, try it", "Not now"]
UNKNOWN = ["  Turn on the experimental memory sync?", ""]
UNKNOWN_ROWS = ["Yes, sync it", "Not this time"]
FOOTER = ["", "  Enter to confirm · Esc to cancel"]


def record(line: str) -> None:
    with open(RECORD, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def draw(lines) -> None:
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines))
    sys.stdout.flush()


def tall_menu(head, rows, cursor) -> None:
    body = [f"  {'❯' if i == cursor else ' '} {i + 1}. {r}" for i, r in enumerate(rows)]
    out = "\x1b[2J\x1b[H"
    for k, line in enumerate([RULE] + head + body + FOOTER):
        out += f"\x1b[{140 + k};1H{line}"
    out += "\x1b[299;1H  /home/user/project   fake-cli v0.0.1"
    sys.stdout.write(out)
    sys.stdout.flush()


def menu(head, rows, cursor) -> None:
    body = [f"  {'❯' if i == cursor else ' '} {i + 1}. {r}" for i, r in enumerate(rows)]
    draw(BANNER + [RULE] + head + body + FOOTER)


def idle(history, composer) -> None:
    draw(BANNER + [f"> {h}" for h in history] + ["", RULE, f"❯ {composer}", RULE,
                                                  "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ? for shortcuts"])


def main() -> None:
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    open(RECORD, "a").close()
    try:
        deadline = time.time() + 120
        state, cursor, history, composer = "menu", 0, [], ""
        head, rows = (UPSELL, UPSELL_ROWS) if MODE == "upsell" else (UNKNOWN, UNKNOWN_ROWS)
        (tall_menu if MODE == "tall" else menu)(head, rows, cursor)
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                continue
            data = os.read(fd, 1024)
            if not data:
                return
            if MODE in ("unknown", "tall"):
                record("BYTE " + repr(data))         # ANY byte is a failure of the guard
                continue
            if state == "menu":
                if data == b"\x1b[B":
                    cursor = min(cursor + 1, len(rows) - 1)
                elif data == b"\x1b[A":
                    cursor = max(cursor - 1, 0)
                elif data == b"\r":
                    record("PICKED " + rows[cursor])
                    state = "idle"
                    idle(history, composer)
                    continue
                else:
                    record("TYPED_INTO_POPUP " + repr(data))
                menu(head, rows, cursor)
                continue
            if data == b"\x15":
                composer = ""
            elif data == b"\r":
                if composer:
                    history.append(composer)
                    record("LINE " + composer)
                composer = ""
            elif not data.startswith(b"\x1b"):
                composer += data.decode("utf-8", "replace")
            idle(history, composer)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


if __name__ == "__main__":
    main()
