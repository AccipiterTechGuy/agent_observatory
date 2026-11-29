"""Regressions for the verified low-severity gallery / HologramChat bugs
(observatory_bug_report/LOW_CANDIDATES_VERIFIED.md: GAL-10, GCG-09, GCG-10, GCG-11, TALK-11)."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import api.gcg_gallery as gcg
from head_animator import heads
from observatory import holo_terminal


@pytest.fixture()
def client():
    return TestClient(app_mod.app)  # no lifespan


@pytest.fixture()
def head_dir(tmp_path, monkeypatch):
    d = tmp_path / "heads"
    for name, cfg in [("lumencore", {"name": "Lumen", "slug": "lumencore"}),
                      ("custom_head", {"name": "Custom Head", "slug": "custom-head"}),
                      ("lumencore-copy", {"name": "Copy", "slug": "lumencore"})]:
        (d / name).mkdir(parents=True)
        (d / name / "head.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(heads, "HEADS", str(d))
    monkeypatch.setattr(heads, "TARGET_ASSIGNMENTS_FILE", str(d / "target_assignments.json"))
    monkeypatch.setattr(gcg, "_HEADS_DIR", d)
    return d


# ---- GAL-10: exited panes are not offered as live targets
def test_gallery_bindings_skip_dead_panes(client, monkeypatch):
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "alive1", "command": "claude", "dead": False},
        {"pane_id": "dead1", "command": "codex", "dead": True}])
    terminals = client.get("/api/gallery/bindings").json()["terminals"]
    assert [t["pane_id"] for t in terminals] == ["alive1"]


# ---- GCG-09: one head identity (its folder) for the catalog, assignments and writes
def test_head_identity_is_the_folder_name(head_dir):
    ids = sorted(h["id"] for h in heads.load_head_catalog()["heads"])
    assert ids == ["custom_head", "lumencore", "lumencore-copy"]   # the copy no longer collides
    assert heads.head_folder("custom-head") == "custom_head"         # old slugified ids still resolve
    assert heads.set_target_head("cli", "custom_head")["assignments"]["cli"] == "custom_head"


def test_non_slug_head_folder_is_listed_for_talk(client, head_dir):
    slugs = [h["slug"] for h in client.get("/api/talk/heads").json()["heads"]]
    assert "custom_head" in slugs


# ---- GCG-11: one head.json that is not an object does not 500 the whole list
def test_non_object_head_json_does_not_break_the_list(client, head_dir):
    (head_dir / "broken").mkdir()
    (head_dir / "broken" / "head.json").write_text("[]", encoding="utf-8")
    r = client.get("/api/talk/heads")
    assert r.status_code == 200 and "lumencore" in [h["slug"] for h in r.json()["heads"]]


# ---- GCG-10: NUL byte / over-long head path is a 404, not a 500
@pytest.mark.parametrize("path", ["/head_animator/%00", "/head_animator/heads/model.glb%00.txt",
                                  "/head_animator/" + "a" * 300])
def test_bad_head_asset_paths_are_404(client, path):
    assert client.get(path).status_code == 404


# ---- TALK-11: non-string fields are 400s, not 500s
@pytest.mark.parametrize("path,body", [
    ("/api/pane/x/send", {"pane_id": 5}),
    ("/api/pane/x/stop", {"pane_id": 5}),
    ("/api/pane/x/close", {"pane_id": [1]}),
    ("/api/terminal/new", {"agent": 5}),
    ("/api/chat_history/zz/inject", {"pane_id": 5}),
    ("/api/chat_history/zz/inject", {"pane_id": "p", "mode": 5}),
])
def test_non_string_fields_are_400(client, path, body):
    assert client.post(path, json=body).status_code == 400
