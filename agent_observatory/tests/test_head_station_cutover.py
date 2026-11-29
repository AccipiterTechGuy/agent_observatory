"""Regressions for the desktop Head Station web cutover (card §5, train 2026-10-21_0001).

The cutover must do three things at once, and each has previously been broken by
a well-meaning "just redirect it":

  * navigation/Settings DIRECT to the desktop product (operator ruling
    2026-10-22: the nav tab keeps the name "HologramChat" and ACTIVATES the
    desktop app; since 2026-11-14 it first asks Heads or Station, Heads first;
    the /talk default is the activation + setup page);
  * (2026-10-30, train 2026-10-30_0001) the browser product that used to stay
    reachable as a rollback is RETIRED: ``/talk?mode=web``, a stored
    ``holo.talk_mode`` and ``HOLO_TALK_MODE`` all land on the desktop page; see
    docs/train/hologramchat_voice_settings_install_2026-10/BROWSER_RETIREMENT.md;
  * the shared surface survives: head assets, galleries, /api/talk/heads, the
    session-log read and the guarded send routes are untouched.

Static/structural checks (no server), matching how this suite is written
elsewhere: parse the templates, import the modules, call the pure functions.
"""
from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))    # agent_observatory/
sys.path.insert(0, ROOT)

TEMPLATES = os.path.join(ROOT, "templates")


def _tpl(name: str) -> str:
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
        return fh.read()


# ------------------------------------------------------------------ navigation
def test_navbar_tab_keeps_its_name_and_asks_heads_or_station():
    nav = _tpl("_navbar.html")
    # name kept, href kept (modified clicks / no-JS land on the activation page),
    # and the click is taken over by the shared activation script, which asks
    # Heads or Station (operator, 2026-11-14: most people want only the heads)
    assert re.search(r'<a class="nav-link\{% if nav_active == "talk" %\} active\{% endif %\}" '
                     r'data-hologramchat="ask" aria-haspopup="dialog"[^>]*href="/talk">HologramChat</a>',
                     nav), \
        "the HologramChat tab must keep its name and open the Heads/Station pop-up"
    assert "Head Station</a>" not in nav, "the tab must not be renamed"
    assert nav.count("/static/hologramchat_tab.js") == 1


def test_settings_button_asks_heads_or_station_too():
    page = _tpl("settings.html")
    assert re.search(r'<a class="btn holo-open" href="/talk" data-hologramchat="ask"[^>]*>'
                     r'Open HologramChat</a>', page), \
        "the Settings HologramChat button must open the same Heads/Station pop-up as the tab"


def test_pick_popup_offers_heads_first_then_station_with_small_pictures():
    js = open(os.path.join(ROOT, "static", "hologramchat_tab.js"), encoding="utf-8").read()
    # "ask" opens the pop-up; a direct marker still goes straight to its target
    assert 'want === "ask"' in js and "openPicker(a)" in js
    assert "window.hologramchatActivate(want)" in js
    # Heads is listed (and marked) first, Station second
    heads, station = js.index('target: "heads"'), js.index('target: "station"')
    assert heads < station, "Heads must be the first choice in the pop-up"
    assert '(i === 0 ? " rec" : "")' in js
    # the pick activates from inside its own click, so the browser keeps the user activation
    assert "window.hologramchatActivate(c.target)" in js
    # Esc and a click outside close it
    assert '"Escape"' in js and '"pointerdown", onPickOutside' in js
    # the pictures exist and stay tiny (the pop-up must cost next to nothing)
    for name in ("heads.webp", "station.webp"):
        assert f'img: "{name}"' in js
        path = os.path.join(ROOT, "static", "hologramchat_pick", name)
        assert os.path.isfile(path), f"missing pop-up picture {name}"
        assert os.path.getsize(path) < 8 * 1024, f"{name} must stay a small thumbnail"


def test_tab_script_activates_by_link_and_proves_it_by_nonce():
    js = open(os.path.join(ROOT, "static", "hologramchat_tab.js"), encoding="utf-8").read()
    assert '"hologramchat://" + target + "?nonce="' in js
    assert "/api/head_station/status" in js and "act.confirmed" in js
    # no launch bridge in the web layer: no POST, no shell, no server-side spawn
    assert "method: \"POST\"" not in js and "method:'POST'" not in js
    assert "subprocess" not in js and "exec" not in js.lower().replace("execut", "")
    # every honest failure state is spelled out
    for needle in ("is not installed", "link handler is not registered",
                   "did not hand the link"):
        assert needle in js


