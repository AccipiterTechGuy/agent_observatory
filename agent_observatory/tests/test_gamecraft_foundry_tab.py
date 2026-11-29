"""The GCF tab: nav discovery and the public filesystem/HTTP connector to Gamecraft Foundry.

Docs: docs/architecture/gamecraft_foundry_tab.md
"""
from __future__ import annotations

import ast
import asyncio
import importlib
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest


_ROOT = Path(__file__).resolve().parents[1]
_MARKER_NAME = "Gamecraft Foundry.dc.html"
_PAGE_PATHS = (
    "/",
    "/live_pty",
    "/crew",
    "/train",
    "/closed",
    "/gallery",
    "/gcg-gallery",
    "/talk",
    "/research",
    "/settings",
    "/recordings/navbar-proof?view=raw",
    "/gcf",
)


class _GcfLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self._open = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("data-gcf-installed") in {"true", "false"}:
            self._open = dict(attrs, text="")

    def handle_data(self, data):
        if self._open is not None:
            self._open["text"] += data

    def handle_endtag(self, tag):
        if tag == "a" and self._open is not None:
            self.links.append(self._open)
            self._open = None


async def _get_all(app, paths):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as client:
        return [await client.get(path) for path in paths]


def _gcf_link(response):
    parser = _GcfLinkParser()
    parser.feed(response.text)
    assert len(parser.links) == 1
    return parser.links[0]


@pytest.fixture
def seam(tmp_path, monkeypatch):
    """The app with the add-on's marker pointed at a temp folder and the bridge DOWN."""
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.gamecraft_foundry")
    discovery = importlib.import_module("runtime.gamecraft_foundry")
    recordings = importlib.import_module("api.recordings")
    marker = tmp_path / "gamecraft_foundry" / _MARKER_NAME
    monkeypatch.setattr(discovery, "GAMECRAFT_FOUNDRY_MARKER", marker)
    monkeypatch.setattr(
        recordings._recorder,
        "get_recording",
        lambda sid: {"meta": {}, "open": False, "lines": []},
    )

    async def down():
        return False

    monkeypatch.setattr(connector, "_bridge_reachable", down)
    return appmod.app, connector, discovery, marker


def _install(marker):
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("definite display marker", encoding="utf-8")


def test_marker_is_the_display_file_not_a_bare_folder(seam):
    _app, _connector, discovery, marker = seam
    assert discovery.GAMECRAFT_FOUNDRY_MARKER.name == _MARKER_NAME
    assert discovery.GAMECRAFT_FOUNDRY_MARKER.parent.name == "gamecraft_foundry"
    marker.parent.mkdir()
    assert discovery.gamecraft_foundry_present() is False      # the folder alone is no install
    _install(marker)
    assert discovery.gamecraft_foundry_present() is True


def test_every_page_has_one_short_gcf_tab_and_it_follows_the_disk_without_restart(seam):
    app, _connector, _discovery, marker = seam
    absent = asyncio.run(_get_all(app, _PAGE_PATHS))
    assert [r.status_code for r in absent] == [200] * len(_PAGE_PATHS)
    for response in absent:
        link = _gcf_link(response)
        assert link["href"] == "/gcf"
        assert link["text"] == "GCF"
        assert link["title"] == "Gamecraft Foundry"
        assert link["data-gcf-installed"] == "false"

    _install(marker)
    present = asyncio.run(_get_all(app, _PAGE_PATHS))
    assert [r.status_code for r in present] == [200] * len(_PAGE_PATHS)
    assert all(_gcf_link(r)["data-gcf-installed"] == "true" for r in present)


def test_gcf_tab_sits_right_after_space_hub_and_is_active_on_its_own_page(seam):
    app, _connector, _discovery, _marker = seam
    html = asyncio.run(_get_all(app, ("/gcf",)))[0].text
    nav = html[html.index('<nav class="nav">'):html.index("</nav>")]
    assert nav.index(">Space Hub</a>") < nav.index(">GCF</a>") < nav.index(">Closed Sessions</a>")
    active = [line for line in nav.splitlines() if 'class="nav-link active"' in line]
    assert len(active) == 1 and 'href="/gcf"' in active[0]


def test_absent_addon_says_politely_that_it_is_coming_soon(seam):
    app, connector, discovery, _marker = seam
    response = asyncio.run(_get_all(app, ("/gcf",)))[0]
    assert response.status_code == 200
    assert 'data-state="absent"' in response.text
    assert "Gamecraft Foundry is coming soon." in response.text
    assert "Thank you for your interest." in response.text
    assert "Nothing is missing or broken on your side" in response.text
    assert "lorem" not in response.text.lower()
    # Nothing here points at, or offers to start, an add-on that is not on the disk.
    assert connector.GAMECRAFT_FOUNDRY_URL not in response.text
    assert discovery.gamecraft_foundry_start_command() not in response.text
    assert "foundryctl" not in response.text
    assert "<form" not in response.text


