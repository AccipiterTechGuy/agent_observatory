# `windows/` — loaded on Windows ONLY

Part of the per-OS platform seam: per-OS code folders and import isolation.

## What belongs here

Windows-only behaviour:
`winreg`, `msvcrt`, the kernel32 ConPTY backend, `CREATE_NEW_PROCESS_GROUP` and Job Objects,
`.bat`/shortcut launcher generation, `%APPDATA%` path resolution, Windows service control.

Windows loads NO POSIX code at all — it does not inherit `posix/`. Every capability Windows
needs must have a Windows implementation here, or the dispatch must report it unsupported.

## What must NEVER go here

`fcntl`, `termios`, `pty`, `os.fork`, `os.killpg`, `/proc` — none of these exist on
Windows. Anything from `posix/`, `linux/` or `darwin/`.

## The rules (enforced by `tests/test_platform_import_isolation.py`)

1. **One dispatch point.** The only module allowed to ask "which OS am I on?" is the parent
   `platform/__init__.py`. Code outside `platform/` must never branch on `sys.platform` /
   `os.name`; it calls a capability factory and stays OS-blind.
2. **Lazy imports inside the branch.** `platform/__init__.py` imports this package *inside*
   the matching branch, so on any other OS these modules are never imported — dead files on disk.
3. **No cross-OS imports.** This package may not import `posix/`, `linux/`, `darwin/` or
   `windows/` siblings. Shared helpers go in the `platform/` package root, not in an OS folder.
4. **No direct reach-in.** Code outside `platform/` may not import `platform.windows.*`; it must
   go through the factory in `platform/__init__.py`.

## Runtime contract

Native Windows ConPTY is currently an unverified, held capability: the hosted
acceptance lane has not passed and `ptyd` reports unsupported on Windows. WSL2 is
the supported Windows path until a hosted Windows lane can execute the acceptance
contract.

`conpty_backend.py` binds the documented ConPTY functions through `ctypes` only when
the Windows factory is selected. The parent keeps the input and output pipe handles;
the pseudoconsole owns the other ends. The child starts suspended, is assigned to a
`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` Job Object, and resumes only after the assignment
succeeds. A blocking `ReadFile` runs in a daemon reader thread and posts bytes to the
event loop; `PtySession` therefore never calls `add_reader` or `add_writer` on Windows.

If ConPTY or Job Object setup fails, spawn raises a precise Windows error. It does not
fall back to a POSIX module or claim a degraded PTY.

## Load matrix

| Running OS | loads                          | never even imports              |
|------------|--------------------------------|---------------------------------|
| Linux      | shared + `posix/` + `linux/`    | `darwin/`, `windows/`           |
| macOS      | shared + `posix/` + `darwin/`   | `linux/`, `windows/`            |
| Windows    | shared + `windows/`             | `posix/`, `linux/`, `darwin/`   |
