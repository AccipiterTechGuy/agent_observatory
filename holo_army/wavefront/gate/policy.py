"""Risk policy: route every tool effect by its `risk_class`, fail closed on anything unknown.

  * ``read``  (read_file / ls / grep) — auto-run, no prompt.
  * ``write`` (write_file / edit_file) — auto-run **inside the workspace**; refused outside root.
  * ``exec``  (bash) — **gated**: never runs until an approver says yes (or explicit auto-approve, or
    the command matches the operator's exec allowlist — release-jail card).

The cross-pane effect router on top of this (calling the observatory's ``actions.py`` envelopes) is
HA-0.8; this module is the in-process risk table the tools consult today. Anything not covered is
refused, never silently allowed.
"""
from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import catalog

# Shell control operators (release-jail card): a command containing ANY of these NEVER matches an
# allowlist entry as a PREFIX — only an EXACT full-line entry may contain one, since the operator
# typed that whole chained command deliberately. This keeps a listed `python3` from being used to
# smuggle `python3 x.py && rm -rf ~` past the gate unapproved. "&" (bare background/chain operator)
# subsumes "&&" — `python3 x.py & rm -rf ~` backgrounds the first command and runs the second
# regardless, the exact same smuggle with one ampersand instead of two (NEEDS_FIX, supervisor
# rework #1: this was missing and let that exact command through).
_CONTROL_OPERATORS = (";", "&", "||", "|", "`", "$(", ">", "<", "\n", "\r")

_EXEC_ALLOWLIST_MAX = 50
_EXEC_ALLOWLIST_LINE_MAX = 2000


def _has_shell_control(cmd: str) -> bool:
    return any(op in cmd for op in _CONTROL_OPERATORS)


def _prefix_match(cmd: str, entry: str) -> bool:
    """True iff `entry` matches `cmd` on leading WORDS: `pip install` matches `pip install pygame`
    (a word boundary follows), never `pip installer` or `pip uninstall`."""
    if not cmd.startswith(entry):
        return False
    if len(cmd) == len(entry):
        return True
    return cmd[len(entry)] in (" ", "\t")


def exec_allowlist_matching_entry(cmd: str, allowlist: list[str]) -> str | None:
    """THE matcher. Returns the allowlist ENTRY that authorizes `cmd`, or ``None``.

    Conservative and fail-closed, consulted BEFORE the approval fallback (release-jail card):

    * An EXACT full-line match against an entry always matches (that entry may contain anything,
      including shell control operators — the operator typed the whole line deliberately).
    * Otherwise `cmd` must contain NO shell control operator (``;``, ``&&``, ``&``, ``||``, ``|``, a
      backtick, ``$(``, ``>``, ``<``, a newline) and must match an entry on leading words.

    Empty allowlist never matches (== today's behavior, everything stays gated).

    The ENTRY (not just a bool) is what the two-allowlists card needs: whether the matched entry is
    ⚠ escape-class decides whether argument containment applies (a shell can name any path, so
    containment is meaningless once one is ticked). ``exec_allowlist_matches`` is a thin wrapper over
    this function — ONE matcher, used identically on the jailed and the released path, because two
    matchers would be two attack surfaces."""
    if not allowlist:
        return None
    stripped = cmd.strip()
    has_control = _has_shell_control(stripped)
    for raw_entry in allowlist:
        entry = (raw_entry or "").strip()
        if not entry:
            continue
        if stripped == entry:
            return entry
        if has_control:
            continue
        if _prefix_match(stripped, entry):
            return entry
    return None


def exec_allowlist_matches(cmd: str, allowlist: list[str]) -> bool:
    """Does `cmd` match an operator-configured allowlist entry? (see
    :func:`exec_allowlist_matching_entry`, of which this is the boolean face — same rules, one
    implementation, no second matcher.)"""
    return exec_allowlist_matching_entry(cmd, allowlist) is not None


def exec_allowlist_from_env(env: dict | None = None) -> list[str]:
    """The operator's IN-JAIL exec allowlist this soldier was spawned with (reads
    ``WAVEFRONT_EXEC_ALLOWLIST``, a JSON array of strings set by the observatory Settings page).
    Non-raising: any bad shape yields ``[]`` (== today's behavior, nothing pre-approved)."""
    return _allowlist_from_env("WAVEFRONT_EXEC_ALLOWLIST", env)


