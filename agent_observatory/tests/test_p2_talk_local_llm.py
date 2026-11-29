"""HoloChat P2 local-LLM head contracts that outlived the browser HologramChat.

The /talk browser lane (talk.html markup + startTalk's local chat) was retired on 2026-10-30;
the desktop app's local-LLM head talks to the same Lab/holy APIs. What stays pinned: the head
catalog API, the served head assets (the Gallery and the desktop WebKit head view load them)
and the head shell's autoload contract.
"""
from __future__ import annotations

import asyncio
import os

import app

_ROOT = app._PKG_ROOT
# The Gallery and the desktop head view serve the de-bundled v2 shell (shell_lab/): the HTML doc + its controller.
_SHELL_LAB = _ROOT / "head_animator" / "shell_lab"
_AVATAR_HTML = ((_SHELL_LAB / "lumencore_avatar_v2.html").read_text(encoding="utf-8")
                + "\n" + (_SHELL_LAB / "avatar_controller.js").read_text(encoding="utf-8"))


def _get(path: str):
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        raise AssertionError(f"httpx unavailable: {exc}") from exc

    async def _go():
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get(path)

    return asyncio.run(_go())


def test_talk_heads_api_lists_lumencore_contract(monkeypatch, tmp_path):
    from head_animator import heads as head_catalog

    if not all(os.path.isdir(os.path.join(head_catalog.HEADS, h)) for h in ("lumencore", "sagenode")):
        import pytest
        pytest.skip("the LumenCore and SageNode heads are sold separately and not installed here")

    # the shipped defaults, not the operator's own pick: choosing a head in the gallery must not fail this
    monkeypatch.setattr(head_catalog, "TARGET_ASSIGNMENTS_FILE", str(tmp_path / "target_assignments.json"))

    r = _get("/api/talk/heads")
    assert r.status_code == 200
    data = r.json()
    assert data["assignments"]["cli"] == "lumencore"
    assert data["assignments"]["local_llm"] == "sagenode"
    lumencore = next(h for h in data["heads"] if h["slug"] == "lumencore")
    assert lumencore["model"] == "model.glb"
    assert lumencore["sleeping"] == "sleeping.glb"
    assert lumencore["has_model"] is True
    assert lumencore["has_sleeping"] is True
    assert lumencore["model_url"].endswith("/head_animator/heads/lumencore/model.glb")
    assert lumencore["sleeping_url"].endswith("/head_animator/heads/lumencore/sleeping.glb")


def test_head_animator_assets_are_served_and_guarded():
    # the head view loads the v2 shell + its controller + vendored three/GLTFLoader (all under shell_lab/);
    # the retained original still serves (rollback target). Traversal stays guarded.
    assert _get("/head_animator/shell_lab/lumencore_avatar_v2.html").status_code == 200
    assert _get("/head_animator/shell_lab/avatar_controller.js").status_code == 200
    assert _get("/head_animator/shell_lab/vendor/three.min.js").status_code == 200
    assert _get("/head_animator/lumencore_avatar.html").status_code == 200  # retained rollback target
    from head_animator import heads as head_catalog
    if os.path.isdir(os.path.join(head_catalog.HEADS, "lumencore")):   # sold separately
        assert _get("/head_animator/heads/lumencore/head.json").status_code == 200
    assert _get("/head_animator/../app.py").status_code in {403, 404}


def test_lumencore_autoload_reads_head_json_model_and_sleeping():
    # v2 autoload (avatar_controller.js): fetch heads/<slug>/head.json, load its model.glb, then defer
    # the sleeping.glb until the head is applied — feeding the GLB buffers straight to loadModelBuffer/
    # loadSleepBuffer (no hidden-file-input dance; that was a DC-shell workaround).
    assert "fetch(base + 'head.json'" in _AVATAR_HTML
    assert "clean(cfg.model, 'model.glb')" in _AVATAR_HTML
    assert "clean(cfg.sleeping, 'sleeping.glb')" in _AVATAR_HTML
    assert "self.loadModelBuffer(b, model)" in _AVATAR_HTML
    assert "self.loadSleepBuffer(b, name)" in _AVATAR_HTML
