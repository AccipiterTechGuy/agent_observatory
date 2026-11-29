# composer/ — 300-row COMPOSER-GEOMETRY captures

Real `holo_terminal.capture` output from panes spawned at `config.PANE_SPAWN_ROWS` (300),
one per crew runtime, with a body typed into the input box. They exist to answer ONE
question — **where on a 300-row grid is this runtime's live input box** — and they are the
evidence behind `observatory/pane_composer.py` and `tests/test_pane_composer.py`.

They live in their own directory ON PURPOSE. The parent `screens/` directory is the CHAT
PARSER's corpus: `tests/test_opencode_screen.py` globs `screens/opencode_*.txt`
(non-recursive) and pins every capture there against `opencode_parse_golden.json`, a golden
generated from a named pre-fix commit. Dropping a composer capture beside that corpus would
enrol it in a different module's evidence — and force the golden and its measured
over-mask counts to be rewritten for a file that says nothing about chat parsing. One
directory per corpus keeps each set of fixtures answerable for its own claim.

Captured on V1 (`train_runs/2026-08-18_0004`) and reused here unchanged: the same CLI
builds paint the same grid, and re-capturing them would only make the two repositories'
evidence differ for no reason.

The `v2_` files are this repository's OWN measurements, taken live on 2026-08-18 from the
candidate V2 pair (`:8171/:8172`, opencode 1.18.18 at 300x300, before any browser resize):

* `v2_opencode_composer_300rows_idle.txt` — a fresh pane. Composer box at rows 149-153; the
  last `config.PANE_VIEW_LINES` (30) rows hold nothing but the cwd status row.
* `v2_opencode_composer_300rows_typed.txt` — the same shape with a body typed and NOT
  submitted (`/api/pane/<id>/send` with `enter:false`). Box at 148-154; the probe body is on
  screen and absent from the 30-row tail, which is the measured `submitted:false`.
* `v2_opencode_300rows_after_long_reply.txt` — after a ~19k-character reply, where the box has
  scrolled off the visible screen ENTIRELY. The locator must answer "not found" here and let
  the verdict fall back to session evidence, rather than point at rows that are not a box.
