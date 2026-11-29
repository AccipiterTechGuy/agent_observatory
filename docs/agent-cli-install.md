# Agent-CLI install recipes — the contract `suitectl agents` implements

`agent_observatory/observatory/config.py` declares nine crew runtimes in `CREW_RUNTIMES`, and
the dashboard offers one-click spawn for each of them. Nothing in this repo used to install
any of them, so a fresh machine got a dashboard full of buttons that fail.

This document is the **contract**: one row per runtime, giving the real install command, where
it came from, what it needs, where the binary lands, and the auth step that follows. The
installer (`suite_control/agents.py`, driven by `suitectl agents` / `suitectl install --agents`)
implements exactly this table and nothing else. **Do not add a runtime to the installer without
first adding a sourced row here.**

Every command below was verified on **2026-08-01** against the vendor's own documentation *and*
by downloading the vendor's own install script and reading it (install directory, prerequisite
commands, sudo behaviour, and prompt behaviour are quoted from the scripts themselves, not
inferred). Where a vendor documents no Linux install path, that is recorded as unsupported
rather than filled in with something plausible.

## Scope

* **In scope:** getting the executable onto this machine, user-locally, without root.
* **Out of scope:** authentication. Every CLI has its own login; the installer prints the auth
  command and stops there. Note the consequence: an *installed but unauthenticated* CLI still
  launches, so a dashboard spawn button opens a pane showing that vendor's sign-in screen rather
  than a working agent — and some of those screens are transient. Measured on 2026-08-01:
  unauthenticated `codex` 0.146.0 shows "Sign in with ChatGPT" for ~15 s, then a permanent
  wordless animated ASCII splash. `agent_observatory/tests/test_mt_concurrent.py` fails on that;
  see the known-failure table in the README. Finish the auth step.
