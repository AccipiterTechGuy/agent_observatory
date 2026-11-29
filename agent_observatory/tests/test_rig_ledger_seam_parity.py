"""The corpus rig's ledger routes answer what the REAL daemon answers — field for field.

WHY THIS FILE EXISTS. ``scripts/cli_shape_rig.py``'s :class:`CorpusLedger` stands in for ptyd at
exactly two seams: the write route (``ptyd_client.input``) and the read route
(``ptyd_client.input_log``). Everything else in the replay is production code, including ptyd's
own :class:`InputLedger` — but the two ROUTE SHAPES are hand-written, and a hand-written shape is
a belief. The rig's docstring has claimed since it was written that those shapes match
``session.py``'s four accessors and the daemon's two handlers; until now nothing asserted it, and
the claim cited THIS FILE, which did not exist. A stand-in that answers a shape production never
sends turns the whole 8-CLI, 490-screen corpus into a test of the stand-in.

The failure this catches is silent and total. If the real route gained a field the consumer starts
reading — or renamed one — the rig would keep answering the old shape, the corpus gate would stay
green, and production would be broken with 44 checks per CLI saying otherwise. The consumer reads
``gap`` to decide whether turns were lost to retention and ``first_seq`` to place its window; both
are rig-supplied, and neither is checked anywhere else.

METHOD. ptyd's real FastAPI app runs in-process over a real pty child (the pattern
``test_chat_ingress_real_ptyd.py`` established), the same bytes are driven through the real
session and through ``CorpusLedger``, and the two answers are compared as STRUCTURES: key sets at
both levels, then the fields whose values must agree for the same input. Values that are
identity-bearing and therefore legitimately different (``session_started_at``, wall-clock ``at``)
are compared for PRESENCE and TYPE, not equality — the point is the contract, not a clock.

SAFETY. In-process ASGI: nothing binds a port, and ``config.PTYD_BASE`` is pinned to a dead
address, so this cannot reach the live daemon on :8032. The child is ``/bin/cat`` in ``/tmp``,
killed on the way out.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from observatory import config

_OBS = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rig():
    """``scripts/cli_shape_rig.py`` loaded as a module (it is a script, not a package member)."""
    spec = importlib.util.spec_from_file_location(
        "cli_shape_rig_seam", _OBS / "scripts" / "cli_shape_rig.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture
def real_ptyd(monkeypatch, posix_tty):
    """ptyd's own app in-process, plus a spawn helper. Yields ``(client, spawn)``."""
    # Inserted inside the fixture, not at module scope: pty_terminal contributes top-level
    # `scripts`, `static` and `tests` packages that collide with this suite's own.
    pty_root = str(_OBS.parent / "pty_terminal")
    sys.path.insert(0, pty_root)
    from fastapi.testclient import TestClient

    from ptyd import daemon
    from ptyd import session as ptyd_session

    from observatory import ptyd_client

    monkeypatch.setattr(daemon, "KILL_CHILDREN_ON_EXIT", True)
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", 2.0)
    monkeypatch.setattr(config, "PTYD_BASE", "http://127.0.0.1:1")   # dead: never the live :8032
    for var in ("PTYD_BASE", "PTYD_PORT", "PTYD_HOST", "PTYD_MAX_SESSIONS",
                "OBSERVATORY_PORT", "WEB_PORT", "WEB_URL"):
        monkeypatch.delenv(var, raising=False)
    ptyd_client.reset()
    try:
        with TestClient(daemon.app) as client:
            monkeypatch.setattr(ptyd_client, "_c", lambda: client)
            spawned: list[str] = []

            def spawn():
                info = ptyd_client.spawn(["/bin/cat"], cwd="/tmp", label="seam-parity")
                spawned.append(info["id"])
                return info["id"]

            try:
                yield client, spawn
            finally:
                for sid in spawned:
                    client.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        # Leave the module-global manager as we found it (see test_chat_ingress_real_ptyd).
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        ptyd_client.reset()
        sys.path.remove(pty_root)


#: The protocol the corpus replays, reduced to what the seam has to carry: a send-box turn, a
#: terminal turn, and the SAME text twice — the case ptyd's ledger exists for.
_TRAFFIC = (
    ("observatory_sendbox", "hi"),
    ("direct_terminal", "hi"),
    ("direct_terminal", "now delete snake_zq.py"),
)


def _drive_real(client, sid):
    """Submit ``_TRAFFIC`` through the real write route, as the composer does: text, then Enter."""
    writes = []
    for source, text in _TRAFFIC:
        client.post(f"/sessions/{sid}/input", json={"data": text, "source": source})
        writes.append(client.post(f"/sessions/{sid}/input",
                                  json={"data": "\r", "source": source}).json())
    return writes


def _drive_rig(led, sid):
    return [led.input(sid, (text + "\r").encode(), source=source, atomic=False)
            for source, text in _TRAFFIC]


