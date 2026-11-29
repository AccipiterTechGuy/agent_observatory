"""WSL detection and the honest ``windows/wsl2`` capability truth (train card W1).

WSL is a **Linux** kernel hosted by Windows: WSL2 runs a real Microsoft-built kernel in a
lightweight VM, WSL1 is a syscall-translation layer. Both report ``sys.platform ==
"linux"``, so this file lives in ``platform/linux/`` — it is loaded on Linux only and is
never imported on native win32 (see the load matrix in this folder's README). Detection
reads ``/proc/sys/kernel/osrelease``, a ``/proc`` read, which is exactly the kind of
Linux-only sensing this folder exists to hold.

## What this ships, and what it deliberately does NOT

Evidence base: ``agent_observatory/docs/research/WINDOWS_SUPPORT_SYNTHESIS.md`` §2.3
(WSL2 viability), §4 (what could not be verified) and §5 card W1/W2.

Card W1 ships **no Windows support claim**. Every runtime capability below is born
``expected-ok-untested``: source-backed by the synthesis, but **no researcher ran anything
on real Windows or WSL2 hardware** (§4 item 13). Only card W2 — the hardware gate that
runs the arena's real ``bwrap_argv()`` on a real Win11 host — may flip a row to
``supported`` or to a recorded ``unsupported: <reason>``.

WSL1 is different, and it is a refusal rather than an untested row: since Codex 0.115 the
Linux sandbox moved to ``bubblewrap`` and WSL1 is explicitly unsupported by its vendor
(§2.3), the failing bwrap report in codex issue #16076 is a WSL1 environment, and the
9p/inotify file-watching story is unreliable there. So WSL1 is refused loudly — never
degraded silently into a half-working install.

An unrecognised ``microsoft``-ish kernel is reported as ``wsl (version undetermined)``
with both possibilities spelled out. It never guesses ``supported``: it falls back to the
``unsupported: <reason>`` label, because failing closed is the only honest default when
the version — and therefore whether the jail can work at all — is unknown.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..base import CapabilityRow, HostFlavor

OSRELEASE = Path("/proc/sys/kernel/osrelease")

#: Kernel strings that carry the Microsoft marker at all. Both WSL1 (``-Microsoft``) and
#: WSL2 (``-microsoft-standard-WSL2``) contain it; case varies by version, hence the
#: case-insensitive test.
_MICROSOFT = "microsoft"

#: WSL2's kernel is built by Microsoft and advertises itself: ``5.15.167.4-microsoft-
#: standard-WSL2``. The ``WSL2`` suffix is the load-bearing token; ``microsoft-standard``
#: without it is still a WSL2-family kernel (older builds), so either form counts.
_WSL2_PATTERNS = (
    re.compile(r"microsoft-standard-wsl2\b"),
    re.compile(r"microsoft-standard\b"),
)

#: WSL1 has no Microsoft-built kernel: it reports a 4.4-era version with a bare
#: ``-Microsoft`` suffix, e.g. ``4.4.0-22621-Microsoft`` (the exact kernel in codex issue
#: #16076, synthesis §2.3). The 4.4 major.minor is what distinguishes it from a WSL2
#: kernel that merely lacks the ``standard`` token.
_WSL1_PATTERN = re.compile(r"^4\.4\.\d+.*-microsoft\b")

DOC = "docs/install-windows-wsl.md"
_WSL1_FIX = "wsl --set-version <distro> 2"

WSL2 = "wsl2"
WSL1 = "wsl1"
UNDETERMINED = "wsl-undetermined"

_UNTESTED = "expected-ok-untested"

#: The capability rows, in display order: (name, WSL2 status, WSL2 note).
#: The desktop row is the one honest ``unsupported`` on WSL2 and it is not a guess —
#: WSL ships no Linux desktop session, so XDG ``.desktop`` launchers have nothing to
#: launch into; the product surface is the Windows browser over localhost forwarding
#: (synthesis §2.3, ``localhostForwarding`` defaults to true).
_ROWS: tuple[tuple[str, str, str], ...] = (
    ("core web + ptyd", _UNTESTED, "flips only when W2 passes"),
    ("crew jail (bwrap)", _UNTESTED, "W2 runs the arena's real bwrap_argv"),
    ("voice (kokoro CPU)", _UNTESTED, ""),
    ("gpu tiers (CUDA)", _UNTESTED, "CUDA-in-WSL2: source-backed, unproven here"),
    ("desktop launchers",
     "unsupported: WSL has no Linux desktop — use the Windows browser", ""),
)


def read_osrelease(path: Path = OSRELEASE) -> str:
    """The kernel release string, or ``""`` when ``/proc`` cannot answer.

    An unreadable ``/proc/sys/kernel/osrelease`` is treated as "not WSL": a plain-Linux
    host with an exotic ``/proc`` must not be told anything about Windows.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def classify(kernel: str) -> str | None:
    """``"wsl2"`` / ``"wsl1"`` / ``"wsl-undetermined"`` — or ``None`` for plain Linux."""
    lowered = kernel.lower()
    if _MICROSOFT not in lowered:
        return None
    if _WSL1_PATTERN.search(lowered):
        return WSL1
    if any(pattern.search(lowered) for pattern in _WSL2_PATTERNS):
        return WSL2
    return UNDETERMINED