def test_migration_page_is_the_desktop_launch_entry():
    page = _tpl("talk_station.html")
    for needle in ("Open HologramChat Station", "hologramchatActivate('station')",
                   "/api/heads/status",
                   "/api/heads/restart", "/api/heads/install", "install_command",
                   "Restart heads", "retired_notice"):
        assert needle in page, f"activation page must mention {needle!r}"
    # the retired browser rollback is offered nowhere on the page any more
    for gone in ("/talk?mode=web", "HOLO_TALK_MODE", "talk_mode", "hc-rollback",
                 "hs-make-web-default", "WEB_CUTOVER.md"):
        assert gone not in page, f"retired rollback affordance {gone!r} is back"
    # the retired installed copy is not offered anywhere any more
    assert "install/install.sh" not in page and "~/holo-head-station" not in page
    # nothing auto-redirects
    assert "location.replace" not in page and 'http-equiv="refresh"' not in page, \
        "a hard redirect would strand a user who has no desktop session"
    # nav partial included exactly once, like every other page
    assert page.count('{% include "_navbar.html" %}') == 1


def test_the_browser_fallback_page_is_retired():
    assert not os.path.exists(os.path.join(TEMPLATES, "talk.html")), \
        "the browser HologramChat page (talk.html) was retired on 2026-10-30"


def test_settings_has_the_surface_section_and_no_rollback_switch():
    s = _tpl("settings.html")
    assert 'data-section="holo_surface"' in s
    assert 'id="holo-station-status"' in s   # filled by settings.js from the status API
    # the browser-rollback switch and the two "Browser HologramChat rollback" sections are gone
    assert 'id="holo-talk-mode"' not in s
    assert "Browser HologramChat rollback" not in s and "mode=web" not in s
    # balanced markup: every settings-section has one header and one body
    assert (s.count('<section class="settings-section"')
            == s.count('class="section-header"')
            == s.count('<div class="section-body"'))


def test_settings_js_uses_the_status_endpoint_and_no_talk_mode():
    js = open(os.path.join(ROOT, "static", "settings.js"), encoding="utf-8").read()
    assert "function saveTalkMode" not in js and "talk_mode" not in js
    assert '"/api/head_station/status"' in js


# ------------------------------------------------------------------ backend
def test_store_has_no_talk_mode_switch_any_more():
    from operator_settings import store
    assert not hasattr(store, "effective_talk_mode")
    assert not hasattr(store, "TALK_MODES")
    assert "talk_mode" not in store._default_settings().get("holo", {})


def test_a_stored_talk_mode_is_ignored_on_load(monkeypatch, tmp_path):
    from operator_settings import store
    path = tmp_path / "operator.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    path.write_text("holo:\n  talk_mode: web\n", encoding="utf-8")
    assert "talk_mode" not in store.load()["holo"], "a pre-retirement value must not load"


def test_talk_route_selects_the_surface_without_redirecting():
    """The route branch is a render, never a 3xx: a redirect would break the
    read-only-observer contract and strand keyboard/screen-reader users."""
    src = open(os.path.join(ROOT, "api", "pages.py"), encoding="utf-8").read()
    start = src.index('async def talk_page')
    seg = src[start:start + 2600]
    assert "talk_station.html" in seg and '"talk.html"' not in seg
    assert "RedirectResponse" not in seg and "307" not in seg and "302" not in seg
    assert "effective_talk_mode" not in seg and "HOLO_TALK_MODE\"" not in seg
    # the ?mode= parameter is still ACCEPTED (old bookmarks) — it only adds the retirement notice
    assert 'mode: str = ""' in seg


def _code_only(path: str) -> str:
    """Source with docstrings/comments stripped: prose is allowed to MENTION the
    things the code must not do ("no subprocess, no writes")."""
    import ast as _ast
    import io as _io
    import tokenize as _tok
    with open(path, encoding="utf-8") as fh:
        tree = _ast.parse(fh.read())
    drop = set()
    for node in _ast.walk(tree):
        if (isinstance(node, _ast.Expr) and isinstance(node.value, _ast.Constant)
                and isinstance(node.value.value, str)):
            drop.update(range(node.lineno, node.end_lineno + 1))
    lines = open(path, encoding="utf-8").read().splitlines()
    out = [ln for i, ln in enumerate(lines, 1)
           if i not in drop and not ln.lstrip().startswith("#")]
    return "\n".join(out)