def exec_allowlist_released_from_env(env: dict | None = None) -> list[str]:
    """The operator's OUT-OF-JAIL exec allowlist (``WAVEFRONT_EXEC_ALLOWLIST_RELEASED``,
    two-allowlists card): the CEILING on a RELEASED soldier. Empty/absent ⇒ a released soldier keeps
    today's blanket auto-approve exactly (back-compat: shipping this card may not change an existing
    released setup)."""
    return _allowlist_from_env("WAVEFRONT_EXEC_ALLOWLIST_RELEASED", env)


def confine_exec_args_from_env(env: dict | None = None) -> bool:
    """Whether an ALLOWLISTED command's arguments must resolve INSIDE the workspace
    (``WAVEFRONT_CONFINE_EXEC_ARGS``, two-allowlists card). **Default ON** — only the literal string
    ``"0"`` turns it off, so an absent var (an older spawner, a hand-run soldier) still gets the
    contained behavior. Unticking it in Settings is the operator's one visible place to say "I want a
    genuinely unrestricted local LLM"."""
    source = env if env is not None else os.environ
    return source.get("WAVEFRONT_CONFINE_EXEC_ARGS", "1") != "0"


def _allowlist_from_env(var: str, env: dict | None = None) -> list[str]:
    source = env if env is not None else os.environ
    raw = source.get(var)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data[:_EXEC_ALLOWLIST_MAX]:
        if isinstance(item, str):
            entry = item.strip()
            if entry and len(entry) <= _EXEC_ALLOWLIST_LINE_MAX:
                out.append(entry)
    return out


def release_from_jail_from_env(env: dict | None = None) -> bool:
    """Whether ``WAVEFRONT_RELEASE_JAIL`` (the observatory Settings checkbox) released this soldier's
    exec gate. Only the literal string ``"1"`` releases; unset/empty/anything else stays jailed."""
    source = env if env is not None else os.environ
    return source.get("WAVEFRONT_RELEASE_JAIL") == "1"


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


