# Settings section icons

Custom holographic emblems for the `/settings` page section headers (operator-generated, matching the
observatory sci-fi command-center look: cyan/electric-blue neon on deep navy). Used by the settings
polish row.

**Convention:** each section has `<slug>.png` (512×512, square, ready for the header, displays ~36px)
+ the original drop in `_source/<slug>.<ext>`. Square-cropped + resized from the source on arrival.

| Section | slug | file | status |
|---|---|---|---|
| Live Agent CLI | `live_agent_cli` | `live_agent_cli.png` | ✅ in |
| Crew | `crew` | `crew.png` | ✅ in |
| Holy Center — Local LLM | `holy_center` | `holy_center.png` | ✅ in |
| HologramChat — Voice | `holochat_voice` | `holochat_voice.png` | 🟡 placeholder (generated neon-mic emblem, on-palette; drop bespoke art to replace) |
| Wavefront — Local Soldier | `wavefront_soldier` | `wavefront_soldier.png` | ✅ in (Grok holo-legionnaire, 2026-07-04; for the item-12 settings section) |
| Chat History | `chat_history` | `chat_history.png` | 🟡 placeholder (generated neon chat-bubbles emblem, on-palette; drop bespoke art to replace) |
| Screenshots in chat | `screenshots_in_chat` | `screenshots_in_chat.png` | 🟡 placeholder (generated neon screenshot-frame + chat-bubble emblem, on-palette; drop bespoke art to replace; the Live Agent CLI → Screenshots in chat subsection title, ~22 px) |
| Crew Train | `crew_train` | `crew_train.png` | ✅ in (Grok train+AI-brain emblem, 2026-07-04; /train nav + section icon) |

To add the next one: drop the image in chat → it's square-cropped to `<slug>.png` (512×512), source
kept in `_source/`, this table flipped to ✅. The settings polish crew reads `<slug>.png` for each
section header (with an emoji fallback if a slug is still pending).
