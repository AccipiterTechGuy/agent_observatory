"""common — small, dependency-free primitives shared across the observatory.

Currently home to the ONE atomic-file-write primitive (:mod:`common.atomic`).
Kept out of the runtime self-check scan on purpose: these helpers legitimately
mutate the filesystem (tempfile + fsync + os.replace), exactly like the writer
packages they serve (chat_history, gallery_store, train_store, recorder).
"""
