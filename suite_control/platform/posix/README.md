# `posix/` — loaded on Linux **and** macOS

Part of the per-OS platform seam: per-OS code folders and import isolation.

## What belongs here

POSIX-shared executable behaviour: `fcntl`, `termios`, `pty`, `select` on fds, signals,
process groups (`os.killpg`, `os.setsid`), `os.fork`, `os.waitpid` status decoding. These are
the ONLY modules in the package allowed to import `fcntl`/`termios`/`pty` at module scope.

## What must NEVER go here

Anything Linux-specific (`/proc`, `bwrap`, `.desktop` files) — that is `linux/`.
Anything macOS-specific (launchd, `.command` files, `open(1)`) — that is `darwin/`.
Anything Windows (`winreg`, `msvcrt`, `pywinpty`, ConPTY) — that is `windows/`.

## The rules (enforced by `tests/test_platform_import_isolation.py`)

1. **One dispatch point.** The only module allowed to ask "which OS am I on?" is the parent
   `platform/__init__.py`. Code outside `platform/` must never branch on `sys.platform` /
   `os.name`; it calls a capability factory and stays OS-blind.
2. **Lazy imports inside the branch.** `platform/__init__.py` imports this package *inside*
   the matching branch, so on any other OS these modules are never imported — dead files on disk.
3. **No cross-OS imports.** This package may not import `posix/`, `linux/`, `darwin/` or
   `windows/` siblings. Shared helpers go in the `platform/` package root, not in an OS folder.
4. **No direct reach-in.** Code outside `platform/` may not import `platform.posix.*`; it must
   go through the factory in `platform/__init__.py`.

## Load matrix

| Running OS | loads                          | never even imports              |
|------------|--------------------------------|---------------------------------|
| Linux      | shared + `posix/` + `linux/`    | `darwin/`, `windows/`           |
| macOS      | shared + `posix/` + `darwin/`   | `linux/`, `windows/`            |
| Windows    | shared + `windows/`             | `posix/`, `linux/`, `darwin/`   |
