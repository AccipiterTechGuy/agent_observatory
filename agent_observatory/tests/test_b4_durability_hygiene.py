"""B4 — durability hygiene bundle (PLAN_ARCH_REFACTOR §4, Track B).

Three independent hygiene items, all ZERO behaviour change; each section proves both halves
of that claim — the hygiene is really there, AND the observable behaviour is unchanged:

1. ``conveyor_engine.runs.write_run_json`` is now DURABLE (``common.atomic``), not merely
   atomic — while the run.json bytes stay identical to the old writer's.
2. ``crew.inject.chunk`` and ``conveyor_engine.panes._chunk`` are ONE recipe
   (``observatory.pty_chunk.chunk_line``) with each caller's own budget preserved.
3. ``llm_lab.server_ctl._http_ready`` returns a :class:`Probe` carrying WHY, while every
   truthiness call site — and the JSON ``ready`` boolean — behave exactly as before.
"""
from __future__ import annotations

import json
import os

import pytest


# --------------------------------------------------------------------------- 1. run.json
@pytest.fixture
def run_root(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    return tmp_path


def _old_writer_bytes(data: dict) -> str:
    """The EXACT serialisation the pre-B4 writer produced (the byte contract)."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def test_run_json_write_is_fsynced_and_leaves_no_tmp(run_root, monkeypatch):
    """The write must fsync (file + parent dir) — the whole point of B4's first item."""
    from conveyor_engine import runs

    runs.prepare_run("2026-07-18_0001", card_slug="b4", workspace="/tmp/wt")  # the real path

    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])

    p = runs.write_run_json("2026-07-18_0001", card_slug="b4", workspace="/tmp/wt")

    # Windows cannot open (so cannot fsync) a directory — common.atomic's parent-dir fsync is a
    # best-effort no-op there; the file's own fsync is the guarantee on every OS.
    want = 1 if os.name == "nt" else 2
    assert len(synced) >= want, f"expected a file fsync AND a parent-dir fsync, got {synced}"
    assert p.exists()
    assert [q.name for q in p.parent.iterdir() if q.name.endswith(".tmp")] == [], \
        "an atomic write must leave no tempfile litter behind"


def test_run_json_bytes_are_unchanged_by_the_durable_writer(run_root):
    """Zero behaviour change: same keys, same order, indent=2, one trailing newline."""
    from conveyor_engine import runs

    runs.prepare_run("2026-07-18_0002", card_slug="cardé", workspace="/tmp/wt")
    p = runs.write_run_json("2026-07-18_0002", card_slug="cardé", workspace="/tmp/wt",
                            roles={"CO": {"agent": "claude"}}, status="departing",
                            panes={"CO": "abc"})
    raw = p.read_text(encoding="utf-8")
    data = json.loads(raw)

    assert raw == _old_writer_bytes(data), "on-disk bytes drifted from the pre-B4 writer"
    # The BRANCH JANITOR card added branch/repo_root/merge_hash/reaped_at (all round-trip via
    # the same convention as panes/shipped_at) — an intentional, in-scope schema growth; the
    # invariant this test actually protects is key ORDER staying INSERTION order, never sorted.
    # The train-hold card added "hold" after "lane" the same way.
    assert list(data) == ["run_id", "card_slug", "workspace", "branch", "repo_root",
                          "roles", "panes", "status",
                          "shipped_at", "panes_closed", "panes_close_failed",
                          "merge_hash", "reaped_at", "lane", "hold",
                          "created_at", "updated_at"], "key ORDER must not be sorted"
    assert data["card_slug"] == "cardé", "ensure_ascii=False must be preserved"


def test_run_json_round_trips_through_read_run_and_set_status(run_root):
    """The durable writer is still the same writer the rest of the engine reads back."""
    from conveyor_engine import runs

    runs.prepare_run("2026-07-18_0003", card_slug="b4", workspace="/tmp/wt")
    runs.write_run_json("2026-07-18_0003", card_slug="b4", workspace="/tmp/wt",
                        panes={"CO": "sess-1"}, status="departing")
    runs.set_status("2026-07-18_0003", "shipped")
    got = runs.read_run("2026-07-18_0003")

    assert got["status"] == "shipped"
    assert got["panes"] == {"CO": "sess-1"}, "round-tripped fields must survive"


# ----------------------------------------------------------------------------- 2. chunking
def test_both_chunk_callers_delegate_to_the_one_shared_recipe():
    """No second copy: crew + conveyor must both reach observatory.pty_chunk."""
    import inspect

    from conveyor_engine import panes
    from crew import inject

    for src in (inspect.getsource(inject.chunk), inspect.getsource(panes._chunk)):
        assert "chunk_line" in src, "caller no longer delegates to the shared helper"
        assert "range(0, len(" not in src, "a re-inlined copy of the recipe reappeared"


