# Phase 3B — the eight-CLI live matrix, run

**This is the first time acceptance item 8 has been MEASURED on this card.** Every previous
statement about the eight CLIs was inference from recorded corpora; `LIVE TEST STATUS` had read
PARTIAL for the whole run because of this row. It was run twice, end to end, through this
checkout's own V2 suite (`:8131`/`:8132`) — never V1 — with one fresh throwaway pane per CLI at
122x43, each spawned and closed by the driver. Zero panes were left behind by either run.

## What it found

**No CLI submits on Alt-Enter.** Seven of eight read NEWLINE, and the eighth is UNDETERMINED
rather than assumed. Because nothing submits, the `direct_terminal#7.0/#7.1` sub-identity the
contract asks for *if any CLI submits* is not needed — that is a measured answer, not a skip.

Every NEWLINE verdict carries a PASSING POSITIVE CONTROL: the same probe re-run with a plain CR,
a keypress all eight unambiguously submit on. An instrument that cannot see a known submit is not
trusted to report its absence, which is exactly what happened to antigravity below.

### Finding 1 — opencode writes a durable user turn for text that was never submitted

Reproduced on both runs. `parity` DIVERGENT, and the divergence is not a mismatch — the ledger and
the chat agree on all six submitted turns. It is an EXTRA turn in the chat with **no `input_seq`**:

    in_ledger_not_in_chat : []
    in_chat_not_in_ledger : []
    text_or_source_mismatch: []
    seqless_user_turns    : ['reply with only the token QQ4417ZZ']

That line is the modified-Enter probe. It was typed and then ESC CR was sent, so it was **never
submitted** — no ledger event, correctly. It reached the transcript anyway, through the screen
sweep, which reconstructs user blocks from pixels and has no seq to attach.

This is the unsubmitted-draft class, and `api/pane_actions.py` names it as something the design
exists to prevent — "a send with `enter=False` put text in the box and submitted NOTHING, yet a
user section was written for it". That was closed for the API door. The SWEEP door still does it,
and of the eight CLIs only opencode's composer painting makes it visible.

### Finding 2 — antigravity cannot be measured by any screen-derived signal

    verdict            : UNDETERMINED (positive_control_failed)
    signals certified  : composer_cleared=False  responded=False  ledger_committed=True
    token on screen    : before=0  after=0   (line_one_reached_composer: False)

The typed token never appeared on screen at all, so both behavioural signals are blind. The ledger
DID commit — but `ledger_committed` cannot certify a submit on its own, and that is the point:
ptyd closes a message when it sees CR regardless of what the CLI does with the keystroke, so it is
evidence about our ledger, not about the CLI. The driver refusing to interpret the ESC CR result
here is correct behaviour, and antigravity's Alt-Enter row is honestly unknown.

### Finding 3 (mine) — the re-sweep check was measuring the wrong quiescence

The first run reported kimi `zero_new_durable_bytes: NO`. It was the instrument. The check gated on
SCREEN stability and then compared two reads `SETTLE_S` = 9 s apart, while the observatory's archive
loop runs on its own timer — `/api/health` reports `poll_s` **10.0 s**. The comparison window was
shorter than one sweep period, so whether a tick landed between the two reads was decided by where
in the cycle the first read happened. With the pane closed, two reads of that same chat are
byte-identical.

Fixed here: the DURABLE side must settle first (read until two consecutive reads match), and the
window is `max(SETTLE_S, 1.5 x poll_s)`. kimi then reads `true`. The seven earlier `yes` answers
came from the same unsound gate, so **the whole matrix was re-run** rather than keeping them.

## The `model` field — no longer a gap for half the eight

The contract asks for "CLI path/version/**model**/geometry recorded". Path, version, argv, pid and
geometry are recorded; the model is not derivable from the pane itself:

