"""THE store-isolation regression pin (train card 2026-07-25_0004).

Before this card, store-writing tests resolved the chat/tool/code stores to the process
default ``<repo>/pane_logs/`` — so a suite run minted fixture chats (pane ids ``K0`` /
``%4`` / ``T2``, ``cwd: /tmp/ws``) into the LIVE store, clobbered the live
``pane_registry.json`` mid-run, and left orphaned test chats in production for days.

The conftest now redirects every store root to pytest tmp for every test (session layer +
per-test layer) and guards the live dir's fingerprint across the whole run. These tests
pin that isolation STRUCTURALLY:

  * the resolved store roots during a test are under pytest tmp — never the repo's live
    ``pane_logs/``;
  * a REAL store write (the same call the send route makes) lands in the tmp store;
  * the guard's fingerprint comparison DETECTS a write (so the session guard genuinely
    fails if anything ever escapes again — proven live against a deliberately-escaping
    test during this card's validation).
"""
from __future__ import annotations

from pathlib import Path

from observatory import config

from store_guard import (
    STORE_ROOT_ATTRS,
    fingerprint_diff,
    live_store_root,
    store_entity_ids,
    store_fingerprint,
    unexplained_changes,
)


def test_store_roots_resolve_under_tmp_never_the_live_dir(tmp_path):
    """Every store root a writer can resolve mid-test is under this test's tmp dir —
    never the live ``<SUITE_ROOT>/pane_logs`` and nowhere else inside the repo either."""
    live = live_store_root()
    suite_root = Path(config.SUITE_ROOT).resolve()
    per_test = (tmp_path / "pane_logs").resolve()
    assert live != per_test and live.is_relative_to(suite_root)
    for attr in STORE_ROOT_ATTRS:
        resolved = Path(getattr(config, attr)).resolve()
        assert resolved.is_relative_to(per_test), (
            f"config.{attr} resolved to {resolved} — outside the per-test store {per_test}"
        )
        assert not resolved.is_relative_to(suite_root), (
            f"config.{attr} resolved to {resolved} — INSIDE the repo; a write there can "
            f"reach the live store"
        )
        assert resolved != live and live not in resolved.parents


def test_a_real_store_write_lands_in_the_tmp_store_never_live(tmp_path):
    """Drive the REAL write path the send route uses (chat_history.store.append_user_message):
    the chat file + both registries land under the per-test tmp store; the live store
    gains nothing."""
    from chat_history import store

    live_before = store_fingerprint(live_store_root())
    pane = {"pane_id": "ISOLATION-PIN", "pid": 1, "process_start_time": 1.0,
            "runtime": "claude", "command": "claude", "cwd": str(tmp_path)}
    store.append_user_message(pane, "isolation pin")
    chat_id = store.lookup_chat_id(pane)
    assert chat_id, "the write path minted no chat"

    chat_root = Path(config.CHAT_HISTORY_DIR)
    assert chat_root.is_relative_to(tmp_path.resolve())
    assert (chat_root / f"{chat_id}.md").is_file()
    for reg in ("pane_registry.json", "id_registry.json"):
        assert (chat_root / reg).is_file(), f"{reg} written outside the store root?"

    live = live_store_root()
    assert not (live / "chat_history" / f"{chat_id}.md").exists()
    assert store_fingerprint(live) == live_before, "the LIVE store changed during a test write"


def test_a_pooled_write_lands_in_the_isolated_store(tmp_path):
    """The async class (how the live registry got clobbered): an endpoint submits the
    store write to ``_CHAT_WRITE_POOL`` and it fires LATER — it must still land in the
    isolated store, never the live dir."""
    from api import pane_live
    from chat_history import store

    live_before = store_fingerprint(live_store_root())
    pane = {"pane_id": "ISOLATION-PIN-POOLED", "pid": 1, "process_start_time": 1.0,
            "runtime": "kimi", "command": "kimi", "cwd": str(tmp_path)}
    fut = pane_live._CHAT_WRITE_POOL.submit(
        store.append_assistant_message, pane, "pooled reply")
    fut.result(timeout=30)

    chat_id = store.lookup_chat_id(pane)
    assert chat_id and (Path(config.CHAT_HISTORY_DIR) / f"{chat_id}.md").is_file()
    assert store_fingerprint(live_store_root()) == live_before


