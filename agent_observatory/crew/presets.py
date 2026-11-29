"""Scenario presets S1–S7 + research R8/R9 — the one-click crews.

Each Preset binds an ordered role list to an engine + routing topology. Every CREW preset
(S1–S7, engine A or C) uses UNIQUE role codes. The RESEARCH presets still repeat one — R1 is
``(RS, RS)`` and R2 ``(RS, RS, SY)`` — so the create path keys duplicates (RS#1/RS#2, and CO#1/CO#2
for any preset that ever repeats a coder): see ``service._disambiguate_order``.

S8 ("Parallel Coders") and S9 ("Audit Panel (vote)") were RETIRED, not renamed: neither could keep
the promise its name made. S8 dispatched two coders into ONE workspace with no branch isolation and
no lock (last writer wins), and S9's "vote" was never counted — engine B reads only the SUPERVISOR's
verdict, so ``topology="voting"`` was a label the engine never branched on. Doing either properly
needs machinery the crew system does not have and is not getting. Codes S8/S9 are BURNED: nothing is
renumbered into them, and a crew recorded under one still opens (unknown codes degrade, never raise).

S7 ("Supervisor Hub") was RETIRED for a time: it rode the dynamic, SU-led relay (``EngineB`` — the
supervisor emits ``DIRECTIVE: @role`` lines and the engine relays them), and that topology was
removed outright. Unlike S8/S9, code S7 was NOT burned — it is RECLAIMED here for a fresh, fully
LINEAR engine (``EngineC``, ``crew/engine_c.py``): a strict CODER -> TESTER -> AUDITOR -> SUPERVISOR
pipeline with loop-back to the coder from any gate, the opposite topology of the retired hub.
``EngineB`` itself was never deleted — research engines R1/R2 still subclass it
(``crew/engine_r.py``), so it survives purely as the research substrate, selectable only via the
"R" engine code, never again via a crew preset.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Preset:
    code: str
    label: str
    engine: str          # "A" | "B" | "C" (linear reborn) | "R" (research)
    order: tuple         # ordered role codes
    min_agents: int
    topology: str        # "linear" | "hub" | "parallel" | "voting" | "research"
    rework_target: str = "CO"
    dynamic_roles: bool = False   # R2: order derives from the assignments (the tuple is
    #                               then only the MINIMUM template, see R2 spec §2)


PRESETS = {
    "S1": Preset("S1", "Pair (coder↔auditor)", "A", ("CO", "AU"), 2, "linear"),
    "S2": Preset("S2", "Research→Code→Audit", "A", ("RS", "CO", "AU"), 3, "linear"),
    "S3": Preset("S3", "Plan→Code→Test", "A", ("PL", "CO", "TE"), 3, "linear"),
    "S4": Preset("S4", "Code→Test→Audit→Supervise", "A", ("CO", "TE", "AU", "SU"), 4, "linear"),
    "S5": Preset("S5", "Full Pipeline", "A", ("PL", "CO", "PO", "TE", "AU"), 5, "linear"),
    # The MODULAR-BUILD preset: coders build modules standalone against interface contracts and
    # never connect them — the INTEGRATOR writes the glue. So the integrator runs BEFORE the
    # documenter (docs of a pile of unconnected modules are stale the moment IN reshapes the public
    # surface), and a terminal SU gates the ASSEMBLED product — integration is exactly where a
    # modular build breaks, and it was the one step with no gate behind it.
    "S6": Preset("S6", "Full SDLC + Docs + Integrate", "A",
                 ("PL", "CO", "PO", "TE", "AU", "IN", "DO", "SU"), 8, "linear"),
    # S8/S9 were retired here and stay burned — see the module docstring. S7 is RECLAIMED below,
    # on its own engine ("C") — never engine "A" or "B" again.
    "S7": Preset("S7", "Linear Pipeline", "C", ("CO", "TE", "AU", "SU"), 4, "linear"),
    # Research engines (EngineR — deterministic hub, no SU robot; specs in
    # harness_research/research_engines/). Deliverable = research markdown in a minted
    # Research_main/ session dir, not a code diff. R8: its LAST researcher (agent ②) doubles as synthesizer;
    # R9: N researchers (order from assignments) + ONE dedicated SY.
    #
    # WHY R8/R9 AND NOT R1/R2 (operator, 2026-07-28). Every preset now owns a UNIQUE NUMBER
    # across both families: S1-S7 and R8/R9. "R2" and "S2" are one keystroke and one glance
    # apart, and the wrong one launches a completely different crew — a research swarm versus a
    # coder+auditor pipeline. Numbering them apart makes the digit alone unambiguous: say "9"
    # and there is exactly one preset it can be. 8 and 9 are free in the R family (the burned
    # S8/S9 are S-codes — retired PRESETS, not reserved digits).
    "R8": Preset("R8", "Research Pair", "R", ("RS", "RS"), 2, "research"),
    "R9": Preset("R9", "Research Swarm", "R", ("RS", "RS", "SY"), 3, "research",
                 dynamic_roles=True),
}

#: Old codes still RESOLVE, and deliberately so: crews already on disk carry ``preset: "R2"``
#: in their crew.md (including one that was running when this landed), the /crew + /closed pages
#: render from that field, and an operator's muscle memory outlives a rename. They are NOT listed
#: — :func:`all_presets` shows only the canonical codes, so the UI teaches R8/R9 while the old
#: spelling keeps working forever.
ALIASES = {"R1": "R8", "R2": "R9"}

DEFAULT_PRESET = "S5"


def get(code: str):
    """Resolve a preset code — canonical (S1-S7, R8, R9) or a legacy alias (R1 → R8, R2 → R9)."""
    key = (code or "").strip().upper()
    return PRESETS.get(ALIASES.get(key, key))


def canonical(code: str) -> str:
    """The canonical spelling of a code (``"R2"`` → ``"R9"``); unknown codes come back unchanged."""
    key = (code or "").strip().upper()
    return ALIASES.get(key, key)


def is_engine_a(code: str) -> bool:
    p = get(code)
    return bool(p and p.engine == "A")
