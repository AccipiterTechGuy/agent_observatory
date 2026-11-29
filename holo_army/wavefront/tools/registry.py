"""Data-driven tool registry — `name -> schema -> handler -> risk_class -> source`.

Registration is a list the loader populates (the 7 core tools first, skills later in HA-1.5), never a
chain of ``if name == ...`` branches (08_skills.md §5.1 — the registry is "skills-shaped" from day one).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

RISK_CLASSES = ("read", "write", "exec")

# A handler takes the validated args dict and a ToolContext, and returns the observation string.
Handler = Callable[[dict, Any], str]


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: dict          # JSON-schema "parameters" object
    handler: Handler
    risk_class: str       # read | write | exec
    source: str = "core"  # core | skill | ...

    def openai_tool(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.schema or {"type": "object", "properties": {}},
            },
        }


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if spec.risk_class not in RISK_CLASSES:
            raise ValueError(f"tool {spec.name!r}: bad risk_class {spec.risk_class!r}")
        self._tools[spec.name] = spec
        return spec

    def register_many(self, specs: Iterable[ToolSpec]) -> None:
        for s in specs:
            self.register(s)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return list(self._tools)

    def specs(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def openai_tools(self) -> list[dict]:
        return [s.openai_tool() for s in self._tools.values()]
