"""train_store — the Crew Train board write surface (phase T1.5).

Covers the round-trip the /train page relies on (create → update → move/drag →
delete), the ⚙ LOADOUT block (per-role agent/model/effort), the SEAL flag + its
drag gate (only a sealed loadout rides onto the rails; a pull-back unseals), the
legacy-card migration, the slug jail that keeps a card write from escaping
``train/cards/``, and the read-only invariant: the store lives OUTSIDE the scanned
service core, and app.py's own AST self-check stays green with the new routes
added. Every write is against a tmp ``OBSERVATORY_TRAIN_DIR`` — no real board file
is touched.
"""
from __future__ import annotations

import importlib
import json

import pytest

import train_store as ts


# A real-shaped agent_config (models + efforts + role_defaults) — the T1.5 schema.
_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["fable", "opus", "sonnet", "haiku"],
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "codex": {"setup_template": ["/model {model}", "/effort {effort}"],
                  "models": ["gpt-5.5"],
                  "efforts": ["minimal", "low", "medium", "high", "xhigh"]},
        "opencode": {"setup_template": ["/model {model}"], "models": ["big-pickle"], "efforts": []},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Point the store at a throwaway train dir + seed the T1.5 agent config."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    # Reload so any module-level caches (none today) re-read the env; harmless + future-proof.
    importlib.reload(ts)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    yield ts


# --------------------------------------------------------------------- round-trip
def test_create_defaults_and_shape(store):
    c = store.create_card(title="Add user auth")
    assert c["slug"] == "add-user-auth"
    assert c["status"] == "designing"
    assert c["sealed"] is False
    # loadout carries the role defaults (SU opus·high / CO sonnet / AU codex default)
    assert c["loadout"]["SU"] == {"agent": "claude", "model": "opus", "effort": "high"}
    assert c["loadout"]["CO"] == {"agent": "claude", "model": "sonnet", "effort": "auto"}
    assert c["loadout"]["AU"] == {"agent": "codex", "model": "auto", "effort": "auto"}
    # derived agent-only view (compSummary / back-compat)
    assert c["roles"] == {"SU": "claude", "CO": "claude", "AU": "codex"}
    # 🎫 track + 📁 repo path default to independent / unset (T1.7)
    assert c["track"] is None
    assert c["repo_path"] == ""
    assert c["order"] == 0.0
    assert c["created_at"] and c["updated_at"]
    for k in ("crew_id", "verdict", "merge_hash"):
        assert c[k] == ""
    # persisted + listable
    assert store.read_card("add-user-auth")["title"] == "Add user auth"
    assert [x["slug"] for x in store.list_cards()] == ["add-user-auth"]


def test_slug_dedup_and_ordering(store):
    a = store.create_card(title="Same Title")
    b = store.create_card(title="Same Title")
    assert a["slug"] == "same-title"
    assert b["slug"] == "same-title-2"
    assert a["order"] == 0.0 and b["order"] == 1.0


def test_update_title_spec(store):
    store.create_card(title="Spec one")
    up = store.update_card("spec-one", title="Spec ONE", spec="do the thing\n")
    assert up["title"] == "Spec ONE"
    assert up["spec"] == "do the thing\n"
    with pytest.raises(store.InvalidField):
        store.update_card("spec-one", bogus=1)


# --------------------------------------------------------- spec_file (T6 todo/→archive/)
def test_create_with_spec_file(store):
    c = store.create_card(title="Filed", spec_file="docs/todo/PLAN_x.md")
    assert c["spec_file"] == "docs/todo/PLAN_x.md"
    # a card without spec_file (the default path) is unaffected — stays ""
    assert store.create_card(title="Unfiled")["spec_file"] == ""


def test_update_spec_file_does_not_unseal(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "proj").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Sealed doc")
    store.move_card("sealed-doc", status="loadout")
    store.update_card("sealed-doc", repo_path=str(home / "proj"))
    store.update_card("sealed-doc", sealed=True)
    up = store.update_card("sealed-doc", spec_file="docs/todo/x.md")
    assert up["spec_file"] == "docs/todo/x.md"
    assert up["sealed"] is True                # not a fitting field — no pull-back


