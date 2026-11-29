# Nemotron ASR runtime

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

This repo does not vendor the Nemotron weights or NeMo dependencies. The engine
loads the already-downloaded local checkpoint:

```text
/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b
```

## Isolated validation environment used for crew/2026-07-01_0004

```bash
cd /home/user/agent_observatory/video_transformation_to_text/.crew-worktrees/2026-07-01_0004
uv venv --python /home/user/.local/bin/python3.11 .venv_nemo
uv pip install --python .venv_nemo/bin/python -U pip setuptools wheel Cython packaging
uv pip install --python .venv_nemo/bin/python --index-url https://download.pytorch.org/whl/cu128 torch torchaudio
uv pip install --python .venv_nemo/bin/python 'nemo_toolkit[asr] @ git+https://github.com/NVIDIA/NeMo.git@6acb47cb654fa64f03880ffcc6668a9fc6d37c73'
uv pip install --python .venv_nemo/bin/python -r requirements.txt -r requirements-parakeet.txt
```

Verified package anchors:

```text
torch==2.11.0+cu128
torchaudio==2.11.0+cu128
nemo-toolkit==3.1.0+6acb47cb6
av==17.1.0
sherpa-onnx==1.13.3
```

Audio decode (webm/opus mic input → 16 kHz mono PCM) runs on the vtt-owned
PyAV decoder (`vtt/audio_decode.py`), so this venv needs `av` — pinned in
`requirements.txt` / `requirements-parakeet.txt` — NOT faster-whisper.
faster-whisper is gone from `requirements.txt` entirely (the Whisper fallback
engine was removed 2026-07-16, VTT-2); Nemotron and Parakeet no
longer import it.

## Production environment variables

```bash
export VTT_NEMOTRON_DIR=/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b
export VTT_PARAKEET_DIR=/home/user/agent_observatory/video_transformation_to_text/models/parakeet/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
```

Nemotron restores the `.nemo` checkpoint on CPU, converts the eval model to fp16
when possible, then moves it to CUDA. That avoids a state-dict load spike on a
3090 that already has a resident LLM.

Run a non-live test server:

```bash
PYTHONPATH=. \
PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True \
VTT_NEMOTRON_DIR=/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b \
VTT_PARAKEET_DIR=/home/user/agent_observatory/video_transformation_to_text/models/parakeet/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8 \
.venv_nemo/bin/python -m vtt.server --host 127.0.0.1 --port 18077
```
