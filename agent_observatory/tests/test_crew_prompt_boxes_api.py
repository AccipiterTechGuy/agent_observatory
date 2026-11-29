"""The CREW ENGINE prompt boxes on /crew — the HTTP surface and the page wiring (card 2/12).

Card 1 shipped the store (``crew/prompt_boxes.py``, tested in test_crew_prompt_boxes.py); this
card puts an EDITOR on top of it:

* ``GET /api/crew/prompt_boxes`` — every boxed preset (S1–S6), its role SLOTS in order, each
  slot's saved body AND the built-in default the engine renders when the box is empty (the UI's
  placeholder — what a CLEARED box falls back to), plus the seeded backup [Load defaults] fills from;
* ``POST /api/crew/prompt_boxes`` — save ONE body; unknown preset/slot, a non-string, and an
  oversized body are REFUSED (never truncated), a blank body CLEARS the box;
* the /crew page's nested-collapser panel (master > per-preset > boxes), which must be
  COLLAPSED by default and must never be confused with the Crew Train's boxes.

Every write runs against a tmp ``OBSERVATORY_CREW_PROMPT_BOXES_DIR`` — the shipped tree is only
ever read.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crew import prompt_boxes as pb
from crew import presets as presets_mod
from crew.roles import RESEARCH_DEFAULTS, ROLE_DUTIES

_ROOT = Path(__file__).resolve().parent.parent
_CREW_JS = (_ROOT / "static" / "crew.js").read_text(encoding="utf-8")
_CREW_HTML = (_ROOT / "templates" / "crew.html").read_text(encoding="utf-8")
# Card 3/12 lifted the editor ITSELF (collapsers, boxes, save-on-change, reset) out of crew.js into
# the shared module Settings § "Crew boxes" mounts too, and its .cpb-* look out of crew.html into
# app.css — one editor, one stylesheet, two surfaces. crew.js keeps only the /crew master collapser.
# Same assertions as card 2, aimed at where the code lives now (Settings dropped its copy
# on 2026-10-01 — /crew is the one surface now).
_CPB_JS = (_ROOT / "static" / "crew_prompt_boxes.js").read_text(encoding="utf-8")
_APP_CSS = (_ROOT / "static" / "app.css").read_text(encoding="utf-8")

#: The locked tree (same table card 1 pinned) — the API must expose exactly this, in this order.
EXPECTED_TREE = {
    "S1": ["CO", "AU"],
    "S2": ["RS-repo", "RS-fresh", "CO", "AU"],
    "S3": ["PL", "CO", "TE"],
    "S4": ["CO", "TE", "AU", "SU"],
    "S5": ["PL", "CO", "PO", "TE", "AU"],
    "S6": ["PL", "CO", "PO", "TE", "AU", "IN", "DO", "SU"],
    "S7": ["CO", "TE", "AU", "SU"],
    "R8": ["RS-1", "RS-2"],  # the research pair: one box per agent (② also synthesizes)
    "R9": ["RS", "SY"],      # one box per role kind (prompt_boxes.RESEARCH_SLOTS)
}

#: Retired preset codes (S8 "Parallel Coders", S9 "Audit Panel"): no longer in presets.py, so the
#: catalog must not list them — and the endpoint that BUILDS the catalog must not raise on one.
#: S7 ("Supervisor Hub") was retired too, but its code was RECLAIMED for the reborn linear engine
#: ("C") — it is a normal boxed preset again, so it is not in this tuple (see
#: test_crew_prompt_boxes.py's test_s7_is_a_boxed_preset_again).
RETIRED = ("S8", "S9")


@pytest.fixture
def dup_preset(monkeypatch):
    """A synthetic preset that REPEATS a role — no crew preset does since S8/S9 were retired (the
    research presets repeat ``RS``, but get one box per role kind), and the payload's per-pane slot rules
    (``CO-1`` is a slot, not a *flavour*) still need proving."""
    code = "SDUP"
    monkeypatch.setitem(presets_mod.PRESETS, code,
                        presets_mod.Preset(code, "dup", "A", ("SU", "CO", "CO", "TE"), 3, "hub"))
    return code


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A client whose box writes land in a throwaway tree (the shipped boxes stay untouched)."""
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(tmp_path / "boxes"))
    pb._warned.clear()
    import app as appmod
    return TestClient(appmod.app)


