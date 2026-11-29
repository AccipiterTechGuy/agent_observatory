# `heads/platform/darwin/` — loaded on macOS ONLY

Native macOS HologramChat (added 2026-11-10/11). Built **locally from this checkout** with
Apple's Command Line Tools and **ad-hoc signed** — not an Apple-notarized distribution.

## What lives here

* `Model.swift`, `Views.swift`, `Audio.swift`, `HologramChat.swift` — SwiftUI/AppKit
  Station and floating heads, WebKit avatar (the Observatory's existing head page, loaded from
  loopback only), AVFoundation capture/playback, Carbon global push-to-talk (Control–Option–P),
  `hologramchat://` URL activation.
* `bridge.py` — private stdio child the app starts. It runs the shared `StationController`,
  `VoiceFlow` and `TalkClient`, so guarded sends, reply polling, epochs and drafts follow the
  same contracts as Linux. No HTTP server; the single-instance activation socket is 0600,
  same-UID only (`getpeereid`).
* `dispatch.py` — serial controller queue standing in for GLib's `idle_add`/`timeout_add`.
* `control.py` — `bin/heads install|status|start|stop|restart` on macOS: compiles, ad-hoc
  signs, self-tests, installs to `~/Applications/HologramChat.app` with backup/rollback, and
  registers the URL scheme with LaunchServices.
* `toolchain.py` — Swift build command, including the build-local VFS overlay that hides an
  orphaned Command Line Tools `usr/include/swift/module.modulemap` (duplicate
  `SwiftBridging` module). No system file is modified.

## What must NEVER go here

GTK/GLib/GStreamer/X11 code (`linux/`), or anything from `windows/`.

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
