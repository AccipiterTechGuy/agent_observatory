"""CLI: argparse, batch loop, and the per-video pipeline.

Per video: probe -> skip-if-exists -> download -> transcribe -> write
transcript.txt + subtitles.srt/.vtt + meta.json (+ kept audio/video) ->
local-LLM summary.txt -> rebuild output/INDEX.md.
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
from pathlib import Path

from .util import OUTROOT, is_url, log, slugify
from .sources import download, fetch_comments, platform_of, probe
from .asr import transcribe
from .writers import (rebuild_index, write_info, write_meta, write_onscreen_text,
                      write_segments_json, write_speaker_transcript, write_speakers_json,
                      write_srt, write_transcript, write_vtt, write_vtt_words)
from .summarize import find_llm, summarize

# yt-dlp fields worth keeping in meta.json — widened from audio-only basics to the
# "what is this video about" set (channel, description, tags, stats, thumbnail).
_META_KEYS = ("uploader", "channel", "channel_url", "webpage_url", "upload_date",
              "duration", "view_count", "like_count", "comment_count",
              "categories", "tags", "description", "thumbnail", "extractor", "ext")


def _derive_hashtags(raw) -> list:
    """Real #hashtags carried in the title/description (where TikTok/Shorts put them)."""
    text = f"{raw.get('title') or ''}\n{raw.get('description') or ''}"
    out, seen = [], set()
    for m in re.findall(r"#\w+", text):
        if m.lower() not in seen:
            seen.add(m.lower())
            out.append(m)
    return out[:40]


def _norm_chapters(chapters) -> list:
    out = []
    for c in (chapters or []):
        if isinstance(c, dict):
            out.append({"start": c.get("start_time"), "end": c.get("end_time"),
                        "title": c.get("title")})
    return out


def _meta_dict(source, platform, title, vid_id, raw) -> dict:
    raw = raw or {}
    d = {"source": source, "platform": platform, "title": title, "id": vid_id}
    for k in _META_KEYS:
        if raw.get(k) is not None:
            d[k] = raw[k]
    hashtags = _derive_hashtags(raw)
    if hashtags:
        d["hashtags"] = hashtags
    chapters = _norm_chapters(raw.get("chapters"))
    if chapters:
        d["chapters"] = chapters
    return d


def _video_dir(platform, title, vid_id) -> Path:
    # slugify BOTH title and the (untrusted) yt-dlp id so neither can inject
    # path separators / traversal (`..`) and escape OUTROOT.
    folder = slugify(title) + (f"__{slugify(vid_id)}" if vid_id else "")
    return OUTROOT / slugify(platform) / folder


def _write_core(vdir: Path, source, title, segments, info, args, *, model_label, meta) -> str:
    """Write the standard artifact set: transcript.txt + .srt/.vtt + meta.json + info.md,
    plus segments.json (--word-timestamps) and karaoke VTT (--karaoke). Returns full text.

    Used by BOTH the STT path and the captions path — caption segments lack words, so the
    word-level writers degrade to nothing for them."""
    full = write_transcript(vdir / "transcript.txt", source=source, title=title,
                            segments=segments, info=info, model=model_label,
                            timestamps=not args.no_timestamps)
    write_srt(vdir / "subtitles.srt", segments)
    write_vtt(vdir / "subtitles.vtt", segments)
    if args.word_timestamps:
        write_segments_json(vdir / "segments.json", segments=segments, info=info, model=model_label)
    if args.karaoke:
        write_vtt_words(vdir / "subtitles.words.vtt", segments)
    write_meta(vdir / "meta.json", meta)
    if not args.no_info_md:
        write_info(vdir / "info.md", meta)
    return full


def _maybe_summary(vdir: Path, full: str, llm) -> None:
    if llm and full:
        s = summarize(full, llm)
        if s:
            (vdir / "summary.txt").write_text(s + "\n", encoding="utf-8")
            log("summary written")