def test_legacy_card_without_spec_file_normalizes_to_empty(store):
    store._cards_dir().mkdir(parents=True, exist_ok=True)
    (store._cards_dir() / "legacy.json").write_text(
        json.dumps({"slug": "legacy", "title": "Legacy"}), encoding="utf-8")
    assert store.read_card("legacy")["spec_file"] == ""


# rework #1 (auditor NEEDS_FIX): an absolute --spec-file INSIDE the card's repo must be
# stored repo-relative — else a later SHIP's todo/->archive/ check (which expects a
# repo-relative path) falsely no-ops as "not under a todo/ dir".
def test_update_repo_path_relativizes_a_previously_stored_absolute_spec_file(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "proj").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    abs_doc = home / "proj" / "docs" / "todo" / "PLAN.md"
    # `trainctl add --repo X --spec-file <abs path under X>` stores spec_file via
    # create_card FIRST (no repo_path known yet), repo_path via a follow-up update — so the
    # fix must re-normalize spec_file when repo_path lands, not just when spec_file does.
    store.create_card(title="Abs Spec", spec_file=str(abs_doc))
    assert store.read_card("abs-spec")["spec_file"] == str(abs_doc)   # not yet relativizable
    up = store.update_card("abs-spec", repo_path=str(home / "proj"))
    assert up["spec_file"] == "docs/todo/PLAN.md"


def test_update_spec_file_absolute_relativized_against_existing_repo_path(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "proj2").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    abs_doc = home / "proj2" / "docs" / "todo" / "OTHER.md"
    store.create_card(title="Repo First")
    store.move_card("repo-first", status="loadout")
    store.update_card("repo-first", repo_path=str(home / "proj2"))
    up = store.update_card("repo-first", spec_file=str(abs_doc))
    assert up["spec_file"] == "docs/todo/OTHER.md"


def test_spec_file_outside_repo_path_left_unchanged(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "proj3").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    outside = tmp_path / "elsewhere.md"
    store.create_card(title="Elsewhere")
    store.move_card("elsewhere", status="loadout")
    up = store.update_card(
        "elsewhere", repo_path=str(home / "proj3"), spec_file=str(outside))
    assert up["spec_file"] == str(outside)          # can't relativize outside the repo — as-is


def test_relative_spec_file_passes_through_unchanged(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "proj4").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Already Relative")
    store.move_card("already-relative", status="loadout")
    up = store.update_card("already-relative", repo_path=str(home / "proj4"),
                            spec_file="docs/todo/x.md")
    assert up["spec_file"] == "docs/todo/x.md"


# ------------------------------------------------------------------- loadout block
def test_update_loadout_valid_and_clamped(store):
    store.create_card(title="Fit me")
    up = store.update_card("fit-me", loadout={
        "SU": {"agent": "claude", "model": "sonnet", "effort": "max"},
        "CO": {"agent": "opencode", "model": "big-pickle"},   # opencode has no efforts -> auto
        "AU": {"agent": "codex", "model": "opus", "effort": "high"},  # opus invalid for codex -> auto
    })
    assert up["loadout"]["SU"] == {"agent": "claude", "model": "sonnet", "effort": "max"}
    assert up["loadout"]["CO"] == {"agent": "opencode", "model": "big-pickle", "effort": "auto"}
    # codex has no 'opus' model -> clamped to auto (stale-tolerant); 'high' is a real codex effort
    assert up["loadout"]["AU"] == {"agent": "codex", "model": "auto", "effort": "high"}
    # derived roles view follows the loadout agents
    assert up["roles"] == {"SU": "claude", "CO": "opencode", "AU": "codex"}


