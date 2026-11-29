#!/usr/bin/env python3
"""sweep_test_store_junk.py — remove TEST-FIXTURE junk from a pane_logs store.

The hazard (train card 2026-07-25_0004): before the suite was isolated from the live
store, store-writing tests minted fixture chats into real ``pane_logs/`` trees — pane ids
``K0`` / ``%4`` / ``T2`` / ``%18`` / ``shared:5.1``, ``cwd: /tmp/ws`` — clobbering a live
``pane_registry.json`` (run-0001, hand-restored) and leaving orphaned test chats in the
production store for days.

This sweeps the residue. It is EVIDENCE-FINGERPRINTED, never date-based (a genuine chat
from the same day MUST survive):

  * a chat is JUNK when its frontmatter convicts it — ``cwd`` under ``/tmp/ws`` or a
    fixture pane id (``K0``, ``%4``, ``T2``, ``%18``, ``shared:5.1``) — AND no GENUINE
    pane_registry row maps to it (a genuine row has a real ``<id>|pid:<n>|start:<n>``
    identity, never the test constants ``pid:4242|start:1.0``);
  * a registry row is JUNK when its identity is a bare fixture pane or carries the test
    constants ``pid:4242|start:1.0``;
  * sweeping a junk chat removes its three sibling files (chat ``.md``, tool-calls
    ``.jsonl``, code-history ``.md``) plus any registry rows / id-registry entries that
    point at it. Genuine chats, rows, and ids are byte-preserved.

DEFAULT IS DRY-RUN: every candidate is LISTED with its reason; nothing is touched.
``--apply`` performs the removals (registry writes are atomic tempfile + os.replace).

    scripts/sweep_test_store_junk.py [--root PANE_LOGS_DIR] [--apply]

``--root`` defaults to this checkout's configured RECORDER_DIR. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

#: Pane ids only ever minted by test fixtures (observed in the live leaks: the run-0001
#: incident + the card's reproduction runs). ``%18``/``shared:5.1`` are the send-route
#: endpoint tests; ``K0``/``%4``/``T2`` are the card's own evidence list.
FIXTURE_PANES = frozenset({"K0", "%4", "T2", "%18", "shared:5.1"})
#: The fixture process identity (tests/_pane() uses pid=4242, process_start_time=1.0).
_FIXTURE_IDENTITY_RE = re.compile(r"\|pid:4242\|start:1\.0$")
#: Frontmatter scalar: `key: value` (value may be JSON-quoted by the store).
_FM_RE = re.compile(r"^(\w+): (.*)$")
#: A genuine pane id is a 12-hex ptyd session id; anything else paired with the fixture
#: pid (4242) convicts a recorder hermes-cache file as test residue.
_HEX_PANE_RE = re.compile(r"^[0-9a-f]{12}$")
_HERMES_NAME_RE = re.compile(r"^(?P<pane>.+)\.(?P<pid>\d+)(?:_\d+)?\.(?:all|conv)\.json$")


def _hermes_junk_reason(path: Path) -> str:
    """Why a hermes parsed-cache file is test residue ('' = genuine/unknown — keep)."""
    m = _HERMES_NAME_RE.match(path.name)
    if not m:
        return ""
    if m.group("pid") == "4242" and not _HEX_PANE_RE.match(m.group("pane")):
        return f"pane {m.group('pane')!r} + fixture pid 4242"
    return ""


def _frontmatter(path: Path) -> dict:
    """The ``key: value`` pairs of a chat .md's frontmatter block (best-effort)."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:2048]
    except OSError:
        return {}
    if not head.startswith("---"):
        return {}
    fm = {}
    for line in head[3:].splitlines()[1:]:
        stripped = line.strip()
        if stripped.startswith("---") or stripped.startswith("# "):
            break
        m = _FM_RE.match(stripped)
        if not m:
            continue
        key, raw = m.group(1), m.group(2).strip()
        try:
            fm[key] = json.loads(raw)          # the store JSON-quotes non-plain scalars
        except ValueError:
            fm[key] = raw
    return fm


def _is_fixture_identity(identity: str) -> bool:
    """A registry-row identity only a test fixture produces."""
    if not identity:
        return False
    if identity in FIXTURE_PANES:
        return True                                    # bare fixture pane, no pid/start
    return bool(_FIXTURE_IDENTITY_RE.search(identity))


def _chat_junk_reason(fm: dict) -> str:
    """Why this chat's frontmatter convicts it as a test fixture ('' = not convicted)."""
    cwd = str(fm.get("cwd") or "")
    pane = str(fm.get("pane_id") or fm.get("addr") or "")
    # The test workspace is exactly /tmp/ws (or something genuinely INSIDE it). A lexical
    # prefix match would convict siblings like /tmp/ws-real-project — a REAL project dir an
    # operator's genuine chat may legitimately carry (audit, run-0004 rework #1).
    if cwd == "/tmp/ws" or cwd.startswith("/tmp/ws/"):
        return f"cwd {cwd!r} is the test workspace"
    if pane in FIXTURE_PANES:
        return f"pane_id {pane!r} is a test fixture"
    return ""


