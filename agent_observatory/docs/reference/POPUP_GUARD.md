# Pop-up guard: ENGINE ERROR and new pop-ups

**Owner rule (2026-12-15): only a RECOGNISED pop-up changes what the engine does.** Before
every line it sends (setup, briefing, turn, ruling) the train reads the pane and asks the pop-up
guard (`common/popups.py`):

```
pane screen --> popups.detect(screen, runtime)
                 |
                 +-- none     : nothing waits for a key       -> type the line
                 +-- known    : a CATALOGUE entry             -> answer it by text (a dismiss
                                                                 entry: Esc), then type
                 +-- unknown  : anything else (an odd box,    -> NO ERROR, NO HOLD: type the
                                a half-redrawn screen, text       line and press Enter as normal;
                                in the box the suite did          the delivery gate (AND, then
                                not type)                         OR) judges whether it went
```

Every gate asks `View.blocks`, not `View.showing`. `blocks` is True for a `known` pop-up, for the
train's OWN text in the box that the guard no longer counts as its own (`own_text`), and for a
screen that could not be read. An `unknown` sighting is still written to the pop-up log.
`popups.UNKNOWN_BLOCKS = True` brings back strict mode, where every unknown screen refuses and
holds. The tests for strict mode use the `strict_unknown` fixture; the default rule is tested in
`tests/test_popup_guard_owner_rule.py`. Why: run 2026-12-15_0001 was held 40 minutes because
antigravity's redraw painted a reply fragment (`> sed; CHECKL`) into its input-box row
(`tests/fixtures/popups/antigravity_2026-12-15_redraw_tear_in_box.txt`). The rest of this page
describes the guard's reading of the screen; where it says an unknown screen gets nothing, that
now holds only in strict mode.

**The box's own completion menu.** A menu drawn under the box that only completes what the box
holds is the box's echo, not a pop-up (`popups._without_own_completion`): a bare `/command` whose
one lit row is that command (agy 1.5.11), or, since 2026-11-29, a `/command <argument>` whose rows
are `label  value` pairs with exactly ONE lit row whose label or value IS the typed argument (agy
1.5.20: `/model Gemini 3.8 Flash (Low)` → `> Gemini 3.8 Flash (Low)   gemini-3.8-flash-low`).
Anything else under the box keeps the menu a pop-up. This is how the train sets an agy seat's model:
ONE command, `/model <model> (<Effort>)` + Enter (`Model set to …`), then `/effort <level>` + Enter
as its own command — never by walking the Switch Model menu, whose Orchestrator row opens a
Planner / Executor panel (runs 2026-11-28_0009 to _0012 could not reach any model below it).

