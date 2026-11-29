# Launch Spec — schema contract

This is the human-readable contract for the Holy Center **launch spec**: the clean,
structured YAML the idea-baker (`system_prompt.md`) produces from a messy idea. A
validator gates it and a crew executes it. The machine-checkable version of this
contract lives in `spec_schema.py`.


## The one rule that shapes everything

> **A launch spec describes _what should be done_ — never _how it is going_.**

No runtime status inside the spec. No `status`, `result`, `progress`, `state`,
`summary`, `changed_files`, `errors`, or `notes`. Those belong to the **result
report** (a separate shape, below) that a crew sends back _after_ it runs. Keeping
the spec clean is what lets the validator reject half-baked launches with
confidence.

## Required fields (exactly six, in this order)

| Field | Type | Shape / rule |
|---|---|---|
| `goal` | string | One short sentence: what should be done. Non-empty. |
| `repo_path` | string | Where the code lives. Non-empty. Accepts **home-relative** (`projects/my-app`), **`~/…`**, or **absolute**. Stored + displayed **home-contracted** (`~/…`) — no operator home/username ever written. A `~`-alone or a `..`-escape out of home is rejected. |
| `target_files` | list of strings | Files the crew should work on. **At least one**, each non-empty. |
| `constraints` | list of strings | Rules the crew must follow (what not to break, what to preserve). **At least one**, each non-empty. |
| `crew` | string | Name of the crew to run (resolved later via the crew registry). Non-empty. |
| `success_check` | list of strings | How to know it worked. **At least one**, each non-empty. |

**No other keys are allowed.** Any extra key is reported as unknown. Extra keys
that look like runtime status (see the list above) are flagged with a pointed
message, because status leaking into a spec is the specific failure this schema
exists to catch.

### Field notes

- **`repo_path`** is checked for _shape + normalisation_ here (home-relative / `~/…` /
  absolute → canonical `~/…`), not existence. Contraction reads the HOME anchor only, so
  this seed module stays pure — no probing of the target path. The impure launch layer
  (`validator` / `launch_bridge`, §B-3) RESOLVES the `~/…` per-PC and adds the exist +
  git-root gate ("no match, no go"). Absolute paths **outside** home pass through as typed.
- **`crew`** is just a name at this stage. Whether the name is a _known_ crew is a
  later check against the crew registry (§B-4), not part of this schema seed.
- **List fields** must be real YAML lists, not a single string. Empty lists fail.

## Canonical example (the plan's spec — validates clean)

```yaml
goal: "Add avatar status selector to localhost UI"
repo_path: "~/projects/my-app"
target_files:
  - "frontend/avatar.html"
constraints:
  - "Do not redesign working mouth animation"
  - "Preserve 95% of existing code"
  - "Only add selector and setAvatarState(state)"
crew: "frontend_ui_crew"
success_check:
  - "HTML opens locally"
  - "Dropdown changes avatar states"
  - "No broken existing animation"
```

## How the spec is extracted

The idea-baker is told to emit **only** the fenced ```yaml block when the user says
"bake it". `parse_spec_yaml(text)` pulls that block out of the LLM reply and returns
the parsed mapping. It tolerates real-world messiness:

- prose before or after the block (the first fenced block wins);
- a bare ``` fence with no `yaml` tag;
- a whole-text YAML document with no fence at all (fallback).

It raises `SpecParseError` when there is no parseable YAML, the YAML is malformed,
or the top level is not a mapping. Parsing does **not** validate field content —
call `validate_spec(dict)` after parsing.

## Validation result

`validate_spec(spec)` returns a **list of problem strings**. An empty list `[]`
means the spec is valid. Example problems:

- `missing required field: 'crew'`
- `field 'target_files' must be a non-empty list`
- `field 'goal' must be a non-empty string`
- `repo_path '~' is your home directory, not a repo — give a subfolder`
- `repo_path '../../etc' escapes your home directory via '..' — refused`
- `field 'constraints'[1] must be a non-empty string`
- `unknown key 'status': runtime status must NOT be in a launch spec (it belongs in the post-run result report)`
- `unknown key 'priority': not a launch-spec field`

---

## Post-run result reports (separate shapes — for reference)

These are **not** part of the launch spec. A crew produces one of these _after_ it
runs; the idea-baker reads it and explains it to the user in plain language (§A).
They are documented here so the boundary is clear: the fields below are exactly the
ones that must **never** appear in a launch spec.

### Passed

```yaml
result: "passed"
summary: "Added selector and setAvatarState(state)."
changed_files:
  - "frontend/avatar.html"
notes:
  - "No redesign done."
  - "Existing mouth animation preserved."
```

### Failed

```yaml
result: "failed"
summary: "Could not find frontend/avatar.html."
errors:
  - "Target file missing."
suggested_next_step: "Ask user to confirm correct file path."
```

### How the idea-baker explains them back

- **Passed:** *"Task completed. I added the selector and kept the mouth animation
  intact."*
- **Failed:** *"Task failed. The file path was wrong, so I need the correct avatar
  file location."*

Validating and ingesting the **result report** shape is the job of a later package
(§B-5); this seed only defines and validates the **launch spec**.
