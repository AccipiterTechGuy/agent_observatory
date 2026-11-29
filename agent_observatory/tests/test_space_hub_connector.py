"""Space Hub nav discovery and the public filesystem/HTTP connector."""
from __future__ import annotations

import asyncio
import importlib
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import httpx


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
)


class _SpaceHubLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("data-installed") in {"true", "false"}:
            self.links.append(attrs)


async def _get_all(app, paths):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as client:
        return [await client.get(path) for path in paths]


async def _post(app, path):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as client:
        return await client.post(path)


def _install_marker(tmp_path, monkeypatch):
    discovery = importlib.import_module("runtime.space_hub")
    marker = tmp_path / "space_hub" / "Spaceship HUD.dc.html"
    marker.parent.mkdir()
    marker.write_text("definite HUD marker", encoding="utf-8")
    monkeypatch.setattr(discovery, "SPACE_HUB_MARKER", marker)
    return marker


def _hub_link(response):
    parser = _SpaceHubLinkParser()
    parser.feed(response.text)
    assert len(parser.links) == 1
    return parser.links[0]


def test_space_hub_marker_is_definite_hud_file_not_bare_directory():
    discovery = importlib.import_module("runtime.space_hub")
    assert discovery.SPACE_HUB_MARKER.name == "Spaceship HUD.dc.html"
    assert discovery.SPACE_HUB_MARKER.parent.name == "space_hub"
    assert discovery.SPACE_HUB_STATUS == discovery.SPACE_HUB_MARKER.with_name("status.json")


