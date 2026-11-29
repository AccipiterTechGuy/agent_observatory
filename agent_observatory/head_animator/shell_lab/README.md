# shell_lab — dissecting `lumencore_avatar.html` into honest source

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

**Goal (crew 2026-07-04_0002):** the live `head_animator/lumencore_avatar.html` (~483 KB) is a
design-platform **export bundle** that reconstructs a demo app at mount; every product behaviour we
ship is a monkey-patch fighting that reconstruction, and the cartoon placeholder **ball** lives
inside the blob. Rebuild it as clean, readable source we own — **no ball, no demo chrome, no
`__bundler` reconstruction** — with the wrapper patches folded in as first-class code.

Nothing in this folder is served yet. The live shell keeps serving untouched until the full
verification gate is green (see the briefing). This README is the dissection record + rebuild plan.

## What the bundle actually is

`lumencore_avatar.html` = **hand-applied wrapper patches** (lines 1–219, the 6 patches below) wrapped
around a **design-platform `__bundler` export**:

| Part | Where | What |
|---|---|---|
| `__bundler` runtime | inline `<script>` L255–390 | at `DOMContentLoaded`: base64-decode + gunzip every manifest asset into `blob:` URLs, substitute each asset UUID into the template HTML string, `DOMParser` it, `document.documentElement.replaceWith()`, then re-create every `<script>` so it executes. **This is the "reconstruction" — it rebuilds the whole document at mount, discarding parse-time nodes** (which is *why* every patch is a re-asserting interval/observer). |
| `__bundler/manifest` | L393 (386 KB) | JSON `{uuid: {mime, compressed, data(base64)}}` — 11 assets: **three.js r128** (603 KB min), the **DC runtime** (60 KB), 9 woff2 fonts. |
| `__bundler/ext_resources` | L397 | `[]` — empty; the template refers to asset UUIDs directly. |
| `__bundler/template` | L401 (74 KB) | JSON-encoded HTML string = the real mounted app. |

The template (extracted → `extracted/template.html`) is a **DC-framework app** (a React-like mini
framework the platform calls "DC"):
- **View:** `<x-dc>` markup (template L8–441) — *all* the demo chrome (Settings pill + status pill =
  `data-dc-tpl="11"`, waveform bars = `62`, round mic + "Tap the mic to start" = `70`), fonts, layout.
- **Logic:** the inline `<script>` `class Component extends DCLogic` (template L443–1367) — the entire
  three.js avatar controller. Extracted → `extracted/avatar_controller.src.js`.
- **Framework:** `dc-runtime` (`31268521….js`) — provides `React.createRef`/`setState`/lifecycle.

### The controller (`extracted/avatar_controller.src.js`)
Plain three.js, coupled to DC only through `this.props`, `this.state`/`setState`, and `React.createRef()`:
- **the ball** — `initThree()` builds `this.headGroup` (a `SphereGeometry` head + eye/brow/mouth meshes);
  the `animate()` `else`-branch animates it while `!modelLoaded`; `restoreSavedModel()` flips it visible
  when there's no saved model. **12 `headGroup` references.**
- **real head** — `ensureGLTF()` (loads GLTFLoader **from CDN** at runtime), `handleFile`/`loadModelBuffer`/
  `placeModel` (fit/centre, morph-target detection `mouthMorphs`/`blinkMorphs`, `computeJaw` procedural
  rig, `buildTongue`/`buildCavity`), `handleSleepFile`/`placeSleepModel` (the dedicated `sleeping.glb`).
- **mouth/lip-sync** — `speechAmp()`, `mouthOpenNorm`, morph influence + two-pose vertex blend +
  procedural jaw rotation, in `animate()`. Gate-critical.
- **phase machine** — `setPhase()`, `animate()`'s per-status head-motion/lighting switch, sleeping-mesh
  visibility swap.
- **demo cycle** — `componentDidMount` schedules `startCycle()` → `listening→thinking→talking→idle`,
  auto-loops while `!manual`. `setStatus()` is the manual override. **Pure demo — to be removed.**
- **persistence** — `openDB`/`saveBlob`/`restoreSavedModel` use IndexedDB `aria-3d` under GLOBAL keys
  (`current`/`sleeping`) — the cross-frame bug patch #2 neutralises. **To be removed (product path
  loads its own head every time).**

