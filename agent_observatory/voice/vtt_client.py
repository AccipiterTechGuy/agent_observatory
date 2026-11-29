"""VTT bridge — call the local transcription service (:8177) with a file PATH.

Pure stdlib (no fastapi), so it imports + unit-tests standalone in any venv. The STT sidecar
(``stt_sidecar.py``) imports this.

Two warts of the VTT service this module hides from callers:
  * its JSON ``transcript`` field is the ENTIRE ``transcript.txt`` (a header block + a
    ``TRANSCRIPT`` body + a ``TIMESTAMPED SEGMENTS`` section), NOT clean speech — so we extract
    just the spoken body (``_clean_transcript``), or the agent would receive metadata + dupes;
  * every call writes a durable corpus folder under ``<output>/<folder>`` + rebuilds INDEX.md.
    We name our temp clips ``holo-rec-*`` and best-effort delete OUR folders afterwards
    (``_cleanup_folder``, guarded to ``holo-rec-*`` under the output root) so a voice chat does
    not litter the VTT library. (The single INDEX.md rewrite per call is the service's own
    behaviour and is left alone.)
"""
import json
import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path

_VTT_PORT = os.environ.get("VTT_PORT", "8177")
VTT_TRANSCRIBE_URL = os.environ.get(
    "VTT_TRANSCRIBE_URL", f"http://127.0.0.1:{_VTT_PORT}/transcribe"
)
VTT_TIMEOUT_S = 300        # first call loads the ASR model; calls are lock-serialized server-side
VTT_WARM_URL = os.environ.get(
    "VTT_WARM_URL", f"http://127.0.0.1:{_VTT_PORT}/warm"
)
VTT_WARM_TIMEOUT_S = 180   # a cold Nemotron GPU/NeMo load can take a while; no real audio to wait on
# Transcription language sent to VTT. Since Parakeet v3 (VTT-3) the default engine is
# multilingual and detects the language INTERNALLY — a code can neither force nor verify
# anything, it is only recorded as requested/asserted metadata. So the honest default is
# "auto" (the metadata then says `auto`, never a false "en" for non-English speech). The
# old forced-"en" default guarded against WHISPER guessing Finnish on a Finnish-locale
# box; that engine was removed 2026-07-16. Override with $VTT_LANGUAGE (e.g. "en") to
# assert a code in the stored metadata instead.
VTT_LANGUAGE = os.environ.get("VTT_LANGUAGE", "auto")
# Where the VTT service writes its corpus folders (response `folder` is relative to this).
# Override with $VTT_OUTPUT_ROOT; default derived from THIS checkout's location (parents[2] =
# suite root) so a worktree-spawned sidecar writes into ITS own tree, not the main tree.
VTT_OUTPUT_ROOT = os.environ.get(
    "VTT_OUTPUT_ROOT",
    str(Path(__file__).resolve().parents[2] / "video_transformation_to_text" / "output"),
)


def _clean_transcript(raw: str) -> str:
    """Extract just the spoken text from the VTT ``transcript.txt`` format.

    Layout (writers.py): header ... ``\\nTRANSCRIPT\\n`` <rule> <body> ``\\nTIMESTAMPED SEGMENTS``
    <rule> <[ts] lines>. We take the body between the ``TRANSCRIPT`` marker and the timestamped
    section. Returns ``raw.strip()`` if the markers aren't present (unknown format), and ``""``
    for the service's "(no speech detected)" sentinel."""
    if not raw:
        return ""
    marker = "\nTRANSCRIPT\n"
    if marker not in raw:                       # "VIDEO -> TEXT TRANSCRIPT" header is NOT line-anchored, so it won't match
        return raw.strip()
    body = raw.split(marker, 1)[1]
    if "\n" in body:                            # drop the leading rule line (e.g. 88 dashes)
        first, rest = body.split("\n", 1)
        if first.strip() and set(first.strip()) <= {"-"}:
            body = rest
    body = body.split("\nTIMESTAMPED SEGMENTS", 1)[0]   # cut the timestamped section
    text = body.strip()
    return "" if text == "(no speech detected)" else text


def _cleanup_folder(folder) -> None:
    """Best-effort delete the corpus folder the VTT service created for OUR temp clip.

    Guarded HARD: only removes a directory that (a) resolves UNDER ``VTT_OUTPUT_ROOT`` (no
    traversal) and (b) whose leaf name starts with ``holo-rec-`` (our temp prefix). Never raises."""
    if not folder or not VTT_OUTPUT_ROOT:
        return
    try:
        root = Path(VTT_OUTPUT_ROOT).resolve()
        target = (root / folder).resolve()
        target.relative_to(root)                # ValueError if not under root -> bail
        if target.name.startswith("holo-rec-") and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    except (ValueError, OSError):
        return


def _model_from_transcript(raw: str) -> str:
    """Pull the VTT header's ``model : ...`` field when present."""
    for line in (raw or "").splitlines():
        k, sep, v = line.partition(":")
        if sep and k.strip().lower() == "model":
            return v.strip()
    return ""


def _infer_engine(payload: dict, raw: str) -> tuple[str, str]:
    """Return (used_engine, model_label) from VTT metadata/header.

    Older VTT builds ignore the request ``engine`` field and still return Parakeet. HoloChat must
    not silently present that as Nemotron, so we infer the actual backend from fields that exist
    today and from likely future labels.
    """
    meta = payload.get("meta") or {}
    source = str(meta.get("transcript_source") or "")
    model = _model_from_transcript(raw)
    hay = " ".join([source, model]).lower()
    if "nemotron" in hay:
        return "nemotron", model
    if "parakeet" in hay:
        return "parakeet", model
    # anything else (e.g. an OLD service still running a removed engine) is
    # reported verbatim — _honored() flags it when an engine was named.
    return (source or model), model