def _maybe_comments(source, args) -> list:
    """When --comments N (N>0) on a URL: fetch up to N top comments, normalized to the
    {author,likes,text} shape write_info renders. Returns [] otherwise (off by default,
    local files, or any fetch failure) — comments must never break a transcript."""
    if not (is_url(source) and args.comments > 0):
        return []
    return fetch_comments(source, args.comments, args.comment_sort)


def _maybe_ocr(vdir: Path, media: Path, args) -> int:
    """When --ocr: sample frames from `media`, OCR overlays, write onscreen_text.txt.

    Returns the number of on-screen text blocks (0 when off / nothing found) so the
    caller can record it in meta.json. Soft-fails to 0 — never breaks the transcript."""
    if not args.ocr:
        return 0
    from .ocr import extract_onscreen_text
    items = extract_onscreen_text(media, every=args.ocr_every,
                                  max_frames=args.ocr_max_frames, min_conf=args.ocr_min_conf)
    if not items:
        return 0
    write_onscreen_text(vdir / "onscreen_text.txt", items)
    log(f"on-screen text written ({len(items)} block(s))")
    return len(items)


def _maybe_diarize(vdir: Path, media: Path, segments, args) -> int:
    """When --diarize: label who-spoke-when from `media`, write the diarization sidecars.

    Returns the speaker count (0 when off / unavailable / failed) so the caller can record
    it in meta.json. Soft-fails to 0 — a missing package, missing models, or any runtime
    error never breaks the transcript. Additive only (speakers.json + transcript.speakers.txt;
    transcript.txt/.srt/.vtt are untouched)."""
    if not args.diarize:
        return 0
    from .diarize import assign_speakers, diarize
    turns = diarize(media, model_dir=args.diarize_model_dir, num_speakers=args.num_speakers)
    if not turns:
        return 0
    labeled = assign_speakers(segments, turns)
    n_spk = len({t[2] for t in turns})
    write_speakers_json(vdir / "speakers.json", turns=turns, labeled=labeled, num_speakers=n_spk)
    write_speaker_transcript(vdir / "transcript.speakers.txt", labeled)
    log(f"diarization written ({n_spk} speaker(s))")
    return n_spk


def _keep_media(media: Path, vdir: Path, args, *, is_url: bool) -> None:
    """Keep a downloaded media file as vdir/video.* or audio.* — single shared policy.

    Video is preferred over audio. Audio is kept only for URLs (a local input file is
    never relocated just to "keep audio"). Skips a no-op when media already IS the dest.
    URL media is moved (it lives in a temp dir); local media is copied (don't move the
    user's own file out from under them)."""
    if args.video:
        dest = vdir / f"video{media.suffix or '.mp4'}"
    elif args.keep_audio and is_url:
        dest = vdir / f"audio{media.suffix or '.m4a'}"
    else:
        return
    if media.resolve() == dest.resolve():
        return
    (shutil.move if is_url else shutil.copy2)(str(media), str(dest))
    log(f"kept {'video' if args.video else 'audio'}: {dest.name}")


def _keep_media_only(source: str, vdir: Path, args) -> None:
    """Download + keep audio/video without transcribing (captions path with --video/--keep-audio)."""
    with tempfile.TemporaryDirectory(prefix="vtt_") as td:
        try:
            media, _ = download(source, Path(td), args.video)
        except Exception as exc:
            log(f"media keep failed: {exc}")
            return
        _keep_media(media, vdir, args, is_url=True)


def _try_captions(raw, args) -> tuple | None:
    """Return (segments, info, kind) from platform captions, or None. Never raises."""
    if not raw:
        return None
    langs = [s.strip() for s in (args.captions_langs or "en").split(",") if s.strip()]
    try:
        from .captions import fetch_captions
        return fetch_captions(raw, langs)
    except Exception as exc:
        log(f"captions fetch error: {exc}")
        return None


