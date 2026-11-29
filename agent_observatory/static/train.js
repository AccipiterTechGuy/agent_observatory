/* train.js — the Crew Train board (/train): the entry of its ES modules.
 *
 * A spec conveyor: cards move ✏️ DESIGNING → ⚙ LOADOUT (the crew is fitted per role — agent ·
 * model · reasoning — and sealed) → 🚉 ON RAILS → 🚂 IN PROGRESS (engine-owned; 1–3 lanes) →
 * ✅ SHIPPED or ⛔ BLOCKED. The board persists cards through the /api/train/* routes, which
 * delegate to the train store; the `auto` model/reasoning option omits that setup line so the CLI
 * keeps its own default. The board is a shared surface: trainctl and the conveyor engine move
 * the same cards. See docs/archive/CREW_TRAIN_PLAN.md.
 *
 * The modules, under static/train/ (no build step; each one's header says what it holds):
 *   core     shared state, helpers, API          loadout  the crew + launch sequence, ⚙ yard
 *   card     a card in a column                  board    state polling, columns, drag & drop
 *   lanes    🛤 the rail yard (🚉 🚂)              run      a run's log: held, reworks, ⛔ cause
 *   tabs     the drawer's Card + Log tabs        spec     📄 Markdown, Spec tab, ✏️ editor
 *   drawer   the card drawer itself
 * Importing board.js loads them all; the import graph sets their order (core.js imports nothing,
 * so it runs first). The ✏ role prompts panel and the AUTO-FEED top bar are separate scripts
 * (train_prompts.js, train_topbar.js); they talk to the board only through the "train:state"
 * event and the window.__train* flags.
 */
import { refresh } from "./train/board.js";

refresh();