def test_head_station_status_is_read_only():
    src = _code_only(os.path.join(ROOT, "api", "head_station.py"))
    # os.kill(pid, 0) IS allowed: signal 0 is a pure liveness probe, it mutates
    # nothing. Everything that could change the machine is what must be absent.
    for forbidden in ("subprocess", "shutil", "os.remove", "os.unlink", "os.mkdir",
                      "os.replace", "unlink", "mkdir", "write_text"):
        assert not re.search(r"\b" + forbidden + r"\b", src), \
            f"{forbidden} must not appear in a read-only status API"
    # the only routes are GETs
    routes = re.findall(r"@head_station_router\.(\w+)\(", src)
    assert routes and set(routes) == {"get"}, f"non-GET route in a read-only API: {routes}"
    assert "open(" not in re.sub(r"def _read_text|def _sha256_12|with open\(path",
                                "", src), "only the two read helpers may open files"
    assert re.search(r"def status\(", src)
    assert '"/api/head_station/status"' in src
    # the retired browser entry points are only NAMED (a retirement note), never offered
    assert '"retired_browser_mode"' in src and '"rollback"' not in src


def test_rollback_documented():
    # the browser rollback is RETIRED (2026-10-30); its retirement inventory names every old door
    doc = os.path.join(ROOT, "..", "docs", "train", "hologramchat_voice_settings_install_2026-10",
                       "BROWSER_RETIREMENT.md")
    if not os.path.exists(os.path.abspath(doc)):
        import pytest
        pytest.skip("the train-run retirement inventory is an internal record that the public tree does not ship")
    text = open(os.path.abspath(doc), encoding="utf-8").read()
    for needle in ("/talk?mode=web", "HOLO_TALK_MODE", "talk_mode", "holo_tts_engine",
                   "obs.talk.voiceEngine", "obs.talk.vadSilenceMs"):
        assert needle in text, f"retirement doc must state {needle!r}"
    # how the desktop app itself is set up / restarted / rolled back lives with the package now
    readme = open(os.path.join(ROOT, "heads", "README.md"), encoding="utf-8").read()
    for needle in ("bin/heads install", "bin/heads restart", "## Rollback"):
        assert needle in readme, f"heads/README.md must state {needle!r}"
    # the rollback is an earlier revision + bin/heads restart; the legacy pet was retired as
    # the rollback (operator ruling, 2026-10-25), so its launch instructions must not return
    rollback = readme.split("## Rollback", 1)[1]
    assert "check out" in rollback and "bin/heads restart" in rollback
    assert "pet.py" not in rollback and "/home/user/prototype_a" not in rollback


def test_status_reports_handler_presentation_and_nonce_confirmation(tmp_path, monkeypatch):
    import json
    from api import head_station as hs
    monkeypatch.setattr(hs, "native_status", lambda: None)  # Linux contract on any host
    lock = tmp_path / "instance.lock"
    pres = tmp_path / "presentation.json"
    mime = tmp_path / "mimeapps.list"
    entry = tmp_path / "hologramchat-url-handler.desktop"
    monkeypatch.setattr(hs, "LOCK_PATH", str(lock))
    monkeypatch.setattr(hs, "PRESENTATION_PATH", str(pres))
    monkeypatch.setattr(hs, "MIMEAPPS_FILES", (str(mime),))
    monkeypatch.setattr(hs, "URL_HANDLER_ENTRY", str(entry))
    d = hs.status("abc123")
    assert d["running"] is False and d["presentation"] == {}
    assert d["url_handler"]["registered"] is False
    assert d["activation"] == {"nonce": "abc123", "confirmed": False}
    entry.write_text("[Desktop Entry]\nTryExec=/elsewhere/bin/desktop-head\n", encoding="utf-8")
    mime.write_text("[Default Applications]\nx-scheme-handler/hologramchat="
                    "hologramchat-url-handler.desktop\n", encoding="utf-8")
    d = hs.status("abc123")
    assert d["url_handler"]["registered"] is False, \
        "a handler that runs another copy is not THIS checkout's handler"
    assert d["url_handler"]["runs"] == "/elsewhere/bin/desktop-head"
    entry.write_text(f"[Desktop Entry]\nTryExec={hs.LAUNCHER}\n", encoding="utf-8")
    mime.write_text("[Default Applications]\nx-scheme-handler/hologramchat="
                    "hologramchat-url-handler.desktop\n", encoding="utf-8")
    lock.write_text(str(os.getpid()), encoding="utf-8")
    pres.write_text(json.dumps({"pid": os.getpid(), "mode": "station",
                                "package": hs.PACKAGE_DIR,
                                "station_mapped": True, "floaters_mapped": [],
                                "activation": {"cmd": "station", "nonce": "abc123",
                                               "source": "url"}}), encoding="utf-8")
    d = hs.status("abc123")
    assert d["url_handler"]["registered"] is True
    assert d["presentation"]["mode"] == "station"
    assert d["activation"]["confirmed"] is True
    assert hs.status("zzz999")["activation"]["confirmed"] is False
    assert hs.status("../bad")["activation"]["nonce"] == "", "malformed nonce ignored"
    # a presentation file left by ANOTHER (dead) process is never trusted
    pres.write_text(json.dumps({"pid": 1, "mode": "station",
                                "activation": {"nonce": "abc123"}}), encoding="utf-8")
    assert hs.status("abc123")["activation"]["confirmed"] is False


