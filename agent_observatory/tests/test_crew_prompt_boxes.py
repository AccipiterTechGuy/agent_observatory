"""The /crew prompt boxes (S1–S7, R8/R9) — the STORAGE layer.

Two halves, locked here:

* the SHIPPED tree — ``crew/prompt_boxes/`` holds exactly one seeded .txt per role slot of every
  boxed preset in ``presets.py``, no more and no fewer (a preset gaining a role must gain its box
  or this fails), each one plain UTF-8/LF body text carrying no engine protocol tokens;
* the LOADER — ``read()`` never raises (missing / blank / corrupt / unknown all read as ``None``
  = "use the built-in default"), ``write()`` validates against ``presets.py`` and writes
  atomically. Every write test runs against a tmp box dir; the shipped tree is only ever READ.
"""
from __future__ import annotations

import multiprocessing
import os
from pathlib import Path

import pytest

from crew import presets as presets_mod
from crew import prompt_boxes as pb

#: The tree the LOCKED DESIGN specifies — slot names spelled out, so a silent change to the
#: slot-derivation logic (a lost RS flavour, a `#` creeping back into a duplicate) is caught here
#: and not just mirrored back by `slots()`.
EXPECTED_TREE = {
    "S1": ("CO", "AU"),
    "S2": ("RS-repo", "RS-fresh", "CO", "AU"),
    "S3": ("PL", "CO", "TE"),
    "S4": ("CO", "TE", "AU", "SU"),
    "S5": ("PL", "CO", "PO", "TE", "AU"),
    "S6": ("PL", "CO", "PO", "TE", "AU", "IN", "DO", "SU"),
    "S7": ("CO", "TE", "AU", "SU"),
    # The RESEARCH presets: one box per role KIND, not per pane (prompt_boxes.RESEARCH_SLOTS) —
    # R9: RS for every researcher + SY for the synthesis. R8: one box per agent (② synthesizes).
    "R8": ("RS-1", "RS-2"),
    "R9": ("RS", "SY"),
}

#: RETIRED preset codes. They are burned as PRESETS keys: no slots, no read/write — but a
#: crew.md that RECORDS one must still load, so every reader has to treat them as "unknown", not
#: as an error. S7 is NOT in this tuple any more — its code was reclaimed for the reborn linear
#: engine (see test_s7_is_a_boxed_preset_again below) — only S8/S9 are gone outright.
RETIRED = ("S8", "S9")

#: Fragments the ENGINE owns. A box is body-only: none of the protocol grammar may be seeded into
#: one, or an operator editing a box could delete the engine's own contract.
PROTOCOL_TOKENS = ("DECISION:", "BLOCKER:", "QUESTION:", "crew_runs/", "bin/coder join")

SHIPPED = Path(pb.__file__).resolve().parent / "prompt_boxes"


@pytest.fixture
def boxes(tmp_path, monkeypatch):
    """Point the loader at a throwaway tree — the shipped boxes are never written by a test."""
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(tmp_path / "boxes"))
    pb._warned.clear()
    return tmp_path / "boxes"


@pytest.fixture
def dup_preset(monkeypatch):
    """A SYNTHETIC preset whose order repeats a role — the only way left to exercise the
    duplicate-slot rule (``CO`` twice -> ``CO-1``/``CO-2``), now that S8 and S9 (the only BOXED
    presets that repeated one) are retired. The rule lives in the STORAGE layer and derives from
    presets.py, so it is proved here against a preset that repeats, not against a preset that
    ships. (R8/R9 repeat ``RS``, but research presets get one box per role kind instead — see
    ``prompt_boxes.RESEARCH_SLOTS``.)"""
    code = "SDUP"
    monkeypatch.setitem(presets_mod.PRESETS, code,
                        presets_mod.Preset(code, "dup", "A", ("SU", "CO", "CO", "TE"), 3, "hub"))
    return code


# --------------------------------------------------------------- slots come from presets.py
def test_every_preset_is_boxed_the_crew_and_the_research_ones():
    assert sorted(pb.boxed_presets()) == sorted(EXPECTED_TREE)
    # engine-R presets render a research brief; their boxes feed its instruction part
    assert [c for c, p in presets_mod.PRESETS.items() if p.engine == "R"]
    for code in presets_mod.PRESETS:
        assert code in pb.boxed_presets()