**One live input box.** Every reader means the same box: THE LIVE INPUT BOX, the LAST framed
box on the screen (`popups.live_input_box`; the box's own completion menu set aside). A screen
can show more than one framed box: antigravity leaves the frame of an old, EMPTY box above its
reply (a leftover of its "Generating..." state). That stale frame is transcript and decides
nothing. `has_composer` ("is the box ready?"), `input_context` (what a draft is bound to),
`detect` (whose draft it is) and `note_input_seen` (which ends the machine's own-typing record
when it sees a ready box) all read the live box only. Run 2026-11-27_0007 (00:06) is why:
`has_composer` used to answer "ready" when ANY box on the screen was empty, so a reader 1.5 s
after the train typed its turn line saw the stale frame, dropped the train's record, and the
Enter was refused over a box holding only the train's own text.

**Look once, then finish.** The guard reads the screen before the train's FIRST write of a
line. Once that line has begun, the rest of its text and the Enter that submits it go without
a second look (within 30 s of the last write: `actions._OWN_TYPING_WINDOW_S`). Every second
look so far was a false alarm (a tip row, a hint the CLI hid while typing, a box that shows only
the start of a long line). Any other key mid-line (an arrow, a `ctrl-u`) is still checked.

**Mid-turn.** While a role works, the turn loop reads its pane on every poll the CLI is not
showing its own busy line:

```
role pane mid-turn --> popups.detect
  |
  +-- dismiss (Esc is its only answer;   -> seen twice unchanged, on a screen that stopped moving
  |   codex's content-filter menu)          (or that has shown it 300 s): Esc, checked gone, then
  |                                         a line tells the role to carry on in the same chat.
  |                                         A THIRD stop in one turn, or two Esc presses that did
  |                                         not close it -> ENGINE ERROR
  +-- codex-rate-limit-model-switch      -> seen twice unchanged, only once all liveness signals
  |   (codex's "Approaching rate limits")   are quiet (never while working): read fresh, answer
  |                                         row 2 ("Keep current model", never row 1 or row 3)
  |                                         pinned to this id, verify gone, log the warning (+ any
  |                                         weekly-limit notice)
  +-- unknown, or the codex update menu  -> ENGINE ERROR, but only once the pane shows no sign of
                                            work: tail unchanged for 45 s, process tree quiet, CLI
                                            status counter still. A pop-up on screen 300 s is
                                            held even while the SCREEN still moves (a clock behind
                                            a modal cannot hide it). A busy process tree waits
                                            longer: the run log names the pop-up once at 300 s,
                                            and it is held when the tree goes quiet or at 30 min
```

A poll on which the CLI shows its busy line keeps what earlier polls saw. The Esc goes through
the send funnel declaring the menu it answers; the funnel reads the screen again and refuses it
unless that very menu is still there (Esc on a codex that went back to work stops its turn).

Run 2026-11-22_0002 (06:54) stopped a codex auditor that was running its tests. Its `ps`
output showed a test helper's `sys.argv[1] ... sys.argv[2] ... sys.argv[3]`, and those indexes
read as a bracket menu (`[1] Good  [2] Fine`). A bracket item's `[` may no longer follow a
letter, digit, `_`, `]`, `)`, `.`, `[` or `,` (`BRACKET_ITEM_RE`); `Rate it:[1] Good` and
`[1] Yes/[2] No` still count. Known limit: `[1]Good[2]Fine` looks exactly like indexing and is
not read as a menu. The fixture
`codex_0.171.0_midturn_argv_indexes.txt` is rebuilt from the run log's excerpt and the helper's
source; the liveness rule above keeps the next misread of this kind from stopping a working run.

**The gate is AND, then OR (owner, 2026-11-28).** The engine sends the message to the seat whose
turn it is and presses Enter; only a recognised pop-up, or the text still in the box, makes it act
differently. The check below first wants POSITIVE ACCEPTANCE (the AND half, its ~3 s of reads).
After those reads ONE sign on the last screen is enough (`popups.delivery_or_verdict`, the OR
half): a busy status row or the echo of the message — NEW against the screen before the send,
unless the sender SAW the message in the box (the train sends the same turn line every turn, so an
older echo is no sign of this send) — or the live box EMPTY after the sender SAW the message in it
before its Enter (its own look: the train reads THE live box, three-valued — an unreadable pane is
no look; with no framed box, the caller's composer region empty or showing opencode's idle hint).
The extra Enter is pressed on a framed box only; opencode's floating composer gets none. An empty box proves nothing about a message that never showed in it: that is
`lost` (the body was swallowed) and still stops. A pop-up and the text still in the box keep their
own answers. The echo is compared without backticks (claude draws a message's `code` spans without
them), and claude's `⏵⏵ … · esc to interrupt` footer counts with a note on its right
(`   1% until auto-compact`). Run 2026-11-28_0002 was held two hours on a turn the coder HAD taken
(fixture `tests/fixtures/popups/claude_2026-11-28_turn_taken_auto_compact_footer.txt`).

**Was it delivered?** After every line an engine types into a pane and submits (a setup line,
a briefing, a turn message, a ruling riding a turn, a nudge), the sender asks ONE shared,
read-only question (`actions.confirm_delivery`, a few reads over ~3 s): did the CLI take it?
`DELIVERED` needs POSITIVE ACCEPTANCE of THIS message from THIS send, against the screen read
right before it, both read as the WHOLE visible grid (a CLI echoes at the top of a 300-row pane
while its composer sits at the bottom; the Crew Deck's composer reads keep their own geometry). A
pop-up is looked for FIRST (the CLI is waiting on it). Then: a BUSY STATUS ROW, recognised by its
GRAMMAR — a spinner or status glyph (braille, `✻ ✽ ✶ ✳ ✢`, codex's `•`; never an assistant bullet
`●` / `⏺`), a few words, then a parenthetical made ONLY of status fields (an elapsed time, a token
counter, `esc to interrupt|cancel`) with a time among them: `✻ Thinking… (12s · esc to interrupt)`,
`• Working (5s • esc to interrupt)`, `⠼ … (25s · ↓ 2.3k tokens · esc to cancel)`; opencode's
`⬝⬝■■  esc interrupt` footer; antigravity's `esc to cancel   auto · …` status line; claude's
`⏵⏵ … · esc to interrupt · …` mode footer. Prose that mentions Esc — "Press Esc to interrupt the
test", "● To stop the recording safely (press Esc to interrupt)" — is never one. It counts only in
the CLI's own STATUS AREA, right above or under the live box, and only when it was not there before; or one more USER-ECHO row of EXACTLY this message — a row that starts
with the CLI's user glyph (`❯` `›` `>`; hermes `●`, opencode's `┃` gutter) whose text, with its
wrapped rows, is the whole message from start to end. A box that merely looks empty proves
nothing (an old empty frame, a pop-up, another text left in the box), nor does a busy line far up
the transcript, an assistant sentence that contains the word, or another prompt that ends the same
way; with no before-screen nothing counts as new. A picker setup step counts only when what its
command opens SHOWED: typed and entered with no picker is NOT DELIVERED (bytes written is not
acceptance). Otherwise it
is `NOT DELIVERED: <why>` — `text still in the box`, `the input box emptied, but nothing shows the
message was taken`, `no input box found`, `screen read failed: <why>`, `pop-up: <what>`. It goes
into the run log (`DELIVERED — the train's turn message to the CO pane`) and the pop-up log.

**Typed once, one Enter — and one more for the train's own text still in the box.** An engine
line is typed ONCE and gets ONE Enter; the delivery check runs before anything else is done about
the line. When the check shows the train's OWN line still in THE live box, the train presses ONE
more Enter through the funnel (the pop-up guard still decides it) and checks once more (owner,
2026-11-28: "message from engine and enter"); still there, it is NOT DELIVERED. Never a third
Enter, never a retype. The old retries are gone — the retype of a
body the landed-check could not see (it wrote the same message up to three times), the train's
second Enter for a long line, its setup-line resend on a missing echo, the Crew Deck driver's extra
Enters, its flush of a leftover and its bootstrap re-delivery, and the 120 s re-delivery of a turn
prompt that was already checked DELIVERED (train and Crew Deck engines alike: that net now only
delivers a prompt that was never sent, a fresh spawn's). A line
the CLI did not take stays in the box, is reported, and is never typed over; a line whose Enter the
GATE refused is finished by the engine itself, once (below: "Finishing the suite's own send"). The
train and the loop engine read the
pane with that one check; the Crew Deck driver proves the box emptied with its own composer reads
(at the pane's own geometry) and reports through the same `actions.report_delivery`. Picker setup
steps (agy / codex / kimi) report their own outcome in the same words. A refused Enter after the
text reached the box is reported as well (`NOT DELIVERED: text still in the box — its Enter was
refused …`) — and that NOT DELIVERED is the hold, not the ENGINE ERROR of the refusal.

**A NOT DELIVERED that is proven stops.** The text still in the box (after its one more Enter),
part of it typed, a pop-up, a message never seen in the box (`lost`), or a send whose Enter did not
go in. A send that WENT with no sign either way (`no input box found`, other text in the box, an
unreadable screen) is logged and the run carries on (`panes._CARRY_ON_STATES`). On the train a
stop HOLDS the run with its own label: `NOT DELIVERED:
the train's turn message is still in the CO box — …` or `NOT DELIVERED: the train's briefing was
NOT DELIVERED to the CO pane: <why> — …` (`source: not_delivered`; the /train card shows "Not
delivered — press Enter in the pane, then rule"). At the departure too: the run departs and holds
(pane alive, worktree kept), never a refused, torn-down departure. The hold's instruction follows
the evidence — the text still in the box (press Enter there, or clear it), a pop-up (answer it by
hand), no input box or an unreadable screen (read the pane), a box that emptied with no sign of
acceptance (check whether the message is there) — then rule. After the ruling nothing is typed
again: a briefing's pane counts as briefed; a SETUP step's pane goes on with the steps after it
and the briefing (the failed step is not retyped — run it by hand if it must run). That SETUP
CHECKPOINT (seat, pane, last step resolved) moves forward with every setup step the CLI TAKES and
with any later stop, is kept until the pane is briefed, survives any other hold on the same pane
(a boot pop-up after the ruling, an ordinary pop-up at the briefing — the steps already taken are
never typed again),
and is stored in `run.json` (`setup_checkpoints`): a `trainctl resume` — a new driver — finds the
pane, does not take it for briefed, and sets it up from the same point. The loop engine does not
advance on a NOT DELIVERED word and never types it again onto the same screen. A word whose body
went in and was not shown taken — its Enter refused (a pop-up came up, the screen could not be
read for the Enter's look), its Enter failed in ptyd, or its Enter went in and the CLI left the
text in its box — is NOT DELIVERED with that reason, in `obs.log` and the pop-up log (the
funnel's `sent` is ptyd's count of the bytes this send COMMITTED, on a refusal and on a failed
write alike — never a guess). The pane is then UNRESOLVED: the loop engine types nothing into it,
on any later tick, whatever the screen shows, until a screen read shows its live input box READY
(the CLI took it, the operator cleared or submitted it) or a person's input reaches the pane — and
a box whose text is no longer the machine's is still never typed into. It types nothing either
into a box holding any machine text still pending (`actions.pending_machine_text` — another
engine's turn line too). The copy in the box is never doubled and no Enter submits two copies.
The Crew Deck carries the same evidence through its chunks: when a long message's first chunk went
in and a later one was refused or failed, the brief is NOT DELIVERED with that reason, `sent` (so
no caller — the research engine's retry included — types it again), and remembered for the next
brief to look at first. So does the TRAIN's own send (`panes._send_line`): a setup line, briefing or
turn whose body was written only in part — an earlier chunk in, a later one refused or failed, or
the very write that failed having committed some of its bytes (ptyd's `written` count) — is NOT
DELIVERED in its own state, `partial` ("part of the line was typed, then the rest was refused / not
written (<why>)"): nothing more is written, no Enter, the step HOLDS, and the remedy says to clear
the box — never to press Enter on the part — and type the whole message by hand if it must go. A
briefing whose write failed with NOTHING of it typed is never taken for briefed either: it holds as
a send failure (`panes.SendFailed`, the pop-up log's `send-failed`), the pane kept unbriefed, and
the ruling sends the briefing then (nothing of it went in — no retype). A picker setup step
(antigravity's `/effort`, the `/model` navigators) whose own command was typed only in part —
ptyd committed `/eff` of `/effort high` and failed — is the same `partial` NOT DELIVERED, never
"the command is in the box" (whose remedy is to press Enter): clear the fragment. Every setup NOT
DELIVERED saves the pane's whole screen, read by the pane's own id (a setup pane is no seat's
yet), beside its `delivery:setup` line and its hold; a hold that carried no screen reads its pane
by id through the transport (`LiveTransport.screen_of`). The supervisor's
ADJUDICATION of a blocker holds the same way — its prompt or its follow-up nudge NOT DELIVERED, a
pop-up on the judge's pane, the judge's own setup — and stays PENDING across the ruling: the run
goes back to the adjudication (waiting for the judge's ruling if its prompt was typed, sending it if
not), never dropping the blocker. What was typed is remembered — the prompt AND the follow-up
"Adjudicate now" nudge — so neither is typed again after the ruling, and the pending adjudication
is kept in `run.json` (`pending_adjudication`): a driver that stops while it is pending (the
operator-wait cap, a ⏹ STOP, an Observatory restart) goes back to it on `trainctl resume`, before
anything else, waiting for the judge's ruling — unless the judge's pane is gone: a NEW judge pane
never saw the old one's prompt, so it is typed to the new pane. A hold meets a NEW ruling: an `OPERATOR RULING` counts for
ONE hold — the judge's own `blocker-hold` after a delivery hold needs a ruling of its own. On the Crew Deck
`brief`'s `ok` IS the delivery (`sent` says its bytes were typed): a NOT DELIVERED is a failed send
to every caller — the member stays unbriefed (an unverifiable bootstrap too), a crew engine's turn
stops, and the research engine never re-sends a prompt that was typed.

`unknown` stops the run as an **ENGINE ERROR (needs a code fix)**. It is not a HOLD:
a HOLD is a role asking you something in the log (`QUESTION: OPERATOR`, or the
supervisor's blocker-hold). An engine error means the train failed to drive a pane.
Either the CLI showed a pop-up the catalogue does not know, or the guard misread
an ordinary screen.

## Finishing the suite's own send, the turn stamp and the quota wait

Card `send-gate-finish-the-train-s-own-send`. Run 2026-11-27_0006 (15:39, lane 2): the train typed
its own turn line into the Codex auditor's pane; the gate's read before the Enter failed ONCE (a
busy Mac, a 300 x 300 pane, a 5 s limit; the same read took 3.3 s on a quiet Mac) and the run held
for a human with nothing wrong in the pane. Run 2026-11-27_0004 (16:42): a Codex pane out of quota
was held as an ENGINE ERROR.

**What is retried.** The send gate's screen read (`actions.gate_screen`) is tried up to 3 times,
each waiting longer for ptyd (5 s, 8 s, 12 s), with a short back-off (0.5 s, 1 s) between. Only
when every try fails does the gate refuse, and the refusal, the run log, the pop-up log and the
HOLD say what failed: `timed out after 12 s (3 tries: 5 s, 8 s, 12 s)`; `unreachable
(ConnectError)` or `non-200 (404)` only when that is what happened. The train, the Crew Deck driver
and the loop engine all write through this one funnel, so all three get the retry.

**What the gate reads.** For the CLIs that draw their box and their menus at the bottom (claude,
codex, qwen, antigravity, hermes, grok, kimi) the gate READS only the screen's last 100 rows that
hold text (blank rows do not count): ptyd answers `GET /sessions/<id>/snapshot?render=screen&
tail_rows=100` with just those rows (`holo_terminal.read_rows`; an older ptyd that ignores
`tail_rows` answers the whole screen and the client cuts it the same way). It DECIDES on the last
80 of them (`popups.gate_detect`, the detector's own `window`): the 20 rows above are for the
redaction, which runs on the whole received screen before the detector looks at its window, so a
credential that wrapped from just above the window into it is redacted in the refusal, the pop-up
log and every excerpt. A draft's context is bound to the same last 80 rows of text by every reader
(`popups.input_context`), so a bounded read and a whole-screen read agree on whether a draft is the
machine's own. opencode, which floats its dialogs mid-grid, and a pane whose CLI is unknown are
read and decided whole. Every pop-up fixture reads the same through the bounded read as on the
whole screen, also under 300 rows of transcript (`tests/test_send_gate_finish_own_send.py`). On a
refusal the EVIDENCE (the hold's screen, the pop-up log's saved screen) is one more read of the
whole screen, and so is everything that LEAVES the guard on a refusal — its excerpt, its option
rows, its draft and its reason are rebuilt from that whole screen (full redaction context: a row a
quoted or wrapped value reached goes out as `[redacted]` whole), or carry no screen text at all when
it cannot be read: a quoted value wrapped over more rows than the margin never leaks its tail (within
the redactor's own 24-row reach for one quoted value, `common.redact._OPEN_QUOTE_ROWS`). ptyd still
renders the whole grid for every read (one cached pyte render); the bounded
read saves the transfer and the parsing of rows the guard does not need, and the retry is what
absorbs a slow render. The delivery check keeps reading the whole grid.

**When the engine presses Enter by itself.** When the gate could not finish the suite's OWN send —
the whole line is in the box and only its Enter was refused because the screen could not be read,
or because the guard did not count the box's text as the machine's own — the engine finishes it
through ONE shared helper (`actions.finish_own_send`), and only when ALL of these hold:

- the screen reads (the same retried read);
- the pop-up guard sees NO pop-up (known, unknown, or a menu drawn like a box);
- THE LIVE INPUT BOX (or opencode's floating composer, found by its border rows) holds EXACTLY
  the text the engine typed into that pane (`popups.box_holds_exactly`): character for character
  after the CLI's own prompt (its glyph and one separator — an ASCII space, or claude's no-break
  space), its rows broken only where the CLI's own wrapping is PROVEN by the rows' lengths — a word wrap
  where the next word would not have fitted, a hard wrap on a full row, a hyphen split where the
  rest of the word would not have fitted. An extra or a missing space, a deleted separator, one
  character more or less: no. The text is what the funnel remembers the engine last typed there
  (`actions.engine_line`); a caller's own memory must agree with it. When that memory is gone (an
  Observatory restart), the box may instead hold ONE message with THIS pane's own turn stamp
  (below): the caller's remembered text if it carries that stamp, else the stamp and the engine's
  own wording after it, and nothing else.

The screen is only half the evidence: a renderer trims the spaces at a row's end, a reply can be
lost, the Observatory can restart. The other half is ptyd's OWN record of the pane's input line
(`input_log`: an exact digest of the pending line, blanks included, the number of lines submitted,
who typed it). The pending line must be EXACTLY the engine's text, every character typed by the
machine; an EMPTY pending line under a box that still shows the text means an Enter for it already
went in (a lost reply, a swallowed submit) — never a second, after any restart. Then, one recovery
at a time per pane (a lock), it looks ONCE more — the final look, the gate's own retried read, as
slow as the pane needs (a 3.3 s uncached screen included) — and the funnel decides the Enter on
that very snapshot (no "look once, then finish" shortcut). The ONE-SHOT is CLAIMED before the
write: in the funnel's memory and, for the train, in `run.json` (the hold record's
`finish.spent`). ptyd writes the Enter only through its `exact` line guard, atomically under its
input lock: the pending line still exactly the one checked (digest), no line submitted since
(`expect.line`), and the SCREEN still the one the Enter was decided on (`expect.screen`). The
final look asks ptyd to keep the pyte screen it rendered (`snapshot?render=screen&guard=1` — the
session's GUARD SCREEN); at the commit ptyd brings it up to date with ONLY the output since (no
re-render), and every row the gate decided on must read exactly as it did — except the CLI's own
busy STATUS rows (`popups.activity_row`), sent as ROW NUMBERS only (`expect.screen.volatile` —
ptyd never runs anything a caller sends; every field of the spec is checked on its raw type before
anything is converted, and anything but integers, row numbers on that screen and SHA-256 digests
is a `malformed_spec` refusal with zero bytes). ptyd judges each listed row with its OWN fixed
grammar (`ptyd.session.busy_skeleton`): the WHOLE row must parse as `<spinner> <head> (<field> ·
<field> …)`, every field one of the CLI's own — an elapsed time, a token counter, `esc to
interrupt`/`esc to cancel`, `ctrl+c: cancel` — and only the genuine moving parts are abstracted:
the spinner frame, an elapsed time, a counter's number and arrow, and the head when it is
claude's rotating verb (one capitalised word ending in an ellipsis; codex's `Working` stays
literal). The head's text — any digit in it included — the separators and the field order are
literal. It was a busy row at the look and is still THAT busy row: a `Working (…)` timer that
ticks during every 3.3 s render passes; a choice drawn over any other part of the row, or a
label's number changed (`Working [12]` → `Working [1]`), does not. OpenCode's busy FOOTER
(`⬝⬝⬝⬝⬝■■■  esc interrupt … tab agents  ctrl+p commands • OpenCode 1.18.18`, as captured) is
the other shape ptyd knows: its ONLY moving part is the spinner bar — the same number of square
glyphs, in any order — and `esc interrupt` and everything after it are literal, so a redrawing
spinner does not stop the recovery while a modal or any other text in its place does. A listed
row that does not parse as a busy row may not change at all — nothing may have appeared below its last row of text, and the geometry
must be the same (a resize refuses). A pop-up drawn after that look, a changed draft, a scrolled transcript:
refused, nothing written; the recovery looks again (up to 3 times). Every exact-guard refusal
carries ptyd's own short reason (`why`: a row NUMBER, never screen text), which the input route and
`ptyd_client.input` pass on, so the hold says which row changed. The Enter itself is ONE
immediate write on ptyd's loop with no await after the check: a PTY that would block, or another
write in flight, is a verified zero-byte refusal — never a wait during which the screen could
change. Only an
outcome PROVEN to have written nothing (a refusal, zero bytes) gives the claim back; a lost reply
keeps it (never pressed again; the run stays held). A ptyd older than this code (no `exact` guard
advertised in `line_guards`) gets no Enter at all until it restarts. A supplied input hold that
expired is never written through (`_send_bytes`). The shared delivery check (`confirm_delivery`) is
judged against the final look. Where it happens:

- **the train** — a held run (`NOT DELIVERED` for a refused Enter, or a setup step / briefing with
  its own text left in the box) looks at the pane every 20 s (`FINISH_EVERY_S`). DELIVERED: one
  run-log line, `pressed Enter for the train's own message on the AU pane: the box held only the
  train's text, no pop-up`, and the run goes on as a ruling "continue" would — a turn is not typed
  again (the role is already on it), a briefing counts as briefed, a setup goes on after its step.
  The turn's results count from THAT Enter's submission (the instant it went to ptyd) — never from
  the hold, while the message sat unsent in the box; the same for a resumed run's leftover line.
  A screen that could not be read before ANYTHING was typed — a turn, a briefing, a setup line —
  holds the same way, its timeout said in the hold line and its remedy: once the pane reads with no
  pop-up and an empty box, the step goes on and its line is sent then. A picker setup step (`/model`
  on codex, kimi, antigravity) is never finished this way: its Enter opens a menu. What the hold may
  finish, and whether its one Enter was already pressed, is kept in run.json (the hold record's
  `finish`): a `trainctl resume` looks at that pane first — an intact message gets its one Enter,
  an edited one nothing, one already pressed never again; a pressed Enter that was not taken pins
  the hold for the operator;
- **the Crew Deck driver** (`crew/drive.py`) — inside `brief`, up to 3 looks 20 s apart before it
  reports NOT DELIVERED (a crew engine stops its turn on one), and one more look at the next brief;
  after a restart, a box holding exactly the stamped turn message it is sending again is finished
  instead of refused;
- **the loop engine** (`loop_engine/sender.py`) — on a later tick, at most every 20 s; a DELIVERED
  word resolves the pane and the tick's own word is not typed on top of it. Its word is the
  operator's bare continue word, not a stamped turn message, so after a restart nothing recognises
  it: the pane stays with the operator (the guard never types on top of it).

On Codex while it is still "Working", Enter delivers the message into the running turn: codex
echoes it above its box (`› …`), which the delivery check counts as DELIVERED. `tab to queue
message` is codex's other choice (send after the turn); Tab is never pressed here.

The draft-ownership diagnostic (why the guard no longer counts the box's text as the machine's —
`own_text`, the hold, the pop-up log) names a changed context in COUNTS and row positions only
(`2 new line(s) above the box (rows -3, -1 from it); 0 gone above; 0 new below`), never the rows'
text: a row of a quoted value above the box never reaches it.

**What it never does.** It never presses Enter on a box holding anything but the engine's own
text, never presses any other key (Esc, Tab, arrows) for this, never types the line again, and
never presses Enter twice for one message: a submit that did not take stays held with its reason
(`pressed Enter once … but the CLI did not show it took it … — it is never pressed again`). A
pop-up on the pane, known or unknown, keeps today's behaviour: nothing typed, held. An operator's
ruling works at any time, and the operator-wait cap still ends a run nobody answers — ALSO while
the train is finishing its own send. A ruling filed during the final look wins: the one-shot's
claim checks for it first, and no Enter is pressed (the run resumes from the ruling as ever). One
filed after the Enter went in — during the commit or the delivery check — is reconciled before the
hold ends: the hold records it (`ruling_index`, `entered_before_ruling`), the run log says
`OPERATOR RULING received while the train's own Enter for its message on the AU pane was already
going in …`, the turn message is NOT typed again, and the ruling goes to the role verbatim as its
OWN stamped message (`briefings.ruling_prompt`) once its pane has settled; only what the role
files after it counts. That boundary is BOUND TO THE RULING'S SUBMISSION: it is taken at the
instant the ruling's OWN Enter goes to ptyd (`panes.on_line_submit`, which arms the funnel's
`actions.on_submit` around that line's Enter only — fired after the pop-up gate and any
input-hold wait; the Enter that answers a catalogued pop-up the same send met first, like codex's
rate-limit menu, never takes it), so a result the role files for the old message while the train
waits for its pane, or while the ruling is still only a draft in the box, never counts as acting
on it — and a fast answer right after the submit does. The empty-box path checks for a ruling the same way before it sends the
line, and a resume carrying a ruling whose leftover line gets its Enter sends the ruling the same
way (it was dropped with the finished turn before).

**The turn stamp** (`common/turn_stamp.py`). Every message the suite types into a pane for a turn
starts with

    Your turn on <system> <id> (<ROLE>).

`<system>` is `coding session` (the Crew Train; `<id>` the run id), `crew` (the Crew Deck; the crew
id) or `Space Hub run` (reserved for Space Hub); `<ROLE>` is the role's log token (`coder`,
`auditor`, …); the id and the role carry no spaces or parentheses. What follows is each engine's
own wording. The recogniser accepts a box holding one stamped message for THIS pane's own system,
id and role, followed by one of the engine's own wordings, and nothing before or after it; another
run's id, another role, extra text, or a stamp quoted in the output above the box never counts.
Space Hub lives in its own repository and imports nothing from the Observatory: it adopts the
format by writing the same words. Stamped: the train's turn messages and the Crew Deck's (AI
members). Not stamped: the train's briefing pointer (`You have joined coding session …`, a join
with its own fixed shape), ⏹ STOP and the coder switch (halts, not turns), and the Crew Deck's line
for a SHELL member (`<cmd> status` — a stamp in front would be run as a command).

**The quota wait.** A seat's pane that shows a USED-UP quota is a `WAITING FOR QUOTA` hold, never
an ENGINE ERROR: `WAITING FOR QUOTA: codex on the AU pane, usage limit, resets at 19:35`. The train
reads it with the loop engine's own code, imported (`conveyor_engine/quota.py`): its limit rules
(`loop_engine/rules/CLI_LIMIT_PATTERNS.md`, the operator's switches included), its matcher (a banner
the terminal wrapped at the margin reads as one line) and its reset reading (a local clock, rolled
past midnight; a relative "resets in"; the rule's 3-minute buffer). A status of what is LEFT
never counts (`⚠ weekly limit: 18% left · /status`, codex's `/status` bars), and is set aside
before matching — each drawn row first, so a full-width status row on a narrow pane is never glued
onto the banner under it — so one drawn above the real banner cannot hide it. A row with explicit
evidence that the quota is gone (hit, reached, exceeded, try again at …, `100% used`) is never set
aside, even when it also states an amount; an upsell beside an amount (`18% left · Upgrade to Pro
for more usage`) is not such evidence. Every other banner a
waiting rule of the loop engine recognises does — codex,
Claude, OpenCode's subscription quota, Antigravity's Starter Quota, Gemini's RESOURCE_EXHAUSTED, an
HTTP 429/402 usage limit, Grok, Kimi, Hermes. It is checked only when a send to the pane is refused
or not delivered. A role whose CLI runs out of quota MID-TURN is not the train's business (operator
rule 2026-12-19): the train holds nothing there — the turn keeps waiting for the role's entry, the
loop engine (which watches train panes) sends the keep-going word at the reset, and the role's
verdict or handoff ends the turn as ever, bounded only by the turn timeout. On a send-time wait the
lane stays held
(panes alive, no turn timeout); at the reset plus the buffer the run goes on by itself, with the
usual pop-up checks first: one Enter on its own (stamped) message if that is what the box holds, or
the turn message typed again if the box is empty — and one run-log line. No reset time on screen:
it waits the rule's back-off (3 h, 6 h, 12 h; else the loop engine's 1 h) and says so. A banner it
already waited out, still on screen, never starts a second wait. Claude's session-limit menu stays
a pop-up answered `Stop and wait for limit to reset` by the catalogue — mid-turn too (the turn
then just waits), and at the reset of a send-time wait if it shows again — never by a recovery
Enter. A quota wait whose one Enter was already pressed is pinned for the operator. A used-up quota
whose rule STOPS for a person (Kimi's weekly 7-day window, a credit balance too low, a model change
with no reset time), met by a send, is a quota hold too — `WAITING FOR QUOTA: kimi on the CO pane, usage limit, no
reset the train can wait for — it needs you` — that only a ruling ends: never an ENGINE ERROR or a
turn timeout (mid-turn the train holds nothing: the loop engine stops for a person there too, and
the turn ends in its turn timeout if nobody acts); the /train card says so (`hold.quota.auto` false), never "goes on by itself". The guard's notice rule excuses the hard-limit line too (`hit … limit`,
`limit reached`, `try again at <time>`, purchase / upgrade wording, and the rows it wraps onto), so
the banner appearing above the box no longer makes the train's own text "a draft the suite did not
type"; a limit line that ASKS anything is never excused.

## 1. Drive the run to its end by hand

The run waits with its panes alive and no turn timeout.

1. Open the pane the message names (the /train card, or the Live page).
2. Look at what it shows:
   - **A real pop-up** (a menu, a question): pick the safe option by hand.
   - **Only the train's own typed text** in the input box (a briefing or a "Your
     turn on coding session ..." line): the guard misread the screen. Press Enter in
     the pane, or clear the box.
3. Rule: `trainctl rule <card> "continue"`, or use the ruling box on the card. The
   run resumes at the role the message names. That role gets your ruling as its
   next turn.
4. If the observatory restarted meanwhile, the run ended blocked but stays
   resumable: rule, then `trainctl resume <card>`. It continues on its own worktree,
   branch and panes.

## 2. Fix the code so it never happens again

Keep the screen. The message quotes it, the pane's text is on the Live page, and the WHOLE
screen is saved by the pop-up log (below) — the path is in the run's `popups.jsonl`.

### The pop-up log

Every time the guard sees a pop-up or refuses a write, one JSON line is written
(`common/popup_log.py`):

- **where**: a local daily file for everything that drives a pane (the train, the Crew Deck
  driver, the loop engine, the boot gate, the departure pre-flight):
  `pane_logs/popups/popups-<date>.jsonl` (gitignored; kept 30 days, pruned by the log itself);
  for a train run ALSO `train_runs/<run id>/popups.jsonl`, with one short line in the run log
  (`pop-up: <what> on the <ROLE> pane -> <decision>`). For a crew, the line goes to the crew's
  log.
- **fields**: `time` (local) and `utc`; `system` (`train` / `crew` / `loop` / `preflight` /
  `boot`); `run` (run or crew id); `role` (the seat); `pane`; `cli` and `cli_version` when
  known; `what` — a catalogue entry id, `unknown`, `own-text-not-recognised` (the box holds the
  machine's own text, which the guard no longer counts as its own), `read-failed: timed out after
  12 s (3 tries: 5 s, 8 s, 12 s)` / `unreachable (...)` / `non-200 (404)`, a delivery check
  `delivery:<kind>`, an engine finishing its own send `own-send:<kind>` (`answered: Enter`), or
  a quota wait `quota:<rule>`;
  `decision` — `answered: <row or key>`, `waiting`, `refused`, `held`, `gone`, `DELIVERED`,
  `NOT DELIVERED: <why>`; `reason`; for every refusal, unknown screen or hold, `screen`: the path
  of the WHOLE screen (never cut, never capped), saved as a text file beside the log
  (`screens/<date>/`, named by its content, so a screen seen again is stored once). A hold's
  line names the pane it is about and saves the capture that stopped it.
- **who writes it**: every guard reader logs what it saw — the boot gate, the send gate, the
  answerer, the turn loop's polls, the Crew Deck driver, the pre-flight: a pop-up (`waiting`), a
  read that failed (`read-failed: <why>`), and a clear read, which closes the last sighting. An
  `answered: <row or key>` line is written by the send funnel when the key LANDS — never for a
  key it refused.
- **no flooding**: the same pop-up on the same pane, unchanged, is logged once; when it goes
  away (or another replaces it) one more line (`decision: gone`) gives the number of reads that
  saw it. Only a clock, an elapsed time or a spinner frame does not count as a change; any other
  number (a percentage left, a count, a row) does.
- **private**: files are owner-only (`0600` in a `0700` folder) and stay on this machine. Before
  anything is written, credential-shaped values on the screen and in the reason are replaced by
  `[redacted]` (`common/redact.py`): every environment line (`name=value` at the start of a
  line, any case; `export` / `declare -x` / `set` too, and csh's `setenv NAME value`),
  `name=value` / `name: "value"` with a key/token/secret/password/pin/auth/session/cookie name
  (any length, a quoted value to its closing quote, escaped quotes included), the continuation of a value the terminal wrapped — a bare value's tail of ANY length, and every row of a
  QUOTED value (an environment line's, or a secret-named one's) that opened and did not close on
  its row, spaces and all, up to its closing quote (kept) — and both of these
  INSIDE a row's frame — a box's side rules (`│ DB_HOST=… │`), a table's pipes, a CLI's gutter or
  prompt glyph (`⎿`, `>`, `❯`), the frame kept as it is — `Bearer` / `Basic` credentials (letters only
  or not), `sk-…` /
  `ghp_…` / `xox…` / `AKIA…` / `AIza…` / JWT shapes, private-key blocks, passwords in URLs, secret
  query parameters — in the screen file and in EVERY field of the line. The send funnel's own
  `obs.log` lines never carry the typed text or the message, only its kind and length (and every
  copy of a reason they carry is redacted), and the hold's question is redacted before it is
  stored. Every screen EXCERPT is redacted where it is made (`popups.excerpt`), as a BLOCK with
  its rows still rows — a value the terminal wrapped onto the next row is recognised only with
  the row above it — and only then folded onto one line, so each sink that quotes one — a
  refusal, a hold, the run log, the card, the departure-error panel — gets the redacted text. The
  departure pre-flight's refusal line (`preflight._screen_note`, which goes to the engine log and
  the departure-error panel) is redacted the same way. The detector itself (`popups.detect`)
  redacts the WHOLE RECEIVED SCREEN — before its own row limit (`MAX_SCREEN_LINES`) and before
  any excerpt slice — and takes each window row from that copy at the row it came from, so a cut
  that falls between a value and its wrapped tail (the window's edge, an excerpt's edge) carries
  neither (detection still reads the raw rows; `redact` keeps a text's row count — a key block's
  rows are each redacted — so the two line up). A view as data (`View.as_dict`, in every engine result) has its option rows
  and its draft redacted too.
- **the loop engine's `incidents.jsonl`** never holds a raw screen: the sender's result carries
  the verdict line and the pop-up's redacted excerpt only (the capture is saved, redacted, by the
  pop-up log), and every row is sanitized before it is written — each string redacted, any
  multi-row `screen`, `screen_text` or `draft` dropped.
- **read it**: `train_runs/<run id>/bin/supervisor popups [N]` (any role's bin works; read-only)
  lists the run's pop-ups, one per line, with the saved screen's path.

**A saved screen becomes a fixture** with no reconstruction: copy the file named in the line to
`tests/fixtures/popups/<cli>_<version>_<what>.txt`, scrub it (account email to
`user@example.com`, home paths to `/home/user`), and test it as below.

**A new pop-up** (a CLI update added a menu). This is data, not code:

1. Save the screen as a fixture under `tests/fixtures/popups/`, named
   `<cli>_<version>_<what>.txt`. Scrub it first: replace the account email with
   `user@example.com` and home paths with `/home/user`.
2. Add one `Popup(...)` entry to `CATALOGUE` in `common/popups.py`:
   - `match`: phrases that are ALL on screen.
   - `options`: the rows as drawn.
   - `answer`: the safe row, chosen by its text.
   - `kind`: `trust`, `decline-upsell`, `safe-choice` or `dismiss` are answered on their own.
     `dismiss` is for a menu where every row starts something (a new chat, a report): its
     `answer` is `""`, it is answered by Esc only (no arrow, no Enter), and its `options` name
     the rows the CLI always draws; the last of them anchors the block. Because Esc also stops
     a working turn, a dismiss block counts only when it is drawn whole: its question
     (`match[0]`) just above its rows, a cursor on one row, its footer (`bottom`) right under
     them, and no busy line below.
   - `changes_settings`, `first_seen`, `evidence`: what answering writes, the CLI
     version, and the fixture.
3. Add a test in `tests/test_popup_guard.py`: the fixture reads as `known` with
   the right target row (a `dismiss` entry: no target row, and only Esc is let
   through), and an unknown look-alike still reads as `unknown`.

**A misread screen** (no real pop-up; the guard got it wrong). This is a bug in
`popups.detect` or in the draft-ownership check (`owns_draft`). Add the scrubbed
screen as a fixture and a test that fails on the old code, then fix the reader.
Example: `antigravity_1.5.11_turn_typed.txt`, where agy's chat history read as
extra input boxes. Another: `antigravity_2026-11-28_stale_empty_box_own_text.txt` (run
2026-11-27_0007), where an old empty box frame above the reply read as "the box is ready" and
ended the train's own-typing record (`tests/test_popup_guard_live_box.py`). Another: `codex_0.169.0_probe_after_notice.txt`, where codex's
weekly-limit notice, printed above the box between two writes, made the crew's own
typing "not the machine's". CLI notices about usage limits and updates are now
matched by their words (`notice_line`) and never count as context; a line that
asks anything still does.

## Debugging

| Symptom | Where to look |
|---|---|
| ENGINE ERROR at the boot gate | the CLI's first screen; a new trust or update menu (the screen is in `popups.jsonl`, `system: boot`) |
| ENGINE ERROR at the briefing or a turn, box holds the train's text | The guard no longer counted the train's own text as its own. The hold says why in plain words (`the box holds the train's text, but the guard no longer counts it as the train's own: no record (forgotten at 00:06:31: a ready input box was seen at screen row 43 ('>') — by the turn loop's poll (coder))`). In `obs.log`: `own-typing record on <pane> dropped by <reader>: <rule>` says who dropped the record (a ready live box seen at row N, a C-u, a person's input, a submit) and what it held; `draft on <pane> not owned: <why>` tells apart `no record (forgotten at …)`, `the record has no starting box` and `draft context changed on <pane>` (which lines around the box differ). Cause seen so far: a stale empty box frame read as the live box (run 2026-11-27_0007 — fixed: `popups.live_input_box`); then `_ambiguous_input` / `owns_draft` (a misread). The screen is in the run's `popups.jsonl` |
| NOT DELIVERED whose question says "finishes its own send by itself" | the gate could not read the screen (or did not count the train's text as its own) before the Enter: the train looks every 20 s and presses Enter ONCE itself when the box holds only its text and no pop-up shows — `pressed Enter for the train's own message …` in the run log when it did; `own-send:<kind>` in `popups.jsonl` |
| WAITING FOR QUOTA | the seat's CLI is out of quota (`conveyor_engine/quota.py`, the loop engine's rules); the run goes on by itself at the reset — rule to go on sooner |
| NOT DELIVERED: the train's ... is still in the <SEAT> box / was NOT DELIVERED to the <SEAT> pane | the CLI did not take the one Enter (or did not show it took it: no echo, no busy line); press Enter in the pane (or clear the box), then rule. `bin/supervisor popups` shows the saved screen; the `delivery:<kind>` line in `popups.jsonl`. A CLI that never echoes a message and shows no busy line cannot prove delivery: its acceptance shape belongs in `popups.delivery_verdict` |
| The box holds the machine's text and a CLI notice appeared above it | `notice_line` / `input_context` (a notice shape not matched yet) |
| A crew role never got its brief, log says `sentinel_not_cleared` | the readiness probe's C-u was refused: read the pane, then the row above |
| ENGINE ERROR on a `/model` or `/effort` step | the picker's catalogue entry (`bottom`, `layout`, `lead`) |
| A pop-up was answered with the wrong row | the entry's `answer`; rows are matched by text, never by number |
| Run log: `... stopped the reply mid-turn — closed with Esc` | a `dismiss` pop-up (codex content filter); the role was told to carry on (`loop._dismiss_nudge`) |
| Run log: `... Esc did not close it (...)` | the funnel refused the key (the screen changed) or the menu stayed; read the pane |
| ENGINE ERROR: `closed with Esc 2 times this turn and came back` | the filter keeps stopping the same work: read the pane, narrow what the role is asked to do, rule |
| ENGINE ERROR on a codex pane showing 'Approaching rate limits' | entry `codex-rate-limit-model-switch` (row 2 `Keep current model`, never row 1 or row 3) |
| ENGINE ERROR mid-turn on a pane that was still working | first the misread itself (the quoted excerpt, as `BRACKET_ITEM_RE` was for 06:54): fixture + reader fix; then the liveness rule (`loop._POPUP_BUSY_HOLD_S`, `_TAIL/_PROC/_STATUS_LIVENESS_S`) |
| "needs calibration" on /train | not the guard: the calibration slot (`conveyor_engine/panel_error_antigravity.py`) |