def test_update_loadout_rejects_unknown_agent(store):
    store.create_card(title="Bad agent")
    with pytest.raises(store.InvalidField):
        store.update_card("bad-agent", loadout={"SU": {"agent": "gpt5"}})
    with pytest.raises(store.InvalidField):
        store.update_card("bad-agent", loadout={"XX": {"agent": "claude"}})


# ------------------------------------------------------------------- seal + drag gate
def test_seal_gate_and_pullback(store, tmp_path, monkeypatch):
    # T1.7: sealing now also requires a real 📁 repo_path — set one to an existing dir.
    home = tmp_path / "home"; home.mkdir(); (home / "ride").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Ride")
    store.move_card("ride", status="loadout")
    store.update_card("ride", repo_path="~/ride")
    # unsealed loadout may NOT enter the rails
    with pytest.raises(store.InvalidField):
        store.move_card("ride", status="on_rails")
    # seal it, then it rides
    sealed = store.update_card("ride", sealed=True)
    assert sealed["sealed"] is True
    on = store.move_card("ride", status="on_rails")
    assert on["status"] == "on_rails" and on["sealed"] is True
    # pull it back to LOADOUT -> unsealed again (editable)
    back = store.move_card("ride", status="loadout")
    assert back["status"] == "loadout" and back["sealed"] is False


def test_editing_loadout_unseals(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "reseal").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Reseal")
    store.update_card("reseal", repo_path="~/reseal")   # T1.7 seal prerequisite
    store.update_card("reseal", sealed=True)
    up = store.update_card("reseal", loadout={"SU": {"agent": "claude", "model": "haiku"}})
    assert up["sealed"] is False   # any fitting change invalidates the seal


def _card_on_rails(store, tmp_path, monkeypatch, name="frozen"):
    """A sealed card sitting on 🚉 ON RAILS — the state the freeze protects."""
    home = tmp_path / "home"; home.mkdir(exist_ok=True); (home / name).mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title=name)
    store.move_card(name, status="loadout")
    store.update_card(name, repo_path="~/" + name)
    store.update_card(name, sealed=True)
    store.move_card(name, status="on_rails")
    return name


@pytest.mark.parametrize("field,value", [
    ("track", 3),
    ("loadout", {"SU": {"agent": "claude", "model": "haiku"}}),
    ("repo_path", "~/frozen"),
    ("sealed", False),
])
def test_on_rails_card_cannot_be_unsealed_in_place(store, tmp_path, monkeypatch, field, value):
    """ON RAILS means armed: a fitting edit is REFUSED, never silently unsealed.

    THE BUG (live, 2026-07-20): the seal gate is a MOVE-time check, so editing a card already
    on the rails stripped its seal while it KEPT its rails position. The picker then skipped it
    every tick ("not sealed") with the reason only in the engine log — the board showed a
    perfectly ready-looking card and auto-feed looked broken."""
    slug = _card_on_rails(store, tmp_path, monkeypatch)
    with pytest.raises(store.InvalidField):
        store.update_card(slug, **{field: value})
    card = store.read_card(slug)
    assert card["status"] == "on_rails" and card["sealed"] is True   # untouched, still armed


def test_on_rails_freeze_allows_non_fitting_edits(store, tmp_path, monkeypatch):
    """The freeze is scoped to the FITTING — the engine's own writes must still land."""
    slug = _card_on_rails(store, tmp_path, monkeypatch)
    up = store.update_card(slug, verdict="all good", crew_id="2026-07-20_0009", title="renamed")
    assert up["sealed"] is True and up["verdict"] == "all good"
    assert up["crew_id"] == "2026-07-20_0009" and up["title"] == "renamed"


def test_pull_back_is_the_way_to_edit_a_queued_card(store, tmp_path, monkeypatch):
    """The freeze must not be a dead end: moving back to ⚙ LOADOUT unseals and re-opens it."""
    slug = _card_on_rails(store, tmp_path, monkeypatch)
    back = store.move_card(slug, status="loadout")
    assert back["status"] == "loadout" and back["sealed"] is False
    assert store.update_card(slug, track=3)["track"] == 3          # editable again


