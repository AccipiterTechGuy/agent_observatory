from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "live.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "app.css").read_text(encoding="utf-8")


def test_live_page_offers_all_avatar_display_sizes_below_history():
    history_end = HTML.index("</section>", HTML.index('id="chat-history-panel"'))
    controls = HTML.index('class="avatar-display-controls"')
    terminal_list = HTML.index('id="term-list"')
    assert history_end < controls < terminal_list
    for value in ("default", "two-thirds", "half", "mini", "hidden"):
        assert f'value="{value}"' in HTML
    for label in ("Large", "Medium", "Tiny", "Mini", "Hidden"):
        assert f">{label}</option>" in HTML


def test_avatar_size_is_validated_persisted_and_applied():
    live = JS[JS.index("function startLive"):JS.index("function startClosed")]
    assert 'localStorage.getItem("obs.live.avatarSize")' in live
    assert 'localStorage.setItem("obs.live.avatarSize", avatarSize)' in live
    assert 'listEl.dataset.avatarSize = avatarSize' in live
    assert '["default", "two-thirds", "half", "mini", "hidden"]' in live


def test_avatar_size_css_has_requested_scales_and_hide_mode():
    assert "--live-avatar-size: 300px" in CSS
    assert 'data-avatar-size="two-thirds"] { --live-avatar-size: 200px' in CSS
    assert 'data-avatar-size="half"] { --live-avatar-size: 150px' in CSS
    assert 'data-avatar-size="mini"] { --live-avatar-size: 72px' in CSS
    assert 'data-avatar-size="hidden"] .tr-avatar { display: none' in CSS


def test_terminal_card_hides_repeated_window_name():
    live = JS[JS.index("function startLive"):JS.index("function startClosed")]
    assert "cleanTitle(t.window_name).toLowerCase()" in live
    assert "cleanTitle(t.command).toLowerCase()" in live
    assert "if (sub.childNodes.length) body.appendChild(sub)" in live
