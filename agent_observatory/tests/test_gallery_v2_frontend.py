from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "app.css").read_text(encoding="utf-8")


def test_gallery_uses_v2_drag_contracts_and_data_driven_statuses():
    segment = JS[JS.rfind("function startGallery(opts)"):JS.find(
        "// -------------------------------------------------------------- theme / colors")]
    assert "application/x-observatory-media-set" in segment
    assert "application/x-observatory-media-slot" in segment
    assert "application/x-observatory-inbox-item" in segment
    assert "state.statuses.forEach" in segment
    assert "Save assignments" in segment and "Assign to..." in segment


def test_runtime_media_is_photo_first_and_server_owned():
    live = JS[JS.find("function startLive"):JS.find("function startClosed")]
    assert "t.visual_state" in live and "t.media || {}" in live
    assert "function agentArt" not in JS
    assert "function heroStateFor" not in JS
    assert "function visState" not in JS
    assert 'img.style.display = "block"' in live
    assert "Promise.resolve(played)" in live
    assert "motionReduced()" in live
    assert ".av-img { display: block; }" in CSS


def test_gallery_has_desktop_rail_and_mobile_drawer():
    assert "grid-template-columns: minmax(260px, 300px)" in CSS
    assert ".target-rail { position: sticky" in CSS
    assert ".gallery-v2.targets-open .target-rail" in CSS


def test_gallery_explains_inbox_formats_and_new_set_behavior():
    segment = JS[JS.rfind("function startGallery(opts)"):JS.find(
        "// -------------------------------------------------------------- theme / colors")]
    assert "? Info" in segment
    assert "PNG photos up to " in segment
    assert "MP4/WebM videos up to " in segment
    assert "480×480 required" in segment
    assert "does not change a bot or set" in segment
    assert "+ New empty set" in segment
    assert "Creates seven empty status slots" in segment
    assert "No uploaded media yet" in segment
