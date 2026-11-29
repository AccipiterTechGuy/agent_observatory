"""Crew data model — roles, members, and the persisted CrewState.

Pure data + (de)serialization helpers. No I/O here; crew/manifest.py owns the file writes
and calls these to round-trip a crew.md frontmatter block.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Canonical role codes (manifest keys / preset order use these).
ROLE_CODES = ("PL", "RS", "CO", "PO", "TE", "AU", "SU", "DO", "IN", "SY")

ROLE_TITLES = {
    "PL": "Planner", "RS": "Researcher", "CO": "Coder", "PO": "Polisher",
    "TE": "Tester", "AU": "Auditor", "SU": "Supervisor", "DO": "Documenter",
    "IN": "Integrator", "SY": "Synthesizer",
}

# The lowercased token an agent writes after `(role):` in log.md. ONE canonical token
# end-to-end: manifest key -> ROLE_TOKEN -> briefing instruction -> verdict_roles set ->
# the actual log line. normalize._ENTRY_RE captures this token verbatim.
ROLE_TOKEN = {
    "PL": "planner", "RS": "researcher", "CO": "coder", "PO": "polisher",
    "TE": "tester", "AU": "auditor", "SU": "supervisor", "DO": "documenter",
    "IN": "integrator", "SY": "synthesizer",
}

# Roles whose verdicts GATE the pipeline (a PASS advances, NEEDS_FIX/FAIL reworks).
# AU is the universal gate; TE gates when it is the terminal role (S3); SU signs off (S4/B).
GATE_ROLES = ("AU", "TE", "SU")

# Which RESEARCHER box a crew is served (crew/prompt_boxes/<preset>/RS-repo.txt vs RS-fresh.txt).
# A data choice, not code: "repo" = map the crew's repo then fill the gaps online, "fresh" = no
# repo, research online, "auto" = let the engine decide from the crew (a target repo ⇒ repo).
# Persisted on the crew record at create; the engines read it once the S<n> wiring cards land.
RESEARCH_MODES = ("auto", "repo", "fresh")
DEFAULT_RESEARCH_MODE = "auto"


def clean_research_mode(value):
    """The canonical research_mode, or ``None`` when the value is not one of RESEARCH_MODES.

    Blank/absent means "unspecified" and folds to the default — a crew record always carries a
    real mode. A *wrong* value is a caller error and returns None, so create() can refuse it
    rather than silently running a crew on a mode the operator did not pick.
    """
    mode = str(value if value is not None else "").strip().lower()
    if not mode:
        return DEFAULT_RESEARCH_MODE
    return mode if mode in RESEARCH_MODES else None


# Status values for a crew (distinct from the board's status columns).
FORMING = "forming"
RUNNING = "running"
BLOCKED = "blocked"
DONE = "done"
ABORTED = "aborted"


def role_token(code: str) -> str:
    """Lowercased log token for a (possibly #-suffixed) role code. CO#1 -> 'co#1'
    only when duplicated; a plain CO -> 'coder'."""
    base = code.split("#", 1)[0]
    if "#" in code:
        return code.lower()  # a disambiguated duplicate (R1/R2's RS#1/RS#2) logs under its own key
    return ROLE_TOKEN.get(base, base.lower())


@dataclass
class CrewMember:
    role: str                       # role code, e.g. "CO" (or "CO#1" for duplicates)
    pane_id: str                    # ptyd session id — "" until the role is LAZY-SPAWNED at its
    #                                 turn (engines A/B). The /crew page renders such a member as
    #                                 pending: it has no terminal to show yet.
    name: str = ""                  # agent's self-reported name (from the join line)
    runtime: str = ""               # the spawn runtime (claude/codex/local); set ONCE at
    #                                 create from `kind`, never overwritten by join. The
    #                                 STABLE per-role runtime carrier the briefing layer reads
    #                                 to pick lean vs standard (§4.1) — `name` is the agent's
    #                                 self-reported join name and is NOT a reliable runtime.
    joined: bool = False
    joined_at: Optional[str] = None
    last_turn_ts: Optional[str] = None
    briefed: bool = False           # its bootstrap pointer has been delivered. Persisted, so a
    #                                 runner rebuilt after a restart never briefs a pane twice.
    briefing: str = ""              # operator custom briefing md (runtime-only; written to
    #                                 briefing_<token>.md at init, NOT persisted in crew.md)

    def to_dict(self) -> dict:
        return {
            "role": self.role, "pane_id": self.pane_id, "name": self.name,
            "runtime": self.runtime,
            "joined": self.joined, "joined_at": self.joined_at or "",
            "last_turn_ts": self.last_turn_ts or "",
            "briefed": self.briefed,
        }

    @classmethod
    def from_dict(cls, role: str, d: dict) -> "CrewMember":
        d = d or {}
        return cls(
            role=role, pane_id=str(d.get("pane_id", "")), name=str(d.get("name", "")),
            runtime=str(d.get("runtime", "")),
            joined=bool(d.get("joined", False)),
            joined_at=(d.get("joined_at") or None),
            last_turn_ts=(d.get("last_turn_ts") or None),
            briefed=bool(d.get("briefed", False)),
        )

    @property
    def pending(self) -> bool:
        """No pane yet — this role has not reached its turn (lazy spawn)."""
        return not self.pane_id


@dataclass
class CrewState:
    crew_id: str
    engine: str                     # "A" | "B" | "R" (research)
    preset: str                     # e.g. "S5"
    goal: str
    order: list                     # ordered role codes (A); hub members (B, SU first)
    members: dict                   # role code -> CrewMember
    status: str = FORMING
    research_mode: str = DEFAULT_RESEARCH_MODE   # which RS box this crew gets served (auto|repo|
    #                                              fresh) — see RESEARCH_MODES. Set at create from
    #                                              the /crew form; only meaningful for a preset
    #                                              that HAS a researcher, inert everywhere else.
    workspace: str = ""             # the shared work dir (worktree or plain)
    branch: str = ""                # git branch for the worktree, "" if plain
    repo_root: str = ""             # target repo root, "" if plain
    current_turn: Optional[str] = None   # role code whose turn is live (A)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    all_aboard_deadline: Optional[str] = None
    spawn_plan: Optional[dict] = None    # role code -> how to spawn that role's pane WHEN ITS TURN
    #                                      COMES (runtime + cwd, or the arena box for a jailed
    #                                      soldier). Set only for a crew that spawns its own agents;
    #                                      persisted so a runner rebuilt after a restart can still
    #                                      spawn the roles that have not run yet.

    # ---- serialization (crew.md frontmatter) --------------------------------
    def to_frontmatter(self) -> dict:
        return {
            "crew_id": self.crew_id,
            "engine": self.engine,
            "preset": self.preset,
            "goal": self.goal,
            "status": self.status,
            "research_mode": self.research_mode,
            "workspace": self.workspace,
            "branch": self.branch,
            "repo_root": self.repo_root,
            "order": list(self.order),
            "current_turn": self.current_turn or "",
            "roles": {r: m.to_dict() for r, m in self.members.items()},
            "created_at": self.created_at or "",
            "updated_at": self.updated_at or "",
            "all_aboard_deadline": self.all_aboard_deadline or "",
            "spawn_plan": dict(self.spawn_plan or {}),
        }

    @classmethod
    def from_frontmatter(cls, fm: dict) -> "CrewState":
        fm = fm or {}
        roles = fm.get("roles") or {}
        members = {r: CrewMember.from_dict(r, d) for r, d in roles.items()}
        return cls(
            crew_id=str(fm.get("crew_id", "")),
            engine=str(fm.get("engine", "A")),
            preset=str(fm.get("preset", "")),
            goal=str(fm.get("goal", "")),
            order=list(fm.get("order") or []),
            members=members,
            status=str(fm.get("status", FORMING)),
            # a crew.md written before this field existed (or with a junk value) reads as the
            # default — an old crew must keep loading.
            research_mode=(clean_research_mode(fm.get("research_mode")) or DEFAULT_RESEARCH_MODE),
            workspace=str(fm.get("workspace", "")),
            branch=str(fm.get("branch", "")),
            repo_root=str(fm.get("repo_root", "")),
            current_turn=(fm.get("current_turn") or None),
            created_at=(fm.get("created_at") or None),
            updated_at=(fm.get("updated_at") or None),
            all_aboard_deadline=(fm.get("all_aboard_deadline") or None),
            spawn_plan=(fm.get("spawn_plan") or None),
        )

    def to_dict(self) -> dict:
        """For the /api/crew JSON (same shape as the frontmatter)."""
        return self.to_frontmatter()

    def verdict_roles(self) -> frozenset:
        """The lowercased log tokens whose verdicts gate THIS crew (passed to
        normalize.index_log_md). Always includes the gate roles present in the order."""
        toks = set()
        for code in self.order:
            base = code.split("#", 1)[0]
            if base in GATE_ROLES:
                toks.add(role_token(code))
        toks.add("auditor")  # AU always gates even if implicit
        return frozenset(toks)