def _presets_of(payload) -> dict:
    return {p["code"]: p for p in payload["presets"]}


def _box(payload, preset: str, slot: str) -> dict:
    for b in _presets_of(payload)[preset]["boxes"]:
        if b["slot"] == slot:
            return b
    raise AssertionError(f"{preset}/{slot} missing from the API payload")


# ------------------------------------------------------------------------------ GET: the catalog
def test_get_lists_every_boxed_preset_with_its_slots_in_order(client):
    d = client.get("/api/crew/prompt_boxes").json()
    assert d["ok"] is True
    got = _presets_of(d)
    assert sorted(got) == sorted(EXPECTED_TREE)          # every crew and research preset
    assert not [c for c in got if c in RETIRED]          # …and nothing retired
    for code, slots in EXPECTED_TREE.items():
        assert [b["slot"] for b in got[code]["boxes"]] == slots
        assert got[code]["label"] == presets_mod.PRESETS[code].label
        assert got[code]["engine"] == presets_mod.PRESETS[code].engine
    assert d["max_chars"] == pb.MAX_BOX_CHARS


def test_get_carries_the_builtin_default_for_every_box(client):
    """The default is what an EMPTY box renders — the UI shows it as placeholder text."""
    d = client.get("/api/crew/prompt_boxes").json()
    for preset, slots in EXPECTED_TREE.items():
        for slot in slots:
            b = _box(d, preset, slot)
            expected = (RESEARCH_DEFAULTS[b["role"]] if presets_mod.PRESETS[preset].engine == "R"
                        else ROLE_DUTIES[b["role"]])
            assert b["default"] == expected, f"{preset}/{slot}"
            assert b["default"].strip()
            assert b["title"]                                   # e.g. "Coder"


def test_get_reads_the_saved_body_not_the_default(client, tmp_path):
    (tmp_path / "boxes" / "S1").mkdir(parents=True)
    (tmp_path / "boxes" / "S1" / "CO.txt").write_text("SAVED CODER BODY\n", encoding="utf-8")
    d = client.get("/api/crew/prompt_boxes").json()
    co = _box(d, "S1", "CO")
    assert co["body"] == "SAVED CODER BODY"
    assert co["default"] == ROLE_DUTIES["CO"]        # the default is still reported alongside
    assert _box(d, "S1", "AU")["body"] == ""         # an unset box reads back empty, not defaulted


def test_the_two_RS_boxes_say_when_each_is_served(client):
    """S2's researcher has TWO boxes; the panel must label WHEN each one is used."""
    d = client.get("/api/crew/prompt_boxes").json()
    repo, fresh = _box(d, "S2", "RS-repo"), _box(d, "S2", "RS-fresh")
    assert repo["role"] == fresh["role"] == "RS"
    assert (repo["flavour"], fresh["flavour"]) == ("repo", "fresh")
    assert "HAS a repo" in repo["served_when"] and "repo" in repo["served_when"]
    assert "NO repo" in fresh["served_when"] and "fresh" in fresh["served_when"]


def test_a_duplicate_pane_slot_is_not_a_flavour(client, dup_preset):
    """``CO-1`` splits on the same dash ``RS-repo`` does — but it is a PANE, not a flavour."""
    d = client.get("/api/crew/prompt_boxes").json()
    assert _box(d, dup_preset, "CO-1")["flavour"] == ""
    assert _box(d, dup_preset, "CO-1")["role"] == "CO"
    assert _box(d, dup_preset, "CO-1")["served_when"] == ""


