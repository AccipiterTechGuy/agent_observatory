"""api.research — the Research page: browse, read, edit, delete and drop-in .md files.

Moved verbatim out of ``app.py`` (A7, architecture refactor), which re-exports
``_REPO_ROOT``, ``_RESEARCH_ROOTS`` and the ``_research_*`` helpers so those names
stay reachable under their original ``app.<name>`` spelling. Mount with::

    from api.research import research_router
    app.include_router(research_router)

The one category here is the operator's research corpus: the ``/research`` page plus
``/api/research/{tree,file,delete,upload}``. Every path a client sends is jailed to the
configured roots (``_RESEARCH_ROOTS``) by ``_research_resolve_file`` /
``_research_resolve_deletable``, which fully resolve the path so ``..``, an absolute
path and a symlink escape are all rejected.

The observer core stays read-only: the save/delete/upload routes perform NO filesystem
write themselves — they jail the path and delegate the mutation to the ``research_store``
sibling module (never scanned), exactly as the gallery routes delegate to ``gallery_store``.
The lazy ``import research_store`` inside those handlers is preserved exactly as it was in
app.py: a broken store must never abort startup.

App-local state comes from ``runtime.state`` (A3): ``templates``/``_asset_v`` for the page
render, imported as MODULE-level names so a test patching ``app.templates`` and a handler
here still see one object.

NOTE for anyone patching the roots in a test: the handlers read the MODULE-level
``_REPO_ROOT``/``_RESEARCH_ROOTS`` at call time, so the bindings that matter are
``api.research._REPO_ROOT`` / ``api.research._RESEARCH_ROOTS`` (patching ``app._REPO_ROOT``
rebinds only the re-export and the routes will not see it) — tests/test_research_page.py
patches this module.

DO NOT TOUCH (§6.11 of docs/archive/PLAN_ARCH_REFACTOR.md): ``_parse_multipart`` is a deliberate
hand-rolled, stdlib-only multipart parser — the agent_observatory deps do NOT include
``python-multipart``. It moves VERBATIM; swapping it is a behavior-change card of its own.

This module is INSIDE the startup self-check's scanned set (``api/`` is scanned since A1)
and stays green: no write-AST is introduced here.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from runtime.state import _asset_v, templates

log = logging.getLogger("agent_observatory")

# The package root (the dir that holds ``app.py``). This file lives at
# ``<pkg_root>/api/research.py``, so two parents up is the package root — the same
# value as ``app._PKG_ROOT``, which is what the research roots hang off of.
_PKG_ROOT = Path(__file__).resolve().parent.parent

research_router = APIRouter()


# ---------------------------------------------------------------------------
# Research page — read-only browser + markdown reader for the project's research
# .md files. Serves ONLY .md files from a fixed allow-list of source roots (below),
# each resolved + verified so a request can never escape a root via ``..``, an
# absolute path, or a symlink. No write surface of any kind.
# ---------------------------------------------------------------------------
_REPO_ROOT = _PKG_ROOT.parent

# The ONE place research source roots are configured — add a dict here to expose
# another tree later. Three scan modes, picked by root type:
#   - "grouped" : one entry per ``<slug>_research_<date>`` subdir (research-crew sessions)
#   - "flat"    : .md files directly under the root (recursive, sorted)
#   - "hub"     : one group per IMMEDIATE subfolder + a "(loose)" group for .md sitting
#                 directly in the root (operator's personal Research_main/ drop target)
# The drag-drop upload route (/api/research/upload) is gated to ``hub`` roots only.
# All roots currently live under the repo root, so the repo-relative path doubles as
# the opaque file id round-tripped through /api/research/file.
_RESEARCH_ROOTS = [
    {"key": "research_crew", "label": "Research Crew Sessions",
     "path": _REPO_ROOT / "Research_from_Crew", "grouped": True},
    {"key": "research_main", "label": "Research Main",
     "path": _REPO_ROOT / "Research_main", "hub": True},
]


def _research_roots_resolved():
    """(root_dict, resolved_base_path) for every configured root that resolves.

    A root that cannot be resolved (bad mount / permission) is skipped rather than
    aborting the whole listing."""
    out = []
    for root in _RESEARCH_ROOTS:
        try:
            out.append((root, root["path"].resolve()))
        except OSError:
            continue
    return out


def _research_rel(p: Path) -> str:
    """Repo-relative POSIX path of ``p`` — the opaque id the client sends back to
    /api/research/file."""
    return p.resolve().relative_to(_REPO_ROOT).as_posix()


def _research_md_sort_key(label: str):
    """Case-insensitive sort that pins an index file (``00_INDEX.md``) to the top."""
    low = label.lower()
    is_index = low.startswith("00_index") or low.startswith("index")
    return (0 if is_index else 1, low)


def _research_scan_flat(base: Path):
    """Every .md under ``base`` (recursive) as {path,label,name}; index file first."""
    files = []
    for p in base.rglob("*.md"):
        try:
            if not p.is_file():
                continue
            files.append({
                "path": _research_rel(p),
                "label": p.relative_to(base).as_posix(),
                "name": p.name,
            })
        except (OSError, ValueError):
            continue
    files.sort(key=lambda f: _research_md_sort_key(f["label"]))
    return files


def _research_scan_sessions(base: Path):
    """Research-crew sessions: one entry per ``<slug>_research_<date>`` subdir,
    newest first, each with its per-agent research.md + synthesis .md files."""
    sessions = []
    try:
        entries = [e for e in os.scandir(base) if e.is_dir()]
    except OSError:
        return sessions
    for e in entries:
        sess_dir = Path(e.path)
        slug, marker, date = e.name.rpartition("_research_")
        if not marker:            # name had no _research_ marker
            slug, date = e.name, ""
        files = []
        try:
            for p in sess_dir.rglob("*.md"):
                try:              # per file: one bad entry must not drop every file after it
                    if not p.is_file():
                        continue
                    files.append({
                        "path": _research_rel(p),
                        "label": p.relative_to(sess_dir).as_posix(),
                        "name": p.name,
                    })
                except (OSError, ValueError) as exc:
                    log.debug("research listing skipped %s (%s)", p, exc)
        except (OSError, ValueError):
            pass
        if not files:
            continue
        files.sort(key=lambda f: f["label"].lower())
        sessions.append({"name": e.name, "slug": slug, "date": date,
                         "path": _research_rel(sess_dir), "files": files})
    # newest first — the date suffix sorts lexicographically (YYYY-MM-DD_HHMMSS)
    sessions.sort(key=lambda s: (s["date"], s["name"]), reverse=True)
    return sessions


def _research_scan_hub(base: Path):
    """Personal-research HUB: one group per IMMEDIATE subfolder of ``base`` (each
    holding its .md files, recursively), PLUS one "(loose)" group for .md files
    sitting directly in ``base``. This is the layout the operator gets when drag-dropping a
    folder (``Voice_playback_research/`` becomes one group) or a single .md file
    (lands under loose).

    Empty subfolders are skipped — a subfolder only earns a group if it has at
    least one .md (recursively). Groups are sorted alphabetically with the
    "(loose)" group pinned LAST (it is the catch-all, so the named folders come
    first in the reader)."""
    groups = []
    try:
        entries = list(os.scandir(base))
    except OSError:
        return groups

    loose_files = []
    for e in entries:
        if e.is_file() and e.name.lower().endswith(".md"):
            try:
                loose_files.append({
                    "path": _research_rel(Path(e.path)),
                    "label": e.name,
                    "name": e.name,
                })
            except (OSError, ValueError):
                continue

    for e in entries:
        if not e.is_dir():
            continue
        subdir = Path(e.path)
        files = []
        try:
            for p in subdir.rglob("*.md"):
                if not p.is_file():
                    continue
                try:
                    files.append({
                        "path": _research_rel(p),
                        "label": p.relative_to(subdir).as_posix(),
                        "name": p.name,
                    })
                except (OSError, ValueError):
                    continue
        except OSError:
            continue
        if not files:
            continue
        files.sort(key=lambda f: _research_md_sort_key(f["label"]))
        groups.append({"name": e.name, "slug": e.name,
                       "path": _research_rel(subdir), "files": files})

    if loose_files:
        loose_files.sort(key=lambda f: _research_md_sort_key(f["label"]))
        groups.append({"name": "(loose)", "slug": "(loose)", "files": loose_files})

    # Alphabetical by name, but "(loose)" pinned to the end.
    groups.sort(key=lambda g: (g["name"] == "(loose)", g["name"].lower()))
    return groups


def _research_resolve_file(rel: str):
    """Resolve a client-supplied path to a real .md file inside an allowed root, or
    None. Guards against ``..``, absolute paths, non-.md, and symlink escapes: the
    path is fully resolved (following symlinks) and must live under a resolved root."""
    if not rel or "\x00" in rel:
        return None
    try:
        # Join under the repo root; an absolute ``rel`` would override the join, but
        # the containment check below still rejects anything outside a root.
        p = (_REPO_ROOT / rel).resolve()
    except OSError:
        return None
    if p.suffix.lower() != ".md":
        return None
    for _root, base in _research_roots_resolved():
        try:
            p.relative_to(base)
        except ValueError:
            continue
        if p.is_file():
            return p
    return None


def _research_resolve_deletable(rel: str):
    """Resolve a client path to a DELETABLE research item (a folder, or a text file) inside an allowed
    root, or None. Guards ``..`` / absolute / symlink escapes, and REFUSES a root itself (only items
    *within* a root can be deleted).

    The jail judges the entry that will actually be REMOVED: the real (resolved) parent directory
    plus the final name, unresolved. The old check resolved the WHOLE path but then handed back the
    unresolved link when the last component was a symlink — so any symlink outside every root (an
    absolute path, or ``Root/../elsewhere/link``) that merely POINTED into a root passed, and the
    link outside was deleted (security audit 2026-11-14, item 7). Now:

    * the entry (real parent + name) must sit strictly inside a root;
    * if it is a symlink, it is returned as-is and only the link is removed — wherever it points;
    * otherwise it is its own real path, and must be a folder or a text file.
    """
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    lexical = _REPO_ROOT / rel
    try:
        if lexical.name in ("", ".", ".."):      # "Root/sub/.." / "/" name no entry of their own
            entry = lexical.resolve()
        else:
            entry = lexical.parent.resolve() / lexical.name
        is_link = entry.is_symlink()
    except OSError:
        return None
    for _root, base in _research_roots_resolved():
        try:
            rel_to = entry.relative_to(base)
        except ValueError:
            continue
        if rel_to == Path("."):          # the root directory itself — never deletable
            return None
        if is_link:
            # The LINK lives inside the root: research_store.delete unlinks it, never its target
            # (rmtree'ing the resolved target was the bug before that).
            return entry
        if entry.is_dir() or (entry.is_file()
                              and entry.suffix.lower() in (".md", ".txt", ".markdown")):
            return entry
    return None


@research_router.get("/research", response_class=HTMLResponse)
async def research_page(request: Request):
    """Research page: browse + read the project's research .md files (read-only)."""
    try:
        return templates.TemplateResponse(
            request, "research.html", {"asset_v": _asset_v()},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("research page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>research template unavailable</p>",
            status_code=200,
        )


@research_router.get("/api/research/tree")
async def api_research_tree():
    """Grouped listing of every research .md file across the configured roots.

    A missing root (e.g. Research_main absent in a worktree) yields an empty group
    rather than an error, so the page always renders. The tree's ``kind`` field
    tells the client which scan mode produced the group (sessions | flat | hub);
    the frontend uses it to know whether the drop zone is meaningful (hub only)
    and how to render the children."""
    def _build():
        groups = []
        for root in _RESEARCH_ROOTS:
            base = root["path"]
            try:
                present = base.is_dir()
            except OSError:
                present = False
            kind = ("hub" if root.get("hub")
                    else ("grouped" if root.get("grouped") else "flat"))
            g = {"key": root["key"], "label": root["label"],
                 "kind": kind, "present": present,
                 "sessions": [], "groups": [], "files": []}
            if present:
                try:
                    if kind == "grouped":
                        g["sessions"] = _research_scan_sessions(base)
                    elif kind == "hub":
                        g["groups"] = _research_scan_hub(base)
                    else:
                        g["files"] = _research_scan_flat(base)
                except Exception as exc:  # noqa: BLE001
                    log.warning("research scan failed for %s (%s)", base, exc)
            groups.append(g)
        return {"ok": True, "groups": groups}

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/research/tree failed (%s)", exc)
        data = {"ok": False, "error": str(exc), "groups": []}
    return JSONResponse(data)


@research_router.get("/api/research/file")
async def api_research_file(path: str = ""):
    """Return the text of ONE research .md file (read-only). 403 on any path that
    escapes the configured roots or isn't a .md file."""
    def _build():
        p = _research_resolve_file(path)
        if p is None:
            return None
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            st = p.stat()
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        # mtime + size travel with the content: the editor round-trips mtime as a
        # stale-write token on save, and refuses to open a file above the size cap.
        return {"ok": True, "path": _research_rel(p), "name": p.name,
                "content": text, "mtime": st.st_mtime, "size": st.st_size}

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/research/file failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "read failed"}, status_code=500)
    if data is None:
        return JSONResponse({"ok": False, "error": "not allowed"}, status_code=403)
    return JSONResponse(data, status_code=200 if data.get("ok") else 500)


