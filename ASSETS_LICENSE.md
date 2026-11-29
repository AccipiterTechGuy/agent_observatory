# Asset License

Copyright (C) 2026 AccipiterTechGuy. All rights reserved.

The GNU General Public License version 3 (see [LICENSE](LICENSE)) applies to the
**source code** in this repository. It does **not** apply to the branding and
visual assets listed below, which are not licensed under the GPL and for which no
rights are granted under trademark law (GPLv3 §7(e)).

The robot designs, animations, videos and 3D heads listed here are original works
created by AccipiterTechGuy.

## What is reserved

**Names and identity**

The project name, the AccipiterTechGuy name, logos, and product identity.

**Visual and 3D assets — the files shipped in this repository**

> **The test is simple: if a file came with the repository, it is reserved. If you
> added, imported, generated, or saved it yourself, it is yours.**
>
> The paths below are where the shipped artwork lives. They are *not* claims over
> the folders: these directories are also the working area the app writes into, so
> what matters is whether a given file was distributed here or put there by you.
> `git ls-files` on a clean checkout lists exactly what is reserved.

| Path | What it is |
|---|---|
| `agent_observatory/static/holo/library/robot-01`, `robot-02` | the two mascot robot designs, "Azure" and "Aqua" — stills and `videos/` animations |
| `agent_observatory/static/holo/agents/` | per-runtime avatar art (claude, codex) |
| `agent_observatory/static/holo/` | shared hologram art |
| `agent_observatory/static/section_icons/` (incl. `_source/`) | section iconography |
| `agent_observatory/static/talk_buttons/` (incl. `_source/`) | talk / voice-channel button art |
| `agent_observatory/static/train_art/` (incl. `_source/`) | crew-train artwork |
| `agent_observatory/static/observatory_art/` | dashboard artwork |
| `agent_observatory/gallery_store/data/` | gallery artwork **as distributed in this repository** (stills and video animations, including the archived sets) |
| `agent_observatory/head_animator/heads/lumencore`, `sagenode` | the two free 3D talking heads — the `.glb` models and previews |
| `agent_observatory/head_animator/assets/` | head-animator artwork |
| `agent_observatory/heads/assets/` | desktop Station artwork and backgrounds |
| `assets/icons/` | application icons (16–512 px) |
| `.github/buy_me_a_coffee.jpeg` | support banner |

LumenCore and SageNode ship with the Observatory. Additional robots and heads are sold
separately on the project website. See
[Assets supplied separately](#assets-supplied-separately-store-purchases).

**You may** redistribute these assets **verbatim and unmodified, as part of this
project** — in a fork, a mirror, or a package built from it. This is what keeps the
project forkable.

**You may not**, without prior written permission:

- modify, remix, or re-render them, or create derivative works from them;
- use them in any other application, product, game, or service;
- distribute them separately from this project;
- sell or sublicense them;
- use them to present an unofficial version as an official AccipiterTechGuy product,
  or as branding for anything else.

These paths are listed because that is where the shipped artwork lives — the
reservation follows the *assets*, not the directories. Anything you add there
yourself is yours; see [Your own assets stay yours](#your-own-assets-stay-yours).

## What is NOT reserved

This reservation covers only the material listed above. In particular it does
**not** claim:

- **Voices, voice samples, or audio.** Voice-reference clips, voice models and QA
  audio captures are stored locally. Audio in the bundled videos that comes
  from third-party voices or models remains governed by its upstream terms
  (see `THIRD_PARTY_NOTICES.md`).
- **Speech, transcription, or TTS models.** Kokoro, Parakeet, sherpa-onnx and
  similar models are third-party works fetched at install time, never committed
  here, and are governed by their own upstream licences.
- **Any third-party dependency.** Every package this project installs keeps its
  own licence.

## Your own assets stay yours

This reservation applies **only** to the specific assets distributed in this
repository by AccipiterTechGuy. It claims nothing over material *you* make or
supply.

Anything you create, generate, commission, or otherwise own — your own artwork,
robot designs, 3D heads, images, videos, voice samples or audio — remains **your**
work, owned by you and licensed on whatever terms you choose. That holds even when
it lives inside the directories listed above, for example:

- your own head under `agent_observatory/head_animator/heads/<your-head>/`
- your own robots or art under `agent_observatory/static/holo/library/`
- your own items in `agent_observatory/gallery_store/`
- your own clips under `agent_observatory/Custom Voices/`

**This explicitly includes the gallery.** Your own art, brought in through the
gallery pages (`/gallery`, `/gcg-gallery`) and then saved into an avatar slot such
as `agent_observatory/static/holo/agents/<bot>/` — where it sits in the same
folder as the shipped art — stays yours and transfers nothing. The app writing
your file to a given path has no bearing on who owns it.

You are free to add, use, keep, publish, or sell your own assets. Nothing in this
file restricts them, and adding them to this project does not transfer any rights
in them to AccipiterTechGuy.

## Assets supplied separately (store purchases)

Assets supplied by AccipiterTechGuy outside this repository — for example head
packages, robots, artwork, animations or voice-reference audio purchased or
downloaded from the project website — are **not** covered by the section above and
are **not** licensed under the GPL.

If you buy one, you **may**:

- use it **inside this project** — including your own modified or forked versions
  of it — for personal or commercial purposes;
- install it on as many machines as you yourself use;
- keep using it indefinitely.

You **may not**:

- use it in any other application, product, game, or service;
- redistribute, resell, sublicense, share, or publish it, modified or not;
- extract, re-render, or derive new assets from it for use elsewhere;
- present it as your own work.

Ownership stays with AccipiterTechGuy. Buying an asset grants the licence above
and nothing more. Installing it into this project does not place it under the GPL,
and loading it through the gallery or dropping it into `head_animator/heads/` does
not make it your own work.

Where a package ships its own licence file, that file governs it.

Only AccipiterTechGuy can grant rights in these assets. A modified copy of this
file — in a fork, or anywhere else — cannot grant what its author does not own.

Removing or replacing the reserved assets does not affect any of your rights
under the GPLv3 in the source code. Code that merely references an asset path is
source code and remains GPL-3.0-only — including `head.json`, `README.md` and the
Python modules that sit alongside the reserved `.glb` files.
