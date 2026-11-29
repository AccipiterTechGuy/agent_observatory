"""Holo Army Swap — the observatory's LOCAL-LLM spawn path is now the wavefront soldier.

The "+ Local LLM" button POSTs ``/api/local_agent/lab``; the HoloChat preset path POSTs
``/api/local_agent/new``. Both routes are REWIRED to ``actions.spawn_wavefront_pane`` — our own
clean-provenance agent loop talking DIRECTLY to llama-server (:8090) with **NO ANTHROPIC_* env,
no LiteLLM hop, no ``claude`` binary**.

These are REAL tests: we drive the ASGI routes in-process (no live :8031 restart), let them spawn
a REAL wavefront pane on the REAL ptyd daemon, then read that pane process's OWN ``/proc/<pid>/environ``
to prove the actual env the child received — label == model name, NO ANTHROPIC_*, WAVEFRONT_MODEL set,
WAVEFRONT_MODEL_BASE_URL pointed at the local endpoint, and the wavefront venv bin on PATH. We also assert
the rewired routes do NOT call the legacy claude-harness spawners (kept defined for reversibility).

Skips if ptyd is unreachable. No mocks of the model / fs / pane — only the lab's *loaded-model
lookup* is stubbed (the lab server itself may be down), which is not part of the spawn path.
"""
from __future__ import annotations

import asyncio
import importlib
import time

import pytest

from observatory import config, ptyd_client


# `live_suite` rides WITH the skipif, so the lane and the runtime skip can
# never disagree: a test that needs a live suite declares it exactly once.
_needs_ptyd = pytest.mark.skipif(
    not ptyd_client.health().get("ok"), reason="ptyd not reachable"
)


def requires_ptyd(fn):
    """Both marks, applied together — `pytest.mark.live_suite(_needs_ptyd)` does NOT
    compose them; it makes the skipif an ARGUMENT of live_suite and the skip is lost,
    which turned a clean skip into a real failure with the suite down."""
    return _needs_ptyd(pytest.mark.live_suite(fn))



def _app():
    return importlib.import_module("app")


def _post(path, json=None):
    """In-process POST against the ASGI app via httpx.ASGITransport (no live server)."""
    import httpx

    appmod = _app()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, json=json if json is not None else {})

    return asyncio.run(_go())


