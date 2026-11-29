# observatory_art — shared observatory art library

Originals that any page may draw from. A page that adopts an image moves the original into its
own asset folder's `_source/` and ships a derivative (crop/resize) beside it — e.g. the /train
rail yard's six lane photos now live in `../train_art/_source/` (see `../train_art/README.md`).

| File | Art |
|---|---|
| `observatory_nro2_all_agents_group.jpg` | all agents, group shot: the empty-screen poster (`EMPTY_ART_POSTER` in app.js) |
| `observatory_nro2_h3_comic_v2_60s_idle.mp4` | 60 s comic clip with stereo sound: plays once when no workers are open (`EMPTY_ART_CLIP`) |
| `crew_train_blue_gold_purple_cutout.webp` | blue, gold, purple trains on short rails, transparent background |

Crew Train art generated with Grok, 2026-10-02. The cutouts were delivered as PNG and are
stored as WebP (quality 92, alpha kept) to keep the repo light.

