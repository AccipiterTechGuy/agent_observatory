# train_art — Crew Train page art (/train)

Generated (Grok, 2026-07-04) from Claude prompts; filed per static-asset conventions
(derivative + untouched original in `_source/`).

| File | Use | Art |
|---|---|---|
| `train_banner.png` (1280x440, cropped strip — empty sky/floor cut 2026-07-05) | /train page TOP HEADER strip, spans left-to-right | holo bullet train, three AI robots waving/having fun, cyan on void |
| `train_maiden_departure.mp4` (6s, 3.7MB) | plays in the banner spot ONCE EVER — only when the FIRST crew departs (maiden voyage), then never again (persisted flag; static banner resumes) | Grok video, 2026-07-04 |
| `_source/train_banner_source.jpg` | original | — |

The page emblem lives in `../section_icons/crew_train.png` (nav/section icon, 512²).

## lanes/ — the rail yard photos (2026-10-02)

ON RAILS and IN PROGRESS open with ONE photo showing as many trains as the board has lanes
(1–3); the lanes sit under it, each as wide as its train. Lane colours: 1 blue, 2 gold, 3 purple.
All six share one shape (1.27:1), so a photo is the same size whatever the lane count: the 1- and
2-train shots are used whole; the wide 3-train shots lose only their outer edges (all three trains
stay in frame). 320px wide, station photos brightened to a common level, lightly sharpened.
Rebuild them all with `python3 scripts/train_art_lanes.py`.

| File | Column | From `_source/` |
|---|---|---|
| `lanes/station_1.webp` | ON RAILS, 1 lane | `crew_train_station_blue.jpg` — blue train + an empty second track |
| `lanes/station_2.webp` | ON RAILS, 2 lanes | `crew_train_station_blue_gold.jpg` |
| `lanes/station_3.webp` | ON RAILS, 3 lanes | `crew_train_station_blue_gold_purple.jpg` — outer edges trimmed |
| `lanes/travel_1.webp` | IN PROGRESS, 1 lane | `crew_train_blue_travel.jpg` — train centred |
| `lanes/travel_2.webp` | IN PROGRESS, 2 lanes | `crew_train_blue_gold_travel_split.jpg` |
| `lanes/travel_3.webp` | IN PROGRESS, 3 lanes | `crew_train_blue_gold_purple_travel.jpg` — outer edges trimmed |

The other Crew Train photos (cutouts, single-train travel shots) stay in the shared library,
`../observatory_art/`.

## lanes/top_*.webp — the card train (2026-10-02)

Each rail-yard card keeps its header and draws one small top-down train under it. Lane colours
match the photos: 1 blue, 2 gold, 3 purple. Cropped from the three-train plate so the rail under
each nose stays in frame (the empty field and the speed streaks are cut away) by
`scripts/train_art_lanes.py`.

| File | Lane | From `observatory_art/` |
|---|---|---|
| `lanes/top_1.webp` | 1 blue | `crew_train_blue_gold_purple_cutout.webp` (left train, with its rail) |
| `lanes/top_2.webp` | 2 gold | `crew_train_blue_gold_purple_cutout.webp` (middle train, with its rail) |
| `lanes/top_3.webp` | 3 purple | `crew_train_blue_gold_purple_cutout.webp` (right train, with its rail) |
