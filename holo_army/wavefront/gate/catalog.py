"""The exec CATALOG: the vetted command list the observatory Settings page renders as a tick-grid
(two-allowlists card), plus the ⚠ ESCAPE-CLASS marking rule that makes a dangerous tick legible.

Why a catalog at all: the shipped free-text allowlist textarea is silent about consequence. A
mistyped entry either does nothing or does far more than intended, and the operator cannot see the
resulting policy at a glance. A grid of known commands with two ticks (IN JAIL / OUT OF JAIL) shows
the whole policy at once and makes each choice deliberate.

**The catalog is COMPLETE — shells and network clients included.** The operator owns the machine and
decides what their own local LLM may run; this module does NOT withhold capability. What it MUST do
is MARK the entries that differ in kind rather than degree:

  * ⚠ **escape-class** — `bash`, `sh`, `sudo`, `curl`, `python3 -c` … Because matching is on leading
    WORDS (see ``policy.exec_allowlist_matches``), an entry of bare ``bash`` does not "allow bash",
    it allows ``bash -c '<anything>'``. Ticking one of these IN JAIL is functionally identical to
    releasing the soldier from jail, and it also bypasses the argument containment of
    ``policy.Gate._exec_args_contained`` (a shell can name any path). Legitimate — just never
    accidental: the UI marks them ⚠, confirms the first tick, and stops claiming JAILED once one is
    ticked.
  * **ordinary** — everything else. Bounded by argument containment when that setting is ON.

``is_escape_class`` is the SINGLE rule, applied to catalog entries and to operator-typed custom
entries alike, so a hand-added ``curl`` is marked ⚠ exactly like the catalog one. A catalog entry
whose leading token is dangerous but which is NOT marked fails the CI test in
``holo_army/tests/test_wavefront_exec_catalog.py`` — the marker is the guarantee here, not absence.
"""
from __future__ import annotations

import shlex

# Programs that spawn a shell, wrap/exec another program, or reach the network. An allowlist entry
# LED by one of these is escape-class: prefix matching hands the soldier everything after it.
ESCAPE_TOKENS = frozenset({
    # shells / shell-alikes
    "bash", "sh", "zsh", "dash", "ksh", "fish", "csh", "tcsh",
    # exec wrappers / privilege
    "env", "xargs", "eval", "exec", "nohup", "setsid", "time", "timeout", "watch",
    "sudo", "su", "doas", "chroot", "nice", "ionice", "script", "expect",
    # remote / network clients
    "ssh", "scp", "sftp", "rsync", "curl", "wget", "nc", "ncat", "netcat", "socat", "telnet", "ftp",
    # interpreters that trivially exec (a bare `perl`/`ruby`/`node` is `-e` away from a shell)
    "perl", "ruby", "node", "php", "lua", "awk", "gawk", "make", "cmake", "npm", "npx", "docker",
})

# Flags that hand an interpreter INLINE CODE instead of a file path: `python3 -c 'os.system(...)'`.
# An entry naming one is escape-class, and (separately) a COMMAND using one can never be contained
# by argument checking — there is no path to contain. See policy._exec_args_contained.
INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "--command", "-Command"})


def split_flag(token: str) -> tuple[str | None, str | None]:
    """Normalise a flag token into ``(flag, attached_value)``; ``(None, None)`` if it is not a flag.

    THE reason this exists (audit rework #1): ``shlex`` lexes the ATTACHED form
    ``python3 -c'print(open("/etc/passwd").read())'`` into the SINGLE token
    ``-cprint(open("/etc/passwd").read())``. That token is not equal to ``-c`` and it starts with a
    dash, so a naive "starts with - ⇒ it's a flag, skip it" check waved arbitrary code straight
    through containment, and ``is_escape_class`` did not mark it. Same shape for an attached path:
    ``grep -f/etc/passwd``. Both callers now normalise through here, so the two can never disagree.

        -c 'code'       -> ("-c", None)      (value is the NEXT token; caller sees "-c" itself)
        -c'code'        -> ("-c", "'code'"-lexed body)
        -f/etc/passwd   -> ("-f", "/etc/passwd")
        -la             -> ("-l", "a")
        --eval=code     -> ("--eval", "code")
        --tb=long       -> ("--tb", "long")
    """
    if not token.startswith("-") or token in ("-", "--"):
        return (None, None)
    if token in INLINE_CODE_FLAGS:          # exact long-ish forms like -Command survive intact
        return (token, None)
    if token.startswith("--"):
        name, sep, value = token.partition("=")
        return (name, value if sep else None)
    return (token[:2], token[2:] or None)


def is_inline_code_flag(token: str) -> bool:
    """Does this token hand an interpreter inline code — in either the spaced (``-c``) or the
    ATTACHED (``-c'...'``) form? Nothing behind such a flag is a path, so nothing about it can be
    contained; the caller must fall back to the approval gate."""
    if token in INLINE_CODE_FLAGS:
        return True
    flag, _ = split_flag(token)
    return flag in INLINE_CODE_FLAGS


def flag_value_paths(token: str) -> list[str]:
    """Every path candidate hiding in a flag's ATTACHED value, for containment to check.

    Fail-closed about bundled short flags: ``-xzf/etc/passwd`` bundles ``-x -z -f`` and then a path,
    so the value alone (``zf/etc/passwd``) looks innocently relative. We therefore return the whole
    value AND every suffix that starts at a ``/``, and the caller requires ALL of them to be inside
    the workspace. ``-la`` yields just ``["a"]``, which resolves inside and passes harmlessly."""
    _, value = split_flag(token)
    if not value:
        return []
    out = [value]
    out.extend(value[i:] for i, ch in enumerate(value) if ch == "/" and i)
    return out