* **Out of scope:** the `local` runtime — see [The `local` runtime](#the-local-runtime-not-a-third-party-cli).

## The table

| Runtime (`CREW_RUNTIMES` key) | Command | Install method | Source | Needs | Binary lands at | On default `PATH`? | Auth step after install |
|---|---|---|---|---|---|---|---|
| `claude` | `claude` | `curl -fsSL https://claude.ai/install.sh \| bash` | [code.claude.com/docs/en/setup](https://code.claude.com/docs/en/setup) | `curl`, `bash` | `~/.local/bin/claude` → `~/.local/share/claude/versions/<v>` | yes | run `claude`, log in via browser |
| `codex` | `codex` | `curl -fsSL https://chatgpt.com/codex/install.sh \| sh` | [github.com/openai/codex](https://github.com/openai/codex/blob/main/README.md), [learn.chatgpt.com/docs/codex/cli](https://learn.chatgpt.com/docs/codex/cli) | `curl`; `sha256sum`/`shasum`/`openssl` | `~/.local/bin/codex` (`$CODEX_INSTALL_DIR`) | yes | run `codex`, choose **Sign in with ChatGPT** |
| `opencode` | `opencode` | `curl -fsSL https://opencode.ai/install \| bash` | [opencode.ai/docs](https://opencode.ai/docs/) | `curl`; `unzip` **or** `tar` | `~/.opencode/bin/opencode` | **no** | run `opencode`, then `/connect` |
| `qwen` | `qwen` | `curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.sh \| bash` | [github.com/QwenLM/qwen-code](https://github.com/QwenLM/qwen-code/blob/main/README.md) | `curl`, `bash`, `tar` | `~/.local/bin/qwen` (`$QWEN_INSTALL_ROOT/bin`) | yes | run `qwen`, then `/auth` |
| `antigravity` | `agy` | `curl -fsSL https://antigravity.google/cli/install.sh \| bash` | [antigravity.google/docs/cli/install](https://antigravity.google/docs/cli/install) | `curl` | `~/.local/bin/agy` | yes | run `agy`, browser OAuth (SSH: paste URL + code) |
| `kimi` | `kimi` | `curl -fsSL https://code.kimi.com/kimi-code/install.sh \| bash` | [moonshotai.github.io/kimi-code](https://moonshotai.github.io/kimi-code/) | `curl`; `sha256sum`/`shasum` | `~/.kimi-code/bin/kimi` (`$KIMI_INSTALL_DIR/bin`) | **no** | run `kimi`, then `/login` |
| `hermes` | `hermes` | `curl -fsSL https://hermes-agent.nousresearch.com/install.sh \| bash -s -- --non-interactive` | [hermes-agent.nousresearch.com/docs/getting-started/installation](https://hermes-agent.nousresearch.com/docs/getting-started/installation) | `git`, `curl`, `xz-utils` | `~/.local/bin/hermes` → `~/.hermes/hermes-agent` | yes | `hermes model` (or `hermes setup --portal`) |
| `grok` | `grok` | `curl -fsSL https://x.ai/cli/install.sh \| bash` | [docs.x.ai/build/overview](https://docs.x.ai/build/overview) | `curl` | `~/.grok/bin/grok` (`$GROK_BIN_DIR`), symlinked into `~/.local/bin` | usually | run `grok`, browser login; headless: `XAI_API_KEY` |
| `local` | `wavefront` | **not installed by this step** — in-repo harness | this repo, `holo_army/` | — | `holo_army/.venv/bin/wavefront` | n/a | none (uses the local model on `:8090`) |

**Needs** lists what must already be on the host for *the recipe as written* to run. Every
recipe is a `curl … | …` pipeline, so `curl` is required even where the vendor's script also
accepts `wget` internally. The installer checks these before running anything and reports the
missing tool by name instead of letting the vendor script fail halfway.

**On default `PATH`?** means: does the binary land in a directory that is already on a typical
Linux login `PATH` (`~/.local/bin` is, per the XDG/systemd user convention that Debian, Ubuntu
and Fedora all follow). The `no` rows install into a vendor-specific directory; each of those
installers appends the directory to your shell rc, so a **new** shell finds them — but the
shell that ran the installer, and any already-running suite service, does not. See
[Detection and `PATH`](#detection-and-path).

`grok` is "usually": its installer drops the binary in `~/.grok/bin` and then, if
`~/.local/bin` is already on `PATH` and writable, symlinks `grok` (and `agent`) there so it
works without restarting the shell. On a host where `~/.local/bin` is not on `PATH`, `grok`
behaves like the `no` rows. Verified live on 2026-08-01: it symlinked.

## Node.js is not a prerequisite — but installing `hermes` gives you one

`node`, `npm`, `npx` and `bun` are **not** prerequisites of any row above: you never have to
install a Node toolchain before running this step. Every runtime here publishes a standalone
installer that ships a native binary. The npm packages under
[npm alternatives](#npm-alternatives) exist and are official, but the suite deliberately does
not use them — requiring Node to install eight CLIs, none of which needs Node at *runtime*, is
a prerequisite the operator should not have to satisfy.

**`hermes` is a documented exception, and it is a side effect worth knowing about.** Its
installer needs Node for its browser tools, so when it finds no `node` on `PATH` satisfying
`^20.19 || >=22.12` it downloads Node 22 LTS into `~/.hermes/node/` and force-links
(`ln -sf`) `node`, `npm` and `npx` into the same directory it links `hermes` into — on a
non-root Linux install, `~/.local/bin`. So:

* after `--agents all` (or `--agents hermes`) on a machine with no Node, `node --version`
  works, and `~/.local/bin/node` is a symlink into `~/.hermes/node/bin/`;
* the links are created with `-f`, so an existing `~/.local/bin/node` symlink is **replaced**.
  A `node` installed via a package manager (`/usr/bin/node`) is untouched — and in that case
  hermes does not install Node at all, because it already found a satisfying one on `PATH`;
* removing hermes leaves those three links dangling. Delete them by hand.

This is hermes's own behaviour, not something this step adds, and it is the one place where
installing an agent CLI changes what *other* tooling on the machine sees. Verified live on
2026-08-01: node v22.23.2 / npm 10.9.8 appeared on `PATH` this way. It is called out here
because it silently satisfies things that previously reported "node is not installed" — see the
known-failure table in the README.

The step *detects* `node`/`npm` and reports them either way, because an operator who prefers the
npm route needs to know whether they have one.

## Non-interactive behaviour (why the installer can run headless)

`.github/workflows/suitectl.yml` runs the installer headless, and a blocking prompt there is a
hard failure. Three of the vendor scripts need care:

* **`codex`** — `prompt_yes_no()` writes to `/dev/tty` and reads from it. It honours
  `CODEX_NON_INTERACTIVE=1` (documented in the script's own `--help`), which the installer sets.
* **`hermes`** — `prompt_yes_no()` reads `/dev/tty` when stdin is not a terminal. It accepts
  `--non-interactive`, which the installer passes.
* **`kimi`** — the URL the older Kimi docs page shows, `https://code.kimi.com/install.sh`, is the
  **deprecated legacy Python `kimi-cli` installer**. It prompts on a TTY with a 30-second
  timeout, and *non-interactively it installs the legacy tool*, which exposes `kimi-cli`, not
  `kimi`. That is why the table uses the Kimi Code URL (`…/kimi-code/install.sh`) — the one the
  legacy script itself names as its successor and that
  [moonshotai.github.io/kimi-code](https://moonshotai.github.io/kimi-code/) documents.

Belt and braces: every install command is run with `stdin` on `/dev/null`, in its **own session**
(`setsid`, so the child has no controlling terminal and `open("/dev/tty")` fails), and under a
wall-clock timeout. A vendor script that tries to prompt therefore takes its non-interactive
default instead of hanging.

## Root, sudo, and privilege

The installer **never** runs `sudo` and never needs root. Notes on what the vendor scripts do:

* `claude` — its installer *refuses* to run under `sudo` from a user shell (it would install into
  `/root`). Everything lands under `$HOME`.
* `hermes` — the only row that touches `sudo` at all, and only for **optional** system packages
  (`ripgrep`, `ffmpeg`). It uses passwordless `sudo` if `sudo -n true` succeeds, otherwise it
  prompts on a TTY; with no controlling terminal it logs "cannot install system packages" and
  continues. Hermes itself does not require or retain root. The installer prints this warning
  before running the hermes recipe, so it is never silent.
* Every other row writes only under `$HOME`.

## Detection and `PATH`

Detection reuses the observatory's single resolution seam,
`agent_observatory/observatory/config.py::resolve_agent_bin` (via
`suite_control/services.py::resolved_cli`) — there is no second resolver. Two things follow:

1. A `<COMMAND>_BIN` / `OBSERVATORY_<RUNTIME>_BIN` env override still wins, so an out-of-tree
   install is found.
2. Because some runtimes install outside `~/.local/bin`, detection searches `PATH` **plus** the
   `bin_dir` this table records for each runtime. A binary found only via the recorded `bin_dir`
   is reported as `installed-off-path` rather than `missing` — honest, and actionable, because
   the dashboard's spawn button resolves through the *service* `PATH` and will not find it.

### The `~/.local/bin` link

An off-`PATH` install is installed and still unusable from the dashboard: the vendor script
appends its directory to your shell **rc**, which does nothing for the shell that ran the
installer and nothing at all for the already-running observatory. So after a successful install
(and on a re-run over an already-installed CLI) the step symlinks the binary into
`~/.local/bin`.

This is the vendors' own remedy, not an invention — `grok`'s installer does exactly this, and
`claude`, `codex`, `qwen`, `antigravity` and `hermes` all land there by design. It is
deliberately limited so it can only ever help:

* **only** when `~/.local/bin` is *already* on the service `PATH`. If it is not, a link there
  would fix nothing, and inventing a new `PATH` entry is not the installer's to do;
* **never** over an existing file or link, whoever created it — an operator's own shim, or a
  second install, is left exactly as it is and reported instead;
* POSIX only; a Windows symlink needs a privilege this step will not ask for;
* opt out with `--no-link`.

The link is recorded as `shim` in `.suite_manifest.json`. `suitectl uninstall` does **not**
remove it (see [What the manifest records](#what-the-manifest-records)) — delete it by hand if
you remove the CLI.

If you decline the link, the other way to make an off-`PATH` CLI reachable by the services is
`suite.local.toml`:

```toml
[suite]
extra_path = ["~/.opencode/bin", "~/.grok/bin", "~/.kimi-code/bin"]
```

## What the manifest records

A successful install writes one entry per runtime under `agent_clis` in
`.suite_manifest.json`: runtime, command, resolved path, version, the exact install command
used, the source URL, the install dir, whether it landed on `PATH`, any `shim` created, the
auth step still outstanding, the timestamp, and the log file. `suitectl doctor` reads it back,
so the report says *how* each CLI got here, not just that it exists.

These entries are deliberately **not** part of the manifest's `owned_paths`. The binaries live
in the operator's home under each vendor's own layout, are shared with everything else on the
machine, and are updated by the vendors' own auto-updaters — `suitectl uninstall` must never
delete them. The record exists so `doctor` can explain the machine, not so uninstall can strip
it.

Per-CLI output is logged to `.suite_install_logs/agent.<runtime>.log`, alongside the tier logs.

## npm alternatives

Official, but not what the installer uses. Recorded so the table is complete.

| Runtime | npm package | Note |
|---|---|---|
| `claude` | `@anthropic-ai/claude-code` | Node.js 22+; installs the same native binary |
| `codex` | `@openai/codex` | on Linux use `npm i -g --include=optional @openai/codex` so the platform binary is fetched |
| `opencode` | `opencode-ai` | also `brew install anomalyco/tap/opencode`, `pacman -S opencode` |
| `qwen` | `@qwen-code/qwen-code@latest` | Node.js 22+; also `brew install qwen-code` |
| `kimi` | `@moonshot-ai/kimi-code` | the standalone installer refuses Alpine/musl and points here |
| `grok` | `@xai-official/grok` | published by the `xai-security` npm account; `docs.x.ai` documents only the curl script |
| `antigravity` | — | native Go binary; Google documents no npm package |
| `hermes` | — | the installer vendors its own Node 22 |

## Platform honesty

Every recipe above is verified for **Linux** (the platform this repo targets first) and applies
unchanged under **WSL2**. macOS uses the same commands per each vendor's docs, but this repo has
not exercised them. Native Windows (not WSL) needs the PowerShell/CMD variants
(`install.ps1` / `install.cmd`) for `claude`, `codex`, `antigravity`, `kimi` and `grok`; the
installer does **not** implement those and refuses on native Windows with that message rather
than running a shell recipe that cannot work there.

Alpine/musl: `kimi`'s installer refuses outright (use the npm package); `claude` needs
`bash curl libgcc libstdc++ ripgrep` from `apk` first. Neither is a supported target here.

## The `local` runtime (not a third-party CLI)

`CREW_RUNTIMES["local"]` points at `holo_army/.venv/bin/wavefront` — the suite's own harness,
built by this repo's own tooling, not a vendor CLI. There is nothing to download and no auth
step. The installer lists it as `in-repo` and never tries to install it.

## Re-verifying this document

The rows are checked against the vendor's *own* script, not only its docs page:

```bash
curl -fsSL https://claude.ai/install.sh                       # DOWNLOAD_DIR, sudo refusal
curl -fsSL https://chatgpt.com/codex/install.sh               # BIN_DIR, CODEX_NON_INTERACTIVE
curl -fsSL https://opencode.ai/install                        # INSTALL_DIR=$HOME/.opencode/bin
curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.sh
curl -fsSL https://antigravity.google/cli/install.sh          # TARGET_DIR=$HOME/.local/bin
curl -fsSL https://code.kimi.com/kimi-code/install.sh         # KIMI_INSTALL_DIR=$HOME/.kimi-code
curl -fsSL https://hermes-agent.nousresearch.com/install.sh   # HERMES_HOME, sudo scope
curl -fsSL https://x.ai/cli/install.sh                        # BIN_DIR=$HOME/.grok/bin
```

Read them — do not pipe them to a shell — then update the affected row **and**
`suite_control/agents.py::AGENT_RECIPES`, which must stay byte-for-byte consistent with this
table. `tests/test_agent_clis.py` asserts that every runtime in `CREW_RUNTIMES` has a row here.
