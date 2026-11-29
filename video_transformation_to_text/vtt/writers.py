"""Output writers: transcript.txt, subtitles.srt/.vtt, meta.json, and the library INDEX.md."""
from __future__ import annotations

import json
import math
from pathlib import Path

from .util import OUTROOT, fmt_ts, srt_ts, vtt_ts


def write_transcript(path: Path, *, source, title, segments, info, model, timestamps=True) -> str:
    full = " ".join(s.text.strip() for s in segments).strip()
    lang = getattr(info, "language", "?")
    langp = getattr(info, "language_probability", None)
    dur = getattr(info, "duration", None)

    L = ["=" * 88, "  VIDEO -> TEXT TRANSCRIPT", "=" * 88,
         f"  source      : {source}", f"  title       : {title}",
         f"  language    : {lang}" + (f" (p={langp:.2f})" if langp is not None else "")]
    if dur is not None:
        L.append(f"  duration    : {fmt_ts(dur)}")
    L += [f"  model       : {model}", f"  segments    : {len(segments)}",
          "=" * 88, "", "TRANSCRIPT", "-" * 88, full or "(no speech detected)"]
    if timestamps and segments:
        L += ["", "TIMESTAMPED SEGMENTS", "-" * 88]
        L += [f"[{fmt_ts(s.start)} -> {fmt_ts(s.end)}] {s.text.strip()}" for s in segments]
    L.append("")
    path.write_text("\n".join(L), encoding="utf-8")
    return full


def write_srt(path: Path, segments) -> None:
    if not segments:
        return
    out = []
    for i, s in enumerate(segments, 1):
        out += [str(i), f"{srt_ts(s.start)} --> {srt_ts(s.end)}", s.text.strip(), ""]
    path.write_text("\n".join(out), encoding="utf-8")


def write_vtt(path: Path, segments) -> None:
    if not segments:
        return
    out = ["WEBVTT", ""]
    for s in segments:
        out += [f"{vtt_ts(s.start)} --> {vtt_ts(s.end)}", s.text.strip(), ""]
    path.write_text("\n".join(out), encoding="utf-8")


def write_meta(path: Path, meta: dict) -> None:
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def write_segments_json(path: Path, *, segments, info, model) -> None:
    """Machine-readable segment + word level transcript (only emitted with --word-timestamps).

    Degrades safely: caption-derived segments carry no .words / .avg_logprob, so this
    still produces valid segment-level JSON (empty words, null confidence)."""
    def confidence(s) -> float | None:
        lp = getattr(s, "avg_logprob", None)
        return round(math.exp(lp), 4) if isinstance(lp, (int, float)) else None

    out = {
        "model": model,
        "language": getattr(info, "language", None),
        "language_probability": getattr(info, "language_probability", None),
        "duration": getattr(info, "duration", None),
        "segments": [
            {
                "id": i,
                "start": round(s.start, 3),
                "end": round(s.end, 3),
                "text": s.text.strip(),
                "confidence": confidence(s),
                "no_speech_prob": getattr(s, "no_speech_prob", None),
                "words": [
                    {"start": round(w.start, 3), "end": round(w.end, 3),
                     "word": w.word, "probability": round(w.probability, 4)}
                    for w in (getattr(s, "words", None) or [])
                ],
            }
            for i, s in enumerate(segments)
        ],
    }
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")


def write_vtt_words(path: Path, segments) -> None:
    """Word-synced (karaoke) VTT: one cue per word. No-op when no word timings exist."""
    cues = []
    for s in segments:
        for w in (getattr(s, "words", None) or []):
            txt = w.word.strip()
            if txt:
                cues.append((w.start, w.end, txt))
    if not cues:
        return
    out = ["WEBVTT", ""]
    for st, en, txt in cues:
        out += [f"{vtt_ts(st)} --> {vtt_ts(en)}", txt, ""]
    path.write_text("\n".join(out), encoding="utf-8")


