"""Speaker diarization (who-spoke-when) — additive sidecars, fully fail-soft.

Off by default and gated behind `--diarize`. The heavy bits (sherpa-onnx + two ONNX
models) are SOFT-imported / lazily discovered, so a missing package or missing models
turns into a one-line hint and a clean skip — diarization must NEVER fail an otherwise
good transcript or the surrounding batch.

Pipeline:
- decode the media to mono float32 PCM at 16 kHz via the vtt-owned PyAV `decode_audio`
- run sherpa-onnx OfflineSpeakerDiarization (CPU, ONNX — no PyTorch, no HF token):
  pyannote segmentation 3.0 + a speaker-embedding model + fast clustering
- turn the result into a list of turns `[(start, end, speaker_int), …]`
- `assign_speakers` (PURE, network-free, importable) labels each transcript segment
  with the speaker whose turns overlap it most.

Models live in `<project_root>/models/diarization/` by default (overridable via
`--diarize-model-dir`); they are NEVER downloaded — see requirements-diarize.txt for URLs.
"""
from __future__ import annotations

from pathlib import Path

from .util import HERE, log

# default model directory — globbed for the two .onnx files (segmentation + embedding)
_DEFAULT_MODEL_DIR = HERE / "models" / "diarization"


def _resolve_models(model_dir: Path) -> tuple | None:
    """Auto-discover (segmentation, embedding) ONNX paths in `model_dir`, or None.

    The segmentation file name typically contains "segmentation" (pyannote 3.0); the
    other .onnx is treated as the speaker-embedding model. Logs a clear, actionable
    message (naming the dir + that two ONNX models are needed) and returns None when
    either is missing — it NEVER downloads anything.
    """
    if not model_dir.is_dir():
        log(f"diarize: model dir not found: {model_dir} — drop two ONNX models there "
            f"(segmentation + embedding); see requirements-diarize.txt for URLs")
        return None
    onnx = sorted(model_dir.glob("*.onnx"))
    seg = next((p for p in onnx if "segment" in p.name.lower()), None)
    emb = next((p for p in onnx if p != seg), None)
    if seg is None or emb is None:
        log(f"diarize: need TWO ONNX models in {model_dir} (a pyannote *segmentation* "
            f"model + a speaker-embedding model); found {[p.name for p in onnx]}. "
            f"See requirements-diarize.txt for download URLs")
        return None
    return seg, emb


def _build_diarizer(seg_model: str, emb_model: str, num_speakers: int):
    """Construct a sherpa-onnx OfflineSpeakerDiarization, or None if the package is missing.

    Soft-imports sherpa_onnx; a missing package logs the install hint and returns None.
    Any config/construction error is logged and turned into None (fail-soft).
    """
    try:
        import sherpa_onnx
    except Exception:
        log("diarize: sherpa-onnx not installed — run "
            "`pip install -r requirements-diarize.txt` to enable --diarize")
        return None
    try:
        config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=seg_model)),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=emb_model),
            clustering=sherpa_onnx.FastClusteringConfig(
                num_clusters=(num_speakers if num_speakers and num_speakers > 0 else -1),
                threshold=0.5),
            min_duration_on=0.3,
            min_duration_off=0.5,
        )
        return sherpa_onnx.OfflineSpeakerDiarization(config)
    except Exception as exc:
        log(f"diarize: could not build the diarizer ({exc}); skipping")
        return None


def diarize(media: Path, *, model_dir: Path | None = None, num_speakers: int = 0) -> list | None:
    """Return speaker turns `[(start, end, speaker_int), …]` for `media`, or None.

    Fully fail-soft: a missing package, missing models, decode failure, or any runtime
    error is logged and turned into None so the transcript and batch survive. Nothing is
    ever downloaded. `num_speakers <= 0` means auto-detect.
    """
    mdir = Path(model_dir) if model_dir else _DEFAULT_MODEL_DIR
    models = _resolve_models(mdir)
    if models is None:
        return None
    seg_model, emb_model = models

    sd = _build_diarizer(str(seg_model), str(emb_model), num_speakers)
    if sd is None:
        return None

    try:
        from vtt.audio_decode import decode_audio
    except Exception:
        log("diarize: PyAV audio decoder unavailable; skipping")
        return None

    try:
        # decode to the rate sherpa-onnx wants (16 kHz mono float32 PCM); resample to
        # sd.sample_rate if it ever differs (it is 16000 for these models).
        target_sr = int(getattr(sd, "sample_rate", 16000) or 16000)
        samples = decode_audio(str(media), sampling_rate=target_sr)
        log(f"diarize: running diarization on {len(samples) / target_sr:.1f}s of audio "
            f"(speakers={'auto' if num_speakers <= 0 else num_speakers})")
        result = sd.process(samples).sort_by_start_time()
        turns = [(float(seg.start), float(seg.end), int(seg.speaker)) for seg in result]
        if not turns:
            log("diarize: no speaker turns detected; skipping")
            return None
        n_spk = len({t[2] for t in turns})
        log(f"diarize: {len(turns)} turn(s), {n_spk} speaker(s)")
        return turns
    except Exception as exc:
        log(f"diarize: diarization failed ({exc}); skipping")
        return None


def _overlap(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    """Temporal overlap (seconds, >= 0) between [a_start,a_end] and [b_start,b_end]."""
    return max(0.0, min(a_end, b_end) - max(a_start, b_start))


def assign_speakers(segments, turns) -> list[dict]:
    """Label each transcript segment with its best-overlap speaker (PURE, no network).

    For each segment (has .start/.end/.text) pick the speaker whose turns have the MAX
    total temporal overlap with [seg.start, seg.end]. Segments with no overlap get
    `"SPEAKER_??"`. Returns `[{start, end, speaker, text}, …]`. Unit-testable without
    sherpa-onnx (turns is just a list of (start, end, speaker_int) tuples).
    """
    out: list[dict] = []
    for s in segments:
        s_start = float(s.start)
        s_end = float(s.end)
        totals: dict[int, float] = {}
        for t_start, t_end, spk in turns:
            ov = _overlap(s_start, s_end, float(t_start), float(t_end))
            if ov > 0:
                totals[spk] = totals.get(spk, 0.0) + ov
        if totals:
            best = max(totals, key=totals.get)
            label = "SPEAKER_%02d" % best
        else:
            label = "SPEAKER_??"
        out.append({"start": round(s_start, 3), "end": round(s_end, 3),
                    "speaker": label, "text": s.text.strip()})
    return out
