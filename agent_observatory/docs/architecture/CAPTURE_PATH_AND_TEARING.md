# The capture path, and where screen damage really comes from

Everything the observatory knows about a pane's OUTPUT arrives through one path. This document maps
that path and records what was found when it was traced end to end and reproduced in-process on
2026-08-03 (train run `2026-08-02_0001`).

**The headline: the damage the per-CLI parsers spend most of their complexity compensating for is
manufactured here, not by the CLIs and not by the PTY.** Torn rows, fused words and dropped spaces
are defects of our own render path. They are fixable, and they are upstream of every parser rule
written to survive them.

---

## 1. The path, hop by hop

| # | hop | what happens | file |
|---|---|---|---|
| 1 | child → PTY master | `pty.fork()`, master non-blocking, bare `os.read(fd, 65536)`. **No framing**: a read returns whatever the kernel has, ending mid-escape-sequence and mid-UTF-8 as often as not. | `pty_terminal/ptyd/platform/posix/pty_backend.py:40,58,72` |
| 2 | reader → ring | `_on_readable` is an `add_reader` **event-loop callback**; it appends to a `bytearray` and broadcasts. | `pty_terminal/ptyd/session.py:187,190,231` |
| 3 | storage | `self._ring = bytearray()`, cap `DEFAULT_RING_BYTES = 2 MiB`. **Raw bytes. There is no grid, no cell model, no cursor state, no persistent emulator anywhere in ptyd.** | `session.py:31,130,251` |
| 4 | snapshot route | Per HTTP request, builds a **throwaway `pyte.Screen`** over `raw[-262144:]` and feeds it. Result memoised as text, keyed by `(mode, cols, rows, ring_seq)`. | `pty_terminal/ptyd/daemon.py:61,133,388` |
| 5 | client | `snapshot()` (text) / `snapshot_bytes()` (raw b64). | `agent_observatory/observatory/ptyd_client.py:130,144` |
| 6 | `holo_terminal.capture` | Picks the mode: `render="strip"` when `scrollback` is passed, else `"screen"`. **The scrollback COUNT is never sent anywhere** — `scrollback=1` and `scrollback=400` are the identical call. `strip` results are memoised for up to 2 s. | `holo_terminal.py:460,471,473` |
| 7 | sweep | claude/codex/opencode/grok/wavefront → `screen`; qwen/hermes/kimi/antigravity → `strip`; `_sync_code_and_tools` → `strip`; `_history_pass` → `strip` for **every** pane. | `runtime/loops.py:162,269,389` |
| 8 | parser | Per-kind screen parsers. `screen_dewrap` (grok, hermes) merges rows; `session_store._delta` stitches frames at LINE granularity. | `observatory/screen_dewrap.py`, `session_store.py:25` |

### The three render modes

| mode | how | tail bound | what it destroys | used by |
|---|---|---|---|---|
| `raw` | the ring verbatim | none (2 MiB) | nothing | WS relay, `scrollback_recon`, `capture_attrs` |
| `screen` | fresh `pyte.Screen` per request | **256 KiB, byte-sliced** | scrollback above the grid, trailing spaces | claude, codex, opencode, grok, wavefront |
| `strip` | `_ANSI_RE.sub(b"", raw)` | **none** — the whole ring, every call | **all cursor motion**, all erases, all SGR | qwen, hermes, kimi, antigravity, `_history_pass` for every pane |

### The four byte cuts

Each slices at an arbitrary byte offset with no awareness of escape or codepoint boundaries.

| cut | where | when it bites |
|---|---|---|
| ring eviction `del self._ring[:n]` | `session.py:234` | only at 2 MiB — the **rarest** |
| `raw[-262144:]` | `daemon.py:142` | **every** `render=screen` call on a pane whose ring exceeds 256 KiB — i.e. always, for a working pane |
| `raw[-262144:]` | `holo_terminal.py:530` | every `capture_attrs` |
| `b[-131072:]` | `api/ws.py:217` | first WS frame on attach |

Measured: a cut through `\x1b[38;5;196m` leaves `';5;196mHELLO world'` as literal text in both modes;
a cut through a UTF-8 codepoint yields one U+FFFD and then resyncs. 51 of 377 cuts injected literal
escape text, 24 injected U+FFFD, and the 256 KiB tail lost 30 of 30 rows of scrollback.

---

## 2. Tearing — five candidate mechanisms, and which are real

The observed damage has two distinct shapes. Real captured rows:

```
inlthedwindawithrthevwatereclosingcbehinddher,tand toafeel,bfor-aofewlminutes,clikeethe   <- the WEAVE
● Compi1es    h, w = scr.getmaxyx()ompiled it — I didn't play it, since curses needs…      <- fused regions
the rock -> therock        3 passed -> 3 pasNed                                            <- lost/replaced cells
```

| candidate | real? | evidence |
|---|---|---|
| (a) mid-repaint sampling | **NO** | Sampling a repaint yields a clean **split**, never a weave. And the corpus tear rows are **byte-identical across 27 consecutive DISTINCT frames** (~54 s) — the rig skips byte-identical repeats, so a transient cannot survive 27 independent re-renders. The reproduced weave is the **settled** value, not a sample artifact. |
| (b) snapshot/reader race | **NO** | Ring writer and snapshot handler are the same event-loop thread, and the route body has no `await` between `ring_seq()`, `snapshot()` and `_render_screen()`. 0 impossible screens over 8 threads. A lock would change nothing. |
| (c) byte cuts | **YES** | See the table above. Damage is head-local (one leaked SGR string or one U+FFFD), not cascading — both the decoder and the emulator resync. |
| (d) stitching two frames | **NO** | Each capture is one HTTP response. `session_store._delta` operates at line granularity and cannot weave characters. |
| **(e) our emulator ignores two ways of clearing** | **YES — this is the weave** | See below. |

