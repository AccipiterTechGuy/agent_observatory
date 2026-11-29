# `darwin/` — loaded on macOS ONLY

Part of the per-OS platform seam: per-OS code folders and import isolation.

## What belongs here

macOS-only behaviour, when a macOS port needs it: `launchd` plists, `.command`
launcher scripts, `open(1)` desktop integration, `security`/Keychain, code-signing and
`SIP`-aware paths, Homebrew-vs-system Python probing.

## What lives here today (added 2026-11-10/11, macOS installation validation)

* `install.py` — installer prerequisites: refuses the Intel-Mac voice tier on Python 3.14
  (ONNX Runtime's last Intel macOS wheel, 1.23.2, stops at cp313).
* `listeners.py` — unprivileged listener ownership: psutil's global TCP table can raise
  AccessDenied for unrelated root processes on macOS, so this falls back to `lsof` and an
  independent bind probe; anything still unknown stays a typed failure (no sudo, no adoption).
* `desktop_app.py` — runs `agent_observatory/bin/heads install` as the installer's native
  HologramChat.app step and reports it truthfully.

Everything else macOS needs is still POSIX-shared and lives in `posix/`.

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