# ------------------------------------------------------------------------------- POST: save one
def test_post_saves_one_body_and_a_fresh_get_agrees(client, tmp_path):
    r = client.post("/api/crew/prompt_boxes",
                    json={"preset": "S5", "role": "PL", "body": "PLAN LIKE THIS"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["body"] == "PLAN LIKE THIS"
    assert d["default"] == ROLE_DUTIES["PL"]
    # it really persisted, into the tmp tree only
    assert (tmp_path / "boxes" / "S5" / "PL.txt").read_text(encoding="utf-8") == "PLAN LIKE THIS\n"
    got = client.get("/api/crew/prompt_boxes").json()
    assert _box(got, "S5", "PL")["body"] == "PLAN LIKE THIS"
    # ...and only that box moved
    assert _box(got, "S5", "CO")["body"] == ""
    assert _box(got, "S1", "CO")["body"] == ""


@pytest.mark.parametrize("slot", ["RS-repo", "RS-fresh", "CO"])
def test_post_saves_each_flavour_of_a_researcher_preset(client, slot):
    body = f"body for {slot}"
    assert client.post("/api/crew/prompt_boxes",
                       json={"preset": "S2", "role": slot, "body": body}).status_code == 200
    got = client.get("/api/crew/prompt_boxes").json()
    assert _box(got, "S2", slot)["body"] == body
    # the OTHER researcher box is untouched — two boxes, two files
    other = "RS-fresh" if slot == "RS-repo" else "RS-repo"
    if slot != "CO":
        assert _box(got, "S2", other)["body"] == ""


def test_post_blank_body_clears_the_box_back_to_the_builtin_default(client, tmp_path):
    client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "AU", "body": "temporary"})
    d = client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "AU", "body": ""}).json()
    assert d["ok"] is True and d["body"] == ""
    assert d["default"] == ROLE_DUTIES["AU"]           # what a crew would now be served
    assert not (tmp_path / "boxes" / "S1" / "AU.txt").exists()   # cleared = the file is gone
    assert _box(client.get("/api/crew/prompt_boxes").json(), "S1", "AU")["body"] == ""


def test_post_accepts_the_engines_hash_form_of_a_duplicate_slot(client, dup_preset):
    """The engine spells a duplicated coder CO#1/CO#2; the tree spells it CO-1/CO-2 — both save."""
    assert client.post("/api/crew/prompt_boxes",
                       json={"preset": dup_preset, "role": "CO#2", "body": "second coder"}).status_code == 200
    assert _box(client.get("/api/crew/prompt_boxes").json(),
                dup_preset, "CO-2")["body"] == "second coder"


@pytest.mark.parametrize("code", RETIRED)
def test_post_rejects_a_retired_preset(client, code, tmp_path):
    """A retired code saves NOTHING — the 400 is what keeps its box dir from being re-created."""
    for slot in ("SU", "CO-1", "AU-3"):
        r = client.post("/api/crew/prompt_boxes", json={"preset": code, "role": slot, "body": "x"})
        assert r.status_code == 400 and "no such preset/role" in r.json()["error"]
    assert not (tmp_path / "boxes" / code).exists()


# -------------------------------------------------------------------------- POST: what it refuses
def test_post_rejects_unknown_preset_or_slot(client):
    assert client.post("/api/crew/prompt_boxes",
                       json={"preset": "S99", "role": "CO", "body": "x"}).status_code == 400
    # SU is not a role of S1 — the slot is validated against presets.py, not the filesystem
    r = client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "SU", "body": "x"})
    assert r.status_code == 400 and "no such preset/role" in r.json()["error"]
    # ...and a research preset has only its RS/SY boxes
    assert client.post("/api/crew/prompt_boxes",
                       json={"preset": "R8", "role": "CO", "body": "x"}).status_code == 400


def test_the_research_boxes_say_who_is_served_and_save_like_any_other(client, tmp_path):
    """R9: RS goes to every researcher, SY to the synthesizer. R8: one box per agent, the last
    (②) also writes the synthesis. A save writes the canonical file and answers with the default."""
    d = client.get("/api/crew/prompt_boxes").json()
    rs, sy = _box(d, "R9", "RS"), _box(d, "R9", "SY")
    assert "every researcher" in rs["served_when"]
    assert sy["served_when"] == "served to the synthesizer"
    assert (rs["default"], sy["default"]) == (RESEARCH_DEFAULTS["RS"], RESEARCH_DEFAULTS["SY"])
    assert rs["seeded_default"].startswith("You are the ")
    assert sy["seeded_default"].startswith("You are the ")
    one, two = _box(d, "R8", "RS-1"), _box(d, "R8", "RS-2")
    assert one["title"] == "Agent ① — Researcher"
    assert two["title"] == "Agent ② — Researcher + synthesis"
    assert "synthesis" not in one["served_when"] and "synthesis" in two["served_when"]
    assert one["default"] == two["default"] == RESEARCH_DEFAULTS["RS"]
    assert "PHASE 2 — SYNTHESIS" in two["seeded_default"]
    assert "PHASE 2 — SYNTHESIS" not in one["seeded_default"]
    r = client.post("/api/crew/prompt_boxes",
                    json={"preset": "R9", "role": "SY", "body": "MERGE CAREFULLY"})
    assert r.status_code == 200 and r.json()["default"] == RESEARCH_DEFAULTS["SY"]
    assert (tmp_path / "boxes" / "R9" / "SY.txt").read_text(encoding="utf-8") == "MERGE CAREFULLY\n"


