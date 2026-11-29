# `windows/` — loaded on Windows ONLY

The Windows half of the writers' platform seam (`common/platform/`), which holds the OS
capabilities that MUTATE files and so cannot live under `observatory/platform/` (the startup
self-check refuses any write there).

## What belongs here

Windows-only file mutation: `replace.py`, the POSIX-semantics rename
(`SetFileInformationByHandle(FileRenameInfoEx)`) that replaces a file while readers that shared
DELETE access hold it open — the legacy `MoveFileExW` that `os.replace` uses refuses then.

## What must NEVER go here

`fcntl`, `os.fork`, `/proc`, anything from `posix/`, `linux/` or `darwin/`.

## The rules (enforced by `tests/test_platform_import_isolation.py`)

1. **One OS decision.** `common/platform/__init__.py` asks `observatory.platform.current_os()`;
   nothing else branches on `sys.platform` / `os.name`.
2. **Lazy imports inside the branch.** On any other OS these modules are never imported.
3. **No cross-OS imports.** Shared helpers go in the package root (`base.py`).
4. **No direct reach-in.** Callers use `make_file_replacer()` (or `common.atomic.replace`).
