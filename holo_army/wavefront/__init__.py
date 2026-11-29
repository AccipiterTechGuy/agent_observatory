"""Holo Army harness — the single-agent "soldier" (internal package name: wavefront).

Drives a local model on an OpenAI-compatible endpoint (llama.cpp llama-server, default :8090),
runs as a ptyd PTY pane in the observatory, and routes privileged effects through the gate.

Clean-provenance: original code, learning architecture only from permissive refs
(aider Apache-2.0, OpenHands MIT, swe-agent MIT) + public llama.cpp/OpenAI docs. No Anthropic
code, no `claude` CLI, no "Claude" branding in the shipped product.
"""

__version__ = "0.0.1"
