"""Settings → Live Agent CLI → "Screenshots in chat" — the section the 2026-10-27 card added.

Built to docs/train/screenshots_settings_unit_2026-10/mockup.html. The behaviour (Copy, the 7/30/90
choice, Clear, loading / error / empty) is exercised in a real browser on the live page; these
tests pin the structure and the wiring so it cannot drift: the one subsection, its icon, no
per-agent table, the retention save going through the operator-settings store, and the routes the
page calls.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent
HTML = (PKG / "templates" / "settings.html").read_text(encoding="utf-8")
JS = (PKG / "static" / "settings.js").read_text(encoding="utf-8")


def _section() -> str:
    a = HTML.index('<h2 class="settings-section-title"><img class="settings-subsection-icon" '
                   'src="/static/section_icons/screenshots_in_chat.png')
    b = HTML.index("</section>", a)
    return HTML[a:b]


def test_the_subsection_sits_after_detection_rules_inside_live_agent_cli():
    live = HTML.index('data-section="live_agent_cli"')
    spawn = HTML.index('data-section="spawn_commands"')
    rules = HTML.index("Detection rules")
    shots = HTML.index("Screenshots in chat</h2>")
    assert live < rules < shots < spawn


def test_the_summary_line_and_the_two_emblems():
    assert ('<span class="section-summary">status timing · colours · keep-alive · '
            'screenshots in chat</span>') in HTML
    # the header keeps its own emblem; the subsection gets its own, in the Terminal grid style
    head = re.search(r'data-section="live_agent_cli">.*?<img class="section-emblem" '
                     r'src="([^"]+)"', HTML, re.S).group(1)
    assert head.startswith("/static/section_icons/live_agent_cli.png?v={{ asset_v }}")
    sub = ('<img class="settings-subsection-icon" src="/static/section_icons/'
           'screenshots_in_chat.png?v={{ asset_v }}" alt="" onerror="this.replaceWith('
           "document.createTextNode('📷'))\">Screenshots in chat</h2>")
    assert sub in HTML
    from PIL import Image
    icon = Image.open(PKG / "static" / "section_icons" / "screenshots_in_chat.png")
    assert icon.size == (512, 512)
    readme = (PKG / "static" / "section_icons" / "README.md").read_text(encoding="utf-8")
    row = next(ln for ln in readme.splitlines() if "`screenshots_in_chat`" in ln)
    assert "🟡" in row, "a placeholder emblem is marked yellow, like chat_history"


def test_the_section_has_exactly_saved_in_usage_keep_and_clear_and_no_agent_table():
    s = _section()
    labels = re.findall(r'class="shots-label"[^>]*>([^<]+)<', s)
    assert labels == ["Saved in", "Keep sent images", "Free up space"]
    for stat in ("images", "on disk", "terminals"):
        assert f"<span>{stat}</span>" in s
    assert "<table" not in s and "per agent" not in s.lower() and "max_images" not in s
    assert re.findall(r'name="shots-keep" id="shots-keep-(\d+)" value="(\d+)"( checked)?', s) == [
        ("7", "7", ""), ("30", "30", " checked"), ("90", "90", "")]
    assert 'id="shots-clear" disabled' in s, "Clear starts disabled until the readout says why not"
    assert 'id="shots-confirm"' in s and "confirm(" not in s


def test_the_note_line_names_the_one_ceiling_without_a_number_of_its_own():
    s = _section()
    assert ("Up to {{ shots_max_per_turn }} images per message. If an agent can't take images, "
            "the chat box says why when you paste.") in s
    assert "OBSERVATORY_ATTACHMENTS_DIR" in JS


def test_the_page_renders_the_ceiling_from_the_unit():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.pages import pages_router
    app = FastAPI()
    app.include_router(pages_router)
    html = TestClient(app).get("/settings").text
    assert "Up to 20 images per message. If an agent can't take images" in html
    assert "{{" not in html.split("Screenshots in chat</h2>", 1)[1].split("</section>", 1)[0]


def test_settings_js_uses_the_summary_and_clear_routes_and_the_operator_settings_save():
    block = JS[JS.index("// Screenshots in chat (Live Agent CLI)"):JS.index(
        'document.addEventListener("DOMContentLoaded"')]
    assert '"/api/attachments/summary"' in block
    assert '"/api/attachments/clear_sent"' in block and 'method: "POST"' in block
    assert "{ attachments: { sent_retention_days: days } }" in block
    assert "confirm(" not in block and "alert(" not in block, "an in-page confirm, never a dialog"
    assert "navigator.clipboard.writeText" in block and "getSelection" in block
    for state in ("Loading", "Could not read the screenshot store", "No screenshots saved yet"):
        assert state in block
    assert "shotsInit();" in JS


def test_the_retention_choice_is_saved_by_the_existing_settings_route(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as ops
    out = ops.save({"attachments": {"sent_retention_days": 7}})
    assert out["settings"]["attachments"]["sent_retention_days"] == 7
    assert "sent_retention_days: 7" in (tmp_path / "s.yaml").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        ops.save({"attachments": {"sent_retention_days": 14}})