def test_in_progress_card_fitting_is_frozen_too(store, tmp_path, monkeypatch):
    """The engine reads the fitting LIVE mid-run — ⏹ STOP is the way in."""
    slug = _card_on_rails(store, tmp_path, monkeypatch)
    store.move_card(slug, status="in_progress", by="engine")
    with pytest.raises(store.InvalidField):
        store.update_card(slug, loadout={"SU": {"agent": "codex"}})
    assert store.update_card(slug, verdict="engine says hi")["verdict"] == "engine says hi"


def test_move_drag_reindexes_columns(store):
    a = store.create_card(title="A")   # order 0 designing
    b = store.create_card(title="B")   # order 1 designing
    c = store.create_card(title="C")   # order 2 designing

    # Drag C to the TOP of LOADOUT (no seal gate on the fitting yard).
    store.move_card("c", status="loadout", order=0)
    assert store.read_card("c")["status"] == "loadout"
    # designing column densely renumbered after C left (A=0, B=1)
    des = [x for x in store.list_cards() if x["status"] == "designing"]
    assert [(x["slug"], x["order"]) for x in des] == [("a", 0.0), ("b", 1.0)]

    # Drag A into LOADOUT at index 0 -> pushes C to 1.
    store.move_card("a", status="loadout", order=0)
    lo = [x for x in store.list_cards() if x["status"] == "loadout"]
    assert [(x["slug"], x["order"]) for x in lo] == [("a", 0.0), ("c", 1.0)]

    # order=None appends to the end of the destination column.
    store.move_card("b", status="loadout")
    lo = [x["slug"] for x in store.list_cards() if x["status"] == "loadout"]
    assert lo == ["a", "c", "b"]


@pytest.mark.parametrize("order", [float("inf"), float("-inf"), 1e999, "nan", "x"])
def test_move_rejects_a_non_integer_order(store, order):
    """TRAINUI-10: Infinity / 1e999 raised OverflowError past the except -> HTTP 500."""
    store.create_card(title="Y")
    with pytest.raises(store.InvalidField):
        store.move_card("y", status="loadout", order=order)


def test_move_rejects_bad_status(store):
    store.create_card(title="X")
    with pytest.raises(store.InvalidField):
        store.move_card("x", status="parking-lot")


def test_delete(store):
    store.create_card(title="Gone soon")
    assert store.delete_card("gone-soon") is True
    assert store.read_card("gone-soon") is None
    assert store.delete_card("gone-soon") is False


# ---------------------------------------------------------------------- migration
def test_legacy_card_migrates_to_loadout(store):
    """A pre-⚙-LOADOUT card (agent-only ``roles``, no loadout/sealed) reads back with
    a full loadout seeded from those agents + the role defaults, unsealed."""
    legacy = {
        "slug": "old-card", "title": "Old card", "spec": "", "status": "on_rails",
        "roles": {"SU": "codex", "CO": "opencode", "AU": "codex"},
        "order": 0, "created_at": "2026-07-04T00:00:00+03:00",
    }
    (store._cards_dir()).mkdir(parents=True, exist_ok=True)
    (store._card_file("old-card")).write_text(json.dumps(legacy), encoding="utf-8")
    c = store.read_card("old-card")
    assert c["sealed"] is False
    assert c["loadout"]["SU"]["agent"] == "codex"
    assert c["loadout"]["CO"]["agent"] == "opencode"
    # model/effort come from the role defaults, clamped to the seeded agent's real
    # options (a default that the migrated agent doesn't offer falls to auto).
    assert c["loadout"]["SU"]["model"] == "auto"    # SU default opus invalid for codex -> auto
    assert c["loadout"]["CO"]["model"] == "auto"    # CO default sonnet invalid for opencode -> auto
    assert c["roles"] == {"SU": "codex", "CO": "opencode", "AU": "codex"}