class Gate:
    def __init__(
        self,
        workspace: str | Path,
        *,
        approver: Callable[[str], bool] | None = None,
        auto_approve_exec: bool = False,
        exec_allowlist: list[str] | None = None,
        exec_allowlist_released: list[str] | None = None,
        confine_exec_args: bool = True,
    ):
        self.workspace = Path(workspace).resolve()
        self.approver = approver
        self.auto_approve_exec = auto_approve_exec
        self.exec_allowlist = list(exec_allowlist) if exec_allowlist else []
        # The OUT-OF-JAIL ceiling (two-allowlists card): consulted ONLY when auto_approve_exec is on.
        # Empty ⇒ released means blanket auto-approve, exactly as it did before this card.
        self.exec_allowlist_released = list(exec_allowlist_released) if exec_allowlist_released else []
        self.confine_exec_args = bool(confine_exec_args)

    def authorize(self, risk_class: str, *, detail: str = "", path: str | Path | None = None) -> Decision:
        # read AND write are contained to the workspace: an absolute path or ../.. escape is refused,
        # never read/written (defends against model- or repo-file prompt-injection exfiltration).
        if risk_class in ("read", "write"):
            if path is not None and not self._inside(path):
                return Decision(False, f"refused: {risk_class} outside the workspace root is not allowed ({path})")
            return Decision(True)
        if risk_class == "exec":
            # Two allowlists, one matcher (two-allowlists card). RELEASED no longer short-circuits:
            # it consults the OUT-OF-JAIL list first, so the operator can put a ceiling on a released
            # soldier. Empty list on either side reproduces the pre-card behavior exactly:
            #   released + []     -> blanket auto-approve (today's release)
            #   jailed   + []     -> nothing matches, straight to the approval gate (today's jail)
            # A matched-but-uncontained command falls back to the APPROVAL GATE rather than being
            # refused outright: the operator stays in the loop instead of being locked out.
            contained_block = ""
            if self.auto_approve_exec:
                if not self.exec_allowlist_released:
                    return Decision(True, "auto-approved (exec)")
                entry = exec_allowlist_matching_entry(detail, self.exec_allowlist_released)
                if entry is not None:
                    if self._exec_args_contained(detail, entry):
                        return Decision(True, "allowlisted (released)")
                    contained_block = self._containment_note()
            else:
                entry = exec_allowlist_matching_entry(detail, self.exec_allowlist)
                if entry is not None:
                    if self._exec_args_contained(detail, entry):
                        return Decision(True, "allowlisted")
                    contained_block = self._containment_note()
            if self.approver is not None and self.approver(detail):
                return Decision(True, "approved")
            return Decision(False, f"refused: `{detail}` — bash execution is refused{contained_block}")
        return Decision(False, f"refused: unknown risk class {risk_class!r}")  # fail-closed

    def _containment_note(self) -> str:
        return (" (allowlisted, but its arguments resolve OUTSIDE the workspace "
                f"{self.workspace} — approval required)")

    # ---------------------------------------------------------------- argument containment (exec)
    def _exec_args_contained(self, cmd: str, entry: str) -> bool:
        """Do this allowlisted command's arguments stay INSIDE the workspace?

        This is what a jail means for ``exec``. The read/write branch above path-checks the fs TOOLS,
        but a bash command runs with the soldier's own privileges and can name ANY path on the
        machine — and matching is on leading words, so a ticked ``cat`` otherwise means
        ``cat ~/.ssh/id_rsa``. That is arbitrary read of the whole machine punched straight through
        the jail, and the soldier reads untrusted repo content, so it is exactly the prompt-injection
        exfiltration path the fs containment exists to close.

        Rules (fail-closed — anything we cannot resolve counts as OUTSIDE):

        * containment OFF (the operator's explicit Settings choice) ⇒ always contained.
        * a ⚠ ESCAPE-CLASS entry ⇒ always "contained", because it genuinely is not: a shell can name
          any path, so containment is meaningless once one is ticked. Asserted in the tests and said
          plainly in the UI rather than implying a protection a ticked ``bash`` already removed.
        * argv[0] is the program; every later non-flag token is treated as a path and must resolve
          (``..`` and symlinks followed via ``Path.resolve()``) inside the workspace. A bare word
          like ``grep``'s pattern resolves to a workspace-relative path and so passes harmlessly.
        * an inline-code flag (``python3 -c``) is UNCONTAINABLE — there is no path to contain, and
          the code can name any path. Falls back to the approval gate.
        * an unlexable line, or a token carrying shell expansion (``$``/backtick/``~user``), is
          ambiguous ⇒ OUTSIDE.
        """
        if not self.confine_exec_args:
            return True
        if catalog.is_escape_class(entry):
            return True   # a shell was ticked; containment cannot bind it (documented, not assumed)
        text = (cmd or "").strip()
        try:
            words = shlex.split(text)
        except ValueError:
            return False
        for word in words[1:]:
            if catalog.is_inline_code_flag(word):
                return False        # inline code, spaced OR attached: nothing to contain
            flag, _value = catalog.split_flag(word)
            if flag is not None:
                # A flag, but its ATTACHED value may still be a path (`grep -f/etc/passwd`,
                # `--file=/etc/shadow`) — check every candidate hiding in it. Audit rework #1: this
                # branch used to `continue` on anything starting with a dash, which is precisely how
                # an attached value walked past containment.
                if not all(self._token_contained(v) for v in catalog.flag_value_paths(word)):
                    return False
                continue
            if not self._token_contained(word):
                return False
        return True

    def _token_contained(self, word: str) -> bool:
        if "$" in word or "`" in word:
            return False            # shell expansion: unresolvable at gate time
        return self._arg_inside(word)

    def _arg_inside(self, word: str) -> bool:
        expanded = os.path.expanduser(word)          # bash would expand `~`; so must we
        if expanded.startswith("~"):
            return False                             # `~someone-else` we cannot resolve => outside
        try:
            target = Path(expanded)
            if not target.is_absolute():
                target = self.workspace / target
            resolved = target.resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return resolved == self.workspace or self.workspace in resolved.parents

    def _inside(self, path: str | Path) -> bool:
        try:
            Path(path).resolve().relative_to(self.workspace)
            return True
        except ValueError:
            return False