@research_router.post("/api/research/file")
async def api_research_file_save(request: Request):
    """Save edited text back to ONE research .md file (edit-EXISTING only — no
    create/delete/rename). Body: ``{path, content, base_mtime}``.

    The observer core stays read-only: this handler performs NO filesystem write
    itself. It jails ``path`` with the SAME ``_research_resolve_file`` guard the
    read route uses (403 outside the roots / non-.md), then delegates the atomic
    write to the ``research_store`` sibling module (never scanned by the read-only
    self-check), exactly as the gallery routes delegate to ``gallery_store``.
    409 when the file changed under the editor; 413 when the payload exceeds the
    size cap; 400 on a malformed body."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid body"}, status_code=400)
    path = body.get("path", "")
    content = body.get("content")
    base_mtime = body.get("base_mtime")
    if not isinstance(content, str):
        return JSONResponse({"ok": False, "error": "content must be a string"},
                            status_code=400)

    def _save():
        p = _research_resolve_file(path)
        if p is None:
            return ("forbidden", "not allowed")
        import research_store as rstore  # lazy: a broken store can never abort startup
        try:
            res = rstore.save(p, content, base_mtime)
        except rstore.StaleWrite as exc:
            return ("stale", str(exc))
        except rstore.TooLarge as exc:
            return ("toolarge", str(exc))
        except rstore.ResearchStoreError as exc:
            return ("bad", str(exc))
        except OSError as exc:
            return ("bad", str(exc))
        return ("ok", {"path": _research_rel(p), "name": p.name,
                       "mtime": res["mtime"], "size": res["size"]})

    try:
        kind, payload = await asyncio.to_thread(_save)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/research/file save failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "save failed"}, status_code=500)

    if kind == "forbidden":
        return JSONResponse({"ok": False, "error": payload}, status_code=403)
    if kind == "stale":
        return JSONResponse({"ok": False, "error": payload}, status_code=409)
    if kind == "toolarge":
        return JSONResponse({"ok": False, "error": payload}, status_code=413)
    if kind == "bad":
        return JSONResponse({"ok": False, "error": payload}, status_code=400)
    payload["ok"] = True
    return JSONResponse(payload, status_code=200)


@research_router.post("/api/research/delete")
async def api_research_delete(request: Request):
    """Delete a research folder (recursively) or a single text file. The route JAILS the path (must be
    inside a research root, never a root itself) then delegates the actual removal to the
    ``research_store`` sibling (app.py performs no filesystem mutation)."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    rel = body.get("path") if isinstance(body, dict) else None
    target = _research_resolve_deletable(rel if isinstance(rel, str) else "")
    if target is None:
        return JSONResponse(
            {"ok": False, "error": "path is not a deletable item inside a research root"},
            status_code=400)

    def _delete():
        import research_store as rstore  # lazy: a broken store can never abort startup
        return rstore.delete(target)

    try:
        return JSONResponse(await asyncio.to_thread(_delete))
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/research/delete failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "delete failed"}, status_code=500)


