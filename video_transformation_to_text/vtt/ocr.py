"""On-screen text (OCR) — sample video frames via bundled PyAV, OCR the overlays.

Captions/memes/overlays carry the message on TikTok/Shorts where it's never spoken.
We sample one frame every `ocr_every` seconds (capped at `ocr_max_frames`), OCR each
with RapidOCR (CPU/ONNX, pip-only — no torch, no system tesseract), drop low-confidence
lines, and de-duplicate the near-identical texts that persist across many frames.

Everything is wrapped so any failure (decode error, corrupt frame, OCR error, missing
engine) is logged and swallowed — OCR must NEVER fail an otherwise-good transcript or
the surrounding batch. A missing `rapidocr_onnxruntime` returns gracefully with a
one-line `pip install -r requirements-ocr.txt` hint.
"""
from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path

from .util import log

# texts whose SequenceMatcher ratio meets this are treated as the same overlay
_DEDUP_RATIO = 0.9


def _load_engine():
    """Soft-import RapidOCR and build the engine ONCE. None (+ a hint) if unavailable."""
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception:
        log("OCR engine not installed — run `pip install -r requirements-ocr.txt` to enable --ocr")
        return None
    return RapidOCR()


def _frame_text(engine, ndarray, min_conf: float) -> str:
    """OCR one BGR frame -> a single text blob of the kept (>= min_conf) lines."""
    result, _ = engine(ndarray)
    if not result:
        return ""
    lines = []
    for item in result:
        # RapidOCR rows are [box, text, score]
        text = (item[1] or "").strip()
        try:
            score = float(item[2])
        except (TypeError, ValueError, IndexError):
            score = 0.0
        if text and score >= min_conf:
            lines.append(text)
    return "\n".join(lines)


def _is_duplicate(text: str, last: str | None) -> bool:
    """True if `text` is ~the same overlay as the last-kept `text` (persists across frames)."""
    if last is None:
        return False
    a, b = text.strip(), last.strip()
    if a == b:
        return True
    return SequenceMatcher(None, a, b).ratio() >= _DEDUP_RATIO


def _sample_times(container, every: float, max_frames: int) -> list[float]:
    """Target sample times (seconds): 0, every, 2*every, … capped at max_frames."""
    duration = None
    if container.duration is not None:
        import av                                   # for av.time_base
        duration = float(container.duration) / av.time_base
    times = []
    t = 0.0
    while len(times) < max_frames:
        if duration is not None and t > duration:
            break
        times.append(t)
        t += every
    return times


def _collect_frames(media: Path, every: float, max_frames: int):
    """Yield (time_seconds, bgr_ndarray) sampled ~every `every` s, capped at max_frames.

    PyAV seek lands on the nearest PRECEDING keyframe, so for each target time we seek
    then decode FORWARD and take the first frame whose pts >= target, tracking the last
    accepted timestamp so we never emit two frames closer than `every` apart.
    """
    import av

    with av.open(str(media)) as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        time_base = float(stream.time_base) if stream.time_base else None
        targets = _sample_times(container, every, max_frames)
        last_accepted = None
        for target in targets:
            if last_accepted is not None and (target - last_accepted) < every:
                continue
            # seek to nearest preceding keyframe in stream time units
            if time_base:
                offset = int(target / time_base)
                container.seek(offset, stream=stream, any_frame=False, backward=True)
            else:
                container.seek(int(target * 1_000_000))   # fall back to container µs
            grabbed = False
            for frame in container.decode(stream):
                if frame.pts is None or time_base is None:
                    ts = target
                else:
                    ts = frame.pts * time_base
                if ts + 1e-3 < target:
                    continue                         # still before the target — keep decoding
                if last_accepted is not None and (ts - last_accepted) < (every - 1e-3):
                    grabbed = True
                    break                            # too close to the last kept frame
                yield ts, frame.to_ndarray(format="bgr24")
                last_accepted = ts
                grabbed = True
                break
            if not grabbed:
                break                                # ran off the end of the stream


def extract_onscreen_text(media: Path, *, every: float = 2.0, max_frames: int = 60,
                          min_conf: float = 0.5) -> list[dict] | None:
    """Sample + OCR frames from `media`; return [{time, text}, …] (deduped) or None.

    Never raises: any decode/OCR/engine failure is logged and turned into None so a
    good transcript and the batch survive. Returns None when the engine is missing or
    nothing usable was found.
    """
    engine = _load_engine()
    if engine is None:
        return None
    try:
        items: list[dict] = []
        last_text: str | None = None
        for ts, ndarray in _collect_frames(Path(media), every, max_frames):
            try:
                text = _frame_text(engine, ndarray, min_conf)
            except Exception as exc:
                log(f"OCR frame at {ts:.1f}s failed ({exc}); skipping")
                continue
            if not text:
                continue
            if _is_duplicate(text, last_text):
                continue                             # same overlay still on screen
            items.append({"time": round(ts, 3), "text": text})
            last_text = text
        if not items:
            log("OCR: no on-screen text found")
            return None
        log(f"OCR: {len(items)} on-screen text block(s)")
        return items
    except Exception as exc:
        log(f"OCR failed ({exc}); skipping on-screen text")
        return None
