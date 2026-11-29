"""P4 leftovers — the server half of the prompt-answer controls.

The browser /talk "you said" panel and in-page answer buttons were retired on 2026-10-30 with
the browser HologramChat. The server allowlist and the by-id `keys` send path they used are
shared (Live panes, the desktop app) and stay pinned.
"""
from __future__ import annotations


def test_answer_keys_are_server_allowlisted():
    # the buttons are useless (and the contract broken) unless the server allowlists these keys.
    from observatory import actions
    for k in ("up", "down", "space", "enter", "escape"):
        assert k in actions._ALLOWED_KEYS, "server _ALLOWED_KEYS missing " + k
    # the by-id send path (Live/HoloChat panes) accepts the `keys` sequence used for menu answers
    import inspect
    assert "keys" in inspect.signature(actions.send_to_pane_by_id).parameters