@pytest.fixture
def both(rig, real_ptyd):
    """The same traffic through both seams. Yields ``(real_writes, rig_writes, real_log, rig_log,
    rig_ledger, sid)``."""
    client, spawn = real_ptyd
    sid = spawn()
    sys.path.insert(0, str(_OBS.parent / "pty_terminal"))
    try:
        from ptyd.input_ledger import InputLedger, is_human
    finally:
        sys.path.remove(str(_OBS.parent / "pty_terminal"))
    led = rig.CorpusLedger(InputLedger, is_human, "2026-08-04T09:00:00+03:00")

    real_writes = _drive_real(client, sid)
    rig_writes = _drive_rig(led, sid)
    real_log = client.get(f"/sessions/{sid}/input_log", params={"after": 0}).json()
    rig_log = led.input_log(sid, after=0)
    return real_writes, rig_writes, real_log, rig_log, led, sid


def test_the_read_route_answers_the_same_field_set_as_the_real_daemon(both):
    """``/sessions/{sid}/input_log`` vs ``CorpusLedger.input_log`` — the envelope."""
    _, _, real_log, rig_log, _, _ = both
    assert set(rig_log) == set(real_log), (
        f"the rig's input_log envelope has diverged from the daemon's: "
        f"rig-only {sorted(set(rig_log) - set(real_log))}, "
        f"daemon-only {sorted(set(real_log) - set(rig_log))} — the corpus is replaying a shape "
        f"production does not send")


def test_the_read_route_answers_the_same_event_field_set(both):
    """The EVENT records, which is where the consumer actually reads."""
    _, _, real_log, rig_log, _, _ = both
    assert real_log["events"] and rig_log["events"], "no events on one side — nothing compared"
    real_keys = {frozenset(e) for e in real_log["events"]}
    rig_keys = {frozenset(e) for e in rig_log["events"]}
    assert rig_keys == real_keys, (
        f"event record shape diverged: rig {sorted(map(sorted, rig_keys))} vs "
        f"daemon {sorted(map(sorted, real_keys))}")


def test_the_read_routes_agree_field_by_field_for_the_same_traffic(both):
    """Same input in, same ledger answer out — for every field whose value is not a clock."""
    _, _, real_log, rig_log, _, _ = both
    assert rig_log["ok"] == real_log["ok"] is True
    assert rig_log["seq"] == real_log["seq"] == len(_TRAFFIC)
    assert rig_log["first_seq"] == real_log["first_seq"]
    assert rig_log["gap"] == real_log["gap"] == 0
    assert [(e["seq"], e["source"], e["text"]) for e in rig_log["events"]] == \
           [(e["seq"], e["source"], e["text"]) for e in real_log["events"]] == \
           [(1, "observatory_sendbox", "hi"), (2, "direct_terminal", "hi"),
            (3, "direct_terminal", "now delete snake_zq.py")]
    # `session_started_at` is the session INSTANCE and must differ; what matters is that both
    # carry one, as a string the consumer can compare against the chat's recorded instance.
    assert isinstance(rig_log["session_started_at"], str) and rig_log["session_started_at"]
    assert str(real_log["session_started_at"])


def test_the_gap_and_window_floor_track_the_real_ledger_under_after(both):
    """``gap`` and ``first_seq`` are the two fields ONLY the rig supplies to the replay, and the
    consumer decides "were turns lost to retention" from them. An ``after`` past the end must read
    the same on both sides."""
    client, _ = both[4], None
    _, _, _, _, led, sid = both
    from observatory import ptyd_client                                    # noqa: F401
    real = ptyd_client._c().get(f"/sessions/{sid}/input_log", params={"after": 2}).json()
    rig = led.input_log(sid, after=2)
    assert (rig["gap"], rig["first_seq"], rig["seq"]) == \
           (real["gap"], real["first_seq"], real["seq"])
    assert [e["seq"] for e in rig["events"]] == [e["seq"] for e in real["events"]] == [3]


def test_the_write_route_answers_the_same_field_set_as_the_real_daemon(both):
    """``/sessions/{sid}/input`` vs ``CorpusLedger.input`` — the identity that travels back."""
    real_writes, rig_writes, _, _, _, _ = both
    assert len(real_writes) == len(rig_writes) == len(_TRAFFIC)
    for real, rigged in zip(real_writes, rig_writes):
        assert set(rigged) == set(real), (
            f"the rig's write-route envelope diverged: rig-only {sorted(set(rigged) - set(real))},"
            f" daemon-only {sorted(set(real) - set(rigged))}")
    assert [w["input_seq"] for w in rig_writes] == [w["input_seq"] for w in real_writes]
    assert [[e["seq"] for e in w["input_events"]] for w in rig_writes] == \
           [[e["seq"] for e in w["input_events"]] for w in real_writes]


def test_a_write_with_no_declared_source_records_nothing_on_either_side(rig, real_ptyd):
    """The rule the whole door rests on: only a caller that DECLARES a human source produces an
    event. A stand-in that recorded machine input would hand the corpus turns nobody typed."""
    client, spawn = real_ptyd
    sid = spawn()
    sys.path.insert(0, str(_OBS.parent / "pty_terminal"))
    try:
        from ptyd.input_ledger import InputLedger, is_human
    finally:
        sys.path.remove(str(_OBS.parent / "pty_terminal"))
    led = rig.CorpusLedger(InputLedger, is_human, "2026-08-04T09:00:00+03:00")

    client.post(f"/sessions/{sid}/input", json={"data": "machine noise\r"})
    led.input(sid, b"machine noise\r", source=None, atomic=False)
    assert client.get(f"/sessions/{sid}/input_log").json()["events"] == []
    assert led.input_log(sid)["events"] == []
    assert led.submitted == []