### (e) The real cause of the weave

**ptyd's shipped `pyte` silently ignores two of the four ways a TUI clears a region:**

- `'S'` (SU, scroll up) and `'T'` (SD, scroll down) are **absent from `Stream.csi` entirely**;
- the alternate-screen modes `?1049` / `?1047` / `?47` are **stored and never acted on** — there is
  no alt-screen buffer at all.

So a TUI that clears by switching to the alternate screen, or by scrolling, does not clear. The next
cell-diff repaint — which writes only its non-space cells — then overlays onto the surviving row. The
result is a per-cell merge of two renderings, verified column by column against the corpus: every
surviving character is the previous row at exactly the columns where the new line has a space, and
the old row survives verbatim past the new line's end.

Proof by battery — the same repaint after each clear primitive a TUI could use:

```
CLEAN   EL0 ESC[K    EL2 ESC[2K    ED0 ESC[J    ED2 ESC[2J    ECH    DCH    spaces    margin+IND
TORN    ALTSCR ESC[?1049h     ALTSCR ESC[?47h     SU ESC[43S     — all byte-identical to NO-CLEAR
```

The same bytes rendered through a `pyte` subclass that implements SU/SD and the alt-screen modes come
out **clean**; through ptyd they come out **torn**.

### The dropped-space class is a different defect: `render=strip`

`_strip_ansi` deletes every CSI, so **emission order becomes text order and any skipped column simply
vanishes**: `the` + CUF + `rock` → `therock`; re-addressed fragments → `3pased`. This is not a
diagnostic path — it feeds `runtime/loops.py:162,269,389`, `api/pane_live.py`, `loop_engine/watcher.py`
and the rig's own ring files.

`3 passed` → `3 pasNed` is the *other* mechanism: a repaint landing a character over an un-cleared
cell.

---

## 3. What this costs today

The parsers have been built to survive damage this path creates:

- `claude_transcript.py:277-323` **detects torn rows and drops them** — discarding operator-visible
  text, with the comment "There is no way to un-merge such a row".
- `grok_tool_call_history._thinned_verb` recovers verbs from character drops — and grok's *normal*
  `◆ Edit` row reaches the store only through that corruption-recovery path, so healthy output is
  counted as damage in `degraded_verb_recoveries`.
- The per-CLI playbook lists torn rows as a hard class: "card it, do not guess".
- The chain checkpoint must be set back from the frame tail past a tear depth of **29 tokens
  (claude)** and **60 (qwen)**. These figures came from a measuring driver that has
  since been removed: re-measure them rather than quoting this line.
  Measured at 32-token windows over the committed corpus, steady non-identical pairs only:

  | | claude | qwen | grok | kimi | codex | hermes | opencode | antigravity |
  |---|---|---|---|---|---|---|---|---|
  | max tear (tokens) | **29** | **60** | 9 | 1 | 0 | 0 | 0 | no pair |
  | flush anchor holds | 8.7 % | 41.7 % | 76.5 % | 94.7 % | 100 % | 100 % | 100 % | — |
  | set back past the tear | **100 %** | **63.6 %** | 100 % | 100 % | 100 % | 100 % | 100 % | — |

  Three of the four recorded claims reproduce exactly — claude 29, qwen 60, and zero for
  hermes/codex/opencode. **Two corrections the driver forces.** claude's flush score is **8.7 %,
  not 19 %**. And "setting the chain back past the tear took it to 100 %" is true of claude and
  **NOT of qwen**, which reaches only 63.6 % even set back past its own max — consistent with
  rule 4, since qwen repaints the same prose at two positions, so a set-back anchor can still land
  on material that moved. grok (9) and kimi (1) are not tear-free either; the old "0 for
  hermes/codex/opencode" left that unsaid rather than wrong.

---

## 4. Fix directions, all in `pty_terminal/ptyd/daemon.py`

1. **Add `S`/`T` to the CSI table and honour `?1049`/`?1047`/`?47`** in a `pyte.Screen` subclass.
   This is the weave.
2. **Raise or remove `_RENDER_TAIL_BYTES`, and cut on an escape boundary** rather than a byte count.
   The 256 KiB slice bites on every render of a busy pane.
3. **Stop feeding `strip` output to parsers that depend on column position.** Deleting cursor motion
   and concatenating what remains is exactly how spaces disappear and how two screen regions fuse.

Re-measure the per-CLI corpus afterwards: the tear depths, the checkpoint setback and several parser
rules exist to compensate for defects 1 and 3, and should shrink or retire once they are fixed.

---

## 5. Related

- Per-CLI parser process: [`../reference/PER_CLI_STREAM_PLAYBOOK.md`](../reference/PER_CLI_STREAM_PLAYBOOK.md)
- Module-level detail on the parsers and `transcript_merge`: [`backend.md`](backend.md)
