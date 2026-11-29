"""Swift build command for the native Mac client (added 2026-11-11).

Uses whatever Apple developer directory ``xcode-select`` points at (Command Line Tools
or Xcode). Never runs sudo and never modifies the toolchain or SDK.

Known Command Line Tools defect handled here: some machines carry an orphaned
``usr/include/swift/module.modulemap`` from an older CLT next to CLT 16's
``bridging.modulemap``. Both declare ``module SwiftBridging``, so every Clang import
(Foundation, CoreServices, …) fails with "redefinition of module 'SwiftBridging'", and
Swift then misleadingly blames an SDK/compiler version mismatch. When — and only when —
both files declare that module, the build passes a VFS overlay that shows the compiler an
empty file in place of the orphan, for this build only.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

_SWIFT_BRIDGING = re.compile(rb"^\s*module\s+SwiftBridging\b", re.MULTILINE)
MIN_MACOS = "13.0"
FRAMEWORKS = ("Cocoa", "SwiftUI", "WebKit", "AVFoundation", "Carbon")


def module_cache_dir() -> Path:
    """Persistent per-user Swift/Clang module cache, so only the first build is slow."""
    base = Path(os.environ.get("HOLO_MAC_MODULE_CACHE")
                or Path.home() / "Library" / "Caches" / "com.accipitertechguy.hologramchat")
    path = base / "swift-module-cache"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def swiftc() -> str:
    try:
        found = subprocess.run(["/usr/bin/xcrun", "--find", "swiftc"], capture_output=True,
                               text=True, timeout=60, stdin=subprocess.DEVNULL)
        if found.returncode == 0 and found.stdout.strip():
            return found.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    path = shutil.which("swiftc")
    if not path:
        raise RuntimeError("Apple's Swift compiler is missing. Install the Command Line Tools "
                           "(xcode-select --install), then run: agent_observatory/bin/heads install")
    return path


def sdk_path() -> str:
    """The SDK the selected developer directory provides. Required because the
    toolchain's swiftc is called directly, not through the /usr/bin xcrun shim that
    would otherwise supply SDKROOT ("unable to load standard library" without it)."""
    try:
        done = subprocess.run(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"],
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    raise RuntimeError("No macOS SDK found. Reinstall the Command Line Tools "
                       "(xcode-select --install), then run: agent_observatory/bin/heads install")


def duplicate_bridging_modulemap(compiler: str) -> Path | None:
    """The orphaned modulemap that redefines SwiftBridging, or None."""
    include = Path(compiler).resolve().parent.parent / "include" / "swift"
    orphan, current = include / "module.modulemap", include / "bridging.modulemap"
    try:
        if (_SWIFT_BRIDGING.search(orphan.read_bytes())
                and _SWIFT_BRIDGING.search(current.read_bytes())):
            return orphan
    except OSError:
        pass
    return None


def describe(compiler: str) -> dict:
    """Toolchain identity recorded in the app's origin.json (audit evidence)."""
    info = {"swiftc": compiler}
    for key, argv in (("swift_version", [compiler, "--version"]),
                      ("sdk_path", ["/usr/bin/xcrun", "--show-sdk-path"]),
                      ("sdk_version", ["/usr/bin/xcrun", "--show-sdk-version"]),
                      ("developer_dir", ["/usr/bin/xcode-select", "-p"])):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                                  stdin=subprocess.DEVNULL)
            info[key] = (done.stdout or done.stderr).strip().splitlines()[0] if (
                done.stdout or done.stderr).strip() else ""
        except (OSError, subprocess.SubprocessError, IndexError):
            info[key] = ""
    return info


def build_command(compiler: str, sources: list[Path], output: Path,
                  workdir: Path, sdk: str = "") -> tuple[list[str], list[str]]:
    """(argv, notes) for one optimized build of the app executable."""
    notes: list[str] = []
    argv = [compiler, "-swift-version", "5", "-parse-as-library", "-O",
            "-sdk", sdk or sdk_path(),
            "-target", f"{platform.machine()}-apple-macosx{MIN_MACOS}",
            "-module-cache-path", str(module_cache_dir())]
    orphan = duplicate_bridging_modulemap(compiler)
    if orphan is not None:
        empty = workdir / "empty.modulemap"
        empty.write_text("")
        overlay = workdir / "vfs-overlay.json"
        overlay.write_text(json.dumps({
            "version": 0, "case-sensitive": "false",
            "roots": [{"type": "directory", "name": str(orphan.parent),
                       "contents": [{"type": "file", "name": orphan.name,
                                     "external-contents": str(empty)}]}]}))
        argv += ["-vfsoverlay", str(overlay), "-Xcc", "-ivfsoverlay", "-Xcc", str(overlay)]
        notes.append(f"Command Line Tools defect worked around for this build only: {orphan} "
                     "duplicates SwiftBridging from bridging.modulemap (left untouched).")
    argv += [str(p) for p in sources] + ["-o", str(output)]
    for name in FRAMEWORKS:
        argv += ["-framework", name]
    return argv, notes