# ---------------------------------------------------------------------------
# Drag-drop upload (Research Main hub)
# ---------------------------------------------------------------------------
# A small stdlib-only multipart parser — the agent_observatory deps do NOT
# include ``python-multipart`` (that lives in ``voice/requirements.txt`` for the
# STT sidecar only). The browser drops one or more files / a folder onto the
# page; the JS slices them into a ``multipart/form-data`` body where EACH part
# is a file with ``Content-Disposition: form-data; name="file"; filename="..."``
# + an ``X-Rel-Path:`` header carrying the browser-supplied relative subpath
# (``webkitRelativePath`` for folder drops, the bare name for single drops).
#
# This route ONLY serves the personal ``Research_main/`` hub — never
# ``Research_from_Crew/`` (the crew writes there itself, via its OWN engine).
# Every part is delegated to ``research_store.upload`` for the actual disk
# write + path jail; this handler does NO filesystem mutation itself (it
# therefore does NOT need to be a sibling module — the body-parsing work is
# also no mutation).
_MAX_UPLOAD_BYTES = 8 * 1024 * 1024   # 8 MiB — drop a few .md files at once, comfortably


def _research_hub_root():
    """Resolve the (single) configured hub root or None. There is exactly one
    personal hub — the brief makes ``Research_main/`` the drag-drop target."""
    for root in _RESEARCH_ROOTS:
        if root.get("hub"):
            try:
                return root["path"].resolve()
            except OSError:
                return None
    return None


