"""Regressions for the LAB-02..LAB-11 fixes (observatory_bug_report, lab lane)."""
from __future__ import annotations

import os
import statistics
import threading
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import app as app_mod
from llm_lab import router, server_ctl


_REG = """\
# hand-measured notes the operator keeps
models:
- id: m1
  name: Model One
  path: {gguf}
  params: 4B
  available: true   # inline note
- id: m2
  name: Missing gguf
  path: /nonexistent/zz.gguf
  available: true
"""


@pytest.fixture()
def reg(tmp_path, monkeypatch):
    gguf = tmp_path / "m1.gguf"
    gguf.write_bytes(b"x")
    path = tmp_path / "llm_lab_registry.yaml"
    path.write_text(_REG.format(gguf=gguf), encoding="utf-8")
    monkeypatch.setattr(router, "REGISTRY_PATH", path)
    monkeypatch.setattr(server_ctl, "REGISTRY_PATH", path)
    monkeypatch.setattr(router, "load_registry", lambda: yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    monkeypatch.setattr(server_ctl, "lab_state", lambda cfg: {
        "running": False, "ready": False, "model_id": None, "pid": None, "port": 8090})
    return path


@pytest.fixture()
def client():
    return TestClient(app_mod.app)


def _row(path, mid):
    return next(m for m in yaml.safe_load(path.read_text(encoding="utf-8"))["models"] if m["id"] == mid)


# ---- LAB-04: the spec editor gets the STORED flag, not the derived one
def test_models_exposes_the_registry_flag_beside_the_derived_one(client, reg):
    rows = {m["id"]: m for m in client.get("/api/lab/models").json()["models"]}
    assert rows["m2"]["available"] is False            # gguf missing → cannot start
    assert rows["m2"]["registry_available"] is True    # but the registry still says available


# ---- LAB-05: atomic, validated, comments kept aside, bad JSON is a 400
@pytest.mark.parametrize("fields", [
    {"size_gb": "nan"}, {"size_gb": "inf"}, {"size_gb": -5}, {"decode_tps": "inf"},
    {"recommended_n_cpu_moe": -3}, '{"port": 1e999}', '{"vram_mib": 1e999}', '{"size_gb": NaN}',
])
def test_non_finite_or_negative_numbers_are_400_and_write_nothing(client, reg, fields):
    before = reg.read_bytes()
    if isinstance(fields, str):        # raw JSON: the client cannot encode inf/NaN itself
        r = client.post("/api/lab/settings", content='{"model_id": "m1", "fields": %s}' % fields,
                        headers={"Content-Type": "application/json"})
    else:
        r = client.post("/api/lab/settings", json={"model_id": "m1", "fields": fields})
    assert r.status_code == 400
    assert reg.read_bytes() == before


def test_invalid_json_body_is_400(client, reg):
    r = client.post("/api/lab/settings", content="not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_a_save_keeps_the_commented_registry_in_a_backup(client, reg):
    original = reg.read_text(encoding="utf-8")
    r = client.post("/api/lab/settings", json={"model_id": "m1", "fields": {"notes": "hi"}})
    assert r.status_code == 200, r.text
    assert "with-comments.bak" in r.json()["note"]
    assert (reg.parent / (reg.name + ".with-comments.bak")).read_text(encoding="utf-8") == original
    assert _row(reg, "m1")["notes"] == "hi"


def test_concurrent_readers_never_see_an_empty_registry(client, reg):
    """Twenty settings saves while three readers poll the registry in tight loops: no reader may
    ever see it empty or half-written, and a save must not wait out the replace retry.

    A COUNT of saves, not a time window: a loaded Windows runner fits only ~5 saves into 2 s
    (four suite workers on four CPUs), which said nothing about correctness. The median
    duration is the regression lock instead: the legacy MoveFileEx refuses to replace a file
    its share-delete readers hold, so every save waited out common.atomic's ~2.9 s retry tail;
    the POSIX-semantics rename lands in milliseconds (Windows probe run 41330675748)."""
    done = threading.Event()
    bad = []

    def reader():
        while not done.is_set():
            if not server_ctl._find_row("m2"):
                bad.append(1)

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    took, refused = [], 0
    try:
        for n in range(20):
            t0 = time.monotonic()
            try:
                client.post("/api/lab/settings",
                            json={"model_id": "m1", "fields": {"notes": f"n{n}"}})
                took.append(time.monotonic() - t0)
            except PermissionError:
                # Windows only: a handle that did not share DELETE (an antivirus or indexer on
                # the fresh file) can hold a replace past common.atomic's retry. The save then
                # fails loudly — never a half-written registry, which is what this test guards.
                if os.name != "nt":
                    raise
                refused += 1
    finally:
        done.set()
        for t in threads:
            t.join()
    assert not bad, (len(bad), refused)
    assert len(took) >= 15, (len(took), refused)
    assert statistics.median(took) < 1.0, sorted(round(x, 3) for x in took)


# ---- LAB-06: a missing/garbled body never turns thinking off; a failed relaunch keeps the flag
@pytest.mark.parametrize("body", [None, {}, {"enabled": True}, {"on": "enable"}, {"on": 1}])
def test_thinking_needs_a_real_bool(client, monkeypatch, body):
    called = []
    monkeypatch.setattr(server_ctl, "set_thinking_and_relaunch", lambda cfg, on: called.append(on))
    r = (client.post("/api/lab/thinking") if body is None
         else client.post("/api/lab/thinking", json=body))
    assert r.status_code == 400
    assert called == []


def test_thinking_flag_is_kept_when_the_relaunch_cannot_run(monkeypatch):
    saved = []
    monkeypatch.setattr(server_ctl, "_thinking_on", True)
    monkeypatch.setattr(server_ctl, "set_thinking",
                        lambda on: (saved.append(on), setattr(server_ctl, "_thinking_on", on)))
    monkeypatch.setattr(server_ctl, "lab_state", lambda cfg: {"running": True})
    monkeypatch.setattr(server_ctl, "_registry_id_for_loaded", lambda cfg, st=None: None)
    res = server_ctl.set_thinking_and_relaunch(router._cfg, False)
    assert res["ok"] is False and res["thinking"] is True
    assert server_ctl.get_thinking() is True and saved == []


def test_thinking_flag_is_restored_when_the_relaunch_fails(monkeypatch):
    monkeypatch.setattr(server_ctl, "_thinking_on", True)
    monkeypatch.setattr(server_ctl, "set_thinking",
                        lambda on: setattr(server_ctl, "_thinking_on", on))
    monkeypatch.setattr(server_ctl, "lab_state", lambda cfg: {"running": True})
    monkeypatch.setattr(server_ctl, "_registry_id_for_loaded", lambda cfg, st=None: "m1")
    seen = []
    monkeypatch.setattr(server_ctl, "switch_lab",
                        lambda cfg, mid: (seen.append(server_ctl._thinking_on), {"ok": False})[1])
    res = server_ctl.set_thinking_and_relaunch(router._cfg, False)
    assert seen == [False]                               # the relaunch was built with the new flag
    assert res["ok"] is False and server_ctl.get_thinking() is True


# ---- LAB-02: a slow start no longer freezes every other route
def test_a_slow_start_does_not_block_the_event_loop(monkeypatch):
    monkeypatch.setattr(server_ctl, "start_lab", lambda cfg, model_id=None: (time.sleep(2.0), {"ok": True})[1])
    monkeypatch.setattr(server_ctl, "lab_state", lambda cfg: {
        "running": False, "ready": False, "model_id": None, "pid": None, "port": 8090})
    lat = []
    with TestClient(app_mod.app) as c:
        t = threading.Thread(target=lambda: c.post("/api/lab/start", json={"model_id": "m1"}))
        t.start()
        time.sleep(0.4)
        t0 = time.monotonic()
        assert c.get("/api/lab/ping").status_code == 200
        lat.append(time.monotonic() - t0)
        t.join()
    assert lat[0] < 1.0, lat


# ---- LAB-11: a dead tracked child is not reported as the active model
class _DeadProc:
    def poll(self):
        return 137


def test_dead_child_is_not_the_active_model(monkeypatch):
    monkeypatch.setattr(server_ctl, "_proc", _DeadProc())
    monkeypatch.setattr(server_ctl, "_proc_meta", {"model_id": "m1", "port": 18999, "pid": 4242})
    monkeypatch.setattr(server_ctl, "_http_ready", lambda url, timeout_s=2.0: False)
    st = server_ctl.lab_state(router._cfg)
    assert st["running"] is False
    assert st["model_id"] is None and st["pid"] is None


# ---- audit rework: an untouched spec Save keeps port / CPU-MoE layers (LAB-04)
def test_models_returns_every_field_the_spec_editor_saves(client, reg):
    text = reg.read_text(encoding="utf-8").replace("  params: 4B\n", "  params: 4B\n  port: 8095\n  recommended_n_cpu_moe: 8\n")
    reg.write_text(text, encoding="utf-8")
    m1 = next(m for m in client.get("/api/lab/models").json()["models"] if m["id"] == "m1")
    assert m1["port"] == 8095 and m1["recommended_n_cpu_moe"] == 8
    spec_keys = ["name", "path", "mmproj_path", "recommended_ctx", "recommended_kv_quant",
                 "vram_mib", "recommended_n_cpu_moe", "port", "reasoning_format",
                 "supports_tools", "supports_vision"]
    fields = {k: ("" if m1.get(k) is None else m1[k]) for k in spec_keys}
    fields["available"] = m1["registry_available"]
    assert client.post("/api/lab/settings", json={"model_id": "m1", "fields": fields}).status_code == 200
    row = _row(reg, "m1")
    assert row["port"] == 8095 and row["recommended_n_cpu_moe"] == 8 and row["available"] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits (0o664) — Windows has none to keep")
def test_a_save_keeps_the_registry_file_mode(client, reg):
    reg.chmod(0o664)
    client.post("/api/lab/settings", json={"model_id": "m1", "fields": {"notes": "x"}})
    assert reg.stat().st_mode & 0o777 == 0o664


# ---- audit rework: lifecycle calls never overlap now that they run in threads
def test_a_second_lifecycle_call_during_a_start_is_refused(monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(server_ctl, "start_lab", lambda cfg, model_id=None: (gate.wait(5), {"ok": True})[1])
    monkeypatch.setattr(server_ctl, "stop_lab", lambda cfg: {"ok": True, "stopped": True})
    out = {}
    with TestClient(app_mod.app) as c:
        t = threading.Thread(target=lambda: out.setdefault("start", c.post("/api/lab/start", json={"model_id": "m1"})))
        t.start()
        time.sleep(0.3)
        out["stop"] = c.post("/api/lab/stop")
        out["switch"] = c.post("/api/lab/switch", json={"model_id": "m1"})
        out["think"] = c.post("/api/lab/thinking", json={"on": False})
        gate.set()
        t.join()
        out["stop_after"] = c.post("/api/lab/stop")
    assert out["start"].status_code == 200
    assert {out[k].status_code for k in ("stop", "switch", "think")} == {409}
    assert out["stop_after"].json() == {"ok": True, "stopped": True}


def test_thinking_flag_is_restored_when_the_relaunch_raises(monkeypatch):
    monkeypatch.setattr(server_ctl, "_thinking_on", True)
    monkeypatch.setattr(server_ctl, "set_thinking", lambda on: setattr(server_ctl, "_thinking_on", on))
    monkeypatch.setattr(server_ctl, "lab_state", lambda cfg: {"running": True})
    monkeypatch.setattr(server_ctl, "_registry_id_for_loaded", lambda cfg, st=None: "m1")

    def boom(cfg, mid):
        raise OSError("log dir gone")
    monkeypatch.setattr(server_ctl, "switch_lab", boom)
    with pytest.raises(OSError):
        server_ctl.set_thinking_and_relaunch(router._cfg, False)
    assert server_ctl.get_thinking() is True


def test_the_comment_backup_is_never_overwritten_by_a_later_save(client, reg):
    original = reg.read_text(encoding="utf-8")
    client.post("/api/lab/settings", json={"model_id": "m1", "fields": {"notes": "see issue #4"}})
    client.post("/api/lab/settings", json={"model_id": "m1", "fields": {"name": "One2"}})
    assert (reg.parent / (reg.name + ".with-comments.bak")).read_text(encoding="utf-8") == original
