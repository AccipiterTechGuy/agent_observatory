"""attachment_store — screenshots in chat, as one self-contained unit.

The observatory core (``app.py`` + ``observatory/`` + ``api/`` + ``runtime/``) is a read-only
observer: the startup self-check refuses any file mutation there. Saving a pasted screenshot is a
write, so — exactly like ``gallery_store`` — it lives in this sibling package the self-check never
scans, and the API routes only call into it. See ``attachment_store/ARCHITECTURE.md`` for the
diagram, the boundary rules and the test that enforces them.

THE PUBLIC FACADE — the only names any other module may import (``from attachment_store import X``):

  ``save``  ``save_batch``  ``thumbnail``  ``discard``      the private image store
  ``support``  ``os_reason``                               which pane / OS may take an image turn
  ``prepare_turn``  ``settle_turn``                        the claim → line → settle of one send
  ``summary``  ``clear_sent``  ``retention_days``  ``limits``   the Settings readout and actions
  ``AttachmentError``

Everything else (``store``, ``adapters``, ``turns``, ``settings``) is internal to the unit.
"""
from attachment_store.settings import retention_days
from attachment_store.store import (AttachmentError, clear_sent, discard, limits, save,
                                    save_batch, summary, thumbnail)
from attachment_store.adapters import os_reason, support
from attachment_store.turns import prepare_turn, settle_turn

__all__ = ["save", "save_batch", "thumbnail", "discard", "support", "os_reason", "prepare_turn",
           "settle_turn", "summary", "clear_sent", "retention_days", "limits",
           "AttachmentError"]
