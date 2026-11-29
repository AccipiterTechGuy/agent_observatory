"""The minimal Claude-Code-*like* pane surface (HA-0.10): banner, streamed text, one-line tool
log, colorized inline diff. A PTY citizen — natural language in, rendered stream out via stdout."""
from .render import Renderer

__all__ = ["Renderer"]
