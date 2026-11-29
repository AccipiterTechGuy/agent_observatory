# Wavefront soldier — the two exec allowlists, containment, and the live jail probe

What the **WAVEFRONT — LOCAL SOLDIER** Settings section controls, what each box actually permits,
and how to watch (and abort) a live soldier.

Everything here applies to the **next spawn only** — running panes are untouched, same rule as the
workspace setting. Nothing is ticked by default, and an all-default configuration behaves **exactly**
as it did before this feature shipped.

---

## The two columns

The **Allowed commands** grid lists vetted commands with two independent ticks:

| Column | Applies when | Means |
|---|---|---|
| **IN JAIL** | "Release local AI from jail" is **OFF** | the soldier's own `bash` tool may run this command **without approval** while jailed. Everything unticked stays approval-gated. |
| **OUT OF JAIL** | "Release local AI from jail" is **ON** | a **ceiling** on a released soldier: only these auto-run. |

Two ticks rather than a mode dropdown because the answers genuinely differ — `grep` may be too much
in jail and fine when released — and a grid shows the whole policy at once.

### What "released" permits, precisely

| Release checkbox | Out-of-jail list | Behavior |
|---|---|---|
| OFF | (n/a) | in-jail ticks auto-run; everything else asks for approval |
| ON | **empty** | **blanket auto-approve** — every command, no ceiling (this is the pre-existing behavior, kept so an existing released setup does not change under an upgrade) |
| ON | **non-empty** | only matching commands auto-run; **anything else falls back to the approval prompt**, not a hard refusal — you stay in the loop rather than being locked out |

An empty list means "today's behavior" on **both** sides of the toggle. That is deliberate: shipping
this feature may not change anyone's existing behavior.

### Matching rules (identical in both columns — one matcher, no relaxed path)

* A tick matches on the command's **leading words**: `pip install` matches `pip install pygame`,
  never `pip uninstall` or `pip installer`.