* `AGENT_ARGV` carries no model flag for any of the eight, and no `--version` output names one.
* The suite has no per-pane model surface (`/api/local_agent/models` is the LLM Lab allowlist).
* The authoritative source is the CLI's own store, and reading it is what `vendor_ingest.FORMATS`
  does — five entries now (claude, codex, kimi, qwen, grok), four of which yield a model.

WHAT CLOSED THE LOOP (2026-08-12): the extractors were INERT. `vendor_qwen.model_of` existed for
three passes and nothing outside its own test ever called it — this module family's own recorded
failure, "correct, measured, defended, and inert". `VendorFormat.model` is now a declared capability
per format, and `report_vendor_state` puts the value on a BOUND pane's row.

THERE ARE TWO NUMBERS HERE AND THEY MUST NOT SHARE A LABEL. The first version of this section had
one, and `scripts/vendor_model_axis_survey.py` printed a DIFFERENT one under a similar name — the
survey said 6 of 8 (every CLI whose store contains a model) while this page said 4 of 8 (every CLI
the product can report one for). Both were true; the pair was not. A reader running the script to
check the page found it refuted, which is worse than either number being absent. So:

| | | |
|---|---|---|
| **(1) model PRESENT** in a store the CLI writes | **7 of 8** | claude, codex, grok, hermes, kimi, opencode, qwen |
| **(2) model REPORTABLE** by the product today | **4 of 8** | claude, codex, grok, qwen |

