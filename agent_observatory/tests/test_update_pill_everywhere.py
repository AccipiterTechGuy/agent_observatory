"""Every full page carries the header update pill and wires update_pill.js (HUB-08: /space-hub's
info page — and /recordings/<sid> — had neither, though update_pill.js documents itself as loaded
on EVERY page)."""
from __future__ import annotations

from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
PAGES = sorted(p for p in TEMPLATES.glob("*.html") if not p.name.startswith("_"))   # _partials excluded


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_has_the_update_pill(page):
    html = page.read_text(encoding="utf-8")
    assert html.count('id="update-indicator"') == 1
    assert '/static/update_pill.js?v={{ asset_v }}' in html


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_pill_sits_right_of_the_header_spacer(page):
    """The header is a flex row and .spacer pushes what follows it to the right edge — the pill
    belongs there on every page (it rendered next to the nav on /recordings and /space-hub)."""
    html = page.read_text(encoding="utf-8")
    header = html[html.index('<header class="health"'):html.index("</header>")]
    assert '<span class="spacer"></span>' in header
    assert header.index('<span class="spacer"></span>') < header.index('id="update-indicator"')