def test_research_presets_get_their_boxes():
    """R9 (has an SY role): RS shared by every researcher (its count comes from the assignments,
    so a per-pane slot could not be named in advance) + SY for the synthesizer. R8 (no SY role):
    one box per AGENT — its last researcher writes the synthesis from the end of its own box."""
    assert pb.slots("R9") == pb.RESEARCH_SLOTS == ("RS", "SY")
    assert pb.slots("R8") == ("RS-1", "RS-2")
    assert "SY" not in presets_mod.get("R8").order and "SY" in presets_mod.get("R9").order


def test_the_legacy_research_codes_resolve_to_their_boxes(boxes):
    """R1/R2 are aliases of R8/R9 (presets.ALIASES), so a crew recorded under an old code is served
    the same boxes — and a save through an old code lands in the canonical dir."""
    pb.write("R1", "RS-2", "old code, new box")
    assert (boxes / "R8" / "RS-2.txt").is_file()
    assert pb.read("R8", "RS-2") == "old code, new box"
    assert pb.slots("R2") == ("RS", "SY")


@pytest.mark.parametrize("preset,expected", sorted(EXPECTED_TREE.items()))
def test_slots_match_the_locked_tree(preset, expected):
    assert pb.slots(preset) == expected


def test_slots_cover_every_role_of_the_preset_order():
    """The derivation is not free-form: one slot per pane, in the preset's own order (crew
    presets; the research ones follow their own rule, tested above)."""
    for preset, expected in EXPECTED_TREE.items():
        if presets_mod.get(preset).engine == "R":
            continue
        order = presets_mod.get(preset).order
        # RS is the one code that yields TWO boxes (repo/fresh); every other role yields one.
        assert len(expected) == len(order) + order.count("RS")
        for slot in expected:
            assert slot.split("-")[0] in order
        assert not any("#" in slot for slot in expected)   # dash suffixes, never '#'


def test_slots_of_an_unknown_preset_is_empty():
    assert pb.slots("S99") == ()
    assert pb.slots("") == ()


# ------------------------------------------------------------------- the SHIPPED (seeded) tree
def test_shipped_tree_is_exactly_the_presets_tree():
    """Every boxed preset has its dir; every dir holds exactly its slots' .txt files, no extras."""
    dirs = {p.name for p in SHIPPED.iterdir() if p.is_dir()}
    assert dirs == set(pb.boxed_presets())
    assert (SHIPPED / "README.md").is_file()
    for preset in pb.boxed_presets():
        files = {p.name for p in (SHIPPED / preset).iterdir()}
        assert files == {f"{slot}.txt" for slot in pb.slots(preset)}, preset


def test_s7_is_a_boxed_preset_again():
    """S7's code was RECLAIMED (crew/presets.py's module docstring) for the reborn linear engine
    ("C") — its box dir survived the old hub's retirement untouched and is now served again."""
    assert "S7" in pb.boxed_presets()
    assert pb.slots("S7") == ("CO", "TE", "AU", "SU")
    files = {p.name for p in (SHIPPED / "S7").iterdir()}
    assert files == {"CO.txt", "TE.txt", "AU.txt", "SU.txt"}


def test_every_shipped_box_is_seeded_and_readable():
    for preset in pb.boxed_presets():
        for slot in pb.slots(preset):
            body = pb.read(preset, slot)
            assert body, f"{preset}/{slot} is empty — every box ships seeded"
            assert len(body) <= pb.MAX_BOX_CHARS
            assert body.startswith("You are the ")


def test_shipped_boxes_are_utf8_lf_body_only():
    for preset in pb.boxed_presets():
        for slot in pb.slots(preset):
            raw = (SHIPPED / preset / f"{slot}.txt").read_bytes()
            text = raw.decode("utf-8")                      # UTF-8 or this raises
            assert b"\r" not in raw, f"{preset}/{slot}: CRLF"
            for token in PROTOCOL_TOKENS:
                assert token not in text, f"{preset}/{slot} carries protocol token {token!r}"


def test_the_two_researcher_boxes_differ_and_the_s6_modular_ones_are_the_addended_variants():
    repo, fresh = pb.read("S2", "RS-repo"), pb.read("S2", "RS-fresh")
    assert "REPO RESEARCHER" in repo and "FRESH RESEARCHER" in fresh
    assert repo != fresh
    # S6 is the modular preset: its PL/CO are the generic bodies + the MODULAR BUILD section
    for slot in ("PL", "CO"):
        s6, generic = pb.read("S6", slot), pb.read("S5", slot)
        assert s6.startswith(generic)
        assert "MODULAR BUILD" in s6 and "MODULAR BUILD" not in generic
    # no boxed preset repeats a role (S7/S8/S9 all retired): plain slots, no -1/-2 files anywhere
    assert not any("-" in slot for p in ("S1", "S3", "S4", "S5", "S6")
                   for slot in pb.slots(p))


