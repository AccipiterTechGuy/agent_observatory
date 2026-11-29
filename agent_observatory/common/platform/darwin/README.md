# `darwin/` — empty on purpose

Part of the writers' platform seam (`common/platform/`, see `windows/README.md` for why it
exists beside `observatory/platform/`). POSIX renames over a file other processes hold open,
so darwin needs nothing beyond the `os.replace` default in `base.py`. Add a module here only
when darwin genuinely behaves differently. Never import `windows/` or another OS folder.