# ----------------------------------------------------------------- 🎫 track id (T1.7)
def test_track_roundtrip_set_and_clear(store):
    store.create_card(title="Lane me")
    assert store.read_card("lane-me")["track"] is None       # default = independent
    up = store.update_card("lane-me", track=3)
    assert up["track"] == 3
    assert store.read_card("lane-me")["track"] == 3          # persisted
    assert store.update_card("lane-me", track=8)["track"] == 8   # 1..8 (bumped from 5)
    cleared = store.update_card("lane-me", track=None)       # — none — again
    assert cleared["track"] is None


def test_track_rejects_invalid_values(store):
    store.create_card(title="Bad lane")
    # 0/9/-1 out of the 1..8 range · "3"/"red" strings · 1.5/2.0 floats · bool (int subclass!)
    for bad in [0, 9, 100, -1, "3", "red", 1.5, 2.0, True, False, [1], {"n": 1}]:
        with pytest.raises(store.InvalidField):
            store.update_card("bad-lane", track=bad)
    assert store.read_card("bad-lane")["track"] is None      # nothing stuck


def test_track_migration_null_and_garbage_coerced(store):
    """A pre-🎫 card (no ``track``) reads back null; a hand-edited garbage track
    coerces to null so the board always renders."""
    (store._cards_dir()).mkdir(parents=True, exist_ok=True)
    (store._card_file("old-lane")).write_text(json.dumps({
        "slug": "old-lane", "title": "Old", "status": "designing", "order": 0,
        "created_at": "2026-07-04T00:00:00+03:00"}), encoding="utf-8")
    assert store.read_card("old-lane")["track"] is None
    (store._card_file("junk-lane")).write_text(json.dumps({
        "slug": "junk-lane", "title": "Junk", "status": "designing",
        "track": "purple", "order": 0}), encoding="utf-8")
    assert store.read_card("junk-lane")["track"] is None


def test_track_edit_unseals_pull_back(store, tmp_path, monkeypatch):
    """A lane change is a fitting change — it unseals (pull back to change), exactly
    like a loadout edit does."""
    home = tmp_path / "home"; home.mkdir(); (home / "r").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Track seal")
    store.update_card("track-seal", repo_path="~/r")
    store.update_card("track-seal", sealed=True)
    up = store.update_card("track-seal", track=4)
    assert up["track"] == 4
    assert up["sealed"] is False


def test_describe_exposes_track_range(store):
    d = store.describe()
    assert d["track_min"] == 1 and d["track_max"] == 8


# --------------------------------------------------------------- 📁 repo path (T1.7)
def test_repo_path_tilde_normalization(store, tmp_path, monkeypatch):
    """Any given form normalises to the portable ``~/…`` — the operator's home never
    survives into the stored value (absolute-under-home → ~, bare-relative → ~, ~ idem);
    an absolute path OUTSIDE home has nothing to hide, so it passes through."""
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Repo A")
    assert store.update_card("repo-a", repo_path=str(home / "proj" / "x"))["repo_path"] == "~/proj/x"
    assert store.update_card("repo-a", repo_path="work/thing")["repo_path"] == "~/work/thing"
    assert store.update_card("repo-a", repo_path="~/already/here")["repo_path"] == "~/already/here"
    assert store.update_card("repo-a", repo_path="")["repo_path"] == ""          # empty clears
    assert store.update_card("repo-a", repo_path="/srv/data/repo")["repo_path"] == "/srv/data/repo"