# ----------------------------------------------------------------------------- read: never raises
def test_read_missing_box_is_none(boxes):
    assert pb.read("S1", "CO") is None                      # tmp tree: nothing written yet


def test_read_write_round_trip(boxes):
    assert pb.write("S1", "CO", "BE THE CODER") == "BE THE CODER"
    assert pb.read("S1", "CO") == "BE THE CODER"
    assert (boxes / "S1" / "CO.txt").read_text(encoding="utf-8") == "BE THE CODER\n"
    assert not list((boxes / "S1").glob("*.tmp"))           # atomic write leaves no litter


def test_read_is_case_tolerant(boxes):
    assert pb.write("S1", "CO", "BE THE CODER") == "BE THE CODER"
    assert pb.read("s1", " co ") == "BE THE CODER"


def test_read_is_hash_tolerant_for_a_duplicated_role(boxes, dup_preset):
    """The engine keys a duplicate role ``CO#2``; the tree spells that slot ``CO-2``.

    No crew preset repeats a role since S8/S9 were retired (R8/R9 repeat the researcher, but get
    one box per role kind) — the storage layer still derives its slots from ``presets.py``, so the
    folding is proved against a preset that does repeat one.
    """
    assert pb.slots(dup_preset) == ("SU", "CO-1", "CO-2", "TE")
    pb.write(dup_preset, "CO-2", "second coder")
    assert pb.read(dup_preset, "co-2") == "second coder"
    assert pb.read(dup_preset, " CO#2 ") == "second coder"


def test_read_unknown_preset_or_role_is_none(boxes):
    pb.write("S1", "CO", "body")
    assert pb.read("S99", "CO") is None                     # no such preset
    assert pb.read("S1", "PL") is None                      # PL is not in S1's order
    assert pb.read("R8", "CO") is None                      # CO is not a research slot
    assert pb.read("S1", "") is None


def test_read_blank_box_is_none(boxes):
    (boxes / "S1").mkdir(parents=True)
    (boxes / "S1" / "CO.txt").write_text("   \n\t\n", encoding="utf-8")
    assert pb.read("S1", "CO") is None                      # blank == "use the built-in default"


def test_read_corrupt_box_is_none_and_never_raises(boxes):
    (boxes / "S1").mkdir(parents=True)
    bad = boxes / "S1" / "CO.txt"
    bad.write_bytes(b"\xff\xfe\x00 not utf-8 \x80")
    assert pb.read("S1", "CO") is None                      # undecodable
    bad.unlink()
    bad.mkdir()                                             # a DIRECTORY where a box should be
    assert pb.read("S1", "CO") is None
    bad.rmdir()
    bad.write_text("unreadable", encoding="utf-8")
    if os.name != "nt":   # POSIX permission bits: chmod 0o000 cannot deny a read on Windows
        os.chmod(bad, 0o000)
        try:
            assert pb.read("S1", "CO") is None              # permission denied
        finally:
            os.chmod(bad, 0o644)
    assert pb.read("S1", "CO") == "unreadable"              # ...and it reads again once readable


def test_read_clamps_an_oversized_box(boxes, caplog):
    (boxes / "S1").mkdir(parents=True)
    fat = "x" * (pb.MAX_BOX_CHARS + 500)
    (boxes / "S1" / "AU.txt").write_text(fat, encoding="utf-8")
    with caplog.at_level("WARNING"):
        body = pb.read("S1", "AU")
    assert body == "x" * pb.MAX_BOX_CHARS                   # clamped, crew still runs
    assert "clamped" in caplog.text
    caplog.clear()
    pb.read("S1", "AU")
    assert "clamped" not in caplog.text                     # warned ONCE, not per read


# ------------------------------------------------------------------------ write: validates, rejects
def test_write_rejects_unknown_preset_and_role(boxes):
    with pytest.raises(pb.InvalidBox):
        pb.write("S99", "CO", "body")                       # no such preset
    with pytest.raises(pb.InvalidBox):
        pb.write("S1", "PL", "body")                        # PL is not a role of S1
    with pytest.raises(pb.InvalidBox):
        pb.write("R8", "CO", "body")                        # CO is not a research slot
    assert not boxes.exists()                               # nothing was written


