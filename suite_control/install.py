"""The transactional cross-platform installer behind ``suitectl install``.

Every install/update is a transaction *per component venv*: build a staging env,
install pinned deps, verify imports, fetch+checksum assets, smoke-test the staged
env, then promote (active→backup, staging→active), verify the promoted env, and
only then delete the backup.  Any failure restores the previous working env and
preserves the failure logs — the installer never mutates the venv a running
service is using, never half-replaces an env, and never deletes the old working
env before the new one has passed final validation.

Environment ownership (plan §"Environment ownership", option A): per-component
``.venv`` dirs are kept exactly where :mod:`suite_control.services` resolves them;
the transaction stages a sibling dir and promotes it in place.  ``services.py`` is
therefore unchanged — the installer and the launcher agree on venv locations.

This module is the ORCHESTRATION category: what the installer owns (the component
table), what it decides (selection, preflight, the per-tier transaction and its
crash recovery), and what it reports.  The two machinery categories it drives live
beside it and are re-exported below:

* :mod:`suite_control.txn`    — crash-safe env promotion: fs primitives, the durable
  journal, ``EnvPromotion`` and its rollback invariants;
* :mod:`suite_control.assets` — install-time model/voice provisioning: the kokoro,
  Parakeet v3 and Chatterbox asset callbacks with their pins and load smokes.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .config import SuiteConfig
from . import licenses as _licenses
from .manifest import Manifest, file_fingerprint
from .platform import installation_checks, make_native_desktop_client, make_process_backend
from .services import chatterbox_venv, venv_python

# --------------------------------------------------------------------------- #
# FACADE (card B6). Two categories were extracted out of this file — the crash-safe
# promotion machinery (:mod:`suite_control.txn`) and the install-time asset
# provisioning (:mod:`suite_control.assets`) — and every name they own is re-exported
# here UNCHANGED, so `from suite_control.install import EnvPromotion` (and every other
# historical import path) keeps working exactly as before.
#
# Where a name is patched in tests, patch it on the module that DEFINES it: rebinding
# `suite_control.install._move` no longer reaches EnvPromotion, which now resolves
# `_move` from `suite_control.txn`'s globals.
#
# The re-export is COMPLETE for every name the two modules define. The one deliberate
# exclusion is `install.tarfile`: it was never part of this module's surface, only an
# import artifact of the extract helper that moved to `assets.py` (which imports it
# itself). Nothing repo-wide reads `suite_control.install.tarfile`.
# --------------------------------------------------------------------------- #
from .download import (  # noqa: F401 - facade: historically re-exported from here
    DownloadError, OfflineError, download_file, sha256_file)
from .durability import fsync_parent_dir  # noqa: F401 - facade
from .txn import (  # noqa: F401 - facade
    TXN_BEGIN, TXN_VERIFIED, EnvPromotion, JournalError, RollbackError,
    _journal_write, _move, _quarantine, _retry_fs, _rmtree)
from .assets import (  # noqa: F401 - facade
    _gpu_tts_assets, _hf_snapshot, _kokoro_identity_defect, _kokoro_load_defect,
    _model_load_defect, _ONNX_DTYPE, _onnx_initializer_dtypes, _parakeet_v3_asset_record,
    _parakeet_v3_dir_defect, _parakeet_v3_load_defect, _parakeet_v3_model_dir,
    _PARAKEET_V3_SMOKE, _pb_fields, _safe_extract_tar, _snapshot_defect,
    _snapshot_fingerprint, _stderr_tail, _varint, _voice_assets, _voice_in_assets,
    _warm_kokoro, _WEIGHT_SUFFIXES, ArtifactIdentityError, CHATTERBOX_MODELS,
    KOKORO_ASSET_SHA256, KOKORO_FORBIDDEN_DTYPES, KOKORO_MODEL_NAME, KOKORO_RELEASE,
    KOKORO_VOICES_NAME, PARAKEET_V3_ARCHIVE_SHA256, PARAKEET_V3_DIRNAME, PARAKEET_V3_FILES,
    PARAKEET_V3_URL)

PYTHON_FLOOR = (3, 11)
WINDOWS = os.name == "nt"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --------------------------------------------------------------------------- #
# Component table — one row per venv the installer owns.                       #
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Component:
    key: str
    tier: str
    service: str | None                     # managed service that uses this venv (refusal check)
    venv: Path
    requirements: Path
    imports: tuple[str, ...]                # staged import smoke test
    optional: bool = False
    assets: Callable[["Installer", Path, dict[str, str], bool], list[dict]] | None = None
    smoke: Callable[[Path], None] | None = None   # staged service boot smoke (injectable)


def component_table(config: SuiteConfig) -> dict[str, Component]:
    root = config.root
    obs = root / "agent_observatory"
    voice = obs / "voice"
    tts = obs / "head_animator" / "tts"
    vtt = root / "video_transformation_to_text"

    return {
        "ptyd": Component(
            "ptyd", "core", "ptyd", root / "pty_terminal" / ".venv",
            root / "pty_terminal" / "requirements.txt",
            ("fastapi", "uvicorn", "psutil", "pyte"),
        ),
        "observatory": Component(
            "observatory", "core", "observatory", obs / ".venv",
            obs / "requirements.txt",
            ("fastapi", "uvicorn", "jinja2", "yaml", "httpx", "websockets", "PIL", "psutil"),
        ),
        "voice": Component(
            "voice", "voice", "sidecar", voice / ".venv",
            voice / "requirements.txt",
            # kokoro_onnx anchors the tier since TTS-2: it is the GUARANTEED voice, so its import
            # missing means the tier cannot speak at all (piper held this slot until 2026-07-16).
            ("fastapi", "uvicorn", "multipart", "kokoro_onnx"),
            optional=True, assets=_voice_assets,
        ),
        "voice-in": Component(
            "voice-in", "voice-in", "vtt", vtt / ".venv",
            vtt / "requirements.txt",
            ("sherpa_onnx", "av"),
            optional=True, assets=_voice_in_assets,
        ),
        "gpu-tts": Component(
            "gpu-tts", "gpu-tts", "chatterbox", chatterbox_venv(config),
            tts / "requirements.txt",
            ("fastapi", "uvicorn", "soundfile", "torch", "torchaudio", "chatterbox"),
            optional=True, assets=_gpu_tts_assets,
        ),
        "lab": Component(
            "lab", "lab", None, root / ".proxy-venv",
            root / "local_llm" / "requirements.txt",
            ("litellm",),
            optional=True,
        ),
    }


TIER_ORDER = ["core", "voice", "voice-in", "gpu-tts", "lab"]

def _is_legacy_chatterbox(comp: Component) -> bool:
    from .services import LEGACY_CHATTERBOX_VENV
    if comp.key != "gpu-tts":
        return False
    try:
        return comp.venv.resolve() == LEGACY_CHATTERBOX_VENV.resolve()
    except OSError:
        return False


def _disk_short(preflight) -> bool:
    return any(level == "error" and message.startswith("insufficient disk")
               for level, message in preflight)


def _process_running_from(venv: Path) -> int | None:
    """pid of a process whose interpreter lives in ``venv``, or None (best-effort, read-only)."""
    try:
        import psutil
        root = str(venv.resolve()) + os.sep
        for proc in psutil.process_iter(["pid", "exe", "cmdline"]):
            info = proc.info
            paths = [info.get("exe") or ""] + list((info.get("cmdline") or [])[:1])
            for path in paths:
                if path and (os.path.realpath(path) + "").startswith(root):
                    return int(info["pid"])
                if path and path.startswith(str(venv) + os.sep):
                    return int(info["pid"])
    except Exception:
        return None
    return None


# Rough on-disk cost per tier (GiB) — the staged venv plus its models/weights. Used as a
# hard preflight gate: staging a torch tier onto a full disk corrupts nothing, but it
# wastes a long download and can wedge the machine, so refuse up front.
# voice dropped 6.0 -> 1.5 with the kokoro-onnx swap: no torch/CUDA/nvidia/triton/spaCy in the
# venv (~5.3 GB -> well under 0.5 GB) and the models are ~120 MB of ONNX + voices instead of a
# 313 MB HF snapshot. 1.5 leaves headroom for pip's build/wheel temp during the staged install.
TIER_DISK_GB = {"core": 1.0, "voice": 1.5, "voice-in": 3.0, "gpu-tts": 8.0, "lab": 2.0}


# --------------------------------------------------------------------------- #
# Staged/promoted service boot smoke — the recipe per component                #
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class BootRecipe:
    argv: list[str]
    cwd: Path
    health_path: str
    port: int
    timeout: float
    env_extra: dict[str, str]


def _boot_recipe(installer: "Installer", comp: Component, python: Path) -> BootRecipe | None:
    """A safe, real boot of the staged/promoted service on an ephemeral port.

    Web services boot under uvicorn ``--lifespan off`` so the actual ASGI app serves
    HTTP and answers its real health route WITHOUT starting the background poller /
    loop_engine (which must never run a second instance beside the live suite).
    Heavy/model-loading services (vtt, gpu-tts) and the proxy (lab) have no cheap
    health boot — they get an honest import-only smoke, recorded truthfully.
    """
    root = installer.config.root
    port = _free_port()
    if comp.key == "ptyd":
        return BootRecipe([str(python), "-m", "ptyd.daemon"], root / "pty_terminal",
                          "/health", port, 20.0,
                          {"PTYD_HOST": "127.0.0.1", "PTYD_PORT": str(port)})
    if comp.key == "observatory":
        return BootRecipe(
            [str(python), "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
             "--port", str(port), "--no-access-log", "--lifespan", "off"],
            root / "agent_observatory", "/api/health", port, 40.0,
            {"OBSERVATORY_HOST": "127.0.0.1", "OBSERVATORY_PORT": str(port)})
    if comp.key == "voice":
        return BootRecipe(
            [str(python), "-m", "uvicorn", "stt_sidecar:app", "--host", "127.0.0.1",
             "--port", str(port), "--lifespan", "off"],
            root / "agent_observatory" / "voice", "/health", port, 40.0,
            {"STT_HOST": "127.0.0.1", "STT_PORT": str(port)})
    return None      # voice-in / gpu-tts / lab: import-only smoke (recorded honestly)


# --------------------------------------------------------------------------- #
# Result reporting                                                             #
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class ComponentResult:
    key: str
    tier: str
    ok: bool
    action: str                 # installed | updated | skipped | refused | failed
    detail: str = ""
    preserved: list[str] = field(default_factory=list)


@dataclass(slots=True)
class InstallResult:
    components: list[ComponentResult] = field(default_factory=list)
    preflight_ok: bool = True
    explicit: bool = False          # the caller named the tiers: none of them is best-effort
    # Native desktop client outcome ({ok, detail}); None where the OS has none or it was not
    # requested. Added 2026-11-11 (macOS HologramChat.app). Best-effort like optional tiers:
    # it never changes core_ok, but --strict counts it.
    desktop: dict | None = None

    @property
    def ok(self) -> bool:
        return (self.preflight_ok and all(item.ok for item in self.components)
                and (self.desktop is None or bool(self.desktop.get("ok"))))

    @property
    def core_ok(self) -> bool:
        """The exit gate for a non-strict install.

        Best-effort optional tiers only make sense when the caller asked for the
        DEFAULT set (core + whatever is enabled). When the caller explicitly named
        tiers, every one of them was requested, so a failure among them must be a
        failure — 'all(core components)' over a selection containing no core component
        is vacuously true and would report a failed `install --tier voice` as success.
        """
        if not self.preflight_ok:
            return False           # a refused preflight installed nothing
        if self.explicit:
            # You asked for these tiers, so every one of them must actually be there.
            # "skipped" is ok for a best-effort optional tier in the DEFAULT set, but as
            # an answer to an explicit request it means nothing was installed — and
            # `verify --tier <it>` would immediately exit 1, so install must not say 0.
            return bool(self.components) and all(
                item.action in {"installed", "updated"} for item in self.components)
        return all(item.ok for item in self.components if item.tier == "core")


# --------------------------------------------------------------------------- #
# Installer                                                                    #
# --------------------------------------------------------------------------- #
class Installer:
    def __init__(self, config: SuiteConfig, *, manager=None, output=print):
        self.config = config
        self.output = output
        self.components = component_table(config)
        self.manifest = Manifest.load(config.root)
        self.backend = make_process_backend()
        # Undo log for changes an asset callback makes to SHARED paths (the kokoro
        # assets dir, HF cache): the env rollback cannot reach those.
        self._asset_undo: list[dict] = []
        self._asset_tier: str | None = None
        # Optional components that degraded (A3): reported AND recorded, never hidden.
        self._degradations: dict[str, str] = {}
        if manager is None:
            from .manager import SuiteManager
            manager = SuiteManager(config, output=lambda *_: None)
        self.manager = manager

    # -- environment for install-time subprocesses --------------------------
    def install_env(self, *, offline: bool) -> dict[str, str]:
        """Env for pip/download subprocesses.

        Repo-contained cache dirs are exported BEFORE any torch/HF import so those
        libraries never scatter caches outside the install (ledger #14), using the
        SAME layout the runtime reads (``HF_HOME``=cache, hub at ``<cache>/hub``).

        Install is the one place allowed to reach the network, so the runtime's
        offline default (``service_environment``) is explicitly lifted here unless the
        caller asked for an offline install — otherwise every fetch would fail.
        """
        env = self.config.service_environment()
        cache = self.config.hf_cache
        torch_cache = self.config.root / ".cache" / "torch"
        xdg = self.config.root / ".cache" / "xdg"
        for path in (cache / "hub", torch_cache, xdg):
            path.mkdir(parents=True, exist_ok=True)
        env["HF_HOME"] = str(cache)
        env["HF_HUB_CACHE"] = str(cache / "hub")
        env["TORCH_HOME"] = str(torch_cache)
        env.setdefault("XDG_CACHE_HOME", str(xdg))
        if offline:
            env["HF_HUB_OFFLINE"] = "1"
            env["TRANSFORMERS_OFFLINE"] = "1"
        else:
            env.pop("HF_HUB_OFFLINE", None)
            env.pop("TRANSFORMERS_OFFLINE", None)
        return env

    # -- selection ----------------------------------------------------------
    def select(self, tiers: Iterable[str] | None, *, with_gpu_tts: bool = False) -> list[Component]:
        requested = [t.strip().lower() for t in (tiers or []) if t.strip()]
        if not requested or requested == ["all"]:
            chosen = (list(self.components.values()) if requested == ["all"]
                      else self._enabled(with_gpu_tts=with_gpu_tts))
        else:
            chosen = []
            for tier in requested:
                matches = [c for c in self.components.values() if c.tier == tier or c.key == tier]
                if not matches:
                    raise ValueError(f"unknown tier/component: {tier}")
                chosen.extend(matches)
        # de-duplicate, keep tier order deterministic
        seen: dict[str, Component] = {}
        for comp in sorted(chosen, key=lambda c: (TIER_ORDER.index(c.tier), c.key)):
            seen[comp.key] = comp
        return list(seen.values())

    def gpu_tts_installed(self) -> bool:
        return venv_python(self.components["gpu-tts"].venv).is_file()

    def _enabled(self, *, with_gpu_tts: bool = False) -> list[Component]:
        """The default install: EVERYTHING the suite runs (operator ruling 2026-10-18 — whether a
        voice service STARTS is a Settings switch, not an install choice). The GPU voice
        (Chatterbox: torch + weights, several GB, NVIDIA only) is the one tier that is ASKED
        (``with_gpu_tts``) unless the config already turns it on."""
        keys = ["ptyd", "observatory"]
        if self.config.voice:
            keys.append("voice")
        if self.config.voice_in:
            keys.append("voice-in")
        # an already-installed GPU voice stays in the default set, so update / verify / repair keep
        # it in sync (it is started whenever its env exists — services.enabled_order)
        if self.config.gpu_tts or with_gpu_tts or self.gpu_tts_installed():
            keys.append("gpu-tts")
        keys.append("lab")
        return [self.components[k] for k in keys]

    # -- running-service refusal -------------------------------------------
    def _service_blocking(self, comp: Component) -> str | None:
        if comp.service is None:
            # an env with no managed service (the lab's LiteLLM proxy): refuse while ANY process
            # still runs from it — promoting a venv under a live proxy breaks it mid-request
            user = _process_running_from(comp.venv)
            return f"a process is running from that env (pid {user})" if user else None
        if comp.service not in self.manager.specs:
            return None
        state = self.manager.state(self.manager.specs[comp.service])
        if state.get("state") in {"running", "starting"} or state.get("healthy"):
            return f"{comp.service} is {state.get('state')} on that env"
        return None

    # -- staged build -------------------------------------------------------
    def _log_dir(self) -> Path:
        path = self.config.root / ".suite_install_logs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # -- crash-recovery journal (ONE per tier, never per component) ---------
    def _txn_path(self, tier: str) -> Path:
        return self._log_dir() / f"tier.{tier}.txn.json"

    def _txn_write(self, tier: str, payload: dict) -> None:
        # Every journal failure surfaces as JournalError, so the one caller that must
        # react (the tier commit) can roll back instead of dying on a stray OSError.
        try:
            _journal_write(self._txn_path(tier), payload)
        except JournalError:
            raise
        except OSError as exc:
            raise JournalError(f"could not journal the {tier} tier: {exc}") from exc

    def _txn_begin(self, tier: str, entries: list[dict]) -> None:
        """Record the whole tier's in-flight promotion BEFORE the first destructive move.

        ONE journal for the entire tier, listing every component. A caught exception can
        roll itself back, but a killed process or power loss cannot — this journal is
        what lets the NEXT suitectl invocation find the uniquely-named backups and put
        the tier back together.
        """
        self._txn_write(tier, {"tier": tier, "entries": entries, "phase": TXN_BEGIN})

    def _txn_commit_decision(self, tier: str, manifest_entries: dict, now: str) -> None:
        """The single durable commit point for the ENTIRE tier.

        Marking components one at a time would split a tier across versions: a kill
        between two marks would leave recovery keeping one NEW and restoring the other
        OLD. One atomic write decides for all of them, so recovery is always all-OLD or
        all-NEW — and it carries the complete next manifest, so a kill mid-commit cannot
        leave promoted envs that the manifest does not own (which would strand them:
        verify would skip their asset checks and uninstall could not remove them).
        """
        path = self._txn_path(tier)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # Returning quietly here would let the caller drop every backup as though the
            # decision were durable — a non-transactional commit with no recovery.
            raise JournalError(f"cannot read the tier journal {path} to commit: {exc}") from exc
        payload["phase"] = TXN_VERIFIED
        payload["manifest_entries"] = manifest_entries
        payload["now"] = now
        self._txn_write(tier, payload)        # raises JournalError unless it lands + verifies
        confirmed = json.loads(path.read_text(encoding="utf-8"))
        if confirmed.get("phase") != TXN_VERIFIED or confirmed.get("manifest_entries") != manifest_entries:
            raise JournalError(f"tier journal {path} does not hold the full commit decision")

    def _txn_end(self, tier: str) -> None:
        self._txn_path(tier).unlink(missing_ok=True)

    def recover_interrupted(self) -> list[str]:
        """Heal a transaction that a kill/power-loss left mid-promotion.

        Runs before any install/update/verify/repair reports or acts, so an
        interrupted install can never leave the product without an active env.

        The journal's PHASE is the authority, never the directory layout: a promoted
        env is trustworthy only once ``TXN_VERIFIED`` was durably recorded. Any other
        live phase means confirmation did not complete, so whatever sits in the active
        slot is unvalidated — it is moved aside (never deleted) and the known-good
        backup is restored. Inferring "completed" from active+backup both existing
        would delete the only good env to keep one that never passed validation.
        """
        actions: list[str] = []
        log_dir = self.config.root / ".suite_install_logs"
        if not log_dir.is_dir():
            return actions
        for txn in sorted(log_dir.glob("tier.*.txn.json")):
            try:
                data = json.loads(txn.read_text(encoding="utf-8"))
                entries = list(data["entries"])
                tier = str(data.get("tier", txn.stem))
            except (OSError, ValueError, KeyError, TypeError):
                txn.unlink(missing_ok=True)
                continue
            phase = data.get("phase", TXN_BEGIN)
            committed = phase == TXN_VERIFIED
            stuck = False
            if committed:
                # Finish the commit the kill interrupted: the decision carried the whole
                # next manifest, so ownership is restored before the backups go.
                manifest_entries = data.get("manifest_entries") or {}
                if manifest_entries:
                    try:
                        self._apply_manifest_entries(
                            manifest_entries, now=data.get("now") or time.strftime("%Y-%m-%dT%H:%M:%S%z"))
                        actions.append(f"recovered tier {tier}: re-applied the committed manifest "
                                       f"for {', '.join(sorted(manifest_entries))}")
                    except OSError as exc:
                        # Recovery must never crash the operator's command. The commit
                        # decision still holds the manifest, so KEEP the journal and let
                        # the next invocation retry the re-apply (idempotent).
                        actions.append(f"WARN: could not re-apply the committed manifest for "
                                       f"tier {tier} ({exc}); keeping its journal so the next "
                                       f"run retries")
                        stuck = True
                # The tier committed, so its assets are KEEPERS: drop the undo journal
                # before it can be replayed and roll good assets back.
                (log_dir / f"assets.{tier}.txn.json").unlink(missing_ok=True)
            for entry in entries:
                try:
                    action = (self._recover_commit(entry) if committed
                              else self._recover_rollback(entry, tier))
                except OSError as exc:
                    # Still locked/unwritable: keep the journal so the NEXT run retries the
                    # WHOLE tier, and never let a recovery failure crash the operator's command.
                    actions.append(f"WARN: could not finish recovering {entry.get('component')} "
                                   f"({exc}); its previous env is preserved at "
                                   f"{entry.get('backup')} — retry, or restore it by hand")
                    stuck = True
                    continue
                if action:
                    actions.append(action)
            if not stuck:
                txn.unlink(missing_ok=True)
        # A kill during phase 1b dies BEFORE any tier journal exists, so the asset
        # journal is the only record of what was touched: replay it on its own.
        actions.extend(self._recover_assets())
        for action in actions:
            self.output(action)
        return actions

    def _recover_commit(self, entry: dict) -> str | None:
        """The tier's commit decision was durable: finish it — keep NEW, drop the backup."""
        backup, staging = Path(entry["backup"]), Path(entry["staging"])
        if backup.exists():
            _rmtree(backup)
        if staging.exists():
            _rmtree(staging)
        return (f"recovered {entry['component']}: its tier was verified before the "
                f"interruption; kept the new env and dropped the stale backup")

    def _recover_rollback(self, entry: dict, tier: str) -> str | None:
        """No durable commit => the tier never completed: put this component back to OLD.

        Whatever sits in the active slot was never confirmed healthy, so it is moved
        aside (never deleted) and the known-good previous env is restored.
        """
        active, staging, backup = (Path(entry["active"]), Path(entry["staging"]),
                                   Path(entry["backup"]))
        had_active = bool(entry.get("had_active", backup.exists()))
        failed = active.parent / f".{active.name}.failed"
        note: str | None = None
        if had_active and backup.exists():
            if active.exists():
                if failed.exists():
                    _rmtree(failed)
                _move(active, failed)          # the unverified new env, preserved
            _move(backup, active)
            note = (f"recovered {entry['component']}: its tier was never verified; restored "
                    f"the previous working env to {active}")
        elif had_active:
            note = (f"recovered {entry['component']}: interrupted before its promotion began; "
                    f"the existing env was untouched")
        elif active.exists():
            if failed.exists():
                _rmtree(failed)
            _move(active, failed)
            note = (f"recovered {entry['component']}: interrupted fresh install was never "
                    f"verified; that env is preserved at {failed} (re-run: suitectl "
                    f"install --tier {tier})")
        else:
            note = (f"recovered {entry['component']}: interrupted fresh install left no env "
                    f"(re-run: suitectl install --tier {tier})")
        if staging.exists():
            _rmtree(staging)
        return note

    def _run(self, argv: list[str], *, env: dict[str, str], log: Path) -> None:
        with log.open("ab", buffering=0) as handle:
            handle.write(("$ " + " ".join(argv) + "\n").encode("utf-8", "replace"))
            completed = subprocess.run(argv, env=env, stdout=handle,
                                       stderr=subprocess.STDOUT, check=False)
        if completed.returncode != 0:
            raise RuntimeError(f"command failed (exit {completed.returncode}): {' '.join(argv[:4])}… — see {log}")

    def _import_smoke(self, python: Path, modules: tuple[str, ...], env: dict[str, str]) -> None:
        if not modules:
            return
        completed = subprocess.run(
            [str(python), "-c", "import " + ",".join(modules)],
            env=env, capture_output=True, text=True, check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"import smoke failed ({','.join(modules)}): {completed.stderr.strip()[:400]}")

    def _terminate(self, proc) -> None:
        try:
            import psutil
            self.backend.terminate(psutil.Process(proc.pid), group_owned=True)
        except Exception:  # noqa: BLE001 - best-effort teardown of a smoke process
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _service_smoke(self, comp: Component, python: Path, *, phase: str) -> dict:
        """Boot the staged/promoted service and confirm its real health route.

        Network-free, ephemeral port, shared runtime state redirected to a scratch
        dir, and web apps booted under ``--lifespan off`` so no background poller /
        loop_engine starts beside the live suite. Raises if the service fails to
        become healthy; returns an honest record of what was checked."""
        recipe = _boot_recipe(self, comp, python)
        if recipe is None:
            return {"boot": False, "detail": f"import smoke only (no cheap health boot for {comp.key})"}
        env = self.install_env(offline=True)
        env.update(recipe.env_extra)
        smoke_state = self._log_dir() / f"{comp.key}.smoke-state"
        _rmtree(smoke_state)
        smoke_state.mkdir(parents=True, exist_ok=True)
        env["OBSERVATORY_SESSIONS_DIR"] = str(smoke_state / "sessions")
        env["OBSERVATORY_AUDIT_ROOT"] = str(smoke_state / "audit")
        if "PTYD_PORT" not in recipe.env_extra:      # isolate any pane polling from the live ptyd
            env["PTYD_PORT"] = str(_free_port())
        env["PTYD_BASE"] = f"http://127.0.0.1:{env['PTYD_PORT']}"
        from .manager import http_ready
        log = self._log_dir() / f"{comp.key}.smoke.log"
        url = f"http://127.0.0.1:{recipe.port}{recipe.health_path}"
        with log.open("ab", buffering=0) as handle:
            handle.write(f"$ [{phase}] {' '.join(recipe.argv)}\n".encode("utf-8", "replace"))
            proc = self.backend.popen(recipe.argv, cwd=str(recipe.cwd), env=env,
                                      stdin=subprocess.DEVNULL, stdout=handle,
                                      stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + recipe.timeout
            while time.monotonic() < deadline and proc.poll() is None:
                if http_ready(url, timeout=1.0):
                    return {"boot": True, "detail": f"{phase} boot: {url} answered 2xx"}
                time.sleep(0.25)
            reason = "process exited during boot" if proc.poll() is not None else "health timeout"
            try:
                tail = log.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
            except OSError:
                tail = "<smoke log unreadable>"
            # Windows hosted runners commonly use cp1252 for the console.  A
            # Unicode replacement glyph from a service traceback must not hide
            # the actual staged-smoke failure while reporting it.
            tail = tail.encode("ascii", "replace").decode("ascii")
            detail = f"; log tail: {tail}" if tail else "; smoke log empty"
            raise RuntimeError(
                f"{comp.key} {phase} service smoke failed: {reason} at {url} "
                f"(see {log}){detail}"
            )
        finally:
            self._terminate(proc)

    def _build_staged(self, comp: Component, staging: Path, *, offline: bool, log: Path) -> None:
        """Build + import-check the staged env ONLY.

        Assets and the boot smoke deliberately live in ``_stage_assets_and_smoke``: an
        asset callback writes to SHARED active paths, so it must not run until every
        component in the tier has proven it can build.
        """
        env = self.install_env(offline=offline)
        _rmtree(staging)
        self._run([sys.executable, "-m", "venv", str(staging)], env=env, log=log)
        python = venv_python(staging)
        if not offline:                       # pip self-upgrade needs the network
            try:
                self._run([str(python), "-m", "pip", "install", "--upgrade", "pip"], env=env, log=log)
            except RuntimeError:
                self.output(f"  WARN: pip self-upgrade failed for {comp.key}; continuing with bundled pip")
        pip_args = [str(python), "-m", "pip", "install"]
        if offline:
            pip_args.append("--no-index")
        pip_args += ["-r", str(comp.requirements)]
        self._run(pip_args, env=env, log=log)
        self._import_smoke(python, comp.imports, env)

    def _finalize_and_verify(self, comp: Component, staging: Path) -> dict:
        """Everything that must pass BEFORE the promotion may be called verified.

        Ordering matters: the venv is re-homed off the staging path FIRST, then the
        product smoke runs against the finished env. Re-homing after verification (or
        after the durable verified marker) would let a kill leave console scripts
        pointing at a vanished staging interpreter while recovery trusted the env and
        dropped the only known-good backup. A re-home failure raises here, inside the
        promotion's try, so it rolls back like any other validation failure.
        """
        _rehome_scripts(comp.venv, staging)     # staged path -> final path (ledger #1)
        return self._verify_promoted(comp)

    def _console_script_smoke(self, comp: Component) -> None:
        """Execute a console script from the FINAL path — proof the re-home landed.

        ``venv/bin/python -m pip`` would pass even with a stale shebang, so it cannot
        catch a broken re-home; running ``venv/bin/pip`` itself does.
        """
        script = comp.venv / ("Scripts/pip.exe" if WINDOWS else "bin/pip")
        if not script.is_file():
            return                              # venv built without pip: nothing to prove
        completed = subprocess.run([str(script), "--version"], capture_output=True,
                                   text=True, check=False)
        if completed.returncode != 0:
            raise RuntimeError(
                f"console script {script} does not run from the promoted path "
                f"(stale re-home?): {_stderr_tail(completed.stderr or completed.stdout, 200)}"
            )

    def _verify_promoted(self, comp: Component) -> dict:
        env = self.install_env(offline=True)   # verification never hits the network
        self._import_smoke(venv_python(comp.venv), comp.imports, env)
        self._console_script_smoke(comp)
        if comp.smoke is not None:
            comp.smoke(venv_python(comp.venv))
            return {"boot": True, "detail": "custom post-promotion smoke passed"}
        return self._service_smoke(comp, venv_python(comp.venv), phase="post-promotion")

    # -- the transaction: per TIER, not per component -----------------------
    def install_component(self, comp: Component, *, offline: bool, now: str) -> ComponentResult:
        """Install a single component as a one-component tier transaction."""
        return self.install_tier([comp], offline=offline, now=now)[0]

    def install_tier(self, comps: list[Component], *, offline: bool, now: str) -> list[ComponentResult]:
        """Install a whole tier atomically: a tier that fails installs NOTHING of itself.

        Three phases, because promoting each component as it finishes would leave the
        earlier ones installed when a later one fails (plan D4 / the briefing's
        per-tier transaction):
          1. BUILD every component's staged env and validate it — nothing is touched;
          2. PROMOTE each (old env -> its own retained backup, staged -> active,
             re-home + product smoke). Every backup is kept;
          3. COMMIT: only once the WHOLE tier is verified are the components marked
             verified, their backups dropped and the manifest written.
        Any failure in 1 or 2 rolls back every already-promoted component in the tier
        and records nothing.
        """
        results: list[ComponentResult] = []
        buildable: list[Component] = []
        # PRECHECK FIRST, for the WHOLE tier. A refusal (or a required component with no
        # requirements file) is a hard stop: letting its siblings install around it is
        # exactly the partial mutation a per-tier transaction must not produce.
        blocked: list[ComponentResult] = []
        for comp in comps:
            blocking = self._service_blocking(comp)
            if _is_legacy_chatterbox(comp):
                # CHATTERBOX_VENV names the pre-repo env: promotion would move a fresh env OVER
                # it (and drop it as the "backup" at commit) — operator data, never replaced
                blocked.append(ComponentResult(
                    comp.key, comp.tier, False, "refused",
                    f"refusing to replace the legacy Chatterbox environment at {comp.venv} "
                    f"(CHATTERBOX_VENV points at it); remove that override to install the "
                    f"repo environment, or keep using the legacy one as it is"))
            elif blocking:
                blocked.append(ComponentResult(
                    comp.key, comp.tier, False, "refused",
                    f"refusing to mutate a live env: {blocking}; run "
                    f"`suitectl stop {comp.service}` first"))
            elif not comp.requirements.is_file() and not comp.optional:
                blocked.append(ComponentResult(
                    comp.key, comp.tier, False, "failed",
                    f"required component has no requirements file at {comp.requirements}"))
        if blocked:
            stopped = {item.key for item in blocked}
            return blocked + [ComponentResult(
                c.key, c.tier, False, "skipped",
                f"tier aborted before staging: {', '.join(sorted(stopped))} cannot be installed")
                for c in comps if c.key not in stopped]
        for comp in comps:
            if not comp.requirements.is_file():      # optional + absent: skip just this one
                results.append(ComponentResult(comp.key, comp.tier, comp.optional, "skipped",
                                               f"no requirements file at {comp.requirements}"))
            else:
                buildable.append(comp)
        if not buildable:
            return results

        # -- phase 1a: build every staged env. NO assets yet: an asset callback writes
        # to SHARED active paths (the kokoro assets dir, HF cache), so it must not run
        # until we know every component in the tier can at least build.
        tier = buildable[0].tier
        staged: list[tuple[Component, Path, Path, bool]] = []
        for comp in buildable:
            # Changed 2026-11-10: long staging names overflow espeak-ng's
            # 160-byte data-path buffer even when the final venv path fits.
            # Keep sibling staging/backup semantics and unique transaction paths.
            token = secrets.token_urlsafe(6)
            staging = comp.venv.parent / f".{comp.venv.name}.staging-{token}"
            backup = comp.venv.parent / f".{comp.venv.name}.backup-{token}"
            log = self._log_dir() / f"{comp.key}.log"
            try:
                self._build_staged(comp, staging, offline=offline, log=log)
            except Exception as exc:  # noqa: BLE001
                _rmtree(staging)
                for _c, _s, *_ in staged:          # discard the tier's other staged envs
                    _rmtree(_s)
                return results + self._tier_aborted(buildable, comp,
                                                    f"staged build failed (tier not promoted, "
                                                    f"previous envs and assets untouched): {exc}")
            staged.append((comp, staging, backup, comp.venv.exists()))

        # -- phase 1b: provision assets, recording an undo log so a later failure can
        # put the shared asset paths back exactly as they were.
        self._asset_journal_begin(tier)   # durable BEFORE any shared-path mutation
        built: list[tuple[Component, Path, Path, list[dict], dict, bool]] = []
        for comp, staging, backup, had_previous in staged:
            try:
                assets, smoke = self._stage_assets_and_smoke(comp, staging, offline=offline)
            except Exception as exc:  # noqa: BLE001
                self._undo_assets()                # shared assets back to their prior state
                for _c, _s, *_ in staged:
                    _rmtree(_s)
                return results + self._tier_aborted(buildable, comp,
                                                    f"asset provisioning failed (tier not "
                                                    f"promoted, assets restored): {exc}")
            built.append((comp, staging, backup, assets, smoke, had_previous))

        # -- phase 2: promote each, RETAINING every backup ---------------------
        self._txn_begin(tier, [{"component": c.key, "active": str(c.venv), "staging": str(s),
                                "backup": str(b), "had_active": had}
                               for c, s, b, _a, _sm, had in built])
        promoted: list[tuple[Component, EnvPromotion, list[dict], dict, bool]] = []
        for comp, staging, backup, assets, smoke, had_previous in built:
            promo = EnvPromotion(comp.venv, staging, backup)
            try:
                promo.run(lambda _active, c=comp, s=staging: self._finalize_and_verify(c, s))
            except RollbackError as rb:
                # Deliberately KEEP the journal: rollback failed (e.g. a lock), so the next
                # suitectl invocation must retry the whole tier's restore once it clears.
                self.output(f"  CRITICAL: {rb}")
                self.output(f"  manual recovery: nothing was deleted. Remove {rb.active} if it is "
                            f"incomplete, then `mv '{rb.old_env}' '{rb.active}'` to restore the "
                            f"previous env; the failed new env is preserved at {rb.new_env}. "
                            f"The next suitectl install/verify/repair will also retry this restore.")
                results.extend(self._abort_tier(promoted, comp, staged, RuntimeError(str(rb))))
                results.append(ComponentResult(comp.key, comp.tier, False, "failed", str(rb),
                                               preserved=[str(rb.old_env), str(rb.new_env)]))
                return results
            except Exception as exc:  # noqa: BLE001 - this component already rolled itself back
                _rmtree(staging)
                results.extend(self._abort_tier(promoted, comp, staged, exc))
                self._txn_end(tier)
                results.append(ComponentResult(
                    comp.key, comp.tier, False, "failed",
                    f"promotion failed, rolled back to previous env: {exc}"))
                return results
            promoted.append((comp, promo, assets, smoke, had_previous))

        # -- phase 3: ONE durable commit decision for the whole tier ------------
        # The manifest is computed FIRST and carried inside the decision, so the record
        # of what is installed commits atomically with the envs. A kill after the
        # decision leaves recovery able to finish exactly this work.
        entries = {comp.key: self._manifest_entry(comp, assets, smoke, now=now)
                   for comp, _promo, assets, smoke, _had in promoted}
        try:
            self._txn_commit_decision(tier, entries, now)  # from here recovery keeps ALL
        except JournalError as exc:
            # No durable decision => this tier is NOT committed. Dropping the backups now
            # would be a non-transactional commit with nothing able to undo it, so roll
            # the whole tier back instead. Every previous env survives.
            self.output(f"  CRITICAL: {exc}")
            self.output(f"  the tier was rolled back because its commit could not be "
                        f"journalled — no backup was dropped.")
            results.extend(self._abort_tier(promoted, promoted[0][0], staged, exc))
            return results
        self._apply_manifest_entries(entries, now=now)
        for comp, promo, assets, smoke, had_previous in promoted:
            promo.commit()                           # now the old envs may go
            results.append(ComponentResult(
                comp.key, comp.tier, True, "updated" if had_previous else "installed",
                f"log: {self._log_dir() / (comp.key + '.log')}"))
        self._asset_journal_end()   # committed: the assets are keepers, drop the undo
        self._txn_end(tier)
        _licenses.record_tier_licenses(self, entries, now=now)   # voice tiers; never fails the tier
        return results

    def _tier_aborted(self, buildable: list[Component], culprit: Component,
                      detail: str) -> list[ComponentResult]:
        """Nothing was promoted: the culprit failed, every other component is skipped."""
        out: list[ComponentResult] = []
        for comp in buildable:
            if comp is culprit:
                out.append(ComponentResult(comp.key, comp.tier, False, "failed", detail))
            else:
                out.append(ComponentResult(comp.key, comp.tier, False, "skipped",
                                           f"tier aborted: {culprit.key} failed"))
        return out

    def _abort_tier(self, promoted: list, culprit: Component, staged: list,
                    cause: BaseException) -> list[ComponentResult]:
        """Undo every component already promoted in this tier, and drop leftovers."""
        undone: list[ComponentResult] = []
        for comp, promo, *_ in promoted:
            try:
                promo.rollback_promoted(cause)
                detail = f"tier rolled back: {culprit.key} failed, previous env restored"
            except RollbackError as rb:              # keep the journal for the next run
                self.output(f"  CRITICAL: {rb}")
                undone.append(ComponentResult(comp.key, comp.tier, False, "failed", str(rb),
                                              preserved=[str(rb.old_env), str(rb.new_env)]))
                continue
            undone.append(ComponentResult(comp.key, comp.tier, False, "rolled-back", detail))
        for _c, _s, *_ in staged:
            _rmtree(_s)
        self._undo_assets()                          # shared assets back to their prior state
        return undone

    # -- asset staging + undo ----------------------------------------------
    def _stage_assets_and_smoke(self, comp: Component, staging: Path, *, offline: bool) -> tuple[list[dict], dict]:
        env = self.install_env(offline=offline)
        python = venv_python(staging)
        assets: list[dict] = []
        if comp.assets is not None:
            assets = comp.assets(self, python, env, offline)
        if comp.smoke is not None:
            comp.smoke(python)
            smoke = {"boot": True, "detail": "custom staged smoke passed"}
        else:
            smoke = self._service_smoke(comp, python, phase="staged")
        return assets, smoke

    def record_degradation(self, component: str, reason: str) -> None:
        """Record an optional piece that degraded, so the manifest never implies it works.

        Card A3 lets an optional voice/GPU piece degrade rather than block — but the
        card also says a skipped optional component must have "the degraded
        functionality clearly reported". Printing alone is not a record.
        """
        self._degradations[component] = reason

    def asset_reserve_replace(self, target: Path) -> Path | None:
        """Journal the intent to displace an EXISTING shared asset, THEN displace it.

        Order is the whole point: ``record(..., replaced=_quarantine(t))`` evaluates the
        quarantine first, so a kill between the move and the record loses the operator's
        asset with an empty journal. Here the undo entry is durable BEFORE anything
        moves, so recovery can always put it back.
        """
        if not target.exists():
            return None
        saved = target.with_name(target.name + ".corrupt")
        self._asset_undo.append({"op": "replace", "target": str(target), "saved": str(saved)})
        self._asset_journal_write()           # durable BEFORE the move
        if saved.exists():
            _rmtree(saved) if saved.is_dir() else saved.unlink(missing_ok=True)
        _move(target, saved)
        return saved

    def asset_reserve_create(self, target: Path) -> Path:
        """Journal the intent to CREATE a shared asset and hand back a staging path.

        Downloads land in a transaction-owned staging file, never straight into the
        shared active path, so a kill mid-fetch cannot leave a half-written model there.
        The undo entry is durable before either path is touched.
        """
        staging = target.with_name(f".{target.name}.incoming")
        self._asset_undo.append({"op": "create", "target": str(target), "staging": str(staging)})
        self._asset_journal_write()           # durable BEFORE anything is written
        return staging

    def asset_publish(self, staging: Path, target: Path) -> None:
        """Move a fully-downloaded staging asset into its shared active path."""
        target.parent.mkdir(parents=True, exist_ok=True)
        _move(staging, target)

    def _asset_journal_path(self) -> Path:
        return self._log_dir() / f"assets.{self._asset_tier or 'unknown'}.txn.json"

    def _asset_journal_write(self) -> None:
        _journal_write(self._asset_journal_path(),
                       {"tier": self._asset_tier, "undo": self._asset_undo})

    def _asset_journal_begin(self, tier: str) -> None:
        self._asset_tier = tier
        self._asset_undo = []
        self._asset_journal_write()                   # exists before the FIRST asset write

    def _asset_journal_end(self) -> None:
        self._asset_journal_path().unlink(missing_ok=True)
        self._asset_undo = []

    @staticmethod
    def _undo_asset_entries(undo: list, output) -> None:
        """Put every journalled shared-asset intent back to the operator's prior state.

        Each entry was journalled BEFORE its mutation, so every partial outcome is
        covered: 'replace' restores the saved original whether or not the new bytes ever
        landed; 'create' removes what we created (and any staging leftover) whether the
        publish happened or not.
        """
        for entry in reversed(undo):
            try:
                target = Path(entry["target"])
                if entry.get("op") == "replace":
                    saved = Path(entry["saved"])
                    if saved.exists():
                        if target.exists():
                            _rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
                        _move(saved, target)
                else:                                  # "create": the target is ours
                    if target.exists():
                        _rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
                    staging = entry.get("staging")
                    if staging and Path(staging).exists():
                        stage = Path(staging)
                        _rmtree(stage) if stage.is_dir() else stage.unlink(missing_ok=True)
            except (OSError, KeyError, TypeError) as exc:
                output(f"  WARN: could not restore asset {entry!r}: {exc}")

    def _undo_assets(self) -> None:
        self._undo_asset_entries(getattr(self, "_asset_undo", []), self.output)
        self._asset_journal_end()

    def _recover_assets(self) -> list[str]:
        """Replay an asset journal a kill left behind: the tier never committed, so any
        shared asset it created/replaced goes back to the operator's prior state."""
        actions: list[str] = []
        log_dir = self.config.root / ".suite_install_logs"
        if not log_dir.is_dir():
            return actions
        for journal in sorted(log_dir.glob("assets.*.txn.json")):
            try:
                data = json.loads(journal.read_text(encoding="utf-8"))
                undo = [e for e in data.get("undo", []) if isinstance(e, dict)]
            except (OSError, ValueError, TypeError):
                journal.unlink(missing_ok=True)
                continue
            if undo:
                self._undo_asset_entries(undo, self.output)
                actions.append(f"recovered tier {data.get('tier')}: restored {len(undo)} shared "
                               f"asset path(s) an interrupted install had changed")
            journal.unlink(missing_ok=True)
        return actions

    def _manifest_entry(self, comp: Component, assets: list[dict], smoke: dict, *, now: str) -> dict:
        """Compute (never apply) this component's manifest record.

        It is computed BEFORE the tier's commit decision and carried INSIDE it, so the
        manifest is part of the single durable record rather than a set of writes that
        a kill can leave half-done.
        """
        python = venv_python(comp.venv)
        version = subprocess.run([str(python), "-c",
                                  "import platform;print(platform.python_version())"],
                                 capture_output=True, text=True, check=False).stdout.strip()
        freeze = subprocess.run([str(python), "-m", "pip", "freeze"],
                                capture_output=True, text=True, check=False).stdout
        # Write the exact installed set as a reproducible lock beside the manifest.
        lockfile = self.config.root / ".suite_install_logs" / f"{comp.key}.lock"
        try:
            lockfile.write_text(freeze, encoding="utf-8")
        except OSError:
            pass
        asset_names = [asset["name"] for asset in assets]
        entry = {
            "component": {
                "tier": comp.tier, "service": comp.service, "venv_path": str(comp.venv),
                "requirements_path": str(comp.requirements),
                "requirements_fingerprint": file_fingerprint(comp.requirements),
                "packages_fingerprint": hashlib.sha256(freeze.encode("utf-8")).hexdigest(),
                "lock_path": str(lockfile), "python_version": version,
                "imports": list(comp.imports), "assets": asset_names, "installed_at": now,
                # Honest: records whether a real service boot happened or import-only.
                "last_smoke": {"ok": True, "boot": bool(smoke.get("boot")),
                               "at": now, "detail": smoke.get("detail", "")},
            },
            "assets": {asset["name"]: {**asset, "component": comp.key} for asset in assets},
        }
        if self._degradations:
            entry["component"]["degraded"] = dict(self._degradations)
        return entry

    def _apply_manifest_entries(self, entries: dict, *, now: str) -> None:
        """Install the tier's recorded manifest — the same code the commit and the
        crash-recovery both run, so an interrupted commit finishes identically."""
        for key, record in entries.items():
            self.manifest.record_component(key, record["component"])
            for name, asset in record.get("assets", {}).items():
                self.manifest.record_asset(name, asset)
        self.manifest.save(now=now)

    # -- preflight ----------------------------------------------------------
    def preflight(self, *, tiers: Iterable[str] = ()) -> list[tuple[str, str]]:
        """Environment GATE before any mutation: python floor, git, disk, platform.

        Returns (level, message) tuples; ``error`` means a hard prerequisite failed and
        install must refuse to stage or mutate anything. Disk is sized from the tiers
        actually selected (torch/CUDA tiers need far more than core). Cross-platform
        binaries (macOS arm64/x86 wheels, Windows launchers) are noted honestly as
        expected-ok-untested until real-hardware phases (P5/P6)."""
        checks: list[tuple[str, str]] = []
        checks.extend(installation_checks(tiers))
        if sys.version_info < PYTHON_FLOOR:
            checks.append(("error", f"python {platform.python_version()} < 3.11 floor (stdlib tomllib)"))
        else:
            checks.append(("ok", f"python {platform.python_version()} (>= 3.11)"))
        if shutil.which("git"):
            checks.append(("ok", "git found"))
        else:
            checks.append(("warn", "git not found — version stamping degrades to 'unknown'"))
        needed = sum(TIER_DISK_GB.get(tier, 1.0) for tier in set(tiers)) or TIER_DISK_GB["core"]
        try:
            free_gb = shutil.disk_usage(self.config.root).free / (1024 ** 3)
            if free_gb < needed:
                checks.append(("error", f"insufficient disk: {free_gb:.1f} GiB free at install "
                                        f"root, {needed:.1f} GiB needed for tier(s) "
                                        f"{', '.join(sorted(set(tiers))) or 'core'}"))
            else:
                checks.append(("ok", f"{free_gb:.1f} GiB free at install root (need {needed:.1f})"))
        except OSError as exc:
            checks.append(("error", f"could not check free disk: {exc}"))
        system = platform.system()
        arch = platform.machine()
        if system == "Linux":
            checks.append(("ok", f"platform Linux/{arch} (live-tested)"))
        elif system in {"Darwin", "Windows"}:
            checks.append(("warn", f"platform {system}/{arch}: transaction logic is OS-agnostic but "
                                   f"unproven on real hardware until P5/P6 — expected-ok-untested"))
        else:
            checks.append(("warn", f"unrecognized platform {system}/{arch}"))
        return checks

    # -- public operations --------------------------------------------------
    def install(self, tiers: Iterable[str] | None = None, *, offline: bool = False,
                strict: bool = False, now: str | None = None,
                with_gpu_tts: bool = False, with_desktop: bool = True) -> InstallResult:
        now = now or time.strftime("%Y-%m-%dT%H:%M:%S%z") or "unknown"
        # An explicit --tier request is not best-effort: everything named must succeed.
        requested = [t for t in (tiers or []) if str(t).strip()]
        result = InstallResult(explicit=bool(requested) and requested != ["all"])
        self.recover_interrupted()          # heal a killed transaction before acting
        selected = self.select(tiers, with_gpu_tts=True) if with_gpu_tts else self.select(tiers)
        preflight = self.preflight(tiers=[comp.tier for comp in selected])
        if not result.explicit and _disk_short(preflight):
            # A DEFAULT install is best-effort beyond core: when the disk cannot hold everything,
            # drop the large optional extras (GPU voice, then lab) instead of refusing core too.
            for extra in ("gpu-tts", "lab"):
                if not _disk_short(preflight):
                    break
                if any(c.tier == extra for c in selected):
                    selected = [c for c in selected if c.tier != extra]
                    self.output(f"skipping the {extra} tier: not enough free disk for it "
                                f"(install it later with: suitectl install --tier {extra})")
                    preflight = self.preflight(tiers=[comp.tier for comp in selected])
        for level, message in preflight:
            self.output(f"preflight [{level}] {message}")
        self.manifest.data["last_preflight"] = [{"level": l, "message": m} for l, m in preflight]
        if any(level == "error" for level, _ in preflight):
            self.output("ERROR: preflight failed — refusing to stage or mutate anything")
            result.preflight_ok = False
            return result
        for notice in _licenses.installer_notices(comp.tier for comp in selected):
            self.output(f"notice: {notice}")
        core_failed = False
        # Group by tier: the transaction is per TIER, so a tier's components are staged
        # and validated together and only committed once all of them pass.
        by_tier: dict[str, list[Component]] = {}
        for comp in selected:
            by_tier.setdefault(comp.tier, []).append(comp)
        for tier in sorted(by_tier, key=TIER_ORDER.index):
            comps = by_tier[tier]
            if core_failed and tier != "core":
                result.components.extend(ComponentResult(
                    c.key, tier, False, "skipped", "core failed; skipping optional tiers")
                    for c in comps)
                continue
            self.output(f"[{tier}] staging {', '.join(c.key for c in comps)} …")
            items = self.install_tier(comps, offline=offline, now=now)
            result.components.extend(items)
            for item in items:
                verb = {"installed": "installed", "updated": "updated", "skipped": "SKIPPED",
                        "refused": "REFUSED", "failed": "FAILED",
                        "rolled-back": "ROLLED BACK"}[item.action]
                self.output(f"[{tier}] {item.key}: {verb} — {item.detail}")
            if tier == "core" and any(not i.ok for i in items):
                core_failed = True
        if (with_desktop and not core_failed and not offline
                and (not result.explicit or "core" in by_tier)):
            result.desktop = self.install_desktop_client(now=now)
        self.manifest.record_config_provenance({
            key: {"value": self.config.values[key], "source": self.config.provenance[key]}
            for key in sorted(self.config.values)
        })
        self.manifest.save(now=now)
        if strict and not result.ok:
            self.output("ERROR: --strict install had failures")
        elif not result.core_ok:
            if result.explicit:
                self.output(f"ERROR: the requested tier(s) "
                            f"{', '.join(sorted({c.tier for c in result.components}))} "
                            f"were not installed — see the reasons above")
            else:
                self.output("ERROR: core tier failed — the suite will not run until repaired")
        elif not result.ok:
            # A best-effort tier failed but core is fine, so the exit stays 0 — yet that failure
            # must not end the run as one line mid-scroll with install.sh printing "done" after
            # it: a failed voice tier leaves HoloChat's mic buttons greyed out and says why nowhere.
            failed = [c for c in result.components if not c.ok]
            self.output("WARN: the suite will run, but these optional tier(s) did NOT install:")
            for item in failed:
                self.output(f"  {item.key} ({item.tier}): {item.detail}")
            if any(item.tier in {"voice", "voice-in"} for item in failed):
                self.output("  HoloChat's Hold to talk / Voice channel stay disabled until "
                            "both voice tiers install.")
            if failed:
                self.output("  fix the cause above, then: python3 suitectl.py install "
                            + " ".join(f"--tier {t}" for t in sorted({c.tier for c in failed},
                                                                     key=TIER_ORDER.index)))
        if result.desktop is not None and not result.desktop.get("ok"):
            self.output("WARN: the native HologramChat desktop app did NOT install: "
                        f"{result.desktop.get('detail')}")
            self.output("  the dashboard and voice services are unaffected; after fixing the cause: "
                        "agent_observatory/bin/heads install")
        return result

    def install_desktop_client(self, *, now: str = "") -> dict | None:
        """Build/install the OS's native HologramChat client, if this OS has one."""
        client = make_native_desktop_client(self.config.root)
        if client is None:
            return None
        self.output(f"[desktop] building {client.name} …")
        outcome = client.install(self.output)
        self.output(f"[desktop] HologramChat: {'installed' if outcome.get('ok') else 'FAILED'} — "
                    f"{outcome.get('detail')}")
        self.manifest.data["desktop_client"] = {"name": client.name, "ok": bool(outcome.get("ok")),
                                                "detail": str(outcome.get("detail") or ""),
                                                "at": now}
        return outcome

    def update(self, tiers: Iterable[str] | None = None, **kwargs) -> InstallResult:
        """Update is install with the same transaction — existing envs are rebuilt safely."""
        return self.install(tiers, **kwargs)

    # -- stale-environment detection ---------------------------------------
    def detect_stale(self, comp: Component) -> list[str]:
        reasons: list[str] = []
        python = venv_python(comp.venv)
        if not comp.venv.exists():
            return []                          # not installed at all is not "stale"
        if not python.is_file():
            return ["missing venv interpreter"]
        version = subprocess.run([str(python), "-c",
                                  "import sys;print('%d.%d'%sys.version_info[:2])"],
                                 capture_output=True, text=True, check=False)
        if version.returncode != 0:
            reasons.append("interpreter does not run")
        else:
            try:
                major, minor = (int(x) for x in version.stdout.strip().split("."))
                if (major, minor) < PYTHON_FLOOR:
                    reasons.append(f"python {major}.{minor} below floor 3.11")
            except ValueError:
                reasons.append("interpreter version unreadable")
        if _venv_relocated(comp.venv):
            reasons.append("venv relocated (pyvenv.cfg/shebang path stale)")
        entry = self.manifest.component(comp.key)
        if entry and entry.get("requirements_fingerprint"):
            if entry["requirements_fingerprint"] != file_fingerprint(comp.requirements):
                reasons.append("dependency lock fingerprint mismatch")
        smoke = subprocess.run([str(python), "-c", "import " + ",".join(comp.imports)],
                               capture_output=True, text=True, check=False) if comp.imports else None
        if smoke is not None and smoke.returncode != 0:
            reasons.append("import smoke test failed / missing packages")
        reasons.extend(self._stale_assets(comp))
        return reasons

    def _stale_assets(self, comp: Component) -> list[str]:
        """A recorded required asset that is missing, incomplete or drifted is stale.

        Single files are checksummed; HF snapshot dirs are re-validated against the
        same completeness contract the install enforced plus their path/size
        fingerprint (hashing multi-GB weights on every verify would be unusable).
        """
        reasons: list[str] = []
        entry = self.manifest.component(comp.key)
        for name in (entry.get("assets", []) if entry else []):
            asset = self.manifest.data["assets"].get(name)
            if not isinstance(asset, dict) or not asset.get("path"):
                continue
            path = Path(asset["path"])
            if not path.exists():
                reasons.append(f"missing asset {name} ({path})")
                continue
            recorded = asset.get("sha256")
            if recorded and sha256_file(path).lower() != str(recorded).lower():
                reasons.append(f"corrupted asset {name} (checksum mismatch)")
            recorded_print = asset.get("fingerprint")
            if recorded_print and path.is_dir():
                defect = _snapshot_defect(path.parent.parent, path)
                if defect:
                    reasons.append(f"incomplete asset {name} ({defect})")
                elif _snapshot_fingerprint(path) != recorded_print:
                    reasons.append(f"corrupted asset {name} (snapshot fingerprint mismatch)")
        return reasons

    def verify(self, tiers: Iterable[str] | None = None) -> list[dict]:
        self.recover_interrupted()          # restore a killed transaction before reporting
        report: list[dict] = []
        for comp in self.select(tiers):
            installed = comp.venv.exists()
            reasons = self.detect_stale(comp) if installed else ["not installed"]
            ok = installed and not reasons
            report.append({"component": comp.key, "tier": comp.tier, "installed": installed,
                           "ok": ok, "optional": comp.optional, "reasons": reasons})
        return report

    def resync_plan(self) -> dict[str, list[str]]:
        """The tiers a post-pull ``update`` must rebuild, each with its reasons, in tier order.

        ``{tier: ["<component>: <reasons>", ...]}``; empty when every installed environment
        already matches the checkout, which is the usual result of a code-only pull. A tier is
        listed when one of its INSTALLED components is stale by :meth:`verify`'s own test (a
        requirements file that no longer matches the fingerprint recorded at install, a broken
        interpreter, a failed import smoke, a drifted asset) or has no recorded requirements
        fingerprint to compare against, or when a REQUIRED component is not installed at all.

        An optional tier that was never installed is left alone: adding a tier is ``install``'s
        job, not an update's. (Added 2026-11-23: update rebuilt every default tier on every run,
        so an uninstalled lab tier on an Intel Mac without OpenSSL 3 failed each update.)
        """
        plan: dict[str, list[str]] = {}
        for item in self.verify():
            reasons = list(item["reasons"])
            if item["installed"]:
                entry = self.manifest.component(item["component"]) or {}
                if not entry.get("requirements_fingerprint"):
                    reasons.append("no requirements fingerprint on record")
            elif item["optional"]:
                continue
            if reasons:
                plan.setdefault(item["tier"], []).append(
                    f"{item['component']}: {'; '.join(reasons)}")
        return {tier: plan[tier] for tier in sorted(plan, key=TIER_ORDER.index)}

    def services_for(self, tiers: Iterable[str]) -> list[str]:
        """The managed services running on these tiers' environments, in tier order.

        These are exactly the services whose being up makes :meth:`install_tier` refuse with
        "refusing to mutate a live env" — stop them before rebuilding the tiers. (The lab's
        LiteLLM proxy is not a managed service and is not listed: the installer still refuses
        while it runs, and the operator stops it.)"""
        names: list[str] = []
        for comp in self.select(tiers):
            if comp.service and comp.service not in names:
                names.append(comp.service)
        return names

    # -- transactional repair (extends P1's pidfile/desktop repair) ---------
    def repair(self, tiers: Iterable[str] | None = None, *, rebuild: bool = True,
               now: str | None = None) -> list[ComponentResult]:
        now = now or time.strftime("%Y-%m-%dT%H:%M:%S%z") or "unknown"
        self.recover_interrupted()          # restore a killed transaction before acting
        actions: list[ComponentResult] = []
        for comp in self.select(tiers):
            if not comp.venv.exists():
                continue
            reasons = self.detect_stale(comp)
            if not reasons:
                if _licenses.ensure_record(self, comp.key, now=now):   # fill a missing licence record
                    self.manifest.save(now=now)
                continue
            self.output(f"[{comp.tier}] {comp.key}: STALE — {', '.join(reasons)}")
            if not rebuild:
                actions.append(ComponentResult(comp.key, comp.tier, False, "stale", "; ".join(reasons)))
                continue
            item = self.install_component(comp, offline=False, now=now)
            self.output(f"[{comp.tier}] {comp.key}: {item.action} — {item.detail}")
            actions.append(item)
        if any(a.ok for a in actions):
            self.manifest.save(now=now)
        return actions

    # -- uninstall (manifest-driven) ---------------------------------------
    def uninstall(self, *, program_files: bool = False, assets: bool = False,
                  config: bool = False, user_data: bool = False, everything: bool = False,
                  dry_run: bool = False, now: str | None = None) -> list[str]:
        now = now or time.strftime("%Y-%m-%dT%H:%M:%S%z") or "unknown"
        if everything:
            program_files = assets = config = True
        targets: list[tuple[str, Path]] = []
        if program_files:
            for key, entry in list(self.manifest.data["components"].items()):
                path = Path(entry.get("venv_path", ""))
                if path and path.exists():
                    targets.append((f"venv:{key}", path))
            for name in ("obs.pid", "obs.log", "vtt.pid", "vtt.log",
                         "sidecar.pid", "sidecar.log", "ptyd.pid",
                         "ptyd.log",
                         # legacy V1-shaped names if a pre-isolation tree left them behind
                         "obs_suite.pid", "obs_suite.log", "vtt_suite.pid", "vtt_suite.log",
                         "sidecar_suite.pid", "sidecar_suite.log", "ptyd_suite.pid",
                         "ptyd_suite.log", "launcher.log", ".suite_install_logs"):
                candidate = self.config.root / name
                if candidate.exists():
                    targets.append((f"runtime:{name}", candidate))
        if assets:
            for name, entry in list(self.manifest.data["assets"].items()):
                path = Path(entry.get("path", ""))
                if path and path.exists():
                    targets.append((f"asset:{name}", path))
            cache = self.config.root / "agent_observatory" / "voice" / "models" / "hf_cache"
            if cache.exists():
                targets.append(("cache:hf", cache))
        if config:
            for name in ("suite.local.toml", ".suite.local.env"):
                candidate = self.config.root / name
                if candidate.exists():
                    targets.append((f"config:{name}", candidate))
        removed: list[str] = []
        for label, path in targets:
            if dry_run:
                removed.append(f"would remove {label}: {path}")
                continue
            if path.is_dir():
                _rmtree(path)
            else:
                path.unlink(missing_ok=True)
            removed.append(f"removed {label}: {path}")
        if not dry_run and program_files:
            for key in list(self.manifest.data["components"].keys()):
                self.manifest.forget_component(key)
            if assets:
                self.manifest.data["assets"] = {}
            self.manifest.save(now=now)
        # user_data is intentionally never touched — projects/transcripts/custom models are user-owned.
        if user_data:
            removed.append("note: user data (projects, transcripts, custom models) is never removed by uninstall")
        if not removed:
            removed.append("nothing to remove (no manifest-owned files matched the requested scope)")
        return removed


def _rehome_scripts(venv: Path, staged_from: Path) -> None:
    """Rewrite the staged build path out of a promoted venv's console scripts.

    ``python -m venv`` stamps the *build* path into every console script —
    directly (``#!<build>/bin/python``) or, when the path has spaces, via the
    ``#!/bin/sh`` ``'''exec' '<build>/bin/python'`` trick.  Because the transaction
    builds in a staging dir and promotes by moving, a freshly promoted venv would
    otherwise embed the now-gone staging path (a broken ``bin/pip`` or
    ``Scripts/pip.exe``).  Replacing the staging path prefix with the final path is
    format-agnostic and space-safe.  Windows' executable launchers are copies, but
    their adjacent ``*-script.py`` payloads carry the interpreter shebang and must
    be rewritten too.
    """
    bindir = venv / ("Scripts" if WINDOWS else "bin")
    if not bindir.is_dir():
        return
    old = str(staged_from).encode("utf-8")
    new = str(venv).encode("utf-8")
    if old == new:
        return
    for entry in bindir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        if WINDOWS and entry.suffix.lower() not in {".py", ".cmd", ".bat", ".exe"}:
            continue
        try:
            data = entry.read_bytes()
        except OSError as exc:
            raise RuntimeError(f"re-home could not read {entry}: {exc}") from exc
        if old not in data:
            continue
        try:
            entry.write_bytes(data.replace(old, new))
        except OSError as exc:
            # Fatal, never swallowed: a script left pointing at the vanished staging
            # interpreter is a broken env, and silently accepting that would let the
            # promotion be marked verified and the known-good backup dropped.
            raise RuntimeError(f"re-home could not rewrite {entry}: {exc}") from exc


def _script_interpreter(script: Path) -> Path | None:
    """Extract the interpreter a console script points at (both shebang forms)."""
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    if not lines or not lines[0].startswith("#!"):
        return None
    first = lines[0][2:].strip().split()
    if not first:
        return None
    head = Path(first[0])
    if head.name not in {"sh", "bash", "env"}:
        return head                          # direct form: #!<venv>/bin/python
    match = re.search(r"exec'\s+'([^']+)'", text)   # /bin/sh exec-trick (spaced paths)
    if match:
        return Path(match.group(1))
    if head.name == "env" and len(first) > 1:
        return None                          # /usr/bin/env python — not an absolute venv path
    return None


def _venv_relocated(venv: Path) -> bool:
    """Detect a venv whose embedded paths point at a moved repo (ledger #1).

    A repo copied/moved to a new location keeps its console scripts pointing at the
    old ``<repo>/…/bin/python`` and may keep a ``pyvenv.cfg`` whose base ``home`` no
    longer exists.  On Windows the console scripts are ``.exe`` launchers, so we fall
    back to the ``home`` check.
    """
    bindir = venv / ("Scripts" if WINDOWS else "bin")
    cfg = venv / "pyvenv.cfg"
    if cfg.is_file():
        for raw in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            if raw.strip().lower().startswith("home") and "=" in raw:
                home = Path(raw.split("=", 1)[1].strip())
                if home.parts and not home.exists():
                    return True
    if not WINDOWS:
        for script in ("pip", "pip3"):
            interpreter = _script_interpreter(bindir / script)
            if interpreter is not None and interpreter.parent.resolve() != bindir.resolve():
                return True
    return False