def test_repo_path_rejects_unusable_shapes(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Repo B")
    for bad in ["~", "~/", "~user/x", "~/../escape", "../outside", 123]:
        with pytest.raises(store.InvalidField):
            store.update_card("repo-b", repo_path=bad)
    assert store.read_card("repo-b")["repo_path"] == ""


def test_seal_refused_on_empty_and_nonexistent_repo(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Need path")
    store.move_card("need-path", status="loadout")
    with pytest.raises(store.InvalidField):                 # empty path -> refused
        store.update_card("need-path", sealed=True)
    with pytest.raises(store.InvalidField):                 # folder doesn't exist -> refused
        store.update_card("need-path", repo_path="~/does/not/exist", sealed=True)
    c = store.read_card("need-path")
    assert c["sealed"] is False and c["repo_path"] == ""    # nothing partially applied


def test_seal_happy_with_existing_dir_then_rails(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "proj").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Real repo")
    store.move_card("real-repo", status="loadout")
    store.update_card("real-repo", repo_path=str(home / "proj"))
    sealed = store.update_card("real-repo", sealed=True)
    assert sealed["sealed"] is True and sealed["repo_path"] == "~/proj"
    on = store.move_card("real-repo", status="on_rails")     # sealed -> rides
    assert on["status"] == "on_rails" and on["sealed"] is True


def test_editing_repo_path_unseals(store, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir(); (home / "a").mkdir(); (home / "b").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Reseal repo")
    store.update_card("reseal-repo", repo_path="~/a")
    store.update_card("reseal-repo", sealed=True)
    up = store.update_card("reseal-repo", repo_path="~/b")   # WHERE it departs changed
    assert up["sealed"] is False and up["repo_path"] == "~/b"


def test_legacy_sealed_card_keeps_seal_but_blocks_reseal(store, tmp_path, monkeypatch):
    """A card sealed BEFORE repo_path existed keeps its seal on read (no surprise
    unseal); the empty path only blocks a FUTURE re-seal until one is set."""
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (store._cards_dir()).mkdir(parents=True, exist_ok=True)
    (store._card_file("legacy-sealed")).write_text(json.dumps({
        "slug": "legacy-sealed", "title": "Legacy", "status": "on_rails",
        "sealed": True, "roles": {"SU": "claude", "CO": "claude", "AU": "codex"},
        "order": 0, "created_at": "2026-07-04T00:00:00+03:00"}), encoding="utf-8")
    c = store.read_card("legacy-sealed")
    assert c["sealed"] is True                    # kept — not surprise-unsealed
    assert c["repo_path"] == "" and c["track"] is None
    # It is ON RAILS, so the fitting freeze applies to a legacy card exactly as to any other:
    # armed is armed, whatever wrote the file.
    with pytest.raises(store.InvalidField):
        store.update_card("legacy-sealed", track=2)
    # Pull it back the normal way — that unseals it and re-opens the fitting…
    store.move_card("legacy-sealed", status="loadout")
    assert store.read_card("legacy-sealed")["sealed"] is False
    store.update_card("legacy-sealed", track=2)
    with pytest.raises(store.InvalidField):       # …and the empty path still blocks re-seal
        store.update_card("legacy-sealed", sealed=True)


def test_track_and_repo_persist_onto_rails_readonly(store, tmp_path, monkeypatch):
    """What was sealed is what departs: track + repo ride onto the rails unchanged
    (the read-only-past-LOADOUT rendering is the UI's job; the store carries them
    through the move without re-defaulting)."""
    home = tmp_path / "home"; home.mkdir(); (home / "repo").mkdir()
    monkeypatch.setenv("HOME", str(home))
    store.create_card(title="Depart")
    store.move_card("depart", status="loadout")
    store.update_card("depart", track=5, repo_path="~/repo")
    store.update_card("depart", sealed=True)
    on = store.move_card("depart", status="on_rails")
    assert on["track"] == 5 and on["repo_path"] == "~/repo" and on["sealed"] is True


# --------------------------------------------------------------------- slug jail
def test_slug_jail_blocks_traversal(store):
    for bad in ["../etc/passwd", "a/b", "..", "/abs", "Upper", "", "-lead", "sp ace"]:
        assert store.valid_slug(bad) is False
        with pytest.raises(store.InvalidSlug):
            store._card_file(bad)
    for good in ["add-user-auth", "card", "x1", "a-b-c-2"]:
        assert store.valid_slug(good) is True


def test_read_missing_is_none_not_raise(store):
    assert store.read_card("nope") is None
    assert store.read_card("../evil") is None   # unsafe slug -> None, never a read


# --------------------------------------------------------------------- board flag
def test_maiden_departure_flag_roundtrip(store):
    assert store.read_board()["maiden_departure_played"] is False
    store.set_maiden_departure_played(True)
    assert store.read_board()["maiden_departure_played"] is True


# ------------------------------------------------------------------ launch config
def test_agent_config_read_and_describe(store):
    cfg = store.read_agent_config()
    assert cfg["agents"]["claude"]["models"] == ["fable", "opus", "sonnet", "haiku"]
    assert cfg["role_defaults"]["SU"]["model"] == "opus"
    store.create_card(title="Desc me")
    d = store.describe()
    assert d["ok"] is True
    assert [c["slug"] for c in d["cards"]] == ["desc-me"]
    assert d["agents"] == list(store.VALID_AGENTS)
    assert d["default_roles"] == {"SU": "claude", "CO": "claude", "AU": "codex"}
    assert d["auto"] == "auto"
    assert "loadout" in d["statuses"]
    assert d["role_defaults"]["AU"] == {"agent": "codex", "model": "auto", "effort": "auto"}


# -------------------------------------------------- per-model efforts (efforts_by_model)
# The codex catalog now gives each model its OWN reasoning list (ultra exists only on
# sol/terra), carried in an optional ``efforts_by_model`` map beside the flat union.
_CFG_EBM = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["opus", "sonnet"],
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "codex": {"setup_template": ["/model {model}"],
                  "models": ["gpt-5.6-sol", "gpt-5.5"],
                  "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
                  "efforts_by_model": {
                      "gpt-5.6-sol": ["low", "medium", "high", "xhigh", "max", "ultra"],
                      "gpt-5.5": ["low", "medium", "high", "xhigh"],
                  }},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def store_ebm(store, tmp_path):
    """The ``store`` fixture, re-seeded with an efforts_by_model (per-model) codex config."""
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(_CFG_EBM), encoding="utf-8")
    return store


def test_seal_effort_valid_on_picked_model_kept(store_ebm):
    slug = store_ebm.create_card(title="sol ultra")["slug"]
    up = store_ebm.update_card(slug, loadout={
        "AU": {"agent": "codex", "model": "gpt-5.6-sol", "effort": "ultra"}})
    # ultra IS in gpt-5.6-sol's per-model list -> kept as sealed
    assert up["loadout"]["AU"] == {"agent": "codex", "model": "gpt-5.6-sol", "effort": "ultra"}


def test_seal_effort_invalid_for_picked_model_clamped(store_ebm):
    slug = store_ebm.create_card(title="fivefive ultra")["slug"]
    up = store_ebm.update_card(slug, loadout={
        "AU": {"agent": "codex", "model": "gpt-5.5", "effort": "ultra"}})
    # ultra is in the flat UNION but NOT in gpt-5.5's list -> clamped to auto (per-model wins)
    assert up["loadout"]["AU"] == {"agent": "codex", "model": "gpt-5.5", "effort": "auto"}


def test_seal_effort_valid_for_picked_model_survives(store_ebm):
    slug = store_ebm.create_card(title="fivefive xhigh")["slug"]
    up = store_ebm.update_card(slug, loadout={
        "AU": {"agent": "codex", "model": "gpt-5.5", "effort": "xhigh"}})
    assert up["loadout"]["AU"] == {"agent": "codex", "model": "gpt-5.5", "effort": "xhigh"}


def test_seal_codex_auto_model_with_concrete_effort_allowed(store_ebm):
    # model=auto + effort=high is INTENTIONALLY valid (flat-union fallback): 'default model, but
    # high reasoning'. The combined-picker departure path applies it (keep current model + effort);
    # it must NOT be clamped away here — see conveyor_engine.panes.codex_picker_plan.
    slug = store_ebm.create_card(title="auto high")["slug"]
    up = store_ebm.update_card(slug, loadout={
        "AU": {"agent": "codex", "model": "auto", "effort": "high"}})
    assert up["loadout"]["AU"] == {"agent": "codex", "model": "auto", "effort": "high"}


def test_seal_agent_without_map_unchanged(store_ebm):
    # claude has NO efforts_by_model -> its effort is validated against the flat list, as before.
    slug = store_ebm.create_card(title="claude high")["slug"]
    up = store_ebm.update_card(slug, loadout={
        "SU": {"agent": "claude", "model": "opus", "effort": "high"}})
    assert up["loadout"]["SU"] == {"agent": "claude", "model": "opus", "effort": "high"}


def test_role_defaults_validator_rejects_effort_invalid_for_model(store_ebm):
    # An operator SAVE of role_defaults is LOUD: gpt-5.5 + ultra (valid on sol, not 5.5) -> 400.
    with pytest.raises(ts.InvalidField):
        ts.write_role_defaults({
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "gpt-5.5", "effort": "ultra"}})


def test_role_defaults_validator_accepts_effort_valid_for_model(store_ebm):
    out = ts.write_role_defaults({
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "gpt-5.6-sol", "effort": "ultra"}})
    assert out["role_defaults"]["AU"] == {"agent": "codex", "model": "gpt-5.6-sol", "effort": "ultra"}