def test_nav_destination_changes_on_disk_without_app_restart(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    discovery = importlib.import_module("runtime.space_hub")
    recordings = importlib.import_module("api.recordings")
    marker = tmp_path / "space_hub" / "Spaceship HUD.dc.html"
    monkeypatch.setattr(discovery, "SPACE_HUB_MARKER", marker)
    monkeypatch.setattr(
        recordings._recorder,
        "get_recording",
        lambda sid: {"meta": {}, "open": False, "lines": []},
    )

    absent = asyncio.run(_get_all(appmod.app, _PAGE_PATHS))
    assert all(response.status_code == 200 for response in absent)
    assert all(
        _hub_link(response)["href"] == "/space-hub"
        and _hub_link(response)["data-installed"] == "false"
        for response in absent
    )

    marker.parent.mkdir()
    marker.write_text("definite HUD marker", encoding="utf-8")
    present = asyncio.run(_get_all(appmod.app, _PAGE_PATHS))
    assert all(response.status_code == 200 for response in present)
    assert all(
        _hub_link(response)["href"] == "/space-hub"
        and _hub_link(response)["data-installed"] == "true"
        for response in present
    )


def test_absent_package_renders_the_ship_page_with_only_the_website_link(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    discovery = importlib.import_module("runtime.space_hub")
    monkeypatch.setattr(discovery, "SPACE_HUB_MARKER", tmp_path / "missing" / "Spaceship HUD.dc.html")

    response = asyncio.run(_get_all(appmod.app, ("/space-hub",)))[0]
    assert response.status_code == 200
    assert 'data-state="absent"' in response.text
    assert "See the whole crew" in response.text
    assert "Twelve formations" in response.text
    assert "Sold separately" in response.text
    assert "https://agentobservatory.pages.dev/space-hub" in response.text
    assert "/static/observatory_art/space_hub_ship.webp" in response.text
    assert "lorem" not in response.text.lower()
    assert connector.SPACE_HUB_URL not in response.text
    # Nothing here can start an add-on that is not on the disk, and the ship is the only art.
    assert 'id="hub-start"' not in response.text
    assert "/space-hub/start" not in response.text
    assert discovery.space_hub_start_command() not in response.text
    assert "hub-node" not in response.text
    assert "hub-core" not in response.text


def test_installed_package_redirects_only_when_bridge_answers(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    discovery = importlib.import_module("runtime.space_hub")
    marker = tmp_path / "space_hub" / "Spaceship HUD.dc.html"
    marker.parent.mkdir()
    marker.write_text("definite HUD marker", encoding="utf-8")
    monkeypatch.setattr(discovery, "SPACE_HUB_MARKER", marker)

    async def down():
        return False

    monkeypatch.setattr(connector, "_bridge_reachable", down)
    response = asyncio.run(_get_all(appmod.app, ("/space-hub",)))[0]
    assert response.status_code == 200
    assert "bridge offline" in response.text.lower()
    assert 'id="hub-start"' in response.text
    # The Start button does this job; the command only appears once a start has failed.
    assert discovery.space_hub_start_command() not in response.text
    assert 'id="hub-copy"' not in response.text
    assert "hubctl start" not in response.text

    async def up():
        return True

    monkeypatch.setattr(connector, "_bridge_reachable", up)
    response = asyncio.run(_get_all(appmod.app, ("/space-hub",)))[0]
    assert response.status_code == 302
    assert response.headers["location"] == "http://127.0.0.1:8787"


def test_start_returns_404_when_addon_not_installed(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    discovery = importlib.import_module("runtime.space_hub")
    monkeypatch.setattr(
        discovery, "SPACE_HUB_MARKER", tmp_path / "missing" / "Spaceship HUD.dc.html"
    )
    popen = mock.Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)

    response = asyncio.run(_post(appmod.app, "/space-hub/start"))
    assert response.status_code == 404
    popen.assert_not_called()


def test_start_redirects_without_spawning_when_bridge_already_answers(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    _install_marker(tmp_path, monkeypatch)

    async def up():
        return True

    monkeypatch.setattr(connector, "_bridge_reachable", up)
    popen = mock.Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)

    response = asyncio.run(_post(appmod.app, "/space-hub/start"))
    assert response.status_code == 302
    assert response.headers["location"] == "/space-hub"
    popen.assert_not_called()


def test_start_spawns_hubctl_serve_start_when_bridge_down(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    _install_marker(tmp_path, monkeypatch)

    async def down():
        return False

    monkeypatch.setattr(connector, "_bridge_reachable", down)
    monkeypatch.setattr(connector, "_START_POLL_DEADLINE", 0.0)
    popen = mock.Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)

    response = asyncio.run(_post(appmod.app, "/space-hub/start"))
    assert response.status_code == 200
    assert "bridge offline" in response.text.lower()
    assert "did not answer" in response.text
    assert importlib.import_module("runtime.space_hub").space_hub_start_command() in response.text
    assert 'id="hub-copy"' in response.text
    popen.assert_called_once()
    argv, cwd = importlib.import_module("runtime.space_hub").space_hub_start_spawn()
    assert popen.call_args.args[0] == argv
    assert popen.call_args.kwargs["cwd"] == str(cwd)
    assert popen.call_args.kwargs.get("shell") is None
    assert popen.call_args.kwargs.get("stdout") is subprocess.DEVNULL
    assert popen.call_args.kwargs.get("stderr") is subprocess.DEVNULL


def test_start_redirects_once_the_spawned_bridge_answers(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    _install_marker(tmp_path, monkeypatch)
    answers = iter([False, True])

    async def comes_up():
        return next(answers)

    monkeypatch.setattr(connector, "_bridge_reachable", comes_up)
    monkeypatch.setattr(connector, "_START_POLL_INTERVAL", 0.0)
    monkeypatch.setattr(subprocess, "Popen", mock.Mock())

    response = asyncio.run(_post(appmod.app, "/space-hub/start"))
    assert response.status_code == 302
    assert response.headers["location"] == "/space-hub"


def test_start_spawn_uses_the_sh_door_on_posix(tmp_path, monkeypatch):
    discovery = importlib.import_module("runtime.space_hub")
    marker = _install_marker(tmp_path, monkeypatch)
    for platform in ("linux", "darwin"):
        monkeypatch.setattr(discovery.sys, "platform", platform)
        argv, cwd = discovery.space_hub_start_spawn()
        assert argv == [str(marker.parent / "bin" / "hubctl"), "serve", "start"]
        assert cwd == marker.parent.parent
        assert discovery.space_hub_start_command() == "space_hub/bin/hubctl serve start"


def test_start_spawn_skips_the_sh_door_on_windows(tmp_path, monkeypatch):
    discovery = importlib.import_module("runtime.space_hub")
    marker = _install_marker(tmp_path, monkeypatch)
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    argv, cwd = discovery.space_hub_start_spawn()
    assert argv == [discovery.sys.executable, "-m", "engines.common.hubctl", "serve", "start"]
    assert cwd == marker.parent
    assert "bin/hubctl" not in discovery.space_hub_start_command()
    assert "engines.common.hubctl serve start" in discovery.space_hub_start_command()


def test_offline_page_shows_only_the_ship_from_the_main_repo(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    _install_marker(tmp_path, monkeypatch)

    async def down():
        return False

    monkeypatch.setattr(connector, "_bridge_reachable", down)
    response = asyncio.run(_get_all(appmod.app, ("/space-hub",)))[0]
    assert "/static/observatory_art/space_hub_ship.webp" in response.text
    assert "orb-node" not in response.text and "hex-core" not in response.text
    root = Path(__file__).resolve().parents[1]
    assert (root / "static" / "observatory_art" / "space_hub_ship.webp").is_file()


def test_start_spawn_failure_rerenders_offline_card_with_reason(tmp_path, monkeypatch):
    appmod = importlib.import_module("app")
    connector = importlib.import_module("api.space_hub")
    _install_marker(tmp_path, monkeypatch)

    async def down():
        return False

    monkeypatch.setattr(connector, "_bridge_reachable", down)
    popen = mock.Mock(side_effect=OSError(13, "Permission denied"))
    monkeypatch.setattr(subprocess, "Popen", popen)

    response = asyncio.run(_post(appmod.app, "/space-hub/start"))
    assert response.status_code == 200
    assert "bridge offline" in response.text.lower()
    assert "Automatic start failed" in response.text
    assert importlib.import_module("runtime.space_hub").space_hub_start_command() in response.text
    assert 'id="hub-copy"' in response.text
    assert "Traceback" not in response.text
    popen.assert_called_once()


def test_connector_modules_never_import_paid_space_hub_package():
    root = Path(__file__).resolve().parents[1]
    pattern = re.compile(r"^\s*(?:from|import)\s+space_hub\b", re.MULTILINE)
    for rel in ("api/space_hub.py", "runtime/space_hub.py"):
        source = (root / rel).read_text(encoding="utf-8")
        assert pattern.search(source) is None, rel