def _parse_multipart(body: bytes, boundary: str):
    """Minimal stdlib multipart/form-data parser. Returns a list of
    ``(headers_dict, content_bytes)`` for every non-empty part.

    The format (RFC 7578): the body opens with ``--boundary\r\n``, then each
    part is ``headers\r\n\r\nbody``, separated by ``\r\n--boundary\r\n``, and
    closes with ``\r\n--boundary--\r\n``. We split on the boundary line
    (separator OR closing ``--``) and then pull headers/body apart per part.
    Empty chunks (preamble, trailing junk) are dropped."""
    boundary_bytes = boundary.encode("latin-1")
    if not boundary_bytes:
        return []
    # Match either the separator ``\r\n--boundary\r\n`` OR the closing
    # ``\r\n--boundary--\r\n``. The body opens with ``--boundary\r\n`` (no
    # preceding CRLF) — we prepend one so every part line is captured by the
    # same regex.
    sep_re = re.compile(
        b"\r\n--" + re.escape(boundary_bytes) + b"(?:--)?\r\n")
    chunks = sep_re.split(b"\r\n" + body)
    parts: list = []
    for chunk in chunks:
        # First chunk may carry the opening boundary's tail (``Content-Disposition: ...\r\n\r\nbody``
        # since we prepended a single ``\r\n``). The preamble, if any, is the
        # text BEFORE the first CRLF — drop it.
        # Heuristic: drop the chunk if it doesn't contain a header/body separator.
        sep = b"\r\n\r\n"
        idx = chunk.find(sep)
        if idx < 0:
            continue
        head, content = chunk[idx + len(sep):], b""
        # Everything BEFORE the separator is preamble (any chars before the
        # first CRLF that lands on ``\r\n--boundary`` line) — but since the
        # regex already split those out, the remaining ``head`` IS the header
        # block. Re-split:
        head = chunk[:idx]
        content = chunk[idx + len(sep):]
        if not head and not content:
            continue
        headers: dict = {}
        for line in head.split(b"\r\n"):
            if b":" in line:
                k, _, v = line.partition(b":")
                headers[k.decode("latin-1").strip().lower()] = v.strip().decode("latin-1")
        parts.append((headers, content))
    return parts