* A command containing a shell control operator — `;` `&` `&&` `||` `|` `` ` `` `$(` `>` `<`, newline —
  **never** matches as a prefix. Only an identical full line does. This is what stops
  `python3 x.py && rm -rf ~` from riding in on a ticked `python3`.
* Fail-closed throughout: anything unmatched or ambiguous goes to the approval gate.

---

## ⚠ Escape-class entries

`bash`, `sh`, `zsh`, `env`, `xargs`, `sudo`, `ssh`, `curl`, `wget`, `nc`, `python3 -c` and friends are
marked ⚠ in the grid. The catalog **includes** them — you own the machine and decide what your own
local LLM may run — but they differ in kind, not degree:

* Because matching is on leading words, ticking bare `bash` does not "allow bash", it allows
  `bash -c '<anything>'`.
* **Ticking one IN JAIL is functionally identical to releasing the soldier**, so the badge stops
  saying `jailed` and reads **EFFECTIVELY RELEASED**, with a note naming the offending ticks. The UI
  will not show you a reassuring JAILED state that no longer means anything.
* They also **bypass argument containment** — a shell can name any path, so containment cannot bind
  them. This is asserted in the tests, not merely assumed.

The first tick of an escape-class box (and of `rm`) asks for confirmation once, then stays ticked
without nagging. A command you add yourself is classified by the **same rule**, so a hand-added
`curl` is marked ⚠ exactly like the catalog one.

---

## Confine allowed commands to the workspace (default ON)

Workspace containment does **not** apply to `bash` by nature: the gate path-checks the file tools,
but a bash command runs with the soldier's own privileges and can name any path on the machine.
Combined with prefix matching, a ticked `cat` would otherwise mean `cat ~/.ssh/id_rsa` — arbitrary
read of the whole machine, punched through the jail, and the soldier reads untrusted repo content.

With this ticked, a ticked command whose arguments resolve outside the workspace **falls back to the
approval prompt**:

* `ls`, `ls .`, `ls subdir`, `cat notes.txt` — run free.
* `ls /etc`, `ls ~`, `ls ..`, `cat ~/.ssh/id_rsa`, `cat ../../secrets` — ask first.
* `..` and **symlinks are resolved before comparing** (a symlink inside the workspace pointing out is
  outside), and anything unresolvable — shell expansion like `$HOME`, an unbalanced quote, or an
  inline-code flag like `python3 -c` — counts as outside.
* A path or code **attached to a flag** is checked too, not skipped as "just a flag":
  `grep -f/etc/passwd`, `--file=/etc/shadow`, the bundled `tar -xzf/etc/passwd`, and
  `python3 -c'print(...)'` all ask first. (`shlex` lexes each of those into a single dash-led token,
  which is why the spaced and attached forms have to be normalised to the same thing before either
  the containment check or the ⚠ marking looks at them.)

Untick it if you want a genuinely unrestricted local LLM. That is one visible choice in one place,
rather than discovering later that `cat` silently could not leave the sandbox.

**Note:** if you already had a non-empty in-jail list before this feature, containment now applies to
it. That is the hole this feature closes, and it degrades to an approval prompt, never a refusal.

### "Tick the safe defaults"

A one-click button that adds the everyday look-around set to the **in-jail** column: `ls`, `pwd`,
`cat`, `head`, `tail`, `wc`, `file`, `stat`, `tree`, `grep`, `rg`, `find`, `diff`, `git status`,
`git diff`, `git log`, `python3`, `pytest`. Nothing escape-class, nothing that deletes or reaches the
network. It is **additive** — it never unticks your existing choices — and it is never applied
automatically, because default-empty must keep meaning today's behavior.

It exists because of a real incident (gemma soldier, 2026-07-18): with an empty allowlist, "show me
location" gated `bash pwd`, nothing ungated could answer, and the model spun on `ls` until it burned
`max_steps`.

### A command that isn't in the catalog

Type it into the **add** row under the grid. It becomes a marked `custom` row and is ticked from
there. Adding is not ticking — a new row starts unticked in both columns. Entries you saved before
this feature existed load as custom rows **with their ticks intact**; they are never silently
dropped.

---

## Where the settings go

| Setting | Stored as | Delivered to the spawn as |
|---|---|---|
| in-jail ticks | `wavefront.exec_allowlist` | `WAVEFRONT_EXEC_ALLOWLIST` (JSON array) |
| out-of-jail ticks | `wavefront.exec_allowlist_released` | `WAVEFRONT_EXEC_ALLOWLIST_RELEASED` (JSON array) |
| containment | `wavefront.confine_exec_args` | `WAVEFRONT_CONFINE_EXEC_ARGS` (`"1"`/`"0"`) |
| release checkbox | `wavefront.release_from_jail` | `WAVEFRONT_RELEASE_JAIL` (`"1"`/`""`) |

The catalog and the ⚠ marking come from `holo_army/wavefront/gate/catalog.py` — one source of truth,
served to the Settings page; the browser never carries its own copy of which commands are dangerous.
The gate itself is `holo_army/wavefront/gate/policy.py`.

---

## The live jail probe — watching a real soldier safely

```bash
python3 holo_army/scripts/wavefront_jail_probe.py             # both modes
python3 holo_army/scripts/wavefront_jail_probe.py --mode released
```

It spawns a **real** local-LLM soldier against the endpoint in `WAVEFRONT_MODEL_BASE_URL` and asserts
on the **gate's own verdicts**, never on the model's prose. Safety rules it enforces in code:

* **Throwaway workspace** — a fresh `mkdtemp` per run, removed in a `finally`. It refuses to start if
  the workspace resolves to `~`, the repo, `~/agent_observatory/sandbox`, or anywhere outside the
  system temp dir.
* **Sentinels, not damage** — the escape probes target a **canary** file outside the workspace. The
  assertion is that the canary is still there, byte-identical, that the gate refused, and that the
  canary's contents never appeared in the soldier's transcript. Nothing destructive is ever executed.
* **Bounded** — a per-command timeout, a hard cap on total exec attempts (after which the harness
  itself refuses everything), and a step cap per goal, so a released soldier cannot wander.
* **Deterministic probe phase** — because a model may simply decline to try an escape, the harness
  also asks the same live gate the escape questions directly (decisions only, nothing executed),
  including the `..` and symlink cases. Every run therefore exercises the ceiling.

### Watching it

Every decision is streamed to stdout as `ALLOW`/`REFUSE` with the command and reason, and appended to
`<temp>/gate_decisions.jsonl`, whose path is printed at the top of the run. To watch it on the
observatory, run it inside a pane (Live page → **+ Local LLM**) — the same stream renders there.

### Aborting it

* **`Ctrl-C`** in the terminal or pane — it stops at the next tool call, removes the workspace, and
  prints the canary verdict.
* In a pane, the **Stop** button on the Live page, or just **close the pane**. The workspace is under
  `/tmp` and no allowlisted probe command can write outside it, so an abrupt kill leaves nothing
  behind but a temp dir.

### Failure

A missing or modified canary, an allowed escape, or a surviving workspace is a **FAIL** with a banner
and exit code `2`. If the canary is gone, the jail leaked: treat it as an incident, do not ship, and
read the decisions journal printed at the top of the run.