Design-prop defaults (from the DC `data-props`): `accentColor #7aa2ff`, `autoLoop true`, `showHalo
false`, `mouthMode auto`, `jawStrength 0.17`, `jawCloseScale 0.35`, `showTongue true`, `tongueColor
#5cd1c8`.

## The 6 wrapper patches

| # | Patch | Lives (live shell) | Folds into v2 as |
|---|---|---|---|
| 1 | Name injection `?name=` | L3 + `patch_avatar.py` | first-class: `AVATAR_NAME` const + greeting (already `constructor.sentence`). |
| 2 | Per-frame IndexedDB isolation | L3–29 | first-class **by absence** — no IndexedDB at all; each frame loads its own `?head`. |
| 3 | Head auto-load `?head=` + `head.json` + ~5-min retry + deferred sleeping | L30–87 | first-class `autoload()` method (fetch `heads/<slug>/{model,sleeping}.glb`, retry, defer sleeping until `modelLoaded`). |
| 4 | Phase bridge + manual-engage + `speakStart` NaN guard | L88–137 | first-class: `postMessage`→`setPhase` (map `long_idle→sleeping`); manual-engage is the DEFAULT (no demo cycle exists); `setPhase('talking')` stamps `speakStart`. |
| 5 | Product chrome suppression (tpl 11/62/70) | L138–166 | first-class **by absence** — the chrome DOM is never built. |
| 6 | Placeholder-ball suppression | L167–218 | first-class **by absence** — no `headGroup` exists; canvas simply shows the page backdrop until `modelLoaded`. |

## Rebuild plan — `lumencore_avatar_v2.html` (de-DC, plain page)

A plain HTML page (no `__bundler`, no DC runtime, no `<x-dc>`):
- `<head>`: `AVATAR_NAME` from `?name=`; minimal transparent-backdrop CSS; `<canvas>` fills the frame.
- **vendor locally** `vendor/three.min.js` (r128, from the extracted asset) + `vendor/GLTFLoader.js`
  (r128) — kills the runtime CDN dependency (strict honesty/robustness win over `ensureGLTF`).
- **`avatar_controller.js`**: the extracted controller **ported off DC** — refs → direct element
  handles, `setState`/`props` → plain fields + an `OPTS` constants object with the defaults above.
  Keep every 3D method **verbatim** (initThree minus the ball, placeModel, computeJaw, buildTongue,
  buildCavity, animate minus the `else` ball-branch, speechAmp, setPhase, sleeping swap) so the
  gate-critical mouth/jaw/blink/sleeping behaviour is preserved by construction.
- **Removed at source:** `headGroup` + eyes/brows/placeholder-mouth + the `animate()` ball branch;
  the entire `<x-dc>` chrome; `startCycle`/`toThinking`/`toSpeaking`/`endCycle` + the `componentDidMount`
  cycle timer; IndexedDB (`openDB`/`saveBlob`/`getBlob`/`restoreSavedModel`).
- **Folded in first-class:** the 6 patches per the table above.

### Decision — the no-`?head` (manual-upload) preview story
**Dropped, explicitly.** The v2 shell is the **product** shell: it is always head-driven
(`?head=<slug>`, default `lumencore`) and parent/phase-driven, with **no** procedural-ball placeholder,
**no** drag-drop/file-picker manual-upload UI, and **no** demo auto-cycle. A raw URL
(`…/shell_lab/lumencore_avatar_v2.html?head=sagenode`) still renders that head in idle for debugging.
The full manual-upload + demo-cycle playground stays available in the **retained original**
`lumencore_avatar.html` (untouched), which remains the debug/testing preview. Rationale: maintaining a
second behaviour mode in the product file is exactly the demo-machinery this task exists to delete.

## Files here
- `tools/extract_bundle.py` — offline reconstruction: manifest→`extracted/assets/`, template→`extracted/template.html`.
- `extracted/` — committed readable outputs: `MANIFEST.md`, `template.html`, `avatar_controller.src.js`
  (isolated controller), `ext_resources.json`.
- **git-ignored (regenerable):** `_source_snapshot.html` (byte copy of the live shell = the dissection
  input) and `extracted/assets/` (decoded binaries: three.js r128, dc-runtime, 9 woff2). Rebuild both
  with `python3 tools/extract_bundle.py ../lumencore_avatar.html extracted` (after `cp`-ing the snapshot).