def test_post_rejects_oversize_body_and_persists_nothing(client, tmp_path):
    client.post("/api/crew/prompt_boxes", json={"preset": "S3", "role": "TE", "body": "good body"})
    r = client.post("/api/crew/prompt_boxes",
                    json={"preset": "S3", "role": "TE", "body": "x" * (pb.MAX_BOX_CHARS + 1)})
    assert r.status_code == 400 and "too large" in r.json()["error"]
    # the previous good body survived — a refused write is not a truncating write
    assert (tmp_path / "boxes" / "S3" / "TE.txt").read_text(encoding="utf-8") == "good body\n"
    assert _box(client.get("/api/crew/prompt_boxes").json(), "S3", "TE")["body"] == "good body"


def test_post_rejects_malformed_bodies(client):
    assert client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "CO"}).status_code == 400
    assert client.post("/api/crew/prompt_boxes", json={"preset": "S1", "body": "x"}).status_code == 400
    assert client.post("/api/crew/prompt_boxes",
                       json={"preset": "S1", "role": "CO", "body": 5}).status_code == 400
    assert client.post("/api/crew/prompt_boxes", json=[]).status_code == 400
    assert client.post("/api/crew/prompt_boxes", data="not json").status_code == 400


def test_the_boxes_route_is_not_swallowed_by_the_crew_id_route(client):
    """/api/crew/{crew_id} would happily match "prompt_boxes" — order matters, lock it."""
    d = client.get("/api/crew/prompt_boxes").json()
    assert "presets" in d and "state" not in d


# ----------------------------------------------------------------------------- the /crew page UI
def test_page_has_the_master_collapser_collapsed_by_default():
    assert 'id="cpb-master"' in _CREW_HTML and 'id="cpb-toggle"' in _CREW_HTML
    assert 'aria-expanded="false"' in _CREW_HTML          # starts closed
    assert ".cpb-body, .cpb-preset-body { display: none; }" in _APP_CSS     # collapsed = no space
    assert ".cpb-master.open > .cpb-body" in _APP_CSS
    # the page loads the shared editor (before crew.js, which mounts it into the master)
    assert "/static/crew_prompt_boxes.js" in _CREW_HTML
    # the JS only opens it when an EARLIER explicit open was remembered
    assert 'localStorage.getItem(LS_MASTER) === "1"' in _CREW_JS
    assert "setMasterOpen(startOpen)" in _CREW_JS


def test_panel_is_labelled_crew_engine_prompt_boxes_and_disowns_the_trains():
    """It must be impossible to mistake these for the Crew Train's boxes."""
    assert "CREW engine prompt boxes" in _CREW_HTML
    assert "Crew Train" in _CREW_HTML          # named only to point AWAY (its boxes live elsewhere)
    assert "crew/prompt_boxes/&lt;preset&gt;/&lt;slot&gt;.txt" in _CREW_HTML
    # the page never reads or writes the TRAIN's store — it only ever talks to the crew endpoint
    assert 'fetch("/api/train/prompts"' not in _CREW_JS
    assert 'fetch("/api/train/prompts"' not in _CPB_JS
    assert 'var API = "/api/crew/prompt_boxes"' in _CPB_JS


