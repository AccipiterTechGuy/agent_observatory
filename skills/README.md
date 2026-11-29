# Skills

Agent skills for this suite — capabilities an AI assistant can invoke by name.

## Available

Each skill is named after the Observatory page it drives.

- **crew-deck** (`crew-deck/SKILL.md`) — start a multi-agent autonomous crew on the
  **Crew Deck** (`/crew`): the human gives direction, the assistant distils it into a goal file
  and runs one CLI (`crewctl`) that spawns a fresh autonomous agent per role and briefs it. The
  crew starts at once and shows up live on the Crew Deck.
- **crew-train** (`crew-train/SKILL.md`) — drive the **Crew Train** (`/train`): add a spec card
  with `trainctl`, fit its loadout (CO codes → AU audits → SU verifies), seal it and put it on the
  rails. Cards wait on the board until departed.

To use them in a local assistant, copy a skill folder into its skills directory, e.g.
`~/.claude/skills/<name>/` for Claude Code or `~/.codex/skills/<name>/` for Codex:

```bash
# from the suite checkout; repeat after every `git pull` that changes skills/
for home in ~/.claude/skills ~/.codex/skills; do
  [ -d "$home" ] && cp -R skills/crew-deck skills/crew-train "$home"/
done
```

An installed copy is a snapshot: it does not follow the checkout. **Re-copy after an update**.

### Where the suite is (any host)

The skills do not assume a checkout location. Each starts with the same small shell block
that resolves the **suite root** — the checkout that holds `suitectl.py` — and every command
uses `$SUITE_ROOT`:

1. `$AGENT_SUITE_ROOT`, when set (use it for a checkout anywhere else);
2. `~/Projects/agent_observatory` or `~/agent_observatory` (a clone of the Observatory repository).

If none holds a `suitectl.py` the block says so and the assistant must ask — it never guesses.
`tests/test_skills_portable.py` executes that block and keeps the two copies identical.

## ⚠️ Caution — autonomous crews

**An AI assistant can run crews through these skills.** This is **tested and working**, but it
**must be used smartly**:

- A crew spawns **autonomous agents** that act on the repo on their own (edit files, run
  commands, commit). Treat starting one like delegating real work to multiple unattended
  engineers.
- Only start a crew for a **well-scoped, clearly-stated goal** — vague directions produce
  unfocused or wasteful agents.
- **Watch the live `/crew` page** while a crew runs; don't fire-and-forget on anything
  risky or hard to reverse.
- Prefer a sandbox / branch / worktree for anything destructive or outward-facing, and review
  what the crew produced before trusting or merging it.

Used deliberately it's powerful; used carelessly it can burn time and make changes you didn't
intend. Drive it, don't just unleash it.