# The engines :8177 can be asked for BY NAME — exactly the two the service has since its fallback
# engine was removed (VTT-2, 2026-07-16). An engine missing from this set is one the service never
# hears about: the request goes out with no `engine` field, VTT runs its DEFAULT, and that is
# honestly reported back as an empty `requested_engine` — a stale localStorage pick (e.g. the
# removed engine's name after an upgrade) must not cost the user their utterance.
_ENGINES = {"parakeet", "nemotron"}


def _normalize_engine(engine: str | None) -> str:
    """A known engine name, or "" for "no pick — let VTT use its default". An UNKNOWN name is
    deliberately fail-soft (default engine, no error): a stale localStorage value must not cost
    the user their utterance. Every engine the service really has belongs in ``_ENGINES``."""
    e = (engine or "").strip().lower()
    return e if e in _ENGINES else ""


def _honored(requested: str, used: str) -> bool:
    """Did VTT actually run the engine we NAMED? (`used` is the backend inferred from its reply.)

    With the fallback engine removed (VTT-2, 2026-07-16) the service has NO legitimate
    degrade target left: a request its engine can't serve comes back as an ERROR (400/503), never
    as another engine's transcript. So whatever engine we asked for BY NAME must be the engine
    that answered — ANY mismatch is the silent substitution /talk's provenance line exists to
    expose, and it must be loud instead of a transcript labelled with an engine that never ran.

    Only the OPT-IN engines are policed. Parakeet is VTT's own default — there is no substitution
    to catch, and an over-strict check there would put every ordinary /talk utterance one missing
    header away from an error instead of a transcript."""
    if not requested or requested == "parakeet":
        return True
    return used == requested


def warm_engine(
    engine: str, *, url: str = VTT_WARM_URL, timeout: int = VTT_WARM_TIMEOUT_S
) -> dict:
    """Ask VTT to pre-load `engine`'s ASR model into its process cache, without
    transcribing anything. Used right when the HoloChat Settings page's voice-engine
    selector changes, so the cold model load happens AHEAD of the user's next real
    utterance instead of during it (where it can be slow enough to look like a
    failure). Never raises: a bad engine name, an unreachable VTT service, or a
    genuine load failure (missing model / deps / CUDA) all come back as
    ``{"ok": False, "error": ...}`` with the real reason, for the caller to show."""
    requested = _normalize_engine(engine)
    if not requested:
        return {"ok": False, "engine": engine or "", "error": f"unknown engine {engine!r}"}
    body = json.dumps({"engine": requested}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read())
    except Exception as exc:
        return {"ok": False, "engine": requested, "error": f"{type(exc).__name__}: {exc}"}
    if not j.get("ok"):
        return {"ok": False, "engine": requested, "error": j.get("error") or "warm failed"}
    return {"ok": True, "engine": requested}


def transcribe_path_result(
    path: str, *, engine: str | None = None, url: str = VTT_TRANSCRIBE_URL, timeout: int = VTT_TIMEOUT_S
) -> dict:
    """POST ``{"url": <path>, "engine": ...}`` to VTT and return clean text + backend metadata.

    The service's ``url`` field accepts a LOCAL FILE PATH. Most failures come back HTTP 200 with
    ``ok:false``; requests the install cannot serve (unknown engine, unsupported language,
    translation) come back 400 and an engine that can't run comes back 503 — all with the same
    JSON body, whose honest ``error`` we surface as the RuntimeError message (never a bare
    "HTTP Error 400"). The full transcript.txt is reduced to spoken text, and our ``holo-rec-*``
    corpus folder is cleaned up. When a non-default engine is requested, the returned metadata
    must prove VTT honored it; otherwise callers get a clear RuntimeError instead of a transcript
    labelled with an engine that never ran. Blocking (caller should use ``asyncio.to_thread``)."""
    requested = _normalize_engine(engine)
    payload = {"url": path, "language": VTT_LANGUAGE, "no_summary": True, "force": True}
    if requested:
        payload["engine"] = requested
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read())
    except urllib.error.HTTPError as exc:
        try:
            j = json.loads(exc.read())
        except Exception:
            raise RuntimeError(f"VTT service error (HTTP {exc.code})") from exc
    if not j.get("ok"):
        raise RuntimeError(j.get("error") or "transcription failed")
    raw = j.get("transcript") or ""
    text = _clean_transcript(raw)
    used_engine, model = _infer_engine(j, raw)
    folder = j.get("folder")
    _cleanup_folder(folder)                    # don't litter the VTT library with mic clips
    if not _honored(requested, used_engine):
        raise RuntimeError(
            f"VTT did not honor engine={requested}"
            + (f"; returned {used_engine}" if used_engine else "")
            + f". Update/restart the VTT service with {requested} support before selecting it."
        )
    return {
        "text": text,
        "requested_engine": requested or "",
        "engine": used_engine or requested or "",
        "model": model,
        "folder": folder or "",
    }


def transcribe_path(path: str, *, engine: str | None = None, url: str = VTT_TRANSCRIBE_URL, timeout: int = VTT_TIMEOUT_S) -> str:
    """Compatibility wrapper returning only the CLEAN spoken transcript."""
    return transcribe_path_result(path, engine=engine, url=url, timeout=timeout)["text"]
