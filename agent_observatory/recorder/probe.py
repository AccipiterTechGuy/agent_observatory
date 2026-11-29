"""recorder/probe.py — the PROBE FINGERPRINT: was this pane a TEST ARTEFACT?

The observatory records EVERY pane, and a large share of the panes that ever exist are not
sessions at all: pytest's transport probes, the crew/train engines' own test shells, the
half-hourly prober's `MARK_*` bash/python pairs, and spawn probes that open an agent on a
canned goal in a sandbox and close again. They pile up in the recorder + chat stores forever
and pollute Closed Sessions. This module is the ONE place that decides which of them is junk.

⚖ IT IS A SAFETY BOUNDARY, NOT A HEURISTIC. Everything it returns True for is eventually
DELETED (recorder/store.py's probe-purge + probe chat GC), so:

  * it is derived from real evidence, not intuition: the operator's two hand-sweeps of
    2026-07-26 applied exactly these rules to 4,674 closed rows and left 475 — 439 worktree
    ROLE panes + ~35 real agent sessions + 1 genuine shell survived, and nothing real matched;
  * every rule is NARROW by construction. Rule 1 keys on the literal ``kind == "shell"``, and
    the agent rule on a kind that is a KNOWN agent — an unrecognised kind is never a probe;
  * changes are ADDITIVE ONLY, and any WIDENING needs its own card. When in doubt, a pane is
    NOT a probe: a false negative costs disk, a false positive costs somebody's transcript.

Pure: no filesystem, no config reads at call time, no imports beyond the stdlib. That is what
makes it unit-testable against every bullet above, which ``tests/test_closed_p4_probe.py`` does.
"""
from __future__ import annotations

#: Every runtime the suite treats as a real coding AGENT. Mirrors the ONE front-end list
#: (``static/app.js`` ``AGENT_KINDS``) — the Closed Sessions page buckets a row by the same
#: membership test, so "is this a shell row?" has ONE answer on both sides of the wire.
#: ``tests/test_closed_p4_probe.py::test_the_agent_kind_list_matches_the_front_end`` pins them
#: together, so this can never silently drift into hiding (or deleting) a real agent's session.
AGENT_KINDS = frozenset({
    "claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "wavefront", "kimi",
})

#: The recorder's ``kind`` for every non-agent pane ptyd reports (bash/python/… all record as
#: this; their COMMAND is what differs, and that lands in ``label``).
SHELL_KIND = "shell"

#: Labels minted by trainctl / the crew + train engines / the prober for their throwaway panes.
#: These are probes at ANY cwd — an engine test shell runs wherever the engine happened to be.
#: (``python`` is here because the prober's python probe pane is labelled by its command.)
PROBE_LABELS = frozenset({
    "crew-test", "tc", "td", "tc-sleep", "stopper", "closeme", "python",
    "ha08-target", "crew-probe",
})

#: The two disposable-checkout roots. A SHELL under one of them is an engine/test shell —
#: note the ROLE panes that live in the same tree are agent-kind and so never match rule 1.
WORKTREE_DIR_NAMES = frozenset({".train-worktrees", ".crew-worktrees"})

#: Throwaway cwd tails: pytest's tmp dirs and the suite's scratch ``sandbox/``.
_TMP_PREFIX = "/tmp/"
_SANDBOX_TAIL = "/sandbox"

#: Markers the prober writes into the CHAT of its probe shell panes (the chat-side sibling of
#: a probe recording). Used by the probe chat GC — see ``recorder.store._probe_chat_gc``.
PROBE_CHAT_MARKERS = ("MARK_BASH_7a1", "MARK_PY_9c3", "train-ok")


def _text(value) -> str:
    return str(value or "").strip()


def is_agent_kind(kind) -> bool:
    """Is this recorder ``kind`` one of the known coding agents?"""
    return _text(kind).lower() in AGENT_KINDS