@pytest.mark.parametrize("code", RETIRED)
def test_a_retired_preset_is_simply_unknown(boxes, code):
    """S7/S8/S9 are gone from presets.py, so every seam already refuses them — none of them
    RAISES on a read (a retired code reads as "no override"), and the write path rejects it like
    any other unknown preset instead of re-creating its box dir. (This uses a throwaway tmp box
    tree, so it says nothing about S7's SHIPPED dir, which is deliberately kept — see
    test_s7_tree_is_kept_on_disk_but_no_longer_a_boxed_preset.)"""
    assert presets_mod.get(code) is None
    assert code not in pb.boxed_presets()
    assert pb.slots(code) == ()
    assert pb.path(code, "SU") is None and pb.default_path(code, "SU") is None
    assert pb.read(code, "SU") is None and pb.read_default(code, "SU") is None
    for slot in ("SU", "CO-1", "CO-2", "TE", "AU-1", "AU-2", "AU-3"):
        with pytest.raises(pb.InvalidBox):
            pb.write(code, slot, "body")
    assert not boxes.exists()                               # not one file, not one dir


def test_write_rejects_a_non_string_body(boxes):
    with pytest.raises(pb.InvalidBox):
        pb.write("S1", "CO", 42)


def test_write_rejects_oversize_and_never_truncates(boxes):
    ok = "x" * pb.MAX_BOX_CHARS
    assert pb.write("S1", "CO", ok) == ok                   # at the cap: fine
    with pytest.raises(pb.InvalidBox):
        pb.write("S1", "CO", "y" * (pb.MAX_BOX_CHARS + 1))
    assert pb.read("S1", "CO") == ok                        # the good value survives


def test_write_blank_clears_the_box_back_to_the_default(boxes):
    pb.write("S1", "AU", "custom auditor")
    assert pb.write("S1", "AU", "  \n ") == ""
    assert not (boxes / "S1" / "AU.txt").exists()           # cleared == deleted
    assert pb.read("S1", "AU") is None                      # ...which reads as "use the default"


def test_write_overwrites_in_place(boxes):
    pb.write("S1", "CO", "first")
    pb.write("S1", "CO", "second")
    assert pb.read("S1", "CO") == "second"
    assert [p.name for p in (boxes / "S1").iterdir()] == ["CO.txt"]


def _hammer_one_box(arg):
    """Save the same box N times from this process; return how many saves raised.

    Top-level (not a closure) so the multiprocessing workers can pickle it.
    """
    boxes_dir, writer = arg
    os.environ["OBSERVATORY_CREW_PROMPT_BOXES_DIR"] = boxes_dir
    body = f"writer-{writer}-" + chr(65 + writer) * 4000
    failures = 0
    for _ in range(40):
        try:
            pb.write("S1", "CO", body)
        except OSError:
            failures += 1
    return failures


def test_concurrent_writers_never_collide(boxes):
    """Two saves of the SAME box in flight must not race on one staging file.

    A shared `<box>.tmp` let the first writer's os.replace() rename the file the second was
    still using — 600 FileNotFoundError in 800 saves. Each save now stages under its own
    unique temp, so a concurrent save is never seen and the winner's body lands COMPLETE
    (a reader either sees the old box or a whole new one, never a torn mix).
    """
    boxes.mkdir(parents=True)
    with multiprocessing.Pool(4) as pool:
        failures = sum(pool.map(_hammer_one_box, [(str(boxes), n) for n in range(4)]))
    assert failures == 0

    body = pb.read("S1", "CO")
    assert body.startswith("writer-")
    filler = body.split("-", 2)[2]
    assert len(filler) == 4000 and len(set(filler)) == 1     # ONE writer's body, not a blend
    assert [p.name for p in (boxes / "S1").iterdir()] == ["CO.txt"]   # no staging litter


def test_write_never_touches_the_shipped_tree(boxes):
    before = (SHIPPED / "S1" / "CO.txt").read_text(encoding="utf-8")
    pb.write("S1", "CO", "tmp-tree only")
    assert (SHIPPED / "S1" / "CO.txt").read_text(encoding="utf-8") == before


# ======================================================================================
# The SEEDED DEFAULTS mirror (crew/prompt_boxes_defaults/) — the read-only backup half.
#
# The twin of the tree above, one directory over: what [Load defaults] fills the textareas from,
# and the reason an accidental edit is now survivable. Two properties are load-bearing and both
# are pinned here: it reads with EXACTLY the tolerance of the live reader (a missing mirror is
# the normal state of a fresh checkout — the tree is an operator artifact, not a shipped one), and
# NOTHING writes it. A write path that could reach this tree would turn the backup into a second
# copy of the mistake it exists to undo.
# ======================================================================================
@pytest.fixture
def seeds(tmp_path, monkeypatch):
    """Point the DEFAULTS reader at a throwaway mirror (the real one is only ever read)."""
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DEFAULTS_DIR", str(tmp_path / "seeds"))
    pb._warned.clear()
    return tmp_path / "seeds"


