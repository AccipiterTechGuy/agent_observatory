# attachment_store — screenshots in chat, as one unit

Pasted or dropped screenshots reach the agent through one self-contained unit. The Live page, the
HologramChat Station, the send route and Settings all **import or call** it; none reaches into its
internals and none keeps its own copy of its logic.

## The diagram, as built

```
                ┌──────────── attachment_store/   THE UNIT (no web, no GTK, no ptyd I/O) ────────────┐
                │ __init__.py   PUBLIC FACADE — the only names any other module imports (below)      │
                │ store.py      files + manifests, limits, per-OS root, sweep (reads retention),     │
                │               summary + clear_sent, save_batch (all-or-nothing upload)              │
                │ adapters.py   per-CLI line shapes from image_adapters.json, OS gate                │
                │ turns.py      image-turn prepare/settle   (moved out of api/pane_actions.py)       │
                │ settings.py   retention_days() from operator_settings (7 | 30 | 90, default 30)    │
                └───────▲──────────────────────▲──────────────────────────▲─────────────────────────┘
                        │ facade only           │ facade only               │ facade only
        ┌───────────────┴────────┐  ┌──────────┴───────────────┐  ┌────────┴──────────────────────┐
        │ api/attachments.py     │  │ api/pane_actions.py      │  │ api/attachments.py            │
        │ upload · thumbnail ·   │  │ /send attachment_ids →   │  │ GET  /api/attachments/summary │
        │ discard · image_support│  │ prepare_turn/settle_turn │  │ POST /api/attachments/        │
        │                        │  │ (no image logic of its   │  │      clear_sent               │
        │                        │  │  own left in this file)  │  │ retention: the existing       │
        └───────▲────────────────┘  └──────────▲───────────────┘  │ operator-settings route       │
                │ HTTP                          │ HTTP             └────────▲──────────────────────┘
                │     api/heads.py ── delegates /api/heads/sessions/*/attachments to api/attachments
   ┌────────────┴────────────────────┐        │                    ┌───────┴───────────────────────┐
   │ static/attach_composer.js       │        │                    │ static/settings.js            │
   │ chips · paste · drop · picker · │        │                    │ "Screenshots in chat" section │
   │ upload · send gate · revoke     │        │                    │ (templates/settings.html)     │
   │ AttachComposer.mount({input,    │        │                    └───────────────────────────────┘
   │   rail, sendBtn, paneId(), …})  │        │
   └────────────▲────────────────────┘   ┌────┴─────────────────────────────────────┐
                │ mount()                │ heads/session.py  (HTTP client only)      │
   ┌────────────┴────────────┐           │ heads/station_attach.py  (GTK rail)       │
   │ static/app.js           │           │ never imports attachment_store — Station  │
   │ Live composer: mounts   │           │ may run as its own process                │
   │ it, keeps no chip code  │           └───────────────────────────────────────────┘
   └─────────────────────────┘
```

Retention is the one setting the unit reads: `settings.retention_days()` →
`operator_settings.yaml` `attachments.sent_retention_days`, read on every sweep (no restart).
The Settings page saves it through the existing operator-settings store
(`POST /api/settings`, strict 7 / 30 / 90).

## The facade

`from attachment_store import <name>` — and nothing else — is how any module outside the unit uses it.

| Name | What it is |
|---|---|
| `save`, `save_batch` | store one image / a request's images (validate all, then store all — all or nothing) |
| `thumbnail`, `discard` | the ≤320 px preview to its owning pane; drop a staged upload from the draft |
| `support`, `os_reason` | may this pane / this OS take an image turn, and why not |
| `prepare_turn`, `settle_turn` | claim the images and build the line for one `/send`; settle it (sent, or back to the draft) |
| `summary`, `clear_sent` | the Settings readout (images, bytes on disk, terminals, sent vs unsent); delete only `sent` images |
| `retention_days`, `limits` | the chosen retention; the numbers a client needs (`max_per_turn`, `max_bytes`, …) |
| `AttachmentError` | a refusal; `.status` is the HTTP status the route answers with |

`turns.prepare_turn(pane_id, ids, caption, sup)` takes the pane's support verdict as an argument and
`settle_turn(turn, result)` takes the send result: the pane row, screen text and ledger data it needs
arrive as arguments, so `turns.py` is tested without a server (`tests/test_attachment_unit.py`).

## One ceiling, no per-agent counts

`store.MAX_PER_TURN = 20` for every agent (a safety ceiling against an accidental folder drop; not
shown in Settings, not adjustable). `store.MAX_STAGED_PER_PANE = 40`. Clients read it from the server
(`limits.max_per_turn` in `/image_support`). `image_adapters.json` carries `max_images` for a CLI
**only** when that CLI failed the 20-image test, with its evidence file.

## Boundary rules (enforced by `tests/test_attachment_unit_boundary.py`)

1. **Outside the unit, only the facade is imported.** Outside `attachment_store/` and the tests, code
   imports only `from attachment_store import <facade name>` (or `import attachment_store` and uses
   a facade attribute) — never `attachment_store.store`, `.adapters`, `.turns`, `.settings`.
2. **The unit imports nothing from `api/`, `heads/`, `static/` or `templates/`.** It may import
   `observatory.platform` and `operator_settings`. It does no HTTP and no ptyd I/O (no `fastapi`,
   `starlette`, `httpx`, `requests`, GTK, no `observatory.ptyd_client`).
3. **`heads/` (the Station) never imports `attachment_store`.** It talks HTTP only, through
   `heads/session.py`, so the Station may run as its own process.
4. **Browser:** every chip, paste, drop, picker, upload and send-gate behaviour lives in
   `static/attach_composer.js` (`window.AttachComposer.mount(opts)`); `app.js` only mounts it for the
   Live composer (`tests/test_live_image_composer.py` fails if attachment logic comes back into it).
   `live.html` loads it with `?v={{ asset_v }}`. Any future composer mounts the same module.
5. **`api/pane_actions.py` keeps only the call.** `prepare_turn` / `settle_turn` own the image-turn
   logic; the route keeps its guard and write behaviour exactly.
6. **This file** is the diagram as built; the `attachment_store/__init__.py` docstring links here.

## Which test enforces what

| Rule | Test |
|---|---|
| 1, 2, 3 | `tests/test_attachment_unit_boundary.py` — AST scan of the whole package, reports `file:line`; it also plants a violation in a temp tree for each rule and requires the scan to fail |
| 4 | `tests/test_live_image_composer.py` — runs the shipped `attach_composer.js` in node; asserts `app.js` carries no attachment logic and `live.html` loads the module |
| 5 | `tests/test_image_turns.py` (the real send route down to ptyd's real ledger) and `tests/test_attachment_unit.py` (the turn, with no server) |
| facade list | `tests/test_attachment_unit_boundary.py::test_the_facade_is_exactly_what_the_unit_exports` |
| Station | `heads/tests/test_station_image_paste.py` (HTTP only; cap comes from the server) |