def test_each_callers_budget_is_preserved():
    """PRESERVE per-caller budgets: the defaults belong to the callers, not the helper."""
    import inspect

    from conveyor_engine import panes
    from crew import inject
    from observatory import pty_chunk

    assert inspect.signature(inject.chunk).parameters["budget"].default == 400
    assert inspect.signature(panes._chunk).parameters["budget"].default == panes._CHUNK_BUDGET
    assert inspect.signature(pty_chunk.chunk_line).parameters["budget"].default \
        is inspect.Parameter.empty, "the shared helper must NOT own a default budget"

    body = "x" * 1000
    assert [len(c) for c in inject.chunk(body)] == [400, 400, 200]
    assert [len(c) for c in panes._chunk(body)] == [400, 400, 200]


@pytest.mark.parametrize("text,budget,expected", [
    ("", 400, []),
    ("   \n  ", 400, []),
    ("one\ntwo   three", 400, ["one two three"]),   # flattened to ONE line (Ink contract)
    ("abcdef", 2, ["ab", "cd", "ef"]),
    (12345, 3, ["123", "45"]),                      # non-str input is coerced
])
def test_shared_chunker_behaviour_matches_the_old_copies(text, budget, expected):
    from conveyor_engine import panes
    from crew import inject
    from observatory import pty_chunk

    assert pty_chunk.chunk_line(text, budget) == expected
    assert inject.chunk(text, budget) == expected
    assert panes._chunk(text, budget) == expected


def test_shared_chunker_is_pure_enough_for_the_scanned_set():
    """pty_chunk lives INSIDE the startup self-check's scanned set (observatory/)."""
    from pathlib import Path

    from runtime.guard import _runtime_sources, _scan_ast_for_mutation

    mod = Path(__file__).resolve().parent.parent / "observatory" / "pty_chunk.py"
    assert mod in _runtime_sources(mod.parent.parent), "pty_chunk must be scanned"
    assert _scan_ast_for_mutation(mod, mod.read_text(encoding="utf-8")) == []


# ------------------------------------------------------------------------- 3. http_ready
def test_probe_is_falsy_on_failure_and_truthy_on_200():
    """Every legacy ``if _http_ready(url):`` site must behave exactly as before."""
    from llm_lab.server_ctl import Probe

    assert bool(Probe(ok=True, status=200)) is True
    assert bool(Probe(ok=False, status=503)) is False
    assert bool(Probe(ok=False, error="ConnectError: refused")) is False


def test_probe_reason_distinguishes_the_failure_modes():
    """The diagnostic the bare bool threw away: refused vs 503 vs timeout."""
    from llm_lab.server_ctl import Probe

    assert Probe(ok=True, status=200).reason == "ready"
    assert Probe(ok=False, status=503).reason == "HTTP 503"
    assert Probe(ok=False, error="ConnectError: refused").reason == "ConnectError: refused"
    assert Probe(ok=False).reason == "unreachable"


def test_http_ready_reports_status_and_transport_errors(monkeypatch):
    import httpx

    from llm_lab import server_ctl

    class _Resp:
        def __init__(self, code): self.status_code = code

    class _Client:
        def __init__(self, code_or_exc): self._x = code_or_exc
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url):
            if isinstance(self._x, Exception):
                raise self._x
            return _Resp(self._x)

    def _patch(x):
        monkeypatch.setattr(server_ctl.httpx, "Client", lambda **kw: _Client(x))

    _patch(200)
    ok = server_ctl._http_ready("http://x/v1/models")
    assert ok and ok.status == 200

    _patch(503)
    busy = server_ctl._http_ready("http://x/v1/models")
    assert not busy and busy.status == 503 and busy.reason == "HTTP 503"

    _patch(httpx.ConnectError("connection refused"))
    down = server_ctl._http_ready("http://x/v1/models")
    assert not down and down.status is None and "ConnectError" in down.reason


def test_wait_ready_returns_a_probe_explaining_the_timeout(monkeypatch):
    from llm_lab import server_ctl

    monkeypatch.setattr(server_ctl, "_proc", None, raising=False)
    monkeypatch.setattr(server_ctl, "_http_ready",
                        lambda url, **kw: server_ctl.Probe(ok=False, status=503))
    monkeypatch.setattr(server_ctl.time, "sleep", lambda s: None)

    res = server_ctl._wait_ready("http://x/v1/models", 0)
    assert not res
    assert "timed out" in res.reason


def test_lab_state_ready_stays_a_real_json_boolean(monkeypatch):
    """llm_lab/router.py serialises this — a Probe here would change the API payload."""
    from llm_lab import server_ctl
    from llm_lab.config import LabConfig

    monkeypatch.setattr(server_ctl, "_proc", None, raising=False)
    monkeypatch.setattr(server_ctl, "_http_ready",
                        lambda url, **kw: server_ctl.Probe(ok=True, status=200))
    monkeypatch.setattr(server_ctl, "cache_props", lambda *a, **k: None)

    state = server_ctl.lab_state(LabConfig())
    assert state["ready"] is True, "ready must be a bool, not a Probe"
    json.dumps(state["ready"])  # would raise if it were a Probe
