"""Crew prompt boxes — once also mounted on Settings § "Crew boxes"; now /crew only (operator
ruling 2026-10-01: the Settings copies of the crew boxes and train role prompts were duplicates).
The API / store tests below still hold. Original card 3/12 notes:

Card 1 shipped the store (``crew/prompt_boxes.py``), card 2 the API + the /crew editor. This card
puts that editor on the Settings page as well — at the CREW spot, NOT the Crew Train's:

* a new collapsible section titled exactly "Crew boxes", with one collapser row per preset
  (S1–S6), the same nested-collapser pattern as /crew — and, for S2, BOTH researcher boxes
  (``RS-repo`` and ``RS-fresh``), the locked addition;
* driven by the SAME ``/api/crew/prompt_boxes`` API, the SAME store and the SAME editor module
  (``static/crew_prompt_boxes.js``) — one source of truth, so an edit on either surface is what
  the other one loads (every GET is ``cache:no-store``);
* the Crew Train's own role-prompt section (``/api/train/prompts``) is left exactly as it was.

Writes go to a throwaway ``OBSERVATORY_CREW_PROMPT_BOXES_DIR``; the shipped box tree is only read.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crew import prompt_boxes as pb

_ROOT = Path(__file__).resolve().parent.parent
_SETTINGS_JS = (_ROOT / "static" / "settings.js").read_text(encoding="utf-8")
_CREW_HTML = (_ROOT / "templates" / "crew.html").read_text(encoding="utf-8")
_CPB_JS = (_ROOT / "static" / "crew_prompt_boxes.js").read_text(encoding="utf-8")
_CREW_JS = (_ROOT / "static" / "crew.js").read_text(encoding="utf-8")


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A client whose box writes land in a throwaway tree (the shipped boxes stay untouched)."""
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(tmp_path / "boxes"))
    pb._warned.clear()
    import app as appmod
    return TestClient(appmod.app)


def _box(payload, preset: str, slot: str) -> dict:
    for p in payload["presets"]:
        if p["code"] == preset:
            for b in p["boxes"]:
                if b["slot"] == slot:
                    return b
    raise AssertionError(f"{preset}/{slot} missing from the API payload")


# ------------------------------------------------------- /settings no longer duplicates them
def test_settings_carries_neither_the_crew_boxes_nor_the_train_prompts(client):
    """Both prompt editors live on their own pages (/crew, /train) — /settings was a duplicate."""
    html = client.get("/settings").text
    assert 'data-section="crew_boxes"' not in html
    assert 'data-section="crew_train_role_prompts"' not in html
    assert "/static/crew_prompt_boxes.js" not in html
    assert "CrewPromptBoxes" not in _SETTINGS_JS
    assert "/api/train/prompts" not in _SETTINGS_JS
    # /crew still mounts the shared editor
    assert "/static/crew_prompt_boxes.js" in _CREW_HTML


# ------------------------------------------------------------- the boxes the section renders
def test_the_section_gets_every_preset_with_its_slots_and_both_RS_boxes_for_S2(client):
    """What the Settings section renders IS the API payload — S2 shows RS-repo AND RS-fresh."""
    d = client.get("/api/crew/prompt_boxes").json()
    assert d["ok"] is True
    # S1–S7 then the research presets R8/R9: S8/S9 are retired and burned; S7 was reclaimed for
    # the reborn linear engine
    assert [p["code"] for p in d["presets"]] == [f"S{n}" for n in range(1, 8)] + ["R8", "R9"]
    s2 = [b["slot"] for p in d["presets"] if p["code"] == "S2" for b in p["boxes"]]
    assert s2 == ["RS-repo", "RS-fresh", "CO", "AU"]
    # both are labelled with WHEN each is served (the same copy the /crew page shows)
    assert "HAS a repo" in _box(d, "S2", "RS-repo")["served_when"]
    assert "NO repo" in _box(d, "S2", "RS-fresh")["served_when"]


def test_the_boxes_arrive_pre_seeded_from_the_shipped_tree(tmp_path, monkeypatch):
    """CO/AU (and friends) come PRE-SEEDED — the section shows that content on first load."""
    import app as appmod
    # The REAL shipped prompt tree, read-only — but NEVER the app lifespan: entering the client
    # as a context manager started the Crew Train autofeed against the live train_runs/ (it
    # wrote the lane engine's boot stamp there, and its first tick would run the orphan sweep).
    for env, name in (("OBSERVATORY_TRAIN_RUNS_DIR", "train_runs"),
                      ("OBSERVATORY_TRAIN_STATUS_FILE", "train_status.json"),
                      ("OBSERVATORY_TRAIN_CALIBRATION_FILE", "calibration_error.json")):
        monkeypatch.setenv(env, str(tmp_path / name))
    c = TestClient(appmod.app)             # not entered → no lifespan, no autofeed
    d = c.get("/api/crew/prompt_boxes").json()
    co = _box(d, "S1", "CO")
    assert co["body"].strip()                       # a seeded body, not an empty box
    assert co["default"].strip()                    # and the built-in default is carried alongside
    assert co["body"] != co["default"]              # the seed is the Crew Train body, not the default


# ------------------------------------------------------------------ cross-surface round trip
def test_a_box_saved_from_one_surface_is_what_the_other_surface_loads(client):
    """Save via the API both pages POST to → the API both pages GET, and the store, agree."""
    body = "S1 coder box, edited from Settings § Crew boxes."
    r = client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "CO", "body": body})
    assert r.status_code == 200 and r.json()["ok"] is True

    # 1) the GET the /crew panel and the Settings section both load
    assert _box(client.get("/api/crew/prompt_boxes").json(), "S1", "CO")["body"] == body
    # 2) the store itself — one file, no second copy anywhere
    assert pb.read("S1", "CO") == body
    assert pb.path("S1", "CO").read_text(encoding="utf-8").strip() == body

    # and clearing it from the other surface reverts BOTH to the built-in default
    r = client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "CO", "body": ""})
    assert r.status_code == 200 and r.json()["body"] == ""
    got = _box(client.get("/api/crew/prompt_boxes").json(), "S1", "CO")
    assert got["body"] == "" and got["default"].strip()
    assert pb.read("S1", "CO") is None
