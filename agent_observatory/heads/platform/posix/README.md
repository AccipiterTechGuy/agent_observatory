# `heads/platform/posix/` — POSIX-shared desktop-client code — placeholder

Part of the HologramChat desktop-client platform seam (added 2026-11-11).

Intentionally empty. Linux uses GTK/GLib (`linux/`) and macOS uses a native AppKit client
(`darwin/`); they share Python logic through the OS-blind `heads` controller modules rather
than through this folder. Add a module here only when Linux and macOS genuinely need the same
POSIX-only behaviour.

## The rules (enforced by `tests/test_platform_import_isolation.py`)

1. **One dispatch point.** The only module allowed to ask "which OS am I on?" is the parent
   `heads/platform/__init__.py`. Shared heads code calls its functions and stays OS-blind.
2. **Lazy imports inside the branch.** The parent imports this package *inside* the matching
   branch, so on any other OS these modules are never imported.
3. **No cross-OS imports.** This package may not import its `posix/`, `linux/`, `darwin/` or
   `windows/` siblings.
4. **No direct reach-in.** Code outside `platform/` may not import `heads.platform.<os>.*`
   (tests are exempt from the scan and may exercise an OS folder on its own OS).

## Load matrix

| Running OS | loads                              | never even imports            |
|------------|------------------------------------|-------------------------------|
| Linux      | shared GTK app + `linux/`          | `darwin/`, `windows/`         |
| macOS      | shared controller + `darwin/`      | `linux/` (GTK/GLib), `windows/` |
| Windows    | nothing (no desktop client)        | `posix/`, `linux/`, `darwin/` |