def test_the_guard_fingerprint_detects_an_escape(tmp_path):
    """The guard is only worth anything if a write TRIPS it: fingerprint a sandbox 'live'
    dir, write into it, and prove the comparison flags the exact file. Also: pure reads
    leave the fingerprint untouched (no false alarms)."""
    fake_live = tmp_path / "fake_live" / "pane_logs"
    (fake_live / "chat_history").mkdir(parents=True)
    (fake_live / "chat_history" / "chat_20260101_000000_aabbccdd.md").write_text("genuine", encoding="utf-8")

    before = store_fingerprint(fake_live)
    assert store_fingerprint(fake_live) == before          # reads are invisible
    assert fingerprint_diff(before, before) == ""

    # an escape lands: a new fixture chat + a registry write, exactly the run-0001 shape
    (fake_live / "chat_history" / "chat_20990101_000000_deadbeef.md").write_text("junk", encoding="utf-8")
    after = store_fingerprint(fake_live)
    assert after != before
    diff = fingerprint_diff(before, after)
    assert "ADDED" in diff and "chat_20990101_000000_deadbeef.md" in diff

    # and a CREATED store (absent -> exists) is caught too — the baseline-run leak shape
    assert store_fingerprint(tmp_path / "nothing_here") is None
    (tmp_path / "nothing_here").mkdir()
    assert store_fingerprint(tmp_path / "nothing_here") is not None


# ---------------------------------------------------------------------------
# The guard's ATTRIBUTION split: live-service churn is not an escape, an escape still is.
# ---------------------------------------------------------------------------
# The pin used to demand byte-identity of the live store across a run. That is the right
# intent and the wrong fact: the observatory is normally running while the suite runs, so its
# own sweep moved the fingerprint on every run and produced one spurious teardown failure per
# xdist worker. These pin the replacement — see store_guard.unexplained_changes.

def _fp(*entries):
    """A fingerprint literal: (relpath, size, mtime_ns) triples."""
    return sorted(entries)


def test_the_live_services_own_sweep_is_not_an_escape():
    """Append to a live pane, rewrite its coordinator record, retire a pane to closed/.

    Every id here was already in the store, which is the whole point: the observatory can only
    sweep panes it is already serving. Measured shape, taken from a real failing run.
    """
    before = _fp(
        ("open/fd4a09ca1c7f.log", 100, 1),
        ("open/3e2de2c20c2e.log", 50, 1),
        ("chat_history/_provider_coordinator/fd4a09ca1c7f__1ee83d9e-461c-7fa0-b3bc-b9fa1a117a97.json", 67443, 1),
        ("chat_history/chat_20260819_114220_c610e242.md", 10, 1),
        ("registry.jsonl", 5, 1),
    )
    after = _fp(
        ("open/fd4a09ca1c7f.log", 180, 2),                       # appended to
        ("closed/3e2de2c20c2e.log", 50, 2),                      # retired: open/ -> closed/
        ("chat_history/_provider_coordinator/fd4a09ca1c7f__1ee83d9e-461c-7fa0-b3bc-b9fa1a117a97.json", 67443, 2),
        ("chat_history/chat_20260819_114220_c610e242.md", 40, 2),
        ("registry.jsonl", 6, 2),                                # shared index, rewritten
    )
    assert store_fingerprint is not None                          # module wiring
    assert unexplained_changes(before, after,
                               known_ids=store_entity_ids(before)) == []


def test_the_2026_07_25_escape_signature_still_fails():
    """Fixture pane ids the live store never held — the incident this guard was built for."""
    before = _fp(("open/fd4a09ca1c7f.log", 100, 1), ("registry.jsonl", 5, 1))
    after = _fp(
        ("open/fd4a09ca1c7f.log", 100, 1),
        ("registry.jsonl", 9, 2),                                 # clobbered, as it was
        ("chat_history/K0_chat.md", 12, 2),                       # the junk the tests minted
        ("chat_history/T2_chat.md", 12, 2),
    )
    found = unexplained_changes(before, after, known_ids=store_entity_ids(before))
    assert len(found) == 2, found
    assert any("K0_chat.md" in f for f in found) and any("T2_chat.md" in f for f in found)
    assert all("no pane/chat id at all" in f for f in found), found


def test_a_brand_new_id_is_never_excused():
    """A pane/chat id that did not exist before is unexplained even if well-formed.

    A live pane opened mid-run lands here too, and that is deliberate: erring toward a named,
    obvious false positive is the safe direction, where excusing new ids is exactly the hole
    the incident went through.
    """
    before = _fp(("open/fd4a09ca1c7f.log", 100, 1))
    after = _fp(("open/fd4a09ca1c7f.log", 100, 1), ("open/aaaabbbbcccc.log", 7, 2))
    found = unexplained_changes(before, after, known_ids=store_entity_ids(before))
    assert len(found) == 1 and "aaaabbbbcccc" in found[0], found


def test_a_vanished_live_store_is_reported_not_shrugged_off():
    assert unexplained_changes([("open/a.log", 1, 1)], None, known_ids=set())
    assert unexplained_changes(None, [("open/a.log", 1, 1)], known_ids=set())
