"""The eleven server-rendered pages share one canonical navigation partial."""
from __future__ import annotations

import asyncio
import importlib
import re
from html.parser import HTMLParser
from pathlib import Path

import httpx


_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATES = _ROOT / "templates"

_PAGES = {
    "live": ("/", "live.html", "/"),
    "live_pty": ("/live_pty", "live_pty.html", "/live_pty"),
    "crew": ("/crew", "crew.html", "/crew"),
    "train": ("/train", "train.html", "/train"),
    "closed": ("/closed", "closed.html", "/closed"),
    "gallery": ("/gallery", "gallery.html", "/gallery"),
    "gcg_gallery": ("/gcg-gallery", "gcg_gallery.html", "/gcg-gallery"),
    "talk": ("/talk", "talk_station.html", "/talk"),
    "research": ("/research", "research.html", "/research"),
    "settings": ("/settings", "settings.html", "/settings"),
    # A recording is a sub-page, not a canonical nav destination. Its key therefore
    # matches no link, preserving the existing no-active-entry rendered behaviour.
    "recordings": ("/recordings/navbar-proof?view=raw", "recordings.html", None),
}

_CANONICAL_LINKS = [
    ("/", "Current Live Sessions"),
    ("/live_pty", "Terminal Page"),
    ("/crew", "Crew Deck"),
    ("/train", "Crew Train"),
    ("/space-hub", "Space Hub"),
    ("/gcf", "GCF"),
    ("/closed", "Closed Sessions"),
    ("/gallery", "CLI Gallery"),
    ("/gcg-gallery", "HGC Gallery"),
    ("/talk", "HologramChat"),
    ("/lab", "LAB"),
    ("/research", "Research"),
    ("/settings", "Settings"),
]


class _NavParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_nav = False
        self.current = None
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "nav" and "nav" in classes:
            self.in_nav = True
        elif self.in_nav and tag == "a":
            self.current = {"href": attrs.get("href"), "classes": classes, "text": ""}

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"] += data

    def handle_endtag(self, tag):
        if self.in_nav and tag == "a" and self.current is not None:
            self.links.append(self.current)
            self.current = None
        elif tag == "nav" and self.in_nav:
            self.in_nav = False


async def _render_pages(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return {
            key: await client.get(path)
            for key, (path, _template, _active_href) in _PAGES.items()
        }


def test_nav_markup_has_one_owner_and_all_pages_include_it():
    distinctive_link = re.compile(
        r'<a class="nav-link.*?href="/talk">HologramChat</a>'
    )
    owners = [path.name for path in _TEMPLATES.glob("*.html")
              if distinctive_link.search(path.read_text(encoding="utf-8"))]
    assert owners == ["_navbar.html"]

    for key, (_path, template_name, _active_href) in _PAGES.items():
        source = (_TEMPLATES / template_name).read_text(encoding="utf-8")
        assert source.count('{% include "_navbar.html" %}') == 1
        assert re.search(rf'nav_active\s*=\s*"{re.escape(key)}"', source)


def test_every_page_route_renders_canonical_nav_with_correct_active_entry(monkeypatch):
    appmod = importlib.import_module("app")
    recordings = importlib.import_module("api.recordings")
    monkeypatch.setattr(
        recordings._recorder,
        "get_recording",
        lambda sid: {"meta": {}, "open": False, "lines": []},
    )

    responses = asyncio.run(_render_pages(appmod.app))
    for key, response in responses.items():
        assert response.status_code == 200, key
        assert "template unavailable" not in response.text.lower(), key

        parser = _NavParser()
        parser.feed(response.text)
        assert [(link["href"], link["text"]) for link in parser.links] == _CANONICAL_LINKS, key

        expected_active = _PAGES[key][2]
        active = [link["href"] for link in parser.links if "active" in link["classes"]]
        assert active == ([expected_active] if expected_active is not None else []), key
