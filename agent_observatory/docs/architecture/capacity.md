# Capacity: how the Observatory stays usable with many working panes

Capacity cards 1 and 2 (train runs 2026-11-20_0001 and 2026-11-21_0001). Card 1 removed the
per-request hot spots (no `/proc` scan, stat-cached compact registry, single-flight
`/api/terminals`, post-send writes off the event loop, history-pass activity gate, phase timing).
Card 2 finished the job for the 50-pane target. This page covers card 2's parts and the timing
lines the operator's capacity test reads.

## Request and work lanes

```
 browser tabs (awaited polls: next request only after the last one answered)
        |
        v
 +-------------------- uvicorn, one event loop (:8131) ---------------------+
 |  event_loop_lag monitor (0.5 s sleep, how late it wakes)                 |
 |                                                                          |
 |  hot per-pane GETs ---> Admission (8 in flight per route)                |
 |     session_log, pane, changes,      | over the bound:                   |
 |     tool_calls, code_history,        |   last-good body (X-Observatory-  |
 |     closed_* ...                     |   Stale: 1) or 503 Retry-After: 1 |
 |     latest_reply, prompt ----------- |   503 only (they feed actions)    |
 |                                                                          |
 |  /api/terminals ---> single-flight shared build (card 1)                 |
 +-----|--------------------|------------------------|----------------------+
       v                    v                        v
  READS executor       SENDS executor          BACKGROUND executor
  (loop default,       (64 threads: send,      (4 threads: poller passes,
   min(32,cpu+4))       close, bulk close,      archive sweep, reply
                        stop, spawn, crew       catch-up)
                        engine sends)
  every task's queue wait -> queue_wait_reads / _sends / _background
```

A sleeping send (settle/verify waits of 1-5 s) holds a SENDS thread, never a READS thread, so 50
sends at once cannot starve page reads. Send ORDER is not the pool's job: the routes' own locks and
the ordered outcome chain in `api/pane_actions.py` decide it, exactly as before.

## Provider registry: two files

```
 chat_history/provider_sessions.json           live provider panes only (rewritten per change)
 chat_history/provider_sessions_retired.jsonl  one line per retired row (append-only)

 retire: append row (fsync) ---> rewrite active file without it
 read:   lookup(id)      = active row, else retired row
         pane_records()  = retired + active (binders' claimed sessions)
         provider_panes()/GC = active only
```

A crash between the two steps leaves the row in both files, identical; the next write only drops
it from the active file. A torn last line is skipped and the next append starts a new line. A file
from before card 2 (retired rows inline) reads the same and migrates on the next registry write.
Retirements are batched: `mark_retired_many` is one append + one rewrite for K panes (a bulk
close of K panes makes exactly one), and
concurrent `mark_retired` calls are group-committed (the first to get the registry lock writes
every queued retirement). A GC sweep that finds K dead or missing panes retires them in one write
(`after_crash_many`). Readers take the active file FIRST and the retired file second: a retirement
appends before it rewrites, so a row moving between the two reads is always in one of them.

## Close lifecycle

```
 POST /api/pane/{id}/close           POST /api/panes/close {"pane_ids": [...]}
            \                                 /
             actions.close_pane / close_panes  (one gate, one rich list per request)
                         |
   begin_close(panes, owner)  -- from here until end_close the panes belong to THIS close:
                                GC never retires them, the recorder never seals them.
                                A pane another close already owns is refused here
                                ("already being closed"), and one a close already sealed
                                ("no longer exists"), before any intent, drain or kill
                         |
   each pane, on one of CLOSE_PARALLEL (6) kill slots shared by EVERY close in the process:
     recorder close intent -> ledger drain + provider pass
     -> final capture (fresh full-ring strip; only if the recorder is recording it) -> ptyd kill
                                                                               (kill_ack_s)
       (the drain MUST precede the kill: ptyd drops the input ledger with the session)
                         |
   when every kill has answered, for the killed panes together (after_close_many):
     final provider pass per pane -> ONE registry retirement write for all of them
     -> inside recorder_view(): the NEWEST frame read before the kill (the close's own, or one
        a history pass read and offered) -> recorder, unless a frame at least as new was fed
        already (untrusted sync: ingests, seals nothing) -> recorder seal "closed"
        -> id marked sealed                                                    (archive_s)
                         |
   end_close(panes); the request answers (every pane archived)
```