def test_status_says_where_the_running_heads_import_from(tmp_path, monkeypatch):
    """One copy: the status names this checkout's launcher/package and tells a running
    instance of ANOTHER copy (the retired ~/holo-head-station install) apart from this one."""
    import json
    from api import head_station as hs
    monkeypatch.setattr(hs, "native_status", lambda: None)  # Linux contract on any host
    lock, pres = tmp_path / "instance.lock", tmp_path / "presentation.json"
    desk = tmp_path / "holo-head-station.desktop"
    monkeypatch.setattr(hs, "LOCK_PATH", str(lock))
    monkeypatch.setattr(hs, "PRESENTATION_PATH", str(pres))
    monkeypatch.setattr(hs, "DESKTOP_ENTRY", str(desk))
    assert hs.LAUNCHER == os.path.join(ROOT, "bin", "heads")
    assert hs.PACKAGE_DIR == os.path.join(ROOT, "heads")
    d = hs.status()
    assert d["installed"] is False and d["launcher"] == hs.LAUNCHER
    assert d["install_command"] == hs.LAUNCHER + " install"
    assert d["restart_command"] == hs.LAUNCHER + " restart"
    desk.write_text(f"[Desktop Entry]\nExec={hs.LAUNCHER}\nTryExec={hs.LAUNCHER}\n", encoding="utf-8")
    assert hs.status()["installed"] is True and hs.status()["desktop_entry_runs"] == hs.LAUNCHER
    lock.write_text(str(os.getpid()), encoding="utf-8")
    pres.write_text(json.dumps({"pid": os.getpid(), "mode": "heads",
                                "package": "/home/x/holo-head-station/desktop_head"}), encoding="utf-8")
    d = hs.status()
    assert d["running"] and d["process"]["cmdline"], "the command line is read from /proc"
    assert d["runs_this_checkout"] is False
    pres.write_text(json.dumps({"pid": os.getpid(), "mode": "heads",
                                "package": hs.PACKAGE_DIR}), encoding="utf-8")
    assert hs.status()["runs_this_checkout"] is True


def test_native_status_confirms_nonce_only_for_a_mapped_station(monkeypatch):
    """The branch of ``status()`` a native desktop client answers through (macOS today).

    Moved here on 2026-11-11 (MAC-037) from ``heads/tests/test_native_mac_bridge.py``, where
    it sat under that file's macOS-only skip although it runs no macOS code: the client is
    stubbed at ``native_status`` and everything after it is shared. It now runs on every OS.
    """
    from api import head_station as hs
    presentation = {"mode": "station", "station_mapped": False, "activation": {"nonce": "abc123"}}
    monkeypatch.setattr(hs, "native_status", lambda: {"ok": True, "platform": "macos-native",
                                                      "presentation": dict(presentation)})
    d = hs.status("abc123")
    assert d["activation"] == {"nonce": "abc123", "confirmed": False}     # not on screen yet
    assert d["retired_browser_mode"]["retired_at"] == "2026-10-30" and "config" in d
    presentation["station_mapped"] = True
    assert hs.status("abc123")["activation"]["confirmed"] is True
    # a well-formed nonce that is not the one the app recorded is never confirmed
    assert hs.status("zzz999")["activation"] == {"nonce": "zzz999", "confirmed": False}
    # ...nor is the right one while the app is showing floating heads instead of the Station
    presentation["mode"] = "heads"
    assert hs.status("abc123")["activation"]["confirmed"] is False
    # anything that is not a nonce is dropped, never echoed back
    assert hs.status("<script>")["activation"] == {"nonce": "", "confirmed": False}
