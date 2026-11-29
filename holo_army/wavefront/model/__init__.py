"""Model layer: the single HTTP adapter to the local model + the capability probe."""
from .client import Client, Reply, ToolCall, parse_reply
from .caps import Caps, probe

__all__ = ["Client", "Reply", "ToolCall", "parse_reply", "Caps", "probe"]
