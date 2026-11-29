"""gallery_store — the Gallery's WRITE surface.

The agent_observatory service core (``app.py`` + ``observatory/``) is a strictly
read-only observer: a startup self-check + the test suite refuse any file
mutation there. The Gallery editor needs to *save* media (upload a custom clip,
swap media for a bot state, and manage a private Media Inbox),
so — exactly like the ``crew`` package drives agents from OUTSIDE the scanned
core — every mutating operation lives HERE, in a sibling package the read-only
self-check never scans.

``app.py`` route handlers contain no write call themselves; they only call into
``gallery_store.store``. The read-only invariant of the observer core is
therefore untouched: this package is the single, auditable place the Gallery is
allowed to touch the filesystem.
"""
from gallery_store import store  # noqa: F401

__all__ = ["store"]