_INTERPRETERS = frozenset({"python", "python2", "python3", "perl", "ruby", "node", "php", "lua"})


def is_escape_class(entry: str) -> bool:
    """Is this allowlist entry ⚠ escape-class — i.e. does ticking it hand the soldier arbitrary
    execution (and bypass argument containment) regardless of which box it was ticked in?

    True when the entry's leading program is a shell / exec wrapper / privilege tool / network
    client, or when it hands an interpreter inline code (``python3 -c``). Applied to catalog entries
    AND to operator-typed custom entries, so nothing dangerous can look ordinary.

    Fail-closed: an entry we cannot even lex (unbalanced quote) is treated as escape-class."""
    text = (entry or "").strip()
    if not text:
        return False
    try:
        words = shlex.split(text)
    except ValueError:
        return True  # unlexable => we cannot reason about it => treat as dangerous
    if not words:
        return False
    lead = words[0].rsplit("/", 1)[-1]  # `/bin/bash` and `bash` are the same capability
    if lead in ESCAPE_TOKENS:
        return True
    # Spaced OR attached inline-code flag: `python3 -c 'x'` and `python3 -c'x'` are the same
    # capability and must carry the same ⚠ marking (audit rework #1 — the attached form did not).
    if lead in _INTERPRETERS and any(is_inline_code_flag(w) for w in words[1:]):
        return True
    return False


# The catalog rendered as the tick-grid. (command, note) — the ⚠ marking is DERIVED by
# is_escape_class rather than hand-declared, so a command added here can never be silently ordinary.
# `confirm` entries additionally ask once on first tick: escape-class ones because ticking them ==
# releasing, and `rm` because uncontained it cannot be undone.
_ORDINARY: tuple[tuple[str, str], ...] = (
    ("ls", "list a directory"),
    ("pwd", "print the working directory"),
    ("cat", "print a file"),
    ("head", "print the first lines of a file"),
    ("tail", "print the last lines of a file"),
    ("wc", "count lines/words/bytes"),
    ("file", "identify a file type"),
    ("stat", "file metadata"),
    ("tree", "directory tree"),
    ("grep", "search file contents"),
    ("rg", "ripgrep — search file contents"),
    ("find", "find files by name"),
    ("diff", "compare two files"),
    ("git status", "working-tree status"),
    ("git diff", "show unstaged changes"),
    ("git log", "commit history"),
    ("git add", "stage changes"),
    ("git commit", "commit staged changes"),
    ("python3", "run a Python script (workspace code — that IS the jail's purpose)"),
    ("pytest", "run the test suite"),
    ("pip install", "install a package (network + arbitrary setup.py — but not a shell)"),
    ("mkdir", "create a directory"),
    ("touch", "create an empty file"),
    ("mv", "move/rename"),
    ("cp", "copy"),
    ("rm", "DELETE files — contained it can only delete inside the workspace; uncontained it cannot be undone"),
)

_ESCAPE: tuple[tuple[str, str], ...] = (
    ("bash", "a shell: `bash -c '<anything>'` — ticking this IS releasing from jail"),
    ("sh", "a shell — same as bash"),
    ("zsh", "a shell — same as bash"),
    ("env", "runs any program with any environment"),
    ("xargs", "runs any program with arguments from stdin"),
    ("sudo", "runs any program AS ROOT"),
    ("ssh", "runs any command on another machine"),
    ("curl", "network client — can fetch and (with a pipe/-o) plant anything"),
    ("wget", "network client — same as curl"),
    ("nc", "raw network connections in and out"),
    ("python3 -c", "inline Python — `python3 -c 'os.system(...)'` is a shell"),
)

_CONFIRM_ORDINARY = frozenset({"rm"})


def _entry(command: str, note: str) -> dict:
    escape = is_escape_class(command)
    return {
        "command": command,
        "note": note,
        "escape_class": escape,
        "confirm": escape or command in _CONFIRM_ORDINARY,
    }


#: The catalog the Settings grid renders, in display order: ordinary first, then the ⚠ block.
EXEC_CATALOG: tuple[dict, ...] = tuple(
    [_entry(c, n) for c, n in _ORDINARY] + [_entry(c, n) for c, n in _ESCAPE]
)

CATALOG_COMMANDS: frozenset[str] = frozenset(e["command"] for e in EXEC_CATALOG)

#: The one-click "tick the safe defaults" set for the IN-JAIL box — the everyday look-around commands
#: whose absence caused the live incident (gemma soldier 2026-07-18: `bash pwd` gated, the model spun
#: on `ls` until max_steps). Read-mostly and bounded by argument containment; NOTHING escape-class,
#: nothing that mutates or deletes, no network. Offered as a button — never auto-inserted, because
#: default-empty must keep meaning exactly today's behavior.
SAFE_DEFAULTS: tuple[str, ...] = (
    "ls", "pwd", "cat", "head", "tail", "wc", "file", "stat", "tree",
    "grep", "rg", "find", "diff", "git status", "git diff", "git log",
    "python3", "pytest",
)


def catalog_payload() -> list[dict]:
    """The catalog as plain JSON-able dicts for the Settings API (single source of truth — the
    browser never carries its own copy of the ⚠ marking)."""
    return [dict(e) for e in EXEC_CATALOG]
