"""Operator's LOCAL model aliases for hermes, merged into the hermes calibration.  # TRAIN-MODULE

Hermes' ``/model`` picker lists the providers it knows; an operator's own aliases in
``~/.hermes/config.yaml`` (``model_aliases: {local-small: {model: ..., provider: local-llm}}``) are
accepted by ``/model <alias>`` but are not a picker row, so a recalibration would drop them from
``agents.hermes.models`` and every loadout using them would clamp to ``auto``. This module reads the
aliases whose provider points at a LOOPBACK endpoint (the local llmr router, 127.0.0.1:8700) and the
hermes probe puts them first in the catalog.

Setup lines: ``/model {model}`` is the accepted live-switch form (verified 2026-10-11 in a live REPL with
the train's own send recipe: clear → one chunk → 0.35 s → Enter switched 4/4, session-scoped), then
``/reasoning {effort}`` (Hermes prints "Reasoning effort set to '<level>' (this session …)"). An ``auto``
effort omits the line, and Hermes keeps its own level (``agent.reasoning_effort``, per model
``agent.reasoning_overrides``).

Efforts: :data:`EFFORTS` is what Hermes accepts for any provider (it clamps per provider). A local alias
is narrowed to what the ENGINE behind its router route accepts (:data:`ENGINE_EFFORTS`, keyed by route-id
prefix): the DeepSeek V4.1 offload engine (vLLM) rejects ``medium`` with a 400, Strata takes
none/low/medium/high (high = the model's top level). Hermes' custom provider forwards the level unchanged.

Config path: ``OBSERVATORY_HERMES_CONFIG`` (tests), else ``$HERMES_HOME/config.yaml``, else
``~/.hermes/config.yaml``. A missing/unreadable file means "no local aliases", never an error.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

#: the hermes live-switch lines the departure types for a chosen model / effort
SETUP_TEMPLATE = ["/model {model}", "/reasoning {effort}"]

#: the levels Hermes' /reasoning accepts that the board offers (minimal/ultra left out)
EFFORTS = ["low", "medium", "high", "xhigh", "max"]

#: router route-id prefix -> the levels that engine accepts (checked against the engines 2026-10-11)
ENGINE_EFFORTS = {
    "offload-deepseek": ["low", "high", "max"],
    "strata-": ["low", "medium", "high"],
}

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def config_path() -> Path:
    explicit = os.environ.get("OBSERVATORY_HERMES_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    home = os.environ.get("HERMES_HOME")
    return (Path(home).expanduser() if home else Path.home() / ".hermes") / "config.yaml"


def _is_loopback(url: str) -> bool:
    try:
        return (urlparse(str(url)).hostname or "") in _LOOPBACK
    except ValueError:
        return False


def _load(path: Path | None) -> dict:
    try:
        import yaml
        data = yaml.safe_load((path or config_path()).read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 — no file / bad YAML / no yaml module = no local aliases
        return {}
    return data if isinstance(data, dict) else {}


_raw_cache: dict = {"key": None, "value": {}}


def read_config() -> dict:
    """The whole Hermes config as a dict (read-only, cached by mtime+size; {} when absent/bad).

    The ONE reader of this file outside the train's calibration: the Hermes pane tag
    (observatory/hermes_pane_tag.py) is handed this dict by /api/terminals, because nothing under
    observatory/ may name an agent folder (tests/test_no_agent_folder_reads.py, Phase E)."""
    path = config_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _raw_cache["key"] != key:
        _raw_cache["key"], _raw_cache["value"] = key, _load(path)
    return _raw_cache["value"]


def _local_alias_specs(data: dict) -> dict:
    """{alias: spec} (config order) for aliases whose provider's api/base_url is a loopback endpoint."""
    providers = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    local_providers = {
        name for name, spec in providers.items()
        if isinstance(spec, dict) and _is_loopback(spec.get("api") or spec.get("base_url") or "")
    }
    aliases = data.get("model_aliases") if isinstance(data.get("model_aliases"), dict) else {}
    return {str(alias): spec for alias, spec in aliases.items()
            if isinstance(spec, dict) and spec.get("provider") in local_providers}


def local_aliases(path: Path | None = None) -> list[str]:
    """Alias names (config order) whose provider's api/base_url is a loopback endpoint."""
    return list(_local_alias_specs(_load(path)))


def local_efforts_by_model(path: Path | None = None) -> dict:
    """{alias: levels} for local aliases whose route's engine has a known level set; others keep EFFORTS."""
    out = {}
    for alias, spec in _local_alias_specs(_load(path)).items():
        route = str(spec.get("model") or "")
        for prefix, levels in ENGINE_EFFORTS.items():
            if route.startswith(prefix):
                out[alias] = list(levels)
                break
    return out
