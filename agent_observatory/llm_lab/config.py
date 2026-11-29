"""Load LLM Lab config / registry / presets from this package's config dir.

All paths resolve relative to the llm_lab/ package dir — nothing reaches outside
this package into another project.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from observatory.platform import make_shared_reader


LAB_ROOT = Path(__file__).resolve().parent
CONFIG_DIR = LAB_ROOT / "config"
# Machine-specific configs are gitignored; portable *.example.yaml templates ship in
# the repo and are used as a fallback when the real file is absent (e.g. a fresh clone).
CONFIG_PATH = CONFIG_DIR / "llm_lab_config.yaml"
CONFIG_EXAMPLE = CONFIG_DIR / "llm_lab_config.example.yaml"
REGISTRY_PATH = CONFIG_DIR / "llm_lab_registry.yaml"
REGISTRY_EXAMPLE = CONFIG_DIR / "llm_lab_registry.example.yaml"
PRESETS_PATH = CONFIG_DIR / "presets.yaml"

RUNS_DIR = LAB_ROOT / "runs"
WORKSPACE_DIR = LAB_ROOT / "workspace"
# Default model location: inside the package (gitignored). Drop .gguf files here, or
# point the registry / a gitignored llm_lab_config.yaml elsewhere (e.g. a big disk).
MODELS_DIR = LAB_ROOT / "models"


@dataclass
class ServerCfg:
    host: str = "127.0.0.1"
    port: int = 8090
    bin: str = "llama-server"  # found on PATH by default; override in llm_lab_config.yaml
    model: str = ""            # fallback only; real paths live per-row in the registry
    context_size: int = 131072
    cache_type_k: str = "q8_0"
    cache_type_v: str = "q8_0"
    n_gpu_layers: int = 999
    flash_attn: str = "on"
    jinja: bool = True
    extra_args: list[str] = field(default_factory=list)
    start_ready_timeout_seconds: int = 120
    start_min_vram_free_mib: int = 20_000
    vram_headroom_mib: int = 512
    # vLLM engine — registry rows with ``engine: vllm``. ``vllm_bin`` is the ``vllm`` CLI of a
    # venv with vLLM installed (bare name = resolved on $PATH). Its venv's bin goes first on the
    # child's PATH: vLLM compiles kernels with that venv's ninja on a first start. ``vllm_env``
    # adds to (and overrides) the engine defaults in server_ctl._VLLM_ENV. vLLM loads, compiles
    # and captures CUDA graphs before /v1/models answers — minutes, not llama-server's seconds.
    vllm_bin: str = "vllm"
    vllm_env: dict[str, str] = field(default_factory=dict)
    vllm_start_ready_timeout_seconds: int = 900


@dataclass
class ChatCfg:
    temperature: float = 0.7
    top_p: float = 0.95
    max_tokens: int = 4096
    system_prompt: str = ""


@dataclass
class LabConfig:
    server: ServerCfg = field(default_factory=ServerCfg)
    chat: ChatCfg = field(default_factory=ChatCfg)
    runs_dir: Path = field(default_factory=lambda: RUNS_DIR)


def _filter_dc_kwargs(dc_cls: type, raw: dict[str, Any]) -> dict[str, Any]:
    """Drop unknown YAML keys so they don't crash the dataclass loader."""
    fields = dc_cls.__dataclass_fields__  # type: ignore[attr-defined]
    return {k: v for k, v in raw.items() if k in fields}


def load_config(path: Path = CONFIG_PATH) -> LabConfig:
    # Prefer the machine-local (gitignored) config; fall back to the shipped template.
    if not path.exists() and CONFIG_EXAMPLE.exists():
        path = CONFIG_EXAMPLE
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    raw = raw or {}
    server = ServerCfg(**_filter_dc_kwargs(ServerCfg, raw.get("server") or {}))
    chat = ChatCfg(**_filter_dc_kwargs(ChatCfg, raw.get("chat") or {}))
    return LabConfig(server=server, chat=chat, runs_dir=RUNS_DIR)


def load_registry(path: Path = REGISTRY_PATH) -> dict[str, Any]:
    # Prefer the machine-local (gitignored) registry; fall back to the shipped template.
    if not path.exists() and REGISTRY_EXAMPLE.exists():
        path = REGISTRY_EXAMPLE
    # A share-delete read on Windows: the settings save atomically REPLACES this file while the
    # Lab page and the server poll it, and a plain open there blocks the replace (WinError 5).
    return yaml.safe_load(make_shared_reader().read_text(path, encoding="utf-8")) or {} if path.exists() else {}


def load_presets(path: Path = PRESETS_PATH) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
