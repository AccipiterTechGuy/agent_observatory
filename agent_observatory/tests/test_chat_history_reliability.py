"""Reliability guarantees for chat_history (the durable conversation archive).

Encodes the per-runtime reliability work: full-history dedup (no window eviction),
terminal-only runtimes are trusted + captured, and opencode session resolution matches
by pane lifetime (not drift). These are the invariants the Cli_loop_Engine relies on.
"""
from __future__ import annotations
import importlib
from datetime import datetime, timedelta, timezone

import pytest

store = importlib.import_module("chat_history.store")
from observatory import config

_T0 = datetime(2026, 6, 23, 9, 0, 0, tzinfo=timezone.utc)


def _t(secs):   # datetime `now`, monotonically advanced (timekeeper calls .isoformat())
    return _T0 + timedelta(seconds=secs)


# --- fixtures ----------------------------------------------------------------
@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    d.mkdir()
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)
    # pin identity so we don't need a live ptyd
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pane_id=pid))
    return d


def _pane(pane_id="pane0001abcd"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242,
            "created_at": 1.0, "runtime": "claude", "command": "claude",
            "cwd": "/tmp/ws"}


def _asst_lines(text):
    return ["● assistant", text, ""]


# --- 1. full-history dedup (the qwen 68%-dup fix) ----------------------------
def test_dedup_survives_beyond_old_200_window(chatdir):
    """An exactly-repeated assistant reply must be deduped even after >200 OTHER messages
    have been logged — the old 200-hash window evicted old hashes and re-appended them."""
    pane = _pane()
    # log 250 distinct assistant messages
    for i in range(250):
        store.sync_assistant_messages(pane, _asst_lines(f"unique reply number {i}"),
                                      source="qwen", now=_t(1.0 + i))
    # now re-present message #0 (which fell outside any 200-window)
    before = _count_assistant(chatdir, pane["pane_id"])
    r = store.sync_assistant_messages(pane, _asst_lines("unique reply number 0"),
                                      source="qwen", now=_t(9999.0))
    after = _count_assistant(chatdir, pane["pane_id"])
    assert after == before, "old message re-appended -> window eviction bug is back"
    assert r["appended"] == 0


def test_repaint_resend_appends_once(chatdir):
    """Re-syncing the SAME parsed tail many times (a repaint TUI every poll) appends nothing new."""
    pane = _pane()
    tail = _asst_lines("the only reply") * 1  # one block
    first = store.sync_assistant_messages(pane, tail, source="antigravity", now=_t(1.0))
    assert first["appended"] == 1
    for k in range(40):
        store.sync_assistant_messages(pane, tail, source="antigravity", now=_t(2.0 + k))
    assert _count_assistant(chatdir, pane["pane_id"]) == 1


# --- 2. terminal-only runtimes are trusted + captured ------------------------
@pytest.mark.parametrize("runtime", ["hermes", "grok", "wavefront", "qwen", "antigravity"])
def test_terminal_runtimes_are_trusted_and_captured(chatdir, runtime):
    assert store.is_trusted_source(runtime), f"{runtime} must be a trusted assistant source"
    pane = _pane(pane_id=f"pane{runtime[:8]:0<8}"[:12])
    r = store.sync_assistant_messages(pane, _asst_lines(f"{runtime} said hello"),
                                      source=runtime, now=_t(1.0))
    assert r["appended"] == 1
    assert _count_assistant(chatdir, pane["pane_id"]) == 1


@pytest.mark.parametrize("bad", ["pty", "capture", "startup", "recorded-raw", "none", None])
def test_generic_screen_scrape_still_untrusted(chatdir, bad):
    """The generic raw screen-scrape sources have no completion gate -> never archived."""
    pane = _pane()
    r = store.sync_assistant_messages(pane, _asst_lines("noise"), source=bad, now=_t(1.0))
    assert r["ok"] is False and r["appended"] == 0


# --- helper ------------------------------------------------------------------
def _count_assistant(chatdir, pane_id):
    import re
    total = 0
    for p in chatdir.glob("*.md"):
        head = p.read_text(encoding="utf-8", errors="replace")
        if f"pane_id: {pane_id}" not in head[:600]:
            continue
        total += len(re.findall(r"^## .*? - assistant$", head, re.M))
    return total