# ---------------------------------------------------------------- read-only core
def test_service_core_self_check_stays_green_with_train_routes():
    """app.py's AST self-check must still pass — the new /api/train/* routes only
    validate + delegate; the mutation lives in train_store (a sibling never scanned).
    Importing app runs the check at import time; call it again to be explicit."""
    import app as appmod
    appmod._self_check_sources(appmod._PKG_ROOT)   # raises RuntimeError on any violation


def test_train_store_is_not_a_scanned_runtime_source():
    """The store must live OUTSIDE the scanned set (app.py + observatory/), exactly
    like research_store/gallery_store — otherwise its atomic writes would trip the
    read-only self-check."""
    import app as appmod
    scanned = {p.name for p in appmod._runtime_sources(appmod._PKG_ROOT)}
    assert "train_store.py" not in scanned


# ------------------------------------------------------- TRAINENG-04 — concurrent same-title creates
def test_concurrent_creates_with_one_title_each_get_their_own_card(store):
    """create_card used to pick the free slug and write it outside the store lock: 12 threads
    creating one title all got the same slug and overwrote each other (TRAINENG-04)."""
    import threading

    n = 12
    barrier = threading.Barrier(n)
    slugs, errors = [], []

    def make(i):
        try:
            barrier.wait()
            slugs.append(store.create_card(title="Same Title", spec=f"spec-{i}")["slug"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=make, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(set(slugs)) == n
    on_disk = [c for c in store.list_cards() if c["slug"].startswith("same-title")]
    assert len(on_disk) == n
    assert sorted(c["spec"] for c in on_disk) == sorted(f"spec-{i}" for i in range(n))
    assert len({c["order"] for c in on_disk}) == n


def test_concurrent_creates_across_processes_each_get_their_own_card(store, tmp_path):
    """The lock also holds across processes (a trainctl/agent and the observatory)."""
    import os
    import subprocess
    import sys

    code = ("import sys, train_store as ts\n"
            "ts.create_card(title='Cross Proc', spec='p' + sys.argv[1])\n")
    env = dict(os.environ, OBSERVATORY_TRAIN_DIR=str(tmp_path / "train"))
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    procs = [subprocess.Popen([sys.executable, "-c", code, str(i)], cwd=here, env=env)
             for i in range(6)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    on_disk = [c for c in store.list_cards() if c["slug"].startswith("cross-proc")]
    assert sorted(c["spec"] for c in on_disk) == sorted(f"p{i}" for i in range(6))
