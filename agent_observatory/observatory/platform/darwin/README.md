# `darwin/` — loaded on macOS ONLY — placeholder

Part of the per-OS platform seam: per-OS code folders and import isolation.

## What belongs here

macOS-only behaviour, when a macOS port needs it: `launchd` plists, `.command`
launcher scripts, `open(1)` desktop integration, `security`/Keychain, code-signing and
`SIP`-aware paths, Homebrew-vs-system Python probing.

This package is intentionally EMPTY today. macOS currently runs on `posix/` alone, which is
correct: everything macOS needs so far is POSIX-shared. Add a module here only when the
behaviour genuinely differs from Linux.

## What must NEVER go here

POSIX behaviour Linux also needs (`fcntl`, `pty`, signals) — that is `posix/`, and macOS
already loads it. Duplicating it here would fork the POSIX implementation.
Anything from `linux/` (`/proc`, bwrap, `.desktop`) or `windows/`.

## The rules (enforced by `tests/test_platform_import_isolation.py`)

1. **One dispatch point.** The only module allowed to ask "which OS am I on?" is the parent
   `platform/__init__.py`. Code outside `platform/` must never branch on `sys.platform` /
   `os.name`; it calls a capability factory and stays OS-blind.
2. **Lazy imports inside the branch.** `platform/__init__.py` imports this package *inside*
   the matching branch, so on any other OS these modules are never imported — dead files on disk.
3. **No cross-OS imports.** This package may not import `posix/`, `linux/`, `darwin/` or
   `windows/` siblings. Shared helpers go in the `platform/` package root, not in an OS folder.
4. **No direct reach-in.** Code outside `platform/` may not import `platform.darwin.*`; it must
   go through the factory in `platform/__init__.py`.

## Load matrix

| Running OS | loads                          | never even imports              |
|------------|--------------------------------|---------------------------------|
| Linux      | shared + `posix/` + `linux/`    | `darwin/`, `windows/`           |
| macOS      | shared + `posix/` + `darwin/`   | `linux/`, `windows/`            |
| Windows    | shared + `windows/`             | `posix/`, `linux/`, `darwin/`   |