def test_the_panels_no_longer_claim_the_boxes_reach_no_crew():
    """The boxes ARE served: crew/roles.py wires S1–S5, and roles.operator_body reads them.

    Both surfaces used to carry a note calling the whole feature a placeholder whose boxes reach
    no crew — true on card 2, false since the first wiring card, and flatly contradicted by the
    editor sitting under it (a save to S1/CO changes what an S1 coder is briefed with). It is gone, and
    what replaces it cannot go stale: the panel badges each preset from the API's `wired` flag,
    which is `roles.WIRED_BOX_PRESETS` itself.
    """
    for html in (_CREW_HTML,):     # /settings no longer carries the boxes (2026-10-01)
        assert "PLACEHOLDER" not in html
        assert "do not read these boxes" not in html
        assert "wiring cards land" not in html
        assert "served to that preset&#39;s crews" in html or "served to that preset's crews" in html


def test_get_says_which_presets_the_engines_actually_serve(client):
    """`wired` is not a copy of the wiring — it IS the wiring (so the badge cannot drift)."""
    from crew.roles import WIRED_BOX_PRESETS
    d = client.get("/api/crew/prompt_boxes").json()
    assert {p["code"]: p["wired"] for p in d["presets"]} == {
        code: code in WIRED_BOX_PRESETS for code in EXPECTED_TREE}
    assert [p["code"] for p in d["presets"] if p["wired"]] == list(WIRED_BOX_PRESETS)


def test_js_badges_only_the_presets_that_are_not_served_yet():
    assert "p.wired === false" in _CPB_JS
    assert ">not served yet</span>" in _CPB_JS
    assert ".cpb-unwired" in _APP_CSS


def test_js_renders_nested_collapsers_and_only_saves_on_the_save_button():
    """The editor's behaviour — now in the shared module BOTH surfaces mount.

    Card "explicit Save + clear + Load defaults" REPLACED the auto-save this test used to pin: a
    `change` listener that POSTed a body the operator never confirmed is exactly how a stray
    keystroke wiped the S1 CO box. The store is now written from ONE place — the Save button.
    (The behaviour itself is EXERCISED in test_crew_prompt_boxes_ui.py, in a real browser.)
    """
    # master (crew.js) > per-preset collapser > one textarea per box (no tabs)
    assert "cpb-preset-toggle" in _CPB_JS and "cpb-boxes" in _CPB_JS
    assert 'setOpen(!!reopen[p.code])' in _CPB_JS          # each preset default COLLAPSED
    # the preset header carries id + name + its role codes
    assert "cpb-preset-code" in _CPB_JS and "cpb-preset-roles" in _CPB_JS
    # boxes: load from the API (never a cached box) …
    assert 'fetch(API, { cache: "no-store" })' in _CPB_JS
    # … and NOTHING saves on an edit: the textarea listener only re-reads the dirty state
    assert 'ta.addEventListener("change"' not in _CPB_JS
    assert 'ta.addEventListener("input", function () { refreshRow(row); });' in _CPB_JS
    # the ONE write path: the per-preset Save button, posting the slots that changed
    assert 'row.saveBtn.addEventListener("click", function () { save(row); });' in _CPB_JS
    assert "var changed = row.boxes.filter(boxDirty);" in _CPB_JS
    assert 'body: JSON.stringify({ preset: row.code, role: box.slot, body: sent })' in _CPB_JS
    # the trio, by their real names — and NO button claims to "reset to default" any more (the
    # old label was a lie: it cleared the box, it never restored anything)
    assert "cpb-clear" in _CPB_JS and "cpb-save" in _CPB_JS and "cpb-load-defaults" in _CPB_JS
    assert "cpb-reset" not in _CPB_JS
    assert ">reset to default<" not in _CPB_JS
    assert ">clear</button>" in _CPB_JS
    # the built-in default is the PLACEHOLDER, and Saved/failed status like the train page
    assert 'ta.placeholder = b.default ? "built-in default: " + b.default' in _CPB_JS
    assert '"Saved "' in _CPB_JS and "cpb-status" in _CPB_JS
    # /crew still mounts it lazily: a shut master fetches nothing, re-opening it REFETCHES
    assert "editor.load()" in _CREW_JS and "editor.reload()" in _CREW_JS


