"""video_transformation_to_text — any video (URL/file) -> text transcript.

Package layout:
  util.py       paths, logging, slugify, timestamp formatters
  sources.py    yt-dlp probe/download + platform detection
  asr.py        engine router (honest errors, no fallback engine)
  parakeet.py   Parakeet ASR (the default; sherpa-onnx, CPU, English)
  nemotron.py   Nemotron ASR (opt-in; NeMo, CUDA)
  audio_decode.py  vtt-owned PyAV 16 kHz mono decoder (every engine)
  captions.py   fast-path fetch of platform-provided captions/subtitles
  ocr.py        on-screen text via rapidocr-onnxruntime (optional --ocr)
  diarize.py    speaker diarization via sherpa-onnx (optional --diarize)
  summarize.py  one-paragraph summary via a local OpenAI-compatible LLM (llama.cpp/Ollama)
  writers.py    transcript.txt / subtitles.srt / subtitles.vtt / meta.json / INDEX.md
  cli.py        argparse, batch loop, per-video pipeline (skip-if-exists)
"""
__version__ = "0.4.0"