While a pane waits inside its close (its own slow step, or a sibling's kill in a bulk close):

| Who | What stops it touching the pane |
|---|---|
| GC (`reconcile_live_panes` -> `after_crash_many`) | skips a pane in `closing_rows()`, checked under the pane's guard: GC sees it closing or already retired, never in between |
| Recorder (history pass, `runtime/loops._hold_closing_panes`) | sees the pane as still present with an `UNCHANGED` capture; ptyd's dead row and closed-on-request mark for it are held back, so the recorder never seals it |
| Fleet provider tick | ticks only panes ptyd still lists, and re-reads the record under the pane's guard |
| A history pass that captured the pane BEFORE its kill (a stale live row) | the close seals inside `pane_lifecycle.recorder_view()` and marks the id sealed; the history pass filters sealed ids out of its rows and syncs the recorder inside the same lock, so a stale row can never reopen (and so duplicate) a sealed recording. Nothing that stale capture read is lost: while the pane is closing, every history pass offers its frame to the close, and the close feeds the newest frame read before the kill. ptyd ids are never reused; the sealed list keeps the last 4,096 ids, and nothing ever clears a mark |
| A late close request (gated while the pane was alive, claiming after another close sealed it) | `begin_close` refuses a sealed id ("no longer exists"): it never kills, never touches the recorder intent and never clears the sealed mark |

The recording turns CLOSED only after the final provider read and the retirement, so the Closed
Sessions page never shows a pane closed before its archive is complete. A kill that fails releases
its pane at once (its recorder intent is cancelled), and GC owns it again. Only the close that
claimed a pane can release it, so a second, overlapping close of the same pane (a double click, a
single close racing a bulk close) can neither take over nor clear the first close's protection.

Provider-coordinator guards are per pane (`provider_coordinator._pane_lock`), not one process-wide
lock held for the whole archive tick: a close waits only for its own pane's pass. The fleet tick
re-reads each pane's record under that pane's lock, so a pane retired after the tick's snapshot is
never ticked again. Discovery binding stays fleet-wide under `_BIND_LOCK` (it excludes sessions
other panes claim), always taken inside a pane lock.

## Shared background captures

The history pass, the archive sweep and the pane-state pass each open
`holo_terminal.capture_tick(panes, listed_at)` after listing the panes. Inside it, `capture()`
reuses a cached ptyd read only when it was fetched after that list, or under the same activity key
(`last_activity`, cols, rows). Otherwise it reads ptyd fresh. Outside a tick `capture()` is
unchanged (2 s strip memo, screens always fresh). The history pass hands the recorder only
`recorder.frame_tail(capture)`, the last `RECORDER_FRAME_TAIL_LINES` it ingests anyway.

Strip read order:
- Only the readers that FEED the recorder order their strip reads (the full-ring text the recorder
  ingests). These are the background passes inside `holo_terminal.ordered_strip_reads()` (history
  pass, archive sweep) and the close's own pre-kill read (`capture_fresh_seq`).
- An ordered read of a pane takes that pane's read lock, so one is in flight per pane. It is
  numbered from one process-wide counter after ptyd answered, while the lock is still held. Per
  pane the numbers therefore follow the order ptyd SERVED the reads; request start times do not
  give that order, and ptyd's answer carries no output position.
- A cached read keeps its number, and `capture()` reports it per thread (`last_capture_seq`).
  Ordered readers reuse only numbered cached reads.
- Page routes and every other reader are unordered: no lock, no wait, no number.
- If an ordered reader cannot get the pane's lock within 1 s (`_READ_WAIT_S`):
  - the archive sweep, which only parses chat, reads unordered instead (real text, no number);
  - the history pass never reads unordered, because a frame without a number could not be placed
    against a close's own read. When the wait expires it asks whether the pane is being closed
    NOW; a close may have claimed it during the wait. If so, it keeps waiting up to one full ptyd
    read and then reads in order. If not, or if the lock is still taken, it reads nothing this pass
    (`last_capture_busy`) and leaves the pane UNCHANGED for the recorder: no empty frame, nothing
    lost, and the next pass records it.
- Screen reads are never ordered.
- The history pass's activity watch (`_history_watch`, which lets a later pass skip an unchanged
  pane) commits a pane's observation only when the recorder holds that pass's frame: its real
  frame was fed and `holds_frame` was true right after the sync, or the pane was already gated
  unchanged. A failed write, a frame withheld from a closing pane, or a busy pane leaves the older
  observation, so the next pass reads the pane again and the frame is retried. A busy pass's
  UNCHANGED clears the recorder's own failure mark, so the watch must not rely on that mark alone.
