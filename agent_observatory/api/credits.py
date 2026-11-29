"""api.credits — Credits / third-party licences for the voice components (read-only).

Three routes, all READ-ONLY (this module is inside the startup self-check's scanned set):

  * ``GET /credits/voice``                 — the local Credits page Settings and the
    HologramChat Station link to;
  * ``GET /api/voice/licenses``            — the same data as JSON;
  * ``GET /credits/voice/notice/{name}``   — one committed upstream licence/notice text,
    served as plain text so every link on the page works offline.

Two sources, never merged into one claim:

  * the COMMITTED notices under ``<checkout>/licenses/voice/`` (upstream licence texts, model
    cards and attribution records fetched from primary sources — see its ``SOURCES.md``);
  * the INSTALLED record ``<install>/.suite_install_logs/licenses/<component>.json`` that the
    installer (``suite_control/licenses.py``) writes after a voice tier commits: what is really
    in the venv, with the wheel-shipped licence files and the model hashes/revisions. When it
    is absent the page says so and names the command that writes it — it never guesses.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from observatory import config
from runtime.state import _asset_v, templates

log = logging.getLogger("agent_observatory")

credits_router = APIRouter()

# Committed notices travel with the checkout; the install record lives with the installation
# that owns the venvs (a train worktree reads its parent installation's record).
NOTICES_DIR = Path(config.SUITE_ROOT) / "licenses" / "voice"
RECORD_DIR = Path(config.SUITE_INSTALL_ROOT) / ".suite_install_logs" / "licenses"
REVIEW_DOC = "THIRD_PARTY_NOTICES.md"
SCHEMA = "suite-voice-licenses/v1"
COMPONENTS = (
    ("voice", "Kokoro voice + speech sidecar", "voice"),
    # Changed 2026-11-10: expose the installed ASR attribution offline too.
    ("voice-in", "NVIDIA Parakeet speech recognition", "voice-in"),
    ("gpu-tts", "Chatterbox (GPU voice cloning)", "gpu-tts"),
)
_NOTICE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_MAX_NOTICE_BYTES = 1_000_000


def _notices() -> list[dict]:
    if not NOTICES_DIR.is_dir():
        return []
    out = []
    for path in sorted(NOTICES_DIR.iterdir(), key=lambda p: p.name.lower()):
        if path.is_file() and _NOTICE_NAME.match(path.name):
            out.append({"name": path.name, "bytes": path.stat().st_size,
                        "url": f"/credits/voice/notice/{path.name}"})
    return out


def _record(component: str) -> dict | None:
    try:
        data = json.loads((RECORD_DIR / f"{component}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None


def _notice_url(path: str) -> str:
    """A record's ``licenses/voice/<file>`` reference -> the page's offline link."""
    name = Path(path).name
    return f"/credits/voice/notice/{name}" if _NOTICE_NAME.match(name) else ""


def licenses_view() -> dict:
    components = []
    for key, label, tier in COMPONENTS:
        rec = _record(key)
        item = {"component": key, "label": label, "recorded": rec is not None}
        if rec is None:
            item["status"] = ("not recorded yet — after installing, run "
                              f"`python3 suitectl.py repair --tier {tier}` to write it "
                              "(or the tier is not installed)")
        else:
            packages = rec.get("packages") or []
            for pkg in packages:
                review = pkg.get("review")
                if isinstance(review, dict):
                    review["notice_urls"] = [u for u in (_notice_url(n) for n in review.get("notices") or []) if u]
            models = rec.get("models") or []
            for model in models:
                model["notice_urls"] = [u for u in (_notice_url(n) for n in model.get("notices") or []) if u]
            item.update({
                "status": "recorded", "recorded_at": rec.get("recorded_at") or "",
                "python_version": rec.get("python_version") or "",
                "venv": rec.get("venv") or "", "lock_path": rec.get("lock_path") or "",
                "packages": packages, "models": models,
                "flagged": [p for p in packages if p.get("review")],
            })
        components.append(item)
    return {"ok": True, "components": components, "notices": _notices(),
            "notices_dir": "licenses/voice", "review": REVIEW_DOC,
            "disclaimer": "An inventory of declared licences and shipped notices, not legal "
                          "advice. What each licence asks of you is in THIRD_PARTY_NOTICES.md."}


@credits_router.get("/api/voice/licenses")
async def api_voice_licenses():
    try:
        return licenses_view()
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/voice/licenses failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@credits_router.get("/credits/voice/notice/{name}")
async def credits_voice_notice(name: str):
    if not _NOTICE_NAME.match(name or ""):
        return PlainTextResponse("no such notice", status_code=404)
    path = NOTICES_DIR / name
    # The name pattern already forbids separators; resolve() makes the containment explicit.
    if not path.is_file() or path.resolve().parent != NOTICES_DIR.resolve():
        return PlainTextResponse("no such notice", status_code=404)
    try:
        text = path.read_bytes()[:_MAX_NOTICE_BYTES].decode("utf-8", errors="replace")
    except OSError:
        return PlainTextResponse("notice unreadable", status_code=500)
    return PlainTextResponse(text)


@credits_router.get("/credits/voice", response_class=HTMLResponse)
async def credits_voice_page(request: Request):
    try:
        return templates.TemplateResponse(request, "credits_voice.html",
                                          {"view": licenses_view(), "asset_v": _asset_v()})
    except Exception as exc:  # noqa: BLE001
        log.warning("credits page render failed (%s)", exc)
        return HTMLResponse("<h1>agent observatory</h1><p>credits page unavailable</p>",
                            status_code=500)