def is_shell_kind(kind) -> bool:
    """Is this recorder ``kind`` a SHELL row for listing purposes — i.e. anything that is not a
    known agent (``shell``/``bash``/``python``/an empty kind/an unknown runtime)?

    This is the Closed Sessions page's own bucket rule, not the fingerprint's rule 1: the LIST
    hides every non-agent row, while DELETION only ever considers the literal ``shell`` kind.
    Hiding something wrongly is recoverable (the 📹 Pane Recordings tab still lists it);
    deleting it is not — so the two questions deliberately have different, separate answers."""
    return not is_agent_kind(kind)


def normalize_cwd(cwd) -> str:
    """A cwd with its trailing slashes shed, so ``…/sandbox/`` and ``…/sandbox`` are one path.
    ``""`` stays ``""`` and the root ``/`` stays ``/`` (never collapses to empty)."""
    text = _text(cwd)
    if len(text) > 1:
        text = text.rstrip("/") or "/"
    return text


def _is_throwaway_cwd(cwd: str) -> bool:
    """A cwd that only ever holds disposable work: pytest's ``/tmp`` roots, the suite's
    ``sandbox/``, or a path INSIDE a train/crew worktree."""
    if cwd.startswith(_TMP_PREFIX) or cwd.endswith(_SANDBOX_TAIL):
        return True
    parts = [p for p in cwd.split("/") if p]
    # ``parts[:-1]``: the worktree root must have something BELOW it. ``…/.train-worktrees``
    # itself is the container of every run's checkout, not a run — a shell sitting in it has no
    # worktree, so under the when-in-doubt rule it is not a probe.
    return any(p in WORKTREE_DIR_NAMES for p in parts[:-1])


def is_probe(kind, label, cwd) -> bool:
    """THE fingerprint — one pure function over a closed pane's ``(kind, label, cwd)``.

    True for, and ONLY for:

      1. ``kind == "shell"`` at a throwaway cwd (``/tmp/…``, ``…/sandbox``, inside a
         ``.train-worktrees``/``.crew-worktrees`` checkout) — pytest transport probes and the
         engines' test shells;
      2. ``kind == "shell"`` with a ``PROBE_LABELS`` label at ANY cwd — trainctl / engine test
         panes (``crew-test``, ``tc``, ``td``, ``stopper``, ``python``, …);
      3. a known AGENT kind whose cwd ends ``/sandbox`` or starts ``/tmp/`` — a spawn probe
         (startup screen + a canned goal, zero real conversation).

    Everything else is False, including: a worktree ROLE pane (agent kind, cwd = the worktree
    root or a dir inside it), a real agent session at a real cwd, a genuine shell at a real cwd,
    and any pane of an unrecognised kind."""
    kind_text = _text(kind).lower()
    cwd_text = normalize_cwd(cwd)
    if kind_text == SHELL_KIND:
        return _is_throwaway_cwd(cwd_text) or _text(label).lower() in PROBE_LABELS
    if kind_text in AGENT_KINDS:
        return cwd_text.startswith(_TMP_PREFIX) or cwd_text.endswith(_SANDBOX_TAIL)
    return False


def is_probe_meta(meta) -> bool:
    """``is_probe`` over a recorder meta dict (``kind``/``label``/``cwd``). A non-dict is False."""
    if not isinstance(meta, dict):
        return False
    return is_probe(meta.get("kind"), meta.get("label"), meta.get("cwd"))


def probe_flag(meta) -> bool:
    """The recording's PROBE flag: the stamped ``probe`` field when the meta has one, else the
    fingerprint computed on read.

    The BACKFILL rule, in one place. Recordings sealed before this shipped carry no field, and
    they are never rewritten (no migration pass) — so every reader derives the same answer the
    sealer would have stamped. A stamped field always wins, so a meta hand-corrected to
    ``"probe": false`` stays out of the purge."""
    if isinstance(meta, dict) and "probe" in meta:
        return bool(meta.get("probe"))
    return is_probe_meta(meta)