def process_one(source: str, args, llm) -> dict | None:
    src_is_url = is_url(source)

    # 1. identity (probe URLs for skip-if-exists without downloading media)
    raw = None
    if src_is_url:
        try:
            raw = probe(source)
        except Exception as exc:
            log(f"probe failed ({exc}); will resolve identity after download")
            raw = {}
        platform = platform_of(raw) if raw else "other"
        title = raw.get("title") or raw.get("id") or "transcript"
        vid_id = str(raw.get("id") or "")
    else:
        p = Path(source).expanduser().resolve()
        if not p.exists():
            log(f"SKIP (file not found): {source}")
            return None
        platform, title, vid_id = "local", p.stem, ""

    vdir = _video_dir(platform, title, vid_id)
    tpath = vdir / "transcript.txt"

    # 2. skip-if-exists
    if tpath.exists() and not args.force:
        log(f"skip (already transcribed): {vdir.relative_to(OUTROOT)}")
        return {"vdir": vdir, "skipped": True}

    # 2b. captions-first (opt-in): reuse the platform's existing captions and skip
    # download+STT entirely. Only taken when it can fully satisfy the request — word
    # timestamps need real STT audio, so that falls through to §3.
    if src_is_url and args.captions_first and not args.word_timestamps:
        cap = _try_captions(raw, args)
        if cap:
            segments, info, kind = cap
            vdir.mkdir(parents=True, exist_ok=True)
            meta = _meta_dict(source, platform, title, vid_id, raw)
            meta["transcript_source"] = f"captions:{kind}"
            comments = _maybe_comments(source, args)
            if comments:
                meta["comments"] = comments
            full = _write_core(vdir, source, title, segments, info, args,
                               model_label=f"{platform} captions ({kind})", meta=meta)
            if args.diarize:
                log("diarize: needs decoded audio; not available on the captions-first "
                    "path (no media downloaded) — skipping (re-run without --captions-first)")
            if args.video or args.keep_audio:
                _keep_media_only(source, vdir, args)
            _maybe_summary(vdir, full, llm)
            log(f"done (captions:{kind}) -> {vdir.relative_to(OUTROOT)}")
            return {"vdir": vdir, "skipped": False}
        log("captions-first: no usable captions found; using speech-to-text")

    # NB: create the output dir only AFTER identity is final (below), so a URL
    # whose probe identity differs from its post-download identity doesn't leave
    # an empty orphan folder at the probe-based path.
    with tempfile.TemporaryDirectory(prefix="vtt_") as td:
        tmp = Path(td)
        if src_is_url:
            try:
                # OCR needs the VIDEO frames, but the default download is audio-only —
                # force a video download when --ocr so a frame-bearing file is present.
                # The video is only KEPT on disk when --video is also set (§4 below).
                media, raw = download(source, tmp, args.video or args.ocr)
            except Exception as exc:
                log(f"download failed for {source}: {exc}")
                return None
            platform = platform_of(raw)
            title = raw.get("title") or title
            vid_id = str(raw.get("id") or vid_id)
            # recompute dir in case probe lacked full identity
            vdir = _video_dir(platform, title, vid_id)
            tpath = vdir / "transcript.txt"
        else:
            media = Path(source).expanduser().resolve()
            log(f"using local file: {media}")
        vdir.mkdir(parents=True, exist_ok=True)

        # 3. transcribe
        segments, info = transcribe(media, args)
        meta = _meta_dict(source, platform, title, vid_id, raw)
        if "duration" not in meta:                       # local files: take it from the engine info
            d = getattr(info, "duration", None)
            if isinstance(d, (int, float)):
                meta["duration"] = round(d, 3)
        # Both engines stamp info.model_label ("parakeet…" / "nemotron…"); resolve
        # the source from it, defaulting to the requested engine name.
        label = str(getattr(info, "model_label", None) or "").lower()
        meta["transcript_source"] = ("nemotron" if label.startswith("nemotron")
                                     else "parakeet" if label
                                     else (getattr(args, "engine", "parakeet") or "parakeet"))

        # 3a. on-screen text (OCR): sample frames from the video while the media is still
        # present in tmp, BEFORE it is moved/deleted (vdir already exists from above);
        # record the count so meta.json is accurate when _write_core writes it. The forced
        # video download (args.video or args.ocr) guarantees `media` is a real video here.
        n_ocr = _maybe_ocr(vdir, media, args)
        if n_ocr:
            meta["onscreen_text_lines"] = n_ocr

        # 3d. optional speaker diarization (--diarize): label who-spoke-when from the real
        # audio while it is still present in tmp, BEFORE _write_core so the count lands in
        # meta.json. STT path only — `media` is real audio here. Additive sidecars; fail-soft.
        n_spk = _maybe_diarize(vdir, media, segments, args)
        if n_spk:
            meta["diarized"] = True
            meta["num_speakers"] = n_spk

        # 3c. optional top comments (--comments N): bounded, fail-soft, URLs only
        comments = _maybe_comments(source, args)
        if comments:
            meta["comments"] = comments

        # write the standard artifact set (meta now carries the OCR count). The label
        # comes from the engine that actually ran (Parakeet/Nemotron both set
        # info.model_label; the engine name is the last-resort label).
        full = _write_core(vdir, source, title, segments, info, args,
                           model_label=getattr(info, "model_label", None)
                           or (getattr(args, "engine", "parakeet") or "parakeet"),
                           meta=meta)

        # 4. keep media (must happen before tmp is cleaned up)
        _keep_media(media, vdir, args, is_url=src_is_url)

    # 5. local-LLM summary
    _maybe_summary(vdir, full, llm)

    log(f"done -> {vdir.relative_to(OUTROOT)}")
    return {"vdir": vdir, "skipped": False}


