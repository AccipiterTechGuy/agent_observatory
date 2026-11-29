"""The avatar pages' CSP follows what each served page actually loads (security audit item 7).

Third audit, 2026-11-15 (MAC-042): ``AVATAR_PAGE_CSP`` said it kept ``'unsafe-eval'`` and ``blob:``
so that the retained legacy avatar (``/head_animator/lumencore_avatar.html``, the rollback target,
and its ``versions/`` copy) keeps working, yet it blocked the two scripts that page loads from
unpkg (React, ReactDOM): in WebKit the page showed ``[bundle] error`` and never booted. And the live
avatar (``shell_lab/lumencore_avatar_v2.html``) got those two concessions without needing either.

These tests take every HTML page ``/head_animator`` serves on the REAL tree, read what it loads
(for a bundled page, out of its own ``__bundler`` manifest and template), and compare that with the
CSP the app actually answers with:

  * a bundled page: every network script it can load is in ``script-src`` by FULL PATH (no bare
    CDN host), ``blob:`` is there because its scripts are unpacked into ``blob:`` URLs, and
    ``'unsafe-eval'`` is there only because its runtime compiles with ``new Function``;
  * any other page: every ``<script src>`` is this origin's, and it gets the plain page policy —
    no ``'unsafe-eval'``, no ``blob:`` script.
"""
from __future__ import annotations

import base64
import gzip
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_mod
from api import gcg_gallery
from runtime import security_headers

HEAD_DIR = Path(gcg_gallery._HEAD_ANIMATOR_DIR)
#: A fallback in the legacy page's ensureGLTF() that is NOT allowed, and why.
NOT_ALLOWED = {
    "https://threejs.org/examples/js/loaders/GLTFLoader.js":
        "unversioned (whatever threejs.org serves today) and answers 404 since three r148",
}


def _served_pages():
    pages = []
    for path in sorted(HEAD_DIR.rglob("*.html")):
        rel = path.relative_to(HEAD_DIR).as_posix()
        kind = gcg_gallery._head_asset_type(rel)
        if kind and kind[1]:
            pages.append(rel)
    return pages


PAGES = _served_pages()


def _directives(csp):
    out = {}
    for part in csp.split(";"):
        words = part.split()
        if words:
            out[words[0]] = words[1:]
    return out


@pytest.fixture(scope="module")
def client():
    return TestClient(app_mod.app)


def _bundle(html):
    """(decoded manifest texts by uuid, template html) of a ``__bundler`` page, or None."""
    manifest = re.search(r'<script type="__bundler/manifest"[^>]*>(.*?)</script>', html, re.S)
    if not manifest:
        return None
    files = {}
    for uuid, entry in json.loads(manifest.group(1)).items():
        raw = base64.b64decode(entry["data"])
        if entry.get("compressed"):
            raw = gzip.decompress(raw)
        if "javascript" in entry.get("mime", ""):
            files[uuid] = raw.decode("utf-8", "replace")
    template = re.search(r'<script type="__bundler/template"[^>]*>(.*?)</script>', html, re.S)
    return files, json.loads(template.group(1))


def _network_scripts(files, template):
    """Every script URL the bundled page can load from the network."""
    urls = set()
    for code in files.values():
        consts = dict(re.findall(r'var (REACT_URL|REACT_DOM_URL|BABEL_URL) = "([^"]+)"', code))
        if consts:
            urls.update((consts["REACT_URL"], consts["REACT_DOM_URL"]))
            # Babel: only for an x-import of jsx, and the template has none (checked below)
    match = re.search(r"ensureGLTF\(\)\{.*?const urls = \[(.*?)\]", template, re.S)
    assert match, "ensureGLTF's URL list moved: re-read what the page loads"
    urls.update(re.findall(r"'(https://[^']+)'", match.group(1)))
    return urls


def test_the_avatar_pages_are_the_ones_this_file_knows():
    assert "lumencore_avatar.html" in PAGES                      # the retained rollback target
    assert "shell_lab/lumencore_avatar_v2.html" in PAGES          # the live avatar
    # The dated snapshot under versions/ is a private record; where it exists it is covered too.
    if any((HEAD_DIR / "versions").glob("*/lumencore_avatar.html")):
        assert any(p.startswith("versions/") and p.endswith("/lumencore_avatar.html") for p in PAGES)


@pytest.mark.parametrize("rel", PAGES)
def test_each_avatar_page_gets_exactly_what_it_loads(client, rel):
    html = (HEAD_DIR / rel).read_text(encoding="utf-8")
    r = client.get("/head_animator/" + rel)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    csp = _directives(r.headers["content-security-policy"])
    script_src = csp["script-src"]
    # never a bare CDN host: a host-only source would allow every package on it
    for source in script_src:
        if source.startswith("https://"):
            assert source.count("/") > 3 and not source.endswith("/"), source
    bundle = _bundle(html)
    if bundle is None:
        for src in re.findall(r'<script[^>]*\bsrc="([^"]*)"', html):
            assert not re.match(r"^(?:[a-z]+:)?//", src, re.I), (rel, src)  # this origin only
        assert script_src == ["'self'", "'unsafe-inline'"], (rel, script_src)
        assert r.headers["content-security-policy"] == security_headers.PAGE_CSP
        return
    files, template = bundle
    needed = _network_scripts(files, template)
    for url in sorted(needed):
        if url in NOT_ALLOWED:
            assert url not in script_src
        else:
            assert url in script_src, (rel, url)
    remote = {source for source in script_src if source.startswith("https://")}
    assert remote == needed - set(NOT_ALLOWED), (rel, remote ^ (needed - set(NOT_ALLOWED)))
    assert "x-import" not in template                  # so Babel never loads, and is not listed
    # its <script> tags name manifest uuids, which the bundler turns into blob: URLs
    srcs = re.findall(r'<script[^>]*\bsrc="([^"]+)"', template)
    assert srcs and set(srcs) <= set(json.loads(re.search(
        r'<script type="__bundler/manifest"[^>]*>(.*?)</script>', html, re.S).group(1)))
    assert "blob:" in script_src
    assert any("new Function(" in code for code in files.values())
    assert "'unsafe-eval'" in script_src


@pytest.mark.parametrize("path,legacy", [
    ("/head_animator/lumencore_avatar.html", True),
    ("/head_animator/versions/2026-07-03_shared_v1/lumencore_avatar.html", True),
    ("/head_animator/shell_lab/lumencore_avatar_v2.html", False),
    ("/head_animator/shell_lab/extracted/template.html", False),
    ("/head_animator/versions/lumencore_avatar.html", False),
    ("/head_animator/versions/a/b/lumencore_avatar.html", False),
    ("/head_animator/versions/../lumencore_avatar.html", False),
    ("/head_animator/heads/h1/lumencore_avatar.html", False),
    ("/lumencore_avatar.html", False),
    ("/head_animator/lumencore_avatar.htm", False),
])
def test_only_the_legacy_page_gets_the_legacy_policy(path, legacy):
    assert security_headers.is_legacy_avatar_page(path) is legacy


def test_the_not_allowed_fallback_is_really_in_the_page():
    html = (HEAD_DIR / "lumencore_avatar.html").read_text(encoding="utf-8")
    files, template = _bundle(html)
    assert set(NOT_ALLOWED) <= _network_scripts(files, template)