def _atomic_write_json(path: Path, data: dict) -> None:
    """tempfile + os.replace in the same dir — the store's own write shape."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def scan(root: Path):
    """Inventory the store: (junk_chats, junk_rows, junk_ids, junk_hermes).

    junk_chats:  [(chat_id, chat_path, reason)]
    junk_rows:   [(pane_key, entry)]           pane_registry rows to drop
    junk_ids:    [chat_id]                     id_registry entries to drop
    junk_hermes: [(path, reason)]              recorder hermes parsed-cache residue
    """
    chat_dir = root / "chat_history"
    pane_reg_path = chat_dir / "pane_registry.json"
    id_reg_path = chat_dir / "id_registry.json"

    pane_reg = {"panes": {}}
    if pane_reg_path.exists():
        try:
            pane_reg = json.loads(pane_reg_path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    panes = pane_reg.get("panes") if isinstance(pane_reg.get("panes"), dict) else {}

    # Registry rows are junk by their own identity shape; a chat mapped ONLY by junk
    # rows (or unmapped) stays a junk candidate; a chat mapped by a GENUINE row is kept
    # even when its frontmatter matches (the mapping is the stronger evidence).
    junk_rows = [(k, e) for k, e in panes.items()
                 if _is_fixture_identity(str((e or {}).get("identity") or k))]
    genuinely_mapped = {
        e.get("chat_id") for k, e in panes.items()
        if isinstance(e, dict) and not _is_fixture_identity(str(e.get("identity") or k))
    }

    junk_chats = []
    for path in sorted(chat_dir.glob("chat_*.md")):
        fm = _frontmatter(path)
        chat_id = str(fm.get("chat_id") or path.stem)
        reason = _chat_junk_reason(fm)
        if not reason:
            continue
        if chat_id in genuinely_mapped:
            continue                                  # a genuine row claims it — KEEP
        mapped_by = [k for k, e in panes.items()
                     if isinstance(e, dict) and e.get("chat_id") == chat_id]
        reason += "; " + ("mapped only by junk row(s) " + ",".join(mapped_by)
                          if mapped_by else "no registry mapping")
        junk_chats.append((chat_id, path, reason))

    junk_chat_ids = {cid for cid, _, _ in junk_chats}
    # Rows pointing at convicted chats are junk too, even if their identity shape is
    # unremarkable (a fork/remap remnant like run-0001's).
    row_keys = {k for k, _ in junk_rows}
    row_keys |= {k for k, e in panes.items()
                 if isinstance(e, dict) and e.get("chat_id") in junk_chat_ids}
    junk_rows = [(k, panes[k]) for k in sorted(row_keys)]

    junk_ids = []
    if id_reg_path.exists():
        try:
            id_reg = json.loads(id_reg_path.read_text(encoding="utf-8"))
            junk_ids = sorted(cid for cid in (id_reg.get("ids") or {}) if cid in junk_chat_ids)
        except ValueError:
            pass

    # The recorder's hermes parsed-cache (pane_logs/hermes/) collects the same residue.
    junk_hermes = []
    hermes_dir = root / "hermes"
    if hermes_dir.is_dir():
        for path in sorted(hermes_dir.glob("*.json")):
            reason = _hermes_junk_reason(path)
            if reason:
                junk_hermes.append((path, reason))
    return junk_chats, junk_rows, junk_ids, junk_hermes


def sweep(root: Path, *, apply: bool) -> int:
    """List (and with apply=True remove) every test-fixture artifact under ``root``."""
    root = Path(root)
    chat_dir = root / "chat_history"
    if not chat_dir.is_dir() and not (root / "hermes").is_dir():
        print(f"sweep: no store dirs at {root} — nothing to do")
        return 0

    junk_chats, junk_rows, junk_ids, junk_hermes = scan(root)
    if not (junk_chats or junk_rows or junk_ids or junk_hermes):
        print(f"sweep: {root} is clean — no test-fixture junk")
        return 0

    mode = "APPLY" if apply else "DRY-RUN"
    print(f"sweep[{mode}] {root}: {len(junk_chats)} junk chat(s), "
          f"{len(junk_rows)} registry row(s), {len(junk_ids)} id-entrie(s), "
          f"{len(junk_hermes)} hermes-cache file(s)")
    for chat_id, path, reason in junk_chats:
        print(f"  JUNK CHAT {path} — {reason}")
        for sib in (root / "tool_calls" / f"{chat_id}.jsonl",
                    root / "code_history" / f"{chat_id}.md"):
            if sib.exists():
                print(f"    sibling   {sib}")
    for key, entry in junk_rows:
        print(f"  JUNK ROW  pane_registry[{key!r}] -> {entry.get('chat_id')}")
    for cid in junk_ids:
        print(f"  JUNK ID   id_registry[{cid}]")
    for path, reason in junk_hermes:
        print(f"  JUNK HERMES {path} — {reason}")

    if not apply:
        print("sweep: dry-run — re-run with --apply to remove the above")
        return 0

    for chat_id, path, _ in junk_chats:
        for victim in (path, root / "tool_calls" / f"{chat_id}.jsonl",
                       root / "code_history" / f"{chat_id}.md"):
            try:
                victim.unlink()
            except FileNotFoundError:
                pass
    for path, _ in junk_hermes:
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    if junk_rows:
        reg_path = chat_dir / "pane_registry.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        drop = {k for k, _ in junk_rows}
        reg["panes"] = {k: e for k, e in reg.get("panes", {}).items() if k not in drop}
        _atomic_write_json(reg_path, reg)
    if junk_ids:
        ids_path = chat_dir / "id_registry.json"
        reg = json.loads(ids_path.read_text(encoding="utf-8"))
        drop = set(junk_ids)
        reg["ids"] = {k: e for k, e in reg.get("ids", {}).items() if k not in drop}
        _atomic_write_json(ids_path, reg)
    print(f"sweep: removed {len(junk_chats)} chat(s), {len(junk_rows)} row(s), "
          f"{len(junk_ids)} id-entrie(s), {len(junk_hermes)} hermes-cache file(s)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=None,
                    help="pane_logs store root (default: this checkout's RECORDER_DIR)")
    ap.add_argument("--apply", action="store_true",
                    help="actually remove (default: dry-run list only)")
    args = ap.parse_args(argv)
    if args.root:
        root = Path(args.root)
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from observatory import config
        root = Path(config.RECORDER_DIR)
    return sweep(root, apply=args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