def _rows(kind: str) -> tuple[CapabilityRow, ...]:
    """The capability truth for this WSL flavour.

    WSL2 gets the born-untested rows verbatim. WSL1 and an undetermined version fail
    closed: every runtime row becomes ``unsupported: <reason>`` with the operator's fix
    in the reason, because the plan's rule-3 vocabulary has no "maybe" label and
    guessing upward is precisely the dishonesty this card exists to prevent.
    """
    if kind == WSL2:
        return tuple(CapabilityRow(name, status, note) for name, status, note in _ROWS)
    if kind == WSL1:
        downgrade = ("unsupported: WSL1 — the jail (bwrap) and file-watching are "
                     f"known-broken here; fix with `{_WSL1_FIX}`")
    else:
        downgrade = ("unsupported: WSL version undetermined — on WSL2 this would be "
                     "expected-ok-untested, on WSL1 it is unsupported; run `wsl -l -v` "
                     "in Windows PowerShell to find out")
    return tuple(
        CapabilityRow(name, status if name == "desktop launchers" else downgrade, "")
        for name, status, _ in _ROWS
    )


def drvfs_warning(root: Path | None) -> str:
    """A warning when the checkout sits on a Windows drive, else ``""``.

    WSL mounts Windows drives at ``/mnt/<letter>`` over **9p**, not ext4. Both Microsoft
    and OpenAI independently tell you to keep repositories in the Linux home directory
    (synthesis §2.3, TRIANGULATED): 9p I/O is slow, and inotify propagation across it is
    unreliable — which for this suite means the crew engine's worktree watches and the
    train conveyor's store watches can silently miss events.

    This is a **warning, not a capability flip**. Card W1 flips no support claim, and a
    misplaced checkout is an operator-fixable mistake rather than a property of the
    platform, so it never touches a ``CapabilityRow`` or the ``doctor`` exit code.

    Only single-letter mounts count: ``/mnt/c`` is a drive, while ``/mnt/wsl`` and
    ``/mnt/wslg`` are WSL's own internal mounts and must not raise a false alarm.
    """
    if root is None:
        return ""
    try:
        parts = Path(root).resolve().parts
    except OSError:
        return ""
    if len(parts) < 3 or parts[0] != "/" or parts[1] != "mnt" or len(parts[2]) != 1:
        return ""
    return (f"WARNING: this checkout is on a Windows drive (/mnt/{parts[2]}) — 9p I/O is "
            f"slow and file-watching is unreliable there, so crew worktrees and train "
            f"stores can stall. Move it under ~ (ext4) and re-run `suitectl repair`   "
            f"(see {DOC} §2)")


def detect(path: Path = OSRELEASE, *, root: Path | None = None) -> HostFlavor | None:
    """The running host's WSL flavour, or ``None`` on plain Linux.

    ``None`` is load-bearing: on a plain-Linux host ``doctor`` must print and serialise
    exactly what it printed before this card, so the caller omits the whole section
    rather than emitting an empty one.

    ``root`` is the resolved checkout root; it only feeds :func:`drvfs_warning`, and the
    warning is WSL-only because ``/mnt/<letter>`` means "a Windows drive" nowhere else.
    """
    kernel = read_osrelease(path)
    kind = classify(kernel)
    if kind is None:
        return None
    detail = {"kernel": kernel, "source": str(path)}
    warnings = tuple(w for w in (drvfs_warning(root),) if w)
    if kind == WSL2:
        return HostFlavor(
            kind=WSL2,
            label=f"linux (WSL2 on Windows — kernel {kernel})",
            section_title="windows/wsl2 capability truth:",
            capabilities=_rows(WSL2), warnings=warnings, detail=detail,
        )
    if kind == WSL1:
        return HostFlavor(
            kind=WSL1,
            label=f"linux (WSL1 — kernel {kernel})",
            section_title="windows/wsl1 capability truth:",
            capabilities=_rows(WSL1), warnings=warnings,
            refused=True,
            refusal=("WSL1 DETECTED: unsupported — the jail and file-watching are "
                     "known-broken here."),
            fix=f"Fix: {_WSL1_FIX}   (see {DOC})",
            detail=detail,
        )
    return HostFlavor(
        kind=UNDETERMINED,
        label=f"linux (WSL, version undetermined — kernel {kernel})",
        section_title="windows/wsl capability truth:",
        capabilities=_rows(UNDETERMINED), warnings=warnings,
        refused=True,
        refusal=("WSL VERSION UNDETERMINED: this kernel is Microsoft-built but matches "
                 "neither the WSL2 nor the WSL1 pattern — it could be WSL2 "
                 "(expected-ok-untested) or WSL1 (unsupported). Not guessed."),
        fix=f"Fix: run `wsl -l -v` in Windows PowerShell; version 2 is required   (see {DOC})",
        detail=detail,
    )