def test_js_offers_load_defaults_only_where_the_mirror_seeded_something():
    """[Load defaults] fills from the seeded body the API carries — and never posts by itself."""
    assert 'var seeded = boxes.some(function (b) { return norm(b.seeded_default); });' in _CPB_JS
    assert '(seeded ? "" : " hidden")' in _CPB_JS          # unseeded preset: no button at all
    assert "box.seeded = b.seeded_default" in _CPB_JS or 'seeded: b.seeded_default || ""' in _CPB_JS
    # filling is client-side only: loadDefaults() touches textareas + status, never fetch()
    fill = _CPB_JS[_CPB_JS.index("function loadDefaults(row)"):]
    fill = fill[:fill.index("function renderBox")]
    assert "fetch(" not in fill
    assert "Loaded defaults — click Save prompts to keep it" in _CPB_JS
    # clear: the textarea only, with the train's exact wording
    assert "Cleared — an empty box falls back to the built-in default; click Save prompts to keep it" in _CPB_JS


def _crew_box_hint(html: str) -> str:
    """The crew-boxes hint paragraph of a surface — the copy that describes THESE boxes.

    Sliced out deliberately: /settings also carries an unrelated 'auto-saves on change' note about
    a different section's inputs, and this test is about what the CREW BOX copy promises.
    """
    start = html.index("crew/prompt_boxes/&lt;preset&gt;/&lt;slot&gt;.txt")
    return html[html.rindex("<p", 0, start):html.index("</p>", start)]


def test_both_surfaces_stop_claiming_the_boxes_auto_save():
    """A1's copy half: neither page may still tell the operator that editing a box saves it."""
    for html in (_CREW_HTML,):     # /settings no longer carries the boxes (2026-10-01)
        hint = _crew_box_hint(html)
        assert "saves on change" not in hint             # the auto-save promise is GONE …
        assert "reset to default" not in hint            # … and so is the mislabelled button
        assert "Save prompts" in hint and "Load defaults" in hint    # the trio is described
        assert "clear" in hint
        assert "crew/prompt_boxes_defaults/" in hint     # …and where the backup lives


# ============================== the SEEDED DEFAULTS mirror in the payload =====================
# [Load defaults] needs a source, and the API is it: every box now carries `seeded_default`, the
# read-only operator-seeded body from crew/prompt_boxes_defaults/. Two things are pinned here.
# (1) The payload stays BACKWARD COMPATIBLE — the key is purely additive, so a client that never
# heard of it reads exactly what it read before. (2) The mirror is a BACKUP: the save route must
# never write it, or the one copy of the text an accidental edit destroyed would be destroyed too.
@pytest.fixture
def seeded_client(tmp_path, monkeypatch):
    """A client with BOTH trees thrown away: a tmp live tree + a tmp seeded mirror we control."""
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(tmp_path / "boxes"))
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DEFAULTS_DIR", str(tmp_path / "seeds"))
    pb._warned.clear()
    import app as appmod
    return TestClient(appmod.app)


def _seed(tmp_path: Path, preset: str, slot: str, body: str) -> Path:
    p = tmp_path / "seeds" / preset / f"{slot}.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def _tree_hashes(root: Path) -> dict:
    import hashlib
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_get_carries_the_seeded_default_for_every_box(seeded_client, tmp_path):
    _seed(tmp_path, "S1", "CO", "SEEDED CO BACKUP\n")
    d = seeded_client.get("/api/crew/prompt_boxes").json()
    co = _box(d, "S1", "CO")
    assert co["seeded_default"] == "SEEDED CO BACKUP"
    # an unseeded box says so with "" — that is what hides [Load defaults] for its preset
    assert _box(d, "S1", "AU")["seeded_default"] == ""
    assert all("seeded_default" in b for p in d["presets"] for b in p["boxes"])


def test_seeded_default_is_a_THIRD_source_distinct_from_body_and_default(seeded_client, tmp_path):
    """body = what a crew is served · default = the built-in · seeded_default = the backup."""
    _seed(tmp_path, "S1", "CO", "THE BACKUP")
    seeded_client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "CO", "body": "THE LIVE ONE"})
    co = _box(seeded_client.get("/api/crew/prompt_boxes").json(), "S1", "CO")
    assert co["body"] == "THE LIVE ONE"                  # the live tree — what the engine reads
    assert co["seeded_default"] == "THE BACKUP"          # the mirror — what Load defaults offers
    assert co["default"] == ROLE_DUTIES["CO"]            # the built-in — what an empty box gets
    assert len({co["body"], co["seeded_default"], co["default"]}) == 3