- The close's read is never put in the shared cache: stamped after its round trip, it would look
  newer than a list taken during that round trip.

Frame order for a pane being closed (`pane_lifecycle.offer_frame` / `frame_fed` / `last_fed`).
"Newer" means a larger read number. "Fed" means the recorder ingested the frame (`holds_frame`
afterwards), not merely that its pass ran; a write error leaves the frame unfed.
The recorder appends what a frame shows beyond the frame before it, so an older frame fed after a
newer one is appended again as a repaint. While a pane is closing:
- the history pass offers each frame it reads to the close;
- it never feeds a frame older than the last one fed;
- the close feeds the newest frame only if that frame is newer than the last fed;
- a close whose own final frame the recorder could not take says so in `archive_warning`.

ptyd's snapshot API has no tail parameter, so ptyd still sends the whole ring per fresh read;
sharing removes the duplicate reads. By operator ruling (2026-11-21, option A) card 2 leaves
`pty_terminal/` and the recorder's and readers' parsing as they are; a ptyd `tail_lines` option may
become a later card after the 50-pane test.

## Timing lines (`obs.log`, logger `agent_observatory.timing`)

| Name | What | Where |
|---|---|---|
| `terminals_build`, `history_pass`, `archive_sweep` | pass time per phase (card 1) | minute summary + SLOW line >= 1 s |
| `close` | per pane: `gate identity recorder_intent before_close kill recorder_finalize after_close`, plus `kill_ack_s` and `archive_s` | one line per close |
| `close_bulk` | whole bulk close: `requested closed parallel` | one line per bulk close |
| `queue_wait_reads` / `_sends` / `_background` | submit -> a worker starts the task; `depth` = tasks in the lane (queued + running; a cancelled task leaves it) | minute summary; SLOW line >= 1 s, at most every 10 s |
| `event_loop_lag` | how late a 0.5 s sleep woke | same |
| `archive_age` | end of the previous OBSERVED archive sweep (one that got a trusted pane list) -> end of this one: the longest a change waits to be archived. `pane_lag_s` = among panes this sweep re-archived, the longest gap from the pane's latest output to the sweep's end | minute summary; line when >= 30 s |
| `archive_unobserved` | a sweep that could not enumerate ptyd (down, malformed answer) archives nothing: time since the last observed sweep (grows through an outage; the next observed sweep's `archive_age` spans the whole gap) | same |
| `admission_<route>` | a request turned away: `served=last_good|503` | minute summary (count) |

## Debugging

| Symptom | Look at | Likely cause |
|---|---|---|
| Pages slow, `event_loop_lag` high | SLOW lines naming the pass that ran then | blocking work on the loop |
| Pages slow, `queue_wait_reads` high | READS depth | too many concurrent page reads; admission should be turning some away |
| Sends slow to answer, `queue_wait_sends` high | SENDS depth | more than 64 sends in flight; raise `OBSERVATORY_SEND_WORKERS` |
| A pane shows `X-Observatory-Stale: 1` answers | `admission_<route>` counts | route at its bound (`OBSERVATORY_READ_ROUTE_LIMIT`) |
| Closes slow | `close` lines: `kill_ack_s` vs `archive_s` | ptyd reaping vs final provider pass / registry; in a bulk close `archive_s` includes waiting for the slowest sibling kill |
| Archive stale during a ptyd outage | `archive_unobserved` lines | sweeps cannot list panes; nothing is archived until ptyd answers |
| Closed pane missing from Closed Sessions | `provider_sessions_retired.jsonl` | lookups read both files; check the row is there |

## Settings (environment)

`OBSERVATORY_SEND_WORKERS` (64), `OBSERVATORY_BACKGROUND_WORKERS` (4), `OBSERVATORY_READ_WORKERS`
(min(32, cpus+4)), `OBSERVATORY_READ_ROUTE_LIMIT` (8), `OBSERVATORY_CLOSE_PARALLEL` (6, clamped
1-8; one process-wide bound). The suite's ptyd session cap is 96 (`suite_control/config.py`, `PTYD_MAX_SESSIONS`).

## macOS, Windows, Linux

Nothing here is platform-specific: thread pools, asyncio, an append-only file opened `"ab"` with
`os.fsync`, and the existing atomic replace (`common/atomic.py`, which already handles Windows'
replace rules). The retired-file reader reopens the file each time it changes, so no handle is held
open across a replace on Windows.
