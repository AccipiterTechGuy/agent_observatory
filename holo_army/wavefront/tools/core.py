"""Assemble the core tool set into a Registry. The loader is a list, never an if/elif chain."""
from __future__ import annotations

from . import edit_tool, finish, fs, search, shell
from .registry import Registry

# Order is purely cosmetic (it sets the tool-list order shown to the model).
CORE_SPECS = [*fs.SPECS, *edit_tool.SPECS, *search.SPECS, *shell.SPECS, *finish.SPECS]


def build_core_registry() -> Registry:
    reg = Registry()
    reg.register_many(CORE_SPECS)
    return reg
