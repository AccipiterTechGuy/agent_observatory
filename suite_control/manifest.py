"""The installation manifest — the record every install/repair/uninstall reads.

One JSON file at the repo root (``.suite_manifest.json``, gitignored) captures what
this host actually installed: suite version, OS/arch/Python, per-component venv
paths with dependency-lock fingerprints, downloaded asset checksums, the last
successful smoke-test, and the provenance of important config values.  It is the
source of truth for uninstall (remove only what we own), repair (what is stale),
and diagnostics.  Writes are atomic AND durable (fsync of file and parent dir); a
missing or corrupt manifest degrades to an empty one rather than crashing callers.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .durability import fsync_parent_dir

MANIFEST_NAME = ".suite_manifest.json"
MANIFEST_VERSION = 1


def file_fingerprint(path: Path) -> str:
    """SHA-256 of a requirements/lock file — the dependency identity we pin to."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def suite_version(root: Path) -> str:
    """Best-effort suite version: a VERSION file, else git description, else 'unknown'."""
    version_file = root / "VERSION"
    if version_file.is_file():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    try:
        described = subprocess.run(
            ["git", "-C", str(root), "describe", "--always", "--dirty", "--tags"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if described.returncode == 0 and described.stdout.strip():
            return described.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def host_facts() -> dict[str, Any]:
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
    }


@dataclass(slots=True)
class Manifest:
    root: Path
    path: Path
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, root: Path) -> "Manifest":
        root = Path(root).resolve()
        path = root / MANIFEST_NAME
        data: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        data.setdefault("manifest_version", MANIFEST_VERSION)
        data.setdefault("suite_version", suite_version(root))
        data.setdefault("host", host_facts())
        data.setdefault("components", {})
        data.setdefault("assets", {})
        data.setdefault("agent_clis", {})
        data.setdefault("config_provenance", {})
        return cls(root, path, data)

    def save(self, *, now: str) -> None:
        self.data["manifest_version"] = MANIFEST_VERSION
        self.data["suite_version"] = suite_version(self.root)
        self.data["host"] = host_facts()
        self.data["updated_at"] = now
        self.data.setdefault("installed_at", now)
        # Same durability bar as the installer's journals: atomic replace alone can
        # still lose the bytes (or the rename) on power failure, and the manifest is
        # what uninstall/repair trust to know which envs and assets the suite owns.
        temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            with temp.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(self.data, indent=2, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
            fsync_parent_dir(self.path)
        except OSError:
            temp.unlink(missing_ok=True)
            raise

    # -- components ---------------------------------------------------------
    def component(self, key: str) -> dict[str, Any] | None:
        entry = self.data["components"].get(key)
        return entry if isinstance(entry, dict) else None

    def record_component(self, key: str, entry: dict[str, Any]) -> None:
        self.data["components"][key] = entry

    def forget_component(self, key: str) -> None:
        self.data["components"].pop(key, None)

    # -- assets -------------------------------------------------------------
    def record_asset(self, name: str, entry: dict[str, Any]) -> None:
        self.data["assets"][name] = entry

    def record_config_provenance(self, provenance: dict[str, Any]) -> None:
        self.data["config_provenance"] = provenance

    # -- agent CLIs (optional, EXTERNAL, never suite-owned files) -------------
    def agent_clis(self) -> dict[str, Any]:
        entries = self.data.get("agent_clis")
        return entries if isinstance(entries, dict) else {}

    def record_agent_cli(self, runtime: str, entry: dict[str, Any]) -> None:
        """Remember an agent CLI this host installed: runtime, version, method, path.

        Deliberately NOT part of :meth:`owned_paths`. These binaries live in the
        operator's home under each vendor's own layout, are shared with everything else
        on the machine, and are updated by the vendors' own auto-updaters — uninstalling
        the suite must never delete them. The record exists so ``doctor`` can say how a
        CLI got here, not so uninstall can remove it.
        """
        self.data.setdefault("agent_clis", {})[runtime] = entry

    # -- owned launcher (.desktop) directory ---------------------------------
    def record_desktop_dir(self, path: str) -> None:
        """Remember where ``repair --desktop-dir`` last generated launcher files, so a
        later self-update can refresh them WITHOUT the caller having to re-specify the
        path every time (button-driven updates have no CLI flag to pass)."""
        self.data["desktop_dir"] = str(path)

    def desktop_dir(self) -> str | None:
        value = self.data.get("desktop_dir")
        return str(value) if value else None

    def owned_paths(self, *, include_assets: bool = True) -> list[str]:
        """Every filesystem path this manifest claims the suite owns."""
        paths: list[str] = []
        for entry in self.data["components"].values():
            if isinstance(entry, dict) and entry.get("venv_path"):
                paths.append(entry["venv_path"])
        if include_assets:
            for entry in self.data["assets"].values():
                if isinstance(entry, dict) and entry.get("path"):
                    paths.append(entry["path"])
        return paths