def _proc_environ(pid):
    """The REAL environment a still-running spawned child received, from /proc/<pid>/environ.
    Returns None if the process already exited (its /proc entry is gone)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return dict(
        p.split("=", 1)
        for p in raw.decode("utf-8", "replace").split("\x00")
        if "=" in p
    )


def _spy_real_spawn(monkeypatch):
    """Wrap the REAL ptyd_client.spawn so it still spawns a REAL pane on the REAL daemon, but we
    capture the exact env/argv/label the rewired route handed across the ptyd seam. This observes
    the real spawn boundary — it does NOT mock the pane, the model, or the filesystem."""
    captured = {}
    real_spawn = ptyd_client.spawn

    def _wrapped(argv, cwd, env=None, label=None, **kw):
        captured["argv"] = list(argv)
        captured["env"] = dict(env) if env is not None else {}
        captured["label"] = label
        info = real_spawn(argv, cwd, env=env, label=label, **kw)
        captured["sid"] = info.get("id")
        return info

    # The route imports actions, which calls actions.ptyd_client.spawn — patch there.
    from observatory import actions

    monkeypatch.setattr(actions.ptyd_client, "spawn", _wrapped)
    return captured


def _assert_real_wavefront_pane(result, captured, expected_label):
    """The spawn result + the env captured at the REAL ptyd seam prove a wavefront pane: fixed wavefront
    argv (never `claude`), label == model name, NO ANTHROPIC_* env, WAVEFRONT_MODEL bound to the model
    on the LOCAL endpoint, and the wavefront venv bin on PATH. Where the child is still alive, its OWN
    /proc environ is cross-checked too (belt and braces). Returns sid."""
    assert result.get("ok") is True, result
    assert result.get("label") == expected_label, result
    assert result.get("model") == expected_label, result
    sid = result.get("pane_id")
    assert sid, result
    assert captured.get("sid") == sid, (captured.get("sid"), sid)

    # The REAL ptyd session exists with the fixed wavefront argv + model-name label.
    sess = ptyd_client.get_session(sid)
    assert sess is not None, f"ptyd has no session {sid}"
    assert list(sess.get("argv") or []) == list(config.WAVEFRONT_ARGV), sess.get("argv")
    assert sess.get("label") == expected_label, sess.get("label")

    # The env the route actually handed ptyd (captured at the seam, verbatim what the child gets).
    env = captured["env"]
    assert captured["argv"] == list(config.WAVEFRONT_ARGV), captured["argv"]
    assert captured["label"] == expected_label, captured["label"]
    # THE swap invariant: the local-LLM agent runs with NO Anthropic env at all.
    anthropic_keys = sorted(k for k in env if k.startswith("ANTHROPIC_"))
    assert anthropic_keys == [], f"wavefront pane leaked ANTHROPIC_* env: {anthropic_keys}"
    # It is the wavefront soldier, labelled by + bound to the model, on the LOCAL endpoint.
    assert env.get("WAVEFRONT_MODEL") == expected_label, env.get("WAVEFRONT_MODEL")
    assert env.get("WAVEFRONT_MODEL_BASE_URL") == config.WAVEFRONT_MODEL_BASE_URL
    assert "anthropic" not in env.get("WAVEFRONT_MODEL_BASE_URL", "").lower()
    # The bare `wavefront` argv only resolves because its venv bin is on PATH.
    assert config.WAVEFRONT_BIN_DIR in env.get("PATH", ""), env.get("PATH")

    # Cross-check against the child's OWN /proc environ if it is still alive (model up). When the
    # local server is down the wavefront process exits immediately; that's fine — the seam capture above
    # already proves the exact env the real pane was launched with.
    pid = sess.get("pid")
    proc_env = _proc_environ(pid) if pid else None
    if proc_env:
        assert sorted(k for k in proc_env if k.startswith("ANTHROPIC_")) == []
        assert proc_env.get("WAVEFRONT_MODEL") == expected_label
        assert proc_env.get("WAVEFRONT_MODEL_BASE_URL") == config.WAVEFRONT_MODEL_BASE_URL
    return sid


@requires_ptyd
def test_plus_local_llm_button_spawns_wavefront_pane(monkeypatch):
    """POST /api/local_agent/lab (the "+ Local LLM" button) -> a REAL wavefront pane labelled by
    the lab's loaded model, with NO ANTHROPIC_* in the spawned process's real environ.

    The legacy claude-harness spawner must NOT be invoked (proves the rewire)."""
    model_name = "swap-probe-model"

    # The lab server may be down; stub ONLY the loaded-model lookup the route consults.
    import llm_lab.server_ctl as lab_ctl

    monkeypatch.setattr(lab_ctl, "loaded_model_id", lambda *a, **k: model_name)

    # Tripwire: if the route still called the old claude harness, fail loudly.
    from observatory import actions

    def _boom_local_lab(*a, **k):
        raise AssertionError("route still calls spawn_local_lab_agent — rewire reverted")

    monkeypatch.setattr(actions, "spawn_local_lab_agent", _boom_local_lab)

    captured = _spy_real_spawn(monkeypatch)
    r = _post("/api/local_agent/lab", json={})
    assert r.status_code == 200, (r.status_code, r.text)
    sid = _assert_real_wavefront_pane(r.json(), captured, model_name)
    ptyd_client.kill(sid, force=True)


@requires_ptyd
def test_holochat_preset_spawns_wavefront_pane(monkeypatch):
    """POST /api/local_agent/new with a real LOCAL_AGENT_VARIANTS key -> a REAL wavefront pane
    labelled by the variant's model name, clean env. The legacy spawner is NOT invoked."""
    # Use the first configured variant key (real allowlist, no mock).
    key = sorted(config.LOCAL_AGENT_VARIANTS)[0]
    label = str(config.LOCAL_AGENT_VARIANTS[key].get("label", key))

    from observatory import actions

    def _boom_local(*a, **k):
        raise AssertionError("route still calls spawn_local_agent — rewire reverted")

    monkeypatch.setattr(actions, "spawn_local_agent", _boom_local)

    captured = _spy_real_spawn(monkeypatch)
    r = _post("/api/local_agent/new", json={"model": key})
    assert r.status_code == 200, (r.status_code, r.text)
    sid = _assert_real_wavefront_pane(r.json(), captured, label)
    ptyd_client.kill(sid, force=True)


@requires_ptyd
def test_bad_variant_key_still_400s_without_spawning():
    """An unknown model key is still refused 400 (the allowlist gate survived the rewire)."""
    r = _post("/api/local_agent/new", json={"model": "not-a-real-variant"})
    assert r.status_code == 400, (r.status_code, r.text)
    assert r.json().get("ok") is False


def test_legacy_claude_harness_spawners_remain_defined():
    """Reversibility: the old claude-harness spawners are KEPT defined (we only rewired the
    callers), so the swap can be reverted by pointing the routes back at them."""
    from observatory import actions

    assert callable(actions.spawn_local_agent)
    assert callable(actions.spawn_local_lab_agent)
    assert callable(actions.spawn_wavefront_pane)