def _extract_upload_parts(headers: dict, content: bytes):
    """From one parsed multipart part, return either ``(rel_path, content_bytes)``
    for a file part, or ``None`` for a non-file part we silently skip.

    The browser sends a header ``X-Rel-Path`` on every file part (the relative
    subpath the UI computed — ``webkitRelativePath`` for folder drops, the bare
    ``file.name`` for single drops). A missing X-Rel-Path on a part with a
    ``filename`` is treated as an upload of that bare filename."""
    disp = headers.get("content-disposition", "")
    if "form-data" not in disp.lower():
        return None
    # Pull filename=...
    fn = None
    for piece in disp.split(";"):
        piece = piece.strip()
        if piece.lower().startswith("filename="):
            v = piece[9:].strip()
            if v.startswith('"') and v.endswith('"') and len(v) >= 2:
                v = v[1:-1]
            fn = v
    if not fn:
        return None                          # non-file form field — skip
    rel = headers.get("x-rel-path", "").strip() or fn
    return (rel, content)


@research_router.post("/api/research/upload")
async def api_research_upload(request: Request):
    """Drag-drop upload → ``Research_main/``. Multipart body: each part is a
    file (``Content-Disposition: form-data; name=file; filename=…`` + an
    ``X-Rel-Path`` header carrying the browser's relative subpath, e.g.
    ``"Voice_playback_research/00_INDEX.md"`` for a folder drop).

    Response: ``{"ok": true, "written": [<repo-relative POSIX path>, ...],
    "rejected": [{"path", "reason"}, ...], "hub": "Research_main"}``.
    400 on a malformed body; 413 when the request body exceeds the cap; 403
    when no hub root is configured (shouldn't happen — every install has one)."""
    ctype = request.headers.get("content-type", "")
    ctype_low = ctype.lower()
    if not ctype_low.startswith("multipart/form-data"):
        return JSONResponse(
            {"ok": False, "error": "expected multipart/form-data"}, status_code=400)
    # Pull ``boundary=…`` out (may be quoted).
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;\s]+))", ctype, re.IGNORECASE)
    if not m:
        return JSONResponse(
            {"ok": False, "error": "missing multipart boundary"}, status_code=400)
    boundary = m.group(1) or m.group(2)

    # The cap holds on the declared Content-Length AND on the bytes actually streamed: a chunked
    # body (no Content-Length) used to be buffered whole by request.body() before its length was
    # looked at (security audit 2026-11-14, item 7) — read_capped stops reading past the cap.
    from api.upload_body import BodyTooLarge, read_capped
    try:
        body = await read_capped(request, _MAX_UPLOAD_BYTES)
    except BodyTooLarge as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=413)

    hub_root = _research_hub_root()
    if hub_root is None:
        return JSONResponse(
            {"ok": False, "error": "no hub root configured"}, status_code=403)

    raw_parts = _parse_multipart(body, boundary)
    if not raw_parts:
        return JSONResponse(
            {"ok": False, "error": "no parts in multipart body"}, status_code=400)

    parts: list = []
    for headers, content in raw_parts:
        item = _extract_upload_parts(headers, content)
        if item is None:
            continue
        parts.append(item)

    if not parts:
        return JSONResponse(
            {"ok": False, "error": "no file parts in multipart body"}, status_code=400)

    def _do():
        import research_store as rstore  # lazy: a broken store can never abort startup
        return rstore.upload(hub_root, parts)

    try:
        result = await asyncio.to_thread(_do)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/research/upload failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "upload failed"}, status_code=500)

    # Translate hub-relative paths to the repo-relative id scheme the client uses
    # elsewhere (``Research_main/<hub-rel>``).
    written_repo = ["Research_main/" + p.replace("\\", "/") for p in result["written"]]
    rejected_repo = [{"path": "Research_main/" + (item["path"] or "").replace("\\", "/"),
                      "reason": item["reason"]} for item in result["rejected"]]
    return JSONResponse({"ok": True, "hub": "Research_main",
                         "written": written_repo, "rejected": rejected_repo,
                         "count_written": len(written_repo),
                         "count_rejected": len(rejected_repo)},
                        status_code=200)