(2) is the product's capability and it is DERIVED from `vendor_ingest.FORMATS` — `coverage()
["model_recordable"]` per row, and the survey reads the same source rather than recomputing it.
Pinned by `test_the_MODEL_AXIS_count_is_derived_from_FORMATS_and_not_written_in_prose` and by
`test_the_SURVEY_and_the_PRODUCT_cannot_disagree_about_what_is_reportable`, so a new reader lands in
both places or in neither. (1) is the upper bound (2) could reach with no new measurement — the gap
between the two lines IS the remaining work on this axis, and it is three CLIs wide.

Reported means reported: a bound pane's row in `report_vendor_state` carries `model`, read from the
session it bound to. Re-derive the whole table with the survey, which walks every record to any
depth for a model-SHAPED key instead of reading a path somebody assumed. Run it before quoting any
cell here.

**THE CARD'S PREMISE WAS "codex makes 5", AND IT DOES NOT — the difference is kimi, measured.**
That premise counts kimi among the four already recordable. kimi's DECLARED store,
`~/.kimi/sessions/*/*/wire.jsonl`, carries no model-shaped key at any depth in any record of any of
its 26 files — re-confirmed here with the walking instrument, not inherited from the 2026-08-10
note that first found it. So the pre-codex figure was 3, codex makes **4**, and no cell was invented
to reach 5: kimi appears in line (1) only because the CURRENT kimi-code CLI writes a model to
`~/.kimi-code` (164 of 214 files), a store `FORMATS` does not read. Pointing kimi's format at that
store is what would move (2) to 5, and it is a corpus change for the binder as well as the model
axis, so it belongs to a card that can measure both.

> **THESE COUNTS ARE OF LIVE CORPORA AND THEY MOVE WHILE YOU READ THEM.** Every number above
> was taken on 2026-08-12 and three of them changed within the hour: codex went 481 -> 482 as
> this run's own auditor worked, and antigravity 169 -> 174 because this run's own hook smoke
> test created five conversations. That is why `matched_when_written` is a TRIPWIRE with a
> proportional threshold rather than an equality check, and why the instruction here is to run
> `scripts/vendor_model_axis_survey.py` rather than to quote a cell: a file count that
> disagrees with this page by a few is the corpus growing, not the reader breaking.

| CLI | files in its store | model recorded there | status |
|---|---|---|---|
| claude | 606 | `claude-opus-5`, `claude-sonnet-5` at `message.model` on `assistant` records — 405 of 606 files | reader landed, **model reported** |
| **codex** | **482** | **`payload.model` on `turn_context` — 481 of 482 files**, 13 distinct values, `gpt-5.5` the commonest at 187 files and `gpt-5.6-sol` at 119 | **reader landed 2026-08-12, model reported** |
| qwen | 160 | `model` on `assistant` records and `systemPayload.uiEvent.model` on `system` ones — 80 of 160 | reader landed (step 5), **model reported** |
| grok | 132 | `model_id` on `assistant` records — 117 of 132 | reader landed (step 6), **model reported** |
| kimi | 26 wire files | **none** — no model-shaped key at any depth in any record of any of the 26 files (re-confirmed 2026-08-12) | reader landed, declared store carries no model |
| hermes | 11 sessions (+52 request dumps, +1 index) | **`model` at the TOP LEVEL of all 11 `session_*.json` — `gpt-5.4`, `kimi-k2.6`, `grok-4.3`, `claude-opus-4-7`** | no reader: whole-file JSON, which the JSONL reader returns ZERO records for |
| opencode | 1 SQLite store, 247 MB | **`modelID` — `message.data:model.modelID`, `event.data:info.modelID`; MiniMax-M3, step-3.7-flash** | no reader: not a file glob |
| antigravity | 174 transcript files | **none** — 0 of 174 carry a model-shaped key at any depth | no reader. Its LIVE hook payload does carry `modelName` — measured, `ANTIGRAVITY_HOOKS_SMOKE_TEST.md` |

> **Corrected 2026-08-12 (run 2026-08-12_0004), measured with an instrument that was validated
> against a known-good first.** Three cells above were wrong, and two of them were wrong in the
> direction that closes a lane:
>
> * **hermes was not "web analytics".** This page said "none found in 14,027 sampled records — the
>   keys are `useragent`, `device_brand`". Its 11 real `session_*.json` files each carry `model` as
>   a TOP-LEVEL key. The old probe read hermes through the line-oriented JSONL reader, which returns
>   **0 records for 64 of 64** of those files — so it sampled 14,027 records of something else and
>   concluded the store had no model. That is this thread's own silent-zero defect producing a
>   documented "never". (`vendor_ingest.read_records` now warns on it, and on the partial-read case
>   that let opencode's SQLite through as 42 "records".)
> * **opencode was not "no transcript directory at all".** `~/.local/share/opencode/opencode.db`
>   carries `modelID` per message. It has no reader because it is SQLite, which is a different
>   problem from having nothing to read.
> * **antigravity does not have "0 (dir exists, empty)" transcripts.** It has 169
>   `transcript.jsonl` files. They genuinely carry no model — it is the only real never on this
>   axis — but the count was stale by 169.
>
> So: **(2) = 4 of 8** reportable today; three more — hermes, opencode, and kimi through its
> CURRENT `~/.kimi-code` store (164 of 214 files carrying `k3`/`kimi-for-coding`) — have the model
> in a store no reader reads, which is what makes **(1) = 7 of 8**; antigravity has none in its
> store at all and is the only real never. Eight, accounted for, with a reason each, and the
> survey prints those reasons one per line rather than leaving a cell blank.

> **Corrected 2026-08-10 (run 2026-08-10_0002), measured not assumed — and SUPERSEDED by the
> 2026-08-12 note above, which is the current one.** This page said "4 of 8"
> with kimi's row "yes" — stale in the kimi cell. kimi's declared store
> (`.kimi/sessions/*/*/wire.jsonl`) carries no model key in ANY record of any of the 26 files
> (recursive key scan, values-only probe). The CURRENT kimi-code CLI writes
> `~/.kimi-code/sessions/**` — 201 files that DO carry it (`k3`, `kimi-code/k3`,
> `kimi-for-coding`) — a store the declared FORMATS pattern does not read. So: the reader
> exists, the model is not in it, and the count that names a CLI as recordable when its store
> cannot record one is the same lie as "2 of 8" was. Recordable today: **3 of 8**. kimi moves to
> "reader reads the wrong (old) store" — the current CLI's store carries the model and has no
> reader, same shape as codex.

> **Corrected 2026-08-09.** The previous wording — "3 of 8 today, 4 once step 6 lands, never for the
> other two" — accounts for 3 + 1 + 2 = **six**. codex and hermes were in neither group, and that
> hole predates qwen's reader: the older "2 of 8 ... 4 of 8 ... other two" had it too. codex has the
> second-largest transcript corpus on this box and demonstrably carries a model, so the row that
> says which CLIs can and cannot have one was leaving out the strongest remaining candidate.
> Measured, not assumed: a first probe of codex reported NO model because it only checked
> `record["model"]` and `record["message"]["model"]` — the value is at `payload.model`, three
> levels down. The instrument, not the data.

> **Updated 2026-08-09 when qwen's reader landed.** This paragraph said "claude and kimi only" and
> "2 of 8" for one commit after that stopped being true, which UNDERSTATED the card on its own
> operator-facing artefact. The count is asserted in
> `tests/test_vendor_ingest.py::test_the_vendor_COVERAGE_is_derived_and_cannot_go_stale_silently`;
> when that test fails because a format landed, this paragraph is one of the two places to fix.

---

# Live matrix — eight CLIs through V2

Generated 2026-08-08T15:36:32 by `scripts/live_matrix.py`. Every row is a fresh throwaway pane at 122x43, driven
through this checkout's own suite and closed by the driver.

## Modified Enter (acceptance item 8) — the direct terminal only

The send box **cannot** produce a modified Enter (`_ALLOWED_KEYS` in `actions.py` has no
such key), so its cell is **N/A** — not tested, and never 'passed'.

| CLI | version | geometry | Alt-Enter | why | parity | re-sweep zero new bytes | journey steps completed |
|---|---|---|---|---|---|---|---|
| claude | 2.1.225 (Claude Code) | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | CLEAN | yes | - |
| codex | codex-cli 0.146.0 | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | CLEAN | yes | - |
| opencode | 1.18.13 | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | DIVERGENT | yes | - |
| qwen | 0.21.5 | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | CLEAN | yes | - |
| antigravity | 1.1.10 | 122x43 | UNDETERMINED (no positive control) | positive control FAILED: a plain CR — which this CLI unambig | CLEAN | yes | - |
| hermes | Hermes Agent v0.16.0 (2026.6.5 | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | CLEAN | yes | - |
| grok | grok 0.2.103 (89c3d36fb6) [sta | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | CLEAN | yes | - |
| kimi | 0.31.1 | 122x43 | NEWLINE | line one is still in the composer and the CLI did not act on | CLEAN | yes | - |

## Per-CLI result

### claude — RAN

- binary: `/home/user/.local/bin/claude`  argv `['claude']`
- geometry 122x43, pid 2724926
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN

### codex — RAN

- binary: `/home/user/.nvm/versions/node/v24.13.0/bin/codex`  argv `['codex']`
- geometry 122x43, pid 2727007
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN

### opencode — RAN

- binary: `/home/user/.nvm/versions/node/v24.13.0/bin/opencode`  argv `['opencode']`
- geometry 122x43, pid 2730469
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): DIVERGENT
    - in ledger, not in chat: []
    - in chat, not in ledger: []
    - text/source mismatch: []
    - seq-less user turns (no identity): ['reply with only the token QQ4417ZZ']

### qwen — RAN

- binary: `/home/user/.nvm/versions/node/v24.13.0/bin/qwen`  argv `['qwen', '--yolo']`
- geometry 122x43, pid 2732574
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN

### antigravity — RAN

- binary: `/home/user/.local/bin/agy`  argv `['agy', '--dangerously-skip-permissions']`
- geometry 122x43, pid 2734906
- positive control (plain CR read as SUBMIT): **NO** — this row's Alt-Enter cell is NOT a measurement
- Alt-Enter: UNDETERMINED (positive_control_failed)
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN

### hermes — RAN

- binary: `/home/user/.local/bin/hermes`  argv `['hermes']`
- geometry 122x43, pid 2736862
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN

### grok — RAN

- binary: `/home/user/.local/bin/grok`  argv `['grok']`
- geometry 122x43, pid 2742548
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN

### kimi — RAN

- binary: `/home/user/.local/bin/kimi`  argv `['kimi', '--yolo']`
- geometry 122x43, pid 2744700
- positive control (plain CR read as SUBMIT): yes
- Alt-Enter: NEWLINE
- input_log: seq=6 first_seq=1 gap=0
- unchanged re-read produced zero new durable bytes: True
- parity (input_log vs chat/history API): CLEAN



---

# Acceptance item 8a — the complete journey, run

Added 2026-08-08. The matrix above is the SMOKE test and the card says so explicitly: it cannot
satisfy COMPLETE because it has no tool call, no code change, no reload/reseed and no close/reopen.
`--journey` adds those, through the confined workspace the driver already carried. All eight CLIs,
rc=0, zero panes left behind.

| CLI | journey steps | tool f/api · code f/api | reseed identical | renders after close | seq-less | parity |
|---|---|---|---|---|---|---|
| claude | 4/4 | 3/3 · 202/202 | yes | yes | 0 | CLEAN |
| codex | 4/4 | 6/6 · 282/282 | yes | yes | 0 | CLEAN |
| opencode | 4/4 | 4/4 · 263/263 | yes | yes | 1 | **DIVERGENT** |
| qwen | 4/4 | 3/3 · 261/261 | yes | yes | 1 | **DIVERGENT** |
| antigravity | 4/4 | **not exercised** | yes | yes | 0 | CLEAN |
| hermes | 4/4 | 3/3 · 310/310 | yes | yes | 0 | CLEAN |
| grok | **2/4** | 1/1 · 229/229 | yes | yes | 0 | CLEAN |
| kimi | 4/4 | **not exercised** | yes | yes | 0 | CLEAN |

Rows that did NOT complete every step: grok 2/4 — their reseed, close and parity were measured immediately after a pane that had not settled, which is where 'both sides quiesced' is least certain.

## What this establishes — and the denominator, which is not eight

**The tool and code axes were exercised on SIX of eight, and agree on all six.** This is the first
live exercise of contract item 3's clean split, which until now was inference from recorded corpora.
The correction matters: antigravity and kimi produced `0 == 0`, and an equality with nothing on
either side is a comparison that cannot fail. The first version of this page said "agree on all
eight" over two of those, which is the exact error this run's own commit message warned about — *a
check that cannot pass is as useless as one that cannot fail, and both times the tell was a uniform
answer*. `tool_axis_agrees` is now `None` rather than `True` when nothing was compared, so the
vacuous case can no longer be counted.

**Those two did not perform the scenario at all**, and the same tell says so: every one of their
four steps went idle in 4.5–4.6 s, which is `wait_idle`'s FLOOR (3 stable reads × 1.5 s). Their
screens never changed after the keystroke. Compare hermes at 66–72 s per step, genuinely working.
Whether that is a spawn/auth problem or these CLIs ignoring the prompt is not established here, and
this page does not guess.

**grok completed 2 of its 4 steps.** `code_create` and `code_modify` each ran out the 150 s step
budget with the pane never going idle. Its `1/1 · 229/229` therefore describes a partial run, and
its reseed, close and parity were measured immediately after a pane that had not settled for 300 s
of scenario — the row where "both sides quiesced" is least certain. The driver recorded `went_idle`
per step from the first version and the report dropped it, so grok read as a clean run; the table
now carries a steps column and the renderer emits it, so it cannot be dropped again.

**Reload/reseed holds on all eight.** The observatory is restarted while the pane stays ALIVE — ptyd
is never touched — so the store must rebuild per-chat state from disk. With both sides quiesced
first, every CLI's surfaces are identical across the restart.

**The closed-session surface reports all three axes.** After the pane is gone the manifest carries
`kinds {chat, code, tool}` with the chat_id matching, and the transcript is still readable.

## The finding: a wrapped prompt becomes a seq-less duplicate (opencode, qwen)

The journey types a 132-character story prompt. At 122 columns it wraps, and on two of eight CLIs
the sweep wrote its FIRST SCREEN ROW as a separate user turn — 90 characters on both, seq-less,
beside the real turn that carries the ledger's `input_seq`. opencode's copy has an earlier marker
(`SBOX_opencode_4417`) merged onto the end, the same row boundary read from another region.

Only the journey could find this: the smoke matrix's longest prompt fits on one row.

The mechanism is in `store._LedgerView`, which folds on TEXT — the 90-character row and the
132-character ledger entry are different keys, so the screen lane is never told the ledger already
owns that turn. Pinned at
`tests/test_multiline_ownership.py::test_a_wrapped_prompt_row_is_NOT_owned_by_the_ledger_entry_it_came_from`,
which asserts the current behaviour and fails when it is fixed. NOT fixed here: this class has
already reverted two variants (`surplus`, `rescue`) for fabricating turns, and absorbing any prefix
would swallow a short message that genuinely prefixes a longer one.

## Provenance of every table on this page

Both tables above are RENDERED by `scripts/live_matrix.py::report`, not typed. They were
regenerated here from the stored artifacts rather than from a fresh run.

That distinction is the point. The first version of this page hand-transcribed the journey numbers
out of the JSON — which is precisely the mechanism that lost grok's `went_idle` between the driver
and the report. A column the renderer protects is worth nothing if the table on the page is not the
one the renderer produced. The smoke matrix's `journey steps completed` column reads `-` for every
row because that run was made with `--journey` off, which is the correct answer for that artifact.

Regenerating exposed a defect in the renderer itself: it read `tool_axis_exercised`, a field added
after those artifacts were written, so every stored row rendered as **not exercised** — including
claude's `3/3 · 202/202`. The counts are now the source of truth and the flag is a convenience. A
report that says LESS than its data is still a report that is wrong.

## Surfaces: 6 of 7

1 ptyd input_log, 2 chat Markdown, 3 consumer_state, 4 tool JSONL vs tool API, 5 code Markdown vs
code API, 6 closed-session rendering — all compared. **7, the four Live Sessions panels, is NOT
claimed.** They are browser-rendered; this driver reaches the APIs behind them and does, which is
not the same thing and is not reported as if it were.

> **Updated 2026-08-10 — vendor step 6 landed.** `vendor_grok.py` shipped, so the count moved from
> 3 of 8 to **4 of 8** and grok's row moved from open to landed. Reached by the derived-coverage
> guard rather than by memory: `test_the_vendor_COVERAGE_is_derived_and_cannot_go_stale_silently`
> went red the moment `FORMATS` gained grok, and its failure message says "check anything quoting
> the old count" — this page was what that sweep found. The file count also corrects, 718 -> **120**:
> 718 counted every `.jsonl` under `~/.grok/sessions`, and the transcript set is
> `*/*/chat_history.jsonl` — the siblings are `events.jsonl` and `hunk_records.jsonl`. Counting the
> wrong noun is the same error the hermes census made at pass 19, one directory over.
>
> **Superseded later the same day (run 2026-08-10_0002):** the count is **3 of 8**, not 4 — kimi's
> declared store carries no model key (see the correction note on the table above). grok's landing
> stands; kimi's cell was the stale one.
>
> **Superseded again 2026-08-12 (run 2026-08-12_0004): 4 of 8, codex's reader landed.** Both
> READER and MODEL counts are now derived rather than written — do not read a number out of
> this note, read the table above or run `scripts/vendor_model_axis_survey.py`.
