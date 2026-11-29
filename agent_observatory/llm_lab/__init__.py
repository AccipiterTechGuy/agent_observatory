"""LLM Lab — a self-contained sibling package for the agent observatory.

Serves a chat page at /lab where you can start/stop/swap a local llama.cpp
``llama-server`` for any GGUF listed in ``config/llm_lab_registry.yaml`` and
stream OpenAI-compatible chat completions from it.

Fully self-contained (no outside job system): server lifecycle is a tracked
``subprocess.Popen`` child (no systemd, no HOLD flag), and the only start
precondition is enough free GPU VRAM plus a free port.
"""