def test_get_payload_stays_backward_compatible(seeded_client, tmp_path):
    """The new keys are ADDITIVE: every key an older client read is still there, unchanged."""
    _seed(tmp_path, "S1", "CO", "backup")
    d = seeded_client.get("/api/crew/prompt_boxes").json()
    assert set(d) == {"ok", "presets", "max_chars"}
    for p in d["presets"]:
        # the old five + `wired` (which preset the engines actually serve — the badge's source)
        assert set(p) == {"code", "label", "engine", "order", "boxes", "wired"}
        for b in p["boxes"]:
            # the old seven + `seeded_default` (the operator's backup — Load defaults' source)
            assert set(b) == {"slot", "role", "flavour", "title", "served_when", "body",
                              "default", "seeded_default"}


def test_get_survives_a_missing_mirror(seeded_client):
    """A fresh checkout has no mirror at all (it is hand-seeded, untracked) — GET still serves."""
    assert not (Path(pb.defaults_dir())).exists()
    d = seeded_client.get("/api/crew/prompt_boxes").json()
    assert d["ok"] is True
    assert all(b["seeded_default"] == "" for p in d["presets"] for b in p["boxes"])


def test_post_never_writes_the_defaults_mirror(seeded_client, tmp_path):
    """THE BACKUP INVARIANT: every kind of save leaves the mirror byte-for-byte identical."""
    _seed(tmp_path, "S1", "CO", "THE BACKUP")
    _seed(tmp_path, "S2", "RS-repo", "RS BACKUP")
    seeds = tmp_path / "seeds"
    before = _tree_hashes(seeds)
    assert before                                        # the mirror really is there to be harmed

    for payload in ({"preset": "S1", "role": "CO", "body": "an edit"},          # overwrite
                    {"preset": "S1", "role": "CO", "body": ""},                 # clear
                    {"preset": "S2", "role": "RS-repo", "body": "x" * 100}):    # another slot
        assert seeded_client.post("/api/crew/prompt_boxes", json=payload).json()["ok"] is True
    # …and the rejected ones, which must not create so much as a directory in there
    for bad in ({"preset": "S99", "role": "CO", "body": "no"},
                {"preset": "S1", "role": "NOPE", "body": "no"},
                {"preset": "S1", "role": "CO", "body": "x" * (pb.MAX_BOX_CHARS + 1)},
                {"preset": "S8", "role": "SU", "body": "a burned preset"}):
        assert seeded_client.post("/api/crew/prompt_boxes", json=bad).status_code == 400

    assert _tree_hashes(seeds) == before                 # not one byte of the backup moved
    assert not (seeds / "S8").exists()                   # and no new seed dir appeared
    assert pb.read("S2", "RS-repo") == "x" * 100         # the LIVE tree took every save


def test_the_shipped_mirror_if_seeded_matches_the_live_tree_and_is_never_written(seeded_client):
    """The REAL mirror (an operator artifact — skipped when absent) is a copy of the live boxes."""
    crew_pkg = Path(pb.__file__).resolve().parent
    real, live = crew_pkg / "prompt_boxes_defaults", crew_pkg / "prompt_boxes"
    if not real.is_dir():
        pytest.skip("no operator-seeded mirror in this checkout (it is untracked by design)")
    before = _tree_hashes(real)
    assert before, (f"mirror dir exists but holds no files ({real}) — the equality below "
                    f"would compare an empty mapping with itself and prove nothing")
    # a save through the API (its live tree is a tmp dir) cannot touch the real mirror
    seeded_client.post("/api/crew/prompt_boxes", json={"preset": "S1", "role": "CO", "body": "x"})
    assert _tree_hashes(real) == before
    for name in before:
        assert (live / name).is_file(), f"the mirror seeds a box the live tree lacks: {name}"