def write_onscreen_text(path: Path, items) -> None:
    """Write `onscreen_text.txt`: a header + `[HH:MM:SS.mmm] text` lines from sampled-frame
    OCR (--ocr). No-op when there's nothing — keeps the default run free of empty sidecars."""
    if not items:
        return
    out = ["=" * 88, "  ON-SCREEN TEXT (OCR)", "=" * 88,
           f"  blocks      : {len(items)}", "=" * 88, ""]
    for it in items:
        text = " ".join((it.get("text") or "").splitlines()).strip()
        out.append(f"[{fmt_ts(it.get('time'))}] {text}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def write_speakers_json(path: Path, *, turns, labeled, num_speakers) -> None:
    """Machine-readable diarization sidecar (only emitted with --diarize). No-op on empty.

    `turns` is [(start, end, speaker_int), …]; `labeled` is the per-segment list from
    assign_speakers ([{start,end,speaker,text}, …]). Additive — transcript.txt/.srt/.vtt
    are never touched."""
    if not turns and not labeled:
        return
    out = {
        "num_speakers": num_speakers,
        "turns": [{"start": round(float(st), 3), "end": round(float(en), 3),
                   "speaker": "SPEAKER_%02d" % int(spk)} for st, en, spk in turns],
        "segments": labeled,
    }
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")


def write_speaker_transcript(path: Path, labeled) -> None:
    """Write `transcript.speakers.txt`: a header + `[ts -> ts] SPEAKER_xx: text` lines from
    the diarization-labeled segments (--diarize). No-op on empty — keeps a default run free
    of empty sidecars. Additive only; the plain transcript.txt is untouched."""
    if not labeled:
        return
    n_spk = len({d.get("speaker") for d in labeled if d.get("speaker") != "SPEAKER_??"})
    out = ["=" * 88, "  SPEAKER-LABELED TRANSCRIPT (diarization)", "=" * 88,
           f"  speakers    : {n_spk}", f"  segments    : {len(labeled)}", "=" * 88, ""]
    for d in labeled:
        out.append(f"[{fmt_ts(d.get('start'))} -> {fmt_ts(d.get('end'))}] "
                   f"{d.get('speaker')}: {(d.get('text') or '').strip()}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _fmt_date(d):
    if isinstance(d, str) and len(d) == 8 and d.isdigit():       # yt-dlp upload_date: YYYYMMDD
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    return d


def write_info(path: Path, meta: dict) -> None:
    """Human-readable Markdown sidecar of everything we know about the video BEYOND the
    spoken transcript — title, channel, date, stats, hashtags, description, chapters,
    (optional) top comments. This is the 'what is this video about' companion to the text."""
    def fact(label, val) -> str | None:
        return f"- **{label}:** {val}" if val not in (None, "", []) else None

    dur = meta.get("duration")
    ds = fmt_ts(dur) if isinstance(dur, (int, float)) else None
    lines = [f"# {meta.get('title') or meta.get('id') or 'video'}", ""]
    facts = [
        fact("Platform", meta.get("platform")),
        fact("Uploader", meta.get("uploader") or meta.get("channel")),
        fact("Channel URL", meta.get("channel_url")),
        fact("Uploaded", _fmt_date(meta.get("upload_date"))),
        fact("Duration", ds),
        fact("Views", meta.get("view_count")),
        fact("Likes", meta.get("like_count")),
        fact("Comments", meta.get("comment_count")),
        fact("Source", meta.get("webpage_url") or meta.get("source")),
        fact("Transcript source", meta.get("transcript_source")),
    ]
    lines += [f for f in facts if f]

    hashtags = meta.get("hashtags") or []
    if hashtags:
        lines += ["", "**Hashtags:** " + " ".join(hashtags)]

    desc = meta.get("description")
    if desc and str(desc).strip():
        lines += ["", "## Description", "", str(desc).strip()]

    chapters = meta.get("chapters") or []
    if chapters:
        lines += ["", "## Chapters", ""]
        for c in chapters:
            st = c.get("start") if isinstance(c, dict) else None
            stamp = fmt_ts(st) if isinstance(st, (int, float)) else ""
            title = (c.get("title") if isinstance(c, dict) else "") or ""
            lines.append(f"- `{stamp}` {title}".rstrip())

    comments = meta.get("comments") or []
    if comments:
        lines += ["", f"## Top comments ({len(comments)})", ""]
        for c in comments:
            who = c.get("author") or "?"
            likes = c.get("likes")
            lk = f" (+{likes})" if isinstance(likes, int) else ""
            text = (c.get("text") or "").strip().replace("\n", " ")
            lines.append(f"- **{who}**{lk}: {text}")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def rebuild_index(outroot: Path = OUTROOT) -> int:
    """Scan output/<platform>/<video>/meta.json and write a browsable INDEX.md."""
    rows = []
    for metaf in sorted(outroot.glob("*/*/meta.json")):
        try:
            m = json.loads(metaf.read_text(encoding="utf-8"))
        except Exception:
            m = {}
        vdir = metaf.parent
        m = dict(m)
        m["_folder"] = vdir.relative_to(outroot).as_posix()
        m["_summary"] = (vdir / "summary.txt").exists()
        rows.append(m)

    L = ["# Transcript library", "",
         f"{len(rows)} video(s) — auto-generated by video_transformation_to_text.", "",
         "| Platform | Title | Duration | Summary | Source | Folder |",
         "|---|---|---|---|---|---|"]
    for r in rows:
        dur = r.get("duration")
        ds = fmt_ts(dur) if isinstance(dur, (int, float)) else ""
        title = str(r.get("title") or r.get("_folder") or "").replace("|", "\\|")[:70]
        url = r.get("webpage_url") or r.get("source") or ""
        link = f"[link]({url})" if url.startswith("http") else url.replace("|", "\\|")
        L.append(f"| {r.get('platform','')} | {title} | {ds} | "
                 f"{'yes' if r.get('_summary') else ''} | {link} | `{r.get('_folder','')}` |")
    (outroot / "INDEX.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return len(rows)