def gather_sources(args) -> list[str]:
    srcs = list(args.sources)
    if args.batch:
        bf = Path(args.batch).expanduser()
        if not bf.exists():
            sys.exit(f"[vtt] ERROR: batch file not found: {bf}")
        for line in bf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                srcs.append(line)
    return srcs


def build_parser() -> argparse.ArgumentParser:
    """Build the fully-configured argparse parser (all add_argument calls).

    Factored out of main() so other entry points (e.g. the lab HTTP server) can
    obtain a complete, default-correct args namespace via
    `build_parser().parse_args([...])` with zero default drift. The
    `--karaoke -> word_timestamps` post-step lives in main(), NOT here."""
    ap = argparse.ArgumentParser(
        description="Transcribe any video(s) to text, organized per platform/video. "
                    "Emits transcript.txt + subtitles + meta.json + optional summary, and a library INDEX.md.")
    ap.add_argument("sources", nargs="*", help="one or more video URLs or local files")
    ap.add_argument("--batch", help="file with one URL/path per line (# comments allowed)")
    ap.add_argument("--video", action="store_true",
                    help="also keep the full video file (single progressive stream)")
    ap.add_argument("--keep-audio", action="store_true", help="keep the downloaded audio file")
    ap.add_argument("--engine", choices=["parakeet", "nemotron"], default="parakeet",
                    help="ASR engine: parakeet (default; 25 European languages, CPU/ONNX) "
                         "or nemotron (NeMo/CUDA; takes its own target language)")
    ap.add_argument("--parakeet-model-dir", dest="parakeet_model_dir", default=None,
                    help="Parakeet model dir (default: <project>/models/parakeet/"
                         "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8/); globbed for "
                         "encoder/decoder/joiner *.onnx + tokens.txt")
    ap.add_argument("--nemotron-model-dir", dest="nemotron_model_dir", default=None,
                    help="Nemotron model dir (default: "
                         "/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b); "
                         "globbed for a local .nemo checkpoint")
    ap.add_argument("--cpu-threads", dest="cpu_threads", type=int, default=4,
                    help="CPU cores for transcription (default: 4 — reserves cores for "
                         "example-bot scans/cooks; ~no speed loss vs 8)")
    ap.add_argument("--language", default=None,
                    help="language code to RECORD in the transcript metadata (default: auto). "
                         "Parakeet v3 detects the language internally and can neither force "
                         "nor verify it, so a code here is requested/asserted — NOT "
                         "model-detected or enforced. Codes outside v3's 25-language set "
                         "are refused before decode (no fallback)")
    ap.add_argument("--no-timestamps", action="store_true")
    ap.add_argument("--no-summary", action="store_true", help="skip the local-LLM summary")
    ap.add_argument("--force", action="store_true", help="re-run even if a transcript already exists")
    # richer extraction
    ap.add_argument("--word-timestamps", action="store_true", dest="word_timestamps",
                    help="also emit segments.json with per-word start/end + confidence")
    ap.add_argument("--karaoke", action="store_true",
                    help="also write subtitles.words.vtt (word-synced); implies --word-timestamps")
    ap.add_argument("--captions-first", action="store_true", dest="captions_first",
                    help="reuse the platform's existing captions when available (skips download+STT); "
                         "falls back to speech-to-text")
    ap.add_argument("--captions-langs", dest="captions_langs", default="en",
                    help="preferred caption languages, comma-separated (default: en)")
    ap.add_argument("--no-info-md", action="store_true", dest="no_info_md",
                    help="skip the info.md sidecar (title/description/hashtags/chapters/…)")
    # top comments (opt-in) — bounded yt-dlp getcomments into info.md/meta.json
    ap.add_argument("--comments", type=int, default=0, dest="comments",
                    help="fetch up to N top comments into info.md/meta.json "
                         "(0=off; off by default because comment extraction is slow)")
    ap.add_argument("--comment-sort", dest="comment_sort", choices=["top", "new"], default="top",
                    help="comment ordering when --comments > 0 (default: top)")
    # on-screen text (OCR) — sample video frames + OCR overlays/captions/memes
    ap.add_argument("--ocr", action="store_true",
                    help="also extract on-screen text by sampling frames + OCR "
                         "(needs `pip install -r requirements-ocr.txt`; forces a video download)")
    ap.add_argument("--ocr-every", dest="ocr_every", type=float, default=2.0,
                    help="OCR: seconds between sampled frames (default: 2.0)")
    ap.add_argument("--ocr-max-frames", dest="ocr_max_frames", type=int, default=60,
                    help="OCR: cap on total sampled frames (default: 60)")
    ap.add_argument("--ocr-min-conf", dest="ocr_min_conf", type=float, default=0.5,
                    help="OCR: drop recognized lines below this confidence (default: 0.5)")
    # speaker diarization (opt-in) — who-spoke-when via sherpa-onnx (CPU/ONNX), additive sidecars
    ap.add_argument("--diarize", action="store_true",
                    help="also label who-spoke-when (speakers.json + transcript.speakers.txt) "
                         "via sherpa-onnx (CPU/ONNX); needs `pip install -r requirements-diarize.txt` "
                         "+ two ONNX models; STT path only (not --captions-first)")
    ap.add_argument("--diarize-model-dir", dest="diarize_model_dir", default=None,
                    help="diarization model dir (default: <project>/models/diarization/); "
                         "globbed for a pyannote segmentation ONNX + a speaker-embedding ONNX")
    ap.add_argument("--num-speakers", dest="num_speakers", type=int, default=0,
                    help="diarization: fixed number of speakers (0 = auto-detect, default)")
    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    if args.karaoke:
        args.word_timestamps = True

    sources = gather_sources(args)
    if not sources:
        ap.error("no sources given — pass one or more URLs/files, or --batch FILE")

    OUTROOT.mkdir(parents=True, exist_ok=True)
    llm = None if args.no_summary else find_llm()
    if not args.no_summary:
        log(f"summary LLM: {llm[1] if llm else 'none found — summaries skipped'}")

    done = skipped = failed = 0
    for i, src in enumerate(sources, 1):
        log(f"[{i}/{len(sources)}] {src}")
        try:
            r = process_one(src, args, llm)
        except SystemExit:
            raise
        except Exception as exc:
            log(f"ERROR on {src}: {exc}")
            r = None
        if r is None:
            failed += 1
        elif r.get("skipped"):
            skipped += 1
        else:
            done += 1

    n = rebuild_index()
    log(f"=== complete: {done} done, {skipped} skipped, {failed} failed | INDEX.md lists {n} videos ===")
    return 0 if failed == 0 else 1
