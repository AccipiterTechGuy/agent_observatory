"""engine_c.py — the reborn S7 "Linear Pipeline": CODER -> TESTER -> AUDITOR -> SUPERVISOR.

The opposite topology of the retired hub (``EngineB``, S7's old "Supervisor Hub"): no SU-led
relay, no supervisor-issued routing instructions parsed mid-run, no concurrency — a strict
ordered pipeline, gated forward, with loop-back to the CODER on any gate failure. CODER is the
sole producer; TESTER and AUDITOR only ever pass-forward or fail-back (never ship, never end the
run); SUPERVISOR is the one terminal PASS. All routing is engine policy read off each pane's
verdict — no pane ever addresses another.

That algorithm — walk ``order``, gate on AU/TE/SU, any non-PASS routes back to the first CODER,
lazy-spawn each pane on its own first turn, DONE only once the walk passes the last role — is
already exactly what :class:`crew.engine_a.EngineA` runs for S4 (``CO, TE, AU, SU``), the proven
linear pipeline this preset is modelled on. EngineC does not re-derive that machinery: it rides it
unchanged, under its own module and class so S7's dispatch (``engine == "C"``) and its future
evolution never entangle with S1-S6's engine ``A``. See ``engine_a.py`` for the run loop itself.
"""
from __future__ import annotations

from .engine_a import EngineA


class EngineC(EngineA):
    pass
