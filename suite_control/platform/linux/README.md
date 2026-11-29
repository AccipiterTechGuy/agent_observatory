# `linux/` — loaded on Linux ONLY

Part of the per-OS platform seam: per-OS code folders and import isolation.

## What belongs here

Linux-only behaviour: `/proc` sensing, cgroups, `bwrap`/namespace sandbox helpers,
XDG `.desktop` entry generation, `systemd`/`journalctl` integration, `/sys` reads.

## What lives here today

* `desktop.py` — XDG `.desktop` launcher generation.
* `wsl.py` — WSL detection (`/proc/sys/kernel/osrelease`) and the `windows/wsl2`
  capability truth `suitectl doctor` prints (train card W1). WSL is a Linux kernel hosted
  by Windows, so it is a *Linux* flavour and is never probed on native win32; reached
  through `platform.detect_host_flavor()`. See `docs/install-windows-wsl.md`.

## What must NEVER go here

POSIX behaviour macOS also needs — that belongs in `posix/` so a macOS port inherits it.
Anything from `darwin/` or `windows/`.

## The rules (enforced by `tests/test_platform_import_isolation.py`)

1. **One dispatch point.** The only module allowed to ask "which OS am I on?" is the parent
   `platform/__init__.py`. Code outside `platform/` must never branch on `sys.platform` /
   `os.name`; it calls a capability factory and stays OS-blind.
2. **Lazy imports inside the branch.** `platform/__init__.py` imports this package *inside*
   the matching branch, so on any other OS these modules are never imported — dead files on disk.
3. **No cross-OS imports.** This package may not import `posix/`, `linux/`, `darwin/` or
   `windows/` siblings. Shared helpers go in the `platform/` package root, not in an OS folder.
4. **No direct reach-in.** Code outside `platform/` may not import `platform.linux.*`; it must
   go through the factory in `platform/__init__.py`.

## Load matrix

| Running OS | loads                          | never even imports              |
|------------|--------------------------------|---------------------------------|
| Linux      | shared + `posix/` + `linux/`    | `darwin/`, `windows/`           |
| macOS      | shared + `posix/` + `darwin/`   | `linux/`, `windows/`            |
| Windows    | shared + `windows/`             | `posix/`, `linux/`, `darwin/`   |