def test_installed_addon_says_how_to_start_it_while_the_bridge_is_down(seam):
    app, _connector, discovery, marker = seam
    _install(marker)
    response = asyncio.run(_get_all(app, ("/gcf",)))[0]
    assert response.status_code == 200
    assert 'data-state="offline"' in response.text
    assert "Gamecraft Foundry is installed." in response.text
    assert "It is not running yet." in response.text
    assert discovery.gamecraft_foundry_start_command() in response.text
    assert "coming soon" not in response.text.lower()
    assert 'href="/gcf">Try again</a>' in response.text


def test_installed_addon_redirects_to_its_home_page_only_when_the_bridge_answers(seam, monkeypatch):
    app, connector, _discovery, marker = seam

    async def up():
        return True

    monkeypatch.setattr(connector, "_bridge_reachable", up)
    # absent add-on: a port that answers is somebody else's -- never redirect to it
    response = asyncio.run(_get_all(app, ("/gcf",)))[0]
    assert response.status_code == 200 and 'data-state="absent"' in response.text

    _install(marker)
    response = asyncio.run(_get_all(app, ("/gcf",)))[0]
    assert response.status_code == 302
    assert response.headers["location"] == "http://127.0.0.1:8099/home.html"


def test_start_command_is_typed_the_way_each_os_types_it(monkeypatch):
    discovery = importlib.import_module("runtime.gamecraft_foundry")
    for platform in ("linux", "darwin"):
        monkeypatch.setattr(discovery.sys, "platform", platform)
        assert discovery.gamecraft_foundry_start_command() == (
            "python3 gamecraft_foundry/foundryctl.py serve start"
        )
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    assert discovery.gamecraft_foundry_start_command() == (
        "python gamecraft_foundry\\foundryctl.py serve start"
    )


class _FakeBridge:
    """Stands in for httpx.AsyncClient inside the connector: answers by path."""

    def __init__(self, answers):
        self.answers = answers

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        answer = self.answers.get(url)
        if answer is None:
            raise httpx.ConnectError("nothing listens here")
        return answer


def _probe(monkeypatch, tmp_path, *, health, page, installed=b"this install's display page"):
    connector = importlib.import_module("api.gamecraft_foundry")
    discovery = importlib.import_module("runtime.gamecraft_foundry")
    marker = tmp_path / "gamecraft_foundry" / _MARKER_NAME
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(installed)
    monkeypatch.setattr(discovery, "GAMECRAFT_FOUNDRY_MARKER", marker)
    answers = {}
    if health is not None:
        answers["http://127.0.0.1:8099/health"] = health
    if page is not None:
        answers["http://127.0.0.1:8099/Gamecraft%20Foundry.dc.html"] = page
    monkeypatch.setattr(connector.httpx, "AsyncClient", _FakeBridge(answers))
    return asyncio.run(connector._bridge_reachable())


def test_bridge_probe_accepts_only_this_installs_own_bridge(monkeypatch, tmp_path):
    ok = httpx.Response(200, json={"ok": True})
    mine = httpx.Response(200, content=b"this install's display page")
    assert _probe(monkeypatch, tmp_path, health=ok, page=mine) is True
    # nothing on the port
    assert _probe(monkeypatch, tmp_path, health=None, page=None) is False
    # something else on the port: a health door that says more, or is not JSON, or another page
    assert _probe(monkeypatch, tmp_path, health=httpx.Response(200, json={"ok": True, "x": 1}),
                  page=mine) is False
    assert _probe(monkeypatch, tmp_path, health=httpx.Response(200, content=b"<html>hi</html>"),
                  page=mine) is False
    assert _probe(monkeypatch, tmp_path, health=httpx.Response(503, json={"ok": True}),
                  page=mine) is False
    assert _probe(monkeypatch, tmp_path, health=ok,
                  page=httpx.Response(200, content=b"another product")) is False
    assert _probe(monkeypatch, tmp_path, health=ok, page=httpx.Response(404)) is False


def test_connector_modules_never_import_the_addon_and_never_write():
    """The seam is a process and HTTP boundary: no import of add-on code, no sys.path edits,
    no open-for-write, no subprocess."""
    for rel in ("api/gamecraft_foundry.py", "runtime/gamecraft_foundry.py"):
        source = (_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots |= {alias.name.split(".", 1)[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".", 1)[0])
        assert "gamecraft_foundry" not in roots, rel
        assert "subprocess" not in roots, rel
        assert "sys.path" not in source, rel
        assert "write_text" not in source and "write_bytes" not in source, rel
        assert ".mkdir(" not in source and "open(" not in source, rel