def _seed(seeds: Path, preset: str, slot: str, body: str) -> Path:
    p = seeds / preset / f"{slot}.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def test_defaults_dir_is_its_own_tree_next_to_the_live_one():
    """Two trees, side by side — and the live override must not drag the mirror with it."""
    assert pb.defaults_dir().name == "prompt_boxes_defaults"
    assert pb.defaults_dir().parent == pb.boxes_dir().parent
    assert pb.defaults_dir() != pb.boxes_dir()


def test_read_default_missing_mirror_is_none(seeds):
    """A fresh checkout has NO mirror (it is untracked, hand-seeded) — that is not an error."""
    assert not seeds.exists()
    assert pb.read_default("S1", "CO") is None


def test_read_default_reads_the_seeded_body(seeds):
    _seed(seeds, "S1", "CO", "SEEDED CO BACKUP\n")
    assert pb.read_default("S1", "CO") == "SEEDED CO BACKUP"
    assert pb.read_default("S1", "AU") is None            # seeded per box, not per preset


def test_read_default_is_slot_aware_like_the_live_reader(seeds, dup_preset):
    """Same canonicalisation: the RS flavours and the engine's CO#1 duplicate form."""
    _seed(seeds, "S2", "RS-fresh", "fresh backup")
    _seed(seeds, dup_preset, "CO-1", "co1 backup")
    assert pb.read_default("s2", " rs-fresh ") == "fresh backup"
    assert pb.read_default(dup_preset, "CO#1") == "co1 backup"


def test_read_default_unknown_preset_or_role_is_none(seeds):
    assert pb.read_default("S99", "CO") is None
    assert pb.read_default("S1", "NOPE") is None
    assert pb.default_path("S99", "CO") is None


def test_read_default_blank_seed_is_none(seeds):
    _seed(seeds, "S1", "CO", "   \n\t\n")
    assert pb.read_default("S1", "CO") is None            # blank = no seed = button offers nothing


def test_read_default_corrupt_seed_is_none_and_never_raises(seeds):
    """A corrupt mirror must degrade to "no backup", never take the editor (or a crew) down."""
    (seeds / "S1").mkdir(parents=True)
    (seeds / "S1" / "CO.txt").write_bytes(b"\xff\xfe\x00 not utf-8")
    assert pb.read_default("S1", "CO") is None
    # a DIRECTORY where a seed file should be: still just "no seed"
    (seeds / "S1" / "AU.txt").mkdir()
    assert pb.read_default("S1", "AU") is None


def test_read_default_clamps_an_oversized_seed(seeds, caplog):
    _seed(seeds, "S1", "CO", "x" * (pb.MAX_BOX_CHARS + 500))
    with caplog.at_level("WARNING"):
        body = pb.read_default("S1", "CO")
    assert len(body) == pb.MAX_BOX_CHARS                  # clamped, exactly like read()
    assert "clamped" in caplog.text


def test_reading_the_defaults_never_creates_or_writes_anything(seeds, boxes):
    """The mirror is READ-ONLY: reading an absent one must not even make the directory."""
    assert pb.read_default("S1", "CO") is None
    assert not seeds.exists()
    _seed(seeds, "S1", "CO", "backup")
    before = {p: p.read_bytes() for p in seeds.rglob("*.txt")}
    pb.read_default("S1", "CO")
    pb.read("S1", "CO")
    pb.write("S1", "CO", "a live edit")                   # the LIVE tree is the only write surface
    assert {p: p.read_bytes() for p in seeds.rglob("*.txt")} == before
    assert (boxes / "S1" / "CO.txt").read_text(encoding="utf-8").strip() == "a live edit"


def test_the_module_has_no_write_path_into_the_mirror(seeds, boxes):
    """write() writes the LIVE tree — whatever the mirror env says, and blank-clear included."""
    pb.write("S1", "CO", "live")
    assert (boxes / "S1" / "CO.txt").is_file()
    assert not (seeds / "S1" / "CO.txt").exists()
    pb.write("S1", "CO", "")                              # clear: unlinks the LIVE file only
    assert not (boxes / "S1" / "CO.txt").exists()
    assert not seeds.exists()
