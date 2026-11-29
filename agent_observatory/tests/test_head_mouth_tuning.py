"""Per-head mouth tuning: head.json "mouth": {"close": 0..2} (optional, non-breaking).

The heads are sculpted with different mouth openings, so how far the procedural jaw closes at rest
is a per-head value. The tag is OPTIONAL: a head without it (or with a bad value) keeps the shared
default, so existing heads and older head.json files are unchanged.
"""
import json
from pathlib import Path

HA = Path(__file__).resolve().parents[1] / "head_animator"
CONTROLLER = (HA / "shell_lab" / "avatar_controller.js").read_text(encoding="utf-8")


def test_every_mouth_tag_is_a_number_in_range():
    for cfg_path in sorted((HA / "heads").glob("*/head.json")):
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if "mouth" not in cfg:
            continue
        mouth = cfg["mouth"]
        assert isinstance(mouth, dict), cfg_path
        for key, top in (("close", 2), ("smile", 2), ("chin", 1)):
            if key not in mouth:
                continue
            v = mouth[key]
            assert isinstance(v, (int, float)) and not isinstance(v, bool), (cfg_path, key)
            assert 0 <= v <= top, (cfg_path, key)


def test_tuned_heads_carry_their_measured_close():
    def close(slug):
        return json.loads((HA / "heads" / slug / "head.json").read_text(encoding="utf-8")) \
            .get("mouth", {}).get("close")
    assert close("sagenode") == 0.6
    assert close("lumencore") is None


def test_bundled_heads_default_to_whole_jaw_motion():
    for slug in ("sagenode", "lumencore"):
        cfg_path = HA / "heads" / slug / "head.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "chin" not in cfg.get("mouth", {}), slug


def test_controller_applies_the_chin_tag_only_when_valid_and_defaults_to_the_whole_jaw():
    assert "cfg.mouth.chin" in CONTROLLER
    assert "typeof mch === 'number' && isFinite(mch) && mch >= 0 && mch <= 1" in CONTROLLER
    assert "jawChin: mch" in CONTROLLER
    # without the tag every head turns its whole lower jaw exactly as before
    assert "const chin = this.opts.jawChin != null ? this.opts.jawChin : 1;" in CONTROLLER
    assert "const keep = chin >= 1 ? 1 :" in CONTROLLER


def test_controller_applies_the_tag_only_when_valid():
    # read from head.json in autoload, guarded so absent/null/non-number/out-of-range is ignored
    assert "cfg.mouth.close" in CONTROLLER
    assert "typeof mc === 'number' && isFinite(mc) && mc >= 0 && mc <= 2" in CONTROLLER
    assert "jawCloseScale: mc" in CONTROLLER
    # the shared default stays what it was for heads without the tag
    assert "jawCloseScale: 0.5" in CONTROLLER


def test_smile_shows_only_in_the_finished_phase_and_never_while_talking():
    # inert until something sends 'finished' (the desktop maps an agent's "done" to "idle" today)
    assert "const smileTarget = (phase === 'finished' && this.smileIdx) ? 1 : 0;" in CONTROLLER
    # per-head strength rides the same guarded head.json read as close
    assert "cfg.mouth.smile" in CONTROLLER
    assert "typeof ms === 'number' && isFinite(ms) && ms >= 0 && ms <= 2" in CONTROLLER
    # the smile is a smooth Gaussian field (no hard cut-offs that could crack the mesh)
    assert "Math.exp(-0.5 * q)" in CONTROLLER
