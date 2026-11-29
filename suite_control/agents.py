"""Detect and install the coding-agent CLIs the dashboard can spawn.

``agent_observatory/observatory/config.py`` declares nine crew runtimes in
``CREW_RUNTIMES`` and the dashboard offers one-click spawn for each.  Nothing in this
repo installed any of them, so a fresh machine got a grid of buttons that fail.  This
module is the install step: it reports what resolves on this host, lets the operator
choose which of the missing ones to install, runs the vendor's own documented
installer, and records the outcome.

``docs/agent-cli-install.md`` is the CONTRACT and :data:`AGENT_RECIPES` is its
implementation — every command, install directory, prerequisite and auth step below
was verified against the vendor's own docs *and* their own install script.  The two
must stay byte-for-byte consistent; ``tests/test_agent_clis.py`` enforces the
runtime coverage half of that.

Four properties this module owes the rest of the suite:

* **ONE resolver.** Detection goes through :func:`suite_control.services.resolved_cli`
  → ``observatory.config.resolve_agent_bin``.  There is no second resolver here, so a
  ``<COMMAND>_BIN`` override and Windows PATHEXT keep working exactly as they do for a
  real spawn.
* **Never hangs.** Every recipe runs with stdin on ``/dev/null``, in its OWN session
  (so the child has no controlling terminal and a vendor script's ``open("/dev/tty")``
  fails instead of blocking), under a wall-clock timeout, and with each vendor's
  documented non-interactive switch set.  Prompting is gated on a real TTY and
  defaults to selecting NOTHING when there isn't one.
* **Never privileged.** No recipe is run through ``sudo``, and the step refuses
  outright when invoked as root *via* sudo — that installs into ``/root`` and leaves
  the operator's own shell without the command.
* **Never fatal.** A CLI that fails, or has no Linux install path at all, is optional:
  it is reported and recorded, and it never fails the tier that ran it.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .config import SuiteConfig
from .manifest import Manifest
from .services import known_bin_dirs, resolved_cli

# The install step is opt-in in every entry point; these are the accepted spellings.
SPEC_ALL = "all"
SPEC_NONE = "none"
SPEC_ASK = "ask"

# A vendor installer that clones a repo and provisions its own toolchain (hermes) needs
# far longer than one that drops a single native binary. Both are bounded.
DEFAULT_TIMEOUT_S = 900.0


@dataclass(frozen=True, slots=True)
class AgentRecipe:
    """One row of ``docs/agent-cli-install.md``, in executable form."""

    runtime: str                       # the CREW_RUNTIMES key
    command: str                       # the executable name (what resolve_agent_bin resolves)
    label: str                         # human name for reports
    method: str = ""                   # the documented shell command, verbatim
    source: str = ""                   # the vendor page the command came from
    bin_dir: str = ""                  # where the binary lands (may be off PATH)
    needs: tuple[tuple[str, ...], ...] = ()   # each inner tuple is an ANY-OF group
    env: tuple[tuple[str, str], ...] = ()     # non-interactive switches, etc.
    auth: str = ""                     # what the operator must still run themselves
    note: str = ""                     # anything the operator must know BEFORE it runs
    timeout: float = DEFAULT_TIMEOUT_S
    platforms: tuple[str, ...] = ("Linux", "Darwin")
    installable: bool = True
    unsupported_reason: str = ""

    @property
    def bin_path(self) -> Path | None:
        return Path(self.bin_dir).expanduser() if self.bin_dir else None


# --------------------------------------------------------------------------- #
# The recipe table — see docs/agent-cli-install.md. Verified 2026-08-01 against  #
# each vendor's docs AND their own install script (install dir, prerequisites,  #
# sudo behaviour and prompt behaviour are quoted from the scripts).             #
# --------------------------------------------------------------------------- #
AGENT_RECIPES: dict[str, AgentRecipe] = {
    "claude": AgentRecipe(
        runtime="claude", command="claude", label="Claude Code (Anthropic)",
        method="curl -fsSL https://claude.ai/install.sh | bash",
        source="https://code.claude.com/docs/en/setup",
        bin_dir="~/.local/bin",
        needs=(("curl",), ("bash",)),
        auth="run `claude` and log in through the browser",
        note="its installer refuses to run under sudo (that would install into /root)",
    ),
    "codex": AgentRecipe(
        runtime="codex", command="codex", label="Codex CLI (OpenAI)",
        method="curl -fsSL https://chatgpt.com/codex/install.sh | sh",
        source="https://github.com/openai/codex/blob/main/README.md",
        bin_dir="~/.local/bin",
        needs=(("curl",), ("sha256sum", "shasum", "openssl")),
        # Documented in the script's own --help: skips its /dev/tty prompts.
        env=(("CODEX_NON_INTERACTIVE", "1"),),
        auth="run `codex` and choose 'Sign in with ChatGPT'",
    ),
    "opencode": AgentRecipe(
        runtime="opencode", command="opencode", label="opencode",
        method="curl -fsSL https://opencode.ai/install | bash",
        source="https://opencode.ai/docs/",
        bin_dir="~/.opencode/bin",
        needs=(("curl",), ("unzip", "tar")),
        auth="run `opencode`, then `/connect`",
        note="installs OUTSIDE ~/.local/bin; the installer appends its dir to your shell rc",
    ),
    "qwen": AgentRecipe(
        runtime="qwen", command="qwen", label="Qwen Code",
        method=("curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com"
                "/installation/install-qwen-standalone.sh | bash"),
        source="https://github.com/QwenLM/qwen-code/blob/main/README.md",
        bin_dir="~/.local/bin",
        needs=(("curl",), ("bash",), ("tar",)),
        auth="run `qwen`, then `/auth`",
    ),
    "antigravity": AgentRecipe(
        runtime="antigravity", command="agy", label="Antigravity CLI (Google)",
        method="curl -fsSL https://antigravity.google/cli/install.sh | bash",
        source="https://antigravity.google/docs/cli/install",
        bin_dir="~/.local/bin",
        needs=(("curl",),),
        auth="run `agy` and complete the browser sign-in (over SSH: paste the URL, then the code)",
    ),
    "kimi": AgentRecipe(
        runtime="kimi", command="kimi", label="Kimi Code CLI (Moonshot)",
        method="curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash",
        source="https://moonshotai.github.io/kimi-code/",
        bin_dir="~/.kimi-code/bin",
        needs=(("curl",), ("sha256sum", "shasum")),
        auth="run `kimi`, then `/login`",
        # The URL the older Kimi docs page shows (code.kimi.com/install.sh) is the
        # DEPRECATED legacy python kimi-cli installer: it prompts on a TTY with a 30s
        # timeout and headless installs the legacy tool, which exposes `kimi-cli`, not
        # `kimi`. This is the successor URL that script itself names.
        note="installs OUTSIDE ~/.local/bin; the installer appends its dir to your shell rc",
    ),
    "hermes": AgentRecipe(
        runtime="hermes", command="hermes", label="Hermes Agent (Nous Research)",
        method=("curl -fsSL https://hermes-agent.nousresearch.com/install.sh"
                " | bash -s -- --non-interactive"),
        source="https://hermes-agent.nousresearch.com/docs/getting-started/installation",
        bin_dir="~/.local/bin",
        needs=(("curl",), ("git",), ("xz",)),
        auth="run `hermes model` (or `hermes setup --portal`)",
        # The Node side effect is called out at the point of action, not only in the doc:
        # this is the one recipe that changes what OTHER tooling on the machine sees.
        note=("clones a repo and provisions its own python/node/uv, so it is slow. If no "
              "node satisfying ^20.19 || >=22.12 is on PATH it installs Node 22 LTS into "
              "~/.hermes/node/ and force-links node/npm/npx into ~/.local/bin — after this, "
              "`node` works machine-wide. It will also use PASSWORDLESS sudo, if your account "
              "has it, for the OPTIONAL packages ripgrep and ffmpeg; hermes itself never "
              "requires or retains root, and this step never invokes sudo itself"),
        timeout=2400.0,
    ),
    "grok": AgentRecipe(
        runtime="grok", command="grok", label="Grok Build CLI (xAI)",
        method="curl -fsSL https://x.ai/cli/install.sh | bash",
        source="https://docs.x.ai/build/overview",
        bin_dir="~/.grok/bin",
        needs=(("curl",),),
        auth="run `grok` and sign in through the browser; headless: export XAI_API_KEY=…",
        note="installs OUTSIDE ~/.local/bin; the installer appends its dir to your shell rc",
    ),
    # Not a vendor CLI: the suite's own harness, built by this repo's own tooling.
    # Listed so the report covers every CREW_RUNTIMES key, never installed from here.
    "local": AgentRecipe(
        runtime="local", command="wavefront", label="wavefront (in-repo local-model harness)",
        source="this repo, holo_army/",
        installable=False,
        unsupported_reason=("in-repo harness — built with holo_army's own venv, "
                            "not a downloadable CLI"),
    ),
}

# `local` resolves to a repo-relative path rather than a name on PATH.
_IN_REPO_BIN = {"local": ("holo_army", ".venv", "bin", "wavefront")}


def crew_runtimes() -> tuple[str, ...]:
    """The runtime keys the dashboard can spawn, straight from the observatory.

    Imported lazily and fail-safe: ``suitectl`` must keep working (and ``doctor`` must
    keep reporting) on a host where the observatory package cannot be imported at all.
    Falling back to the recipe keys keeps the report complete rather than empty.
    """
    try:
        from agent_observatory.observatory.config import CREW_RUNTIMES
        return tuple(CREW_RUNTIMES)
    except Exception:  # noqa: BLE001 - a missing/broken observatory must not break doctor
        return tuple(AGENT_RECIPES)


# --------------------------------------------------------------------------- #
# Detection                                                                     #
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class AgentStatus:
    runtime: str
    command: str
    present: bool = False
    on_path: bool = False
    path: str = ""
    version: str = ""
    recipe: AgentRecipe | None = None
    recorded: dict = field(default_factory=dict)   # what .suite_manifest.json remembers

    @property
    def installable(self) -> bool:
        return bool(self.recipe and self.recipe.installable)

    @property
    def state(self) -> str:
        if self.present:
            return "installed" if self.on_path else "installed-off-path"
        return "missing" if self.installable else "unavailable"

    def as_dict(self) -> dict[str, object]:
        recipe = self.recipe
        return {
            "runtime": self.runtime, "command": self.command, "state": self.state,
            "label": recipe.label if recipe else self.runtime,
            "path": self.path, "on_path": self.on_path, "version": self.version,
            "method": recipe.method if recipe else "",
            "source": recipe.source if recipe else "",
            "bin_dir": recipe.bin_dir if recipe else "",
            "auth": recipe.auth if recipe else "",
            "installable": self.installable,
            "unsupported_reason": recipe.unsupported_reason if recipe else "no recipe",
            "recorded": dict(self.recorded),
        }


def recipe_bin_dirs() -> list[str]:
    """Every directory the contract says a CLI can land in, expanded.

    Three runtimes install outside ``~/.local/bin`` (their installers append the dir to
    the operator's shell rc, which the CURRENT process and the running services do not
    see). Searching these as well is what turns a useless "missing" into an actionable
    "installed, but not on your PATH".

    The recipes are not the whole contract, though: they describe what THIS installer would
    do, and codex/opencode/qwen are npm packages an operator very often installed with
    ``npm i -g`` (typically into an nvm-managed node) long before meeting this suite. Those
    dirs appear in no recipe, so detection used to call an installed CLI "missing" and offer
    to install a SECOND copy — the opposite of actionable. ``known_bin_dirs`` is the
    resolver's own fallback list, so what the doctor searches and what a spawn searches stay
    the same set by construction.
    """
    out: list[str] = []
    for recipe in AGENT_RECIPES.values():
        path = recipe.bin_path
        if path is not None and str(path) not in out:
            out.append(str(path))
    for extra in known_bin_dirs():
        if extra not in out:
            out.append(extra)
    return out


def _declared(config: SuiteConfig, recipe: AgentRecipe) -> str:
    parts = _IN_REPO_BIN.get(recipe.runtime)
    if parts:
        return str(Path(config.root).joinpath(*parts))
    return recipe.command


def _executable(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.access(path, os.X_OK)
    except OSError:
        return False


def probe_version(path: str, *, timeout: float = 15.0) -> str:
    """Best-effort ``<cli> --version``. Never raises, never blocks, never opens a TUI."""
    try:
        completed = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL, check=False, start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    for line in (completed.stdout or completed.stderr or "").splitlines():
        if line.strip():
            return line.strip()[:120]
    return ""


def detect(config: SuiteConfig, *, runtimes: Iterable[str] | None = None,
           probe: bool = False, manifest: Manifest | None = None) -> list[AgentStatus]:
    """Per-runtime: does its command resolve on this machine, and where?

    Resolution goes through the observatory's ONE seam (``resolve_agent_bin`` via
    ``resolved_cli``) so an env override and Windows PATHEXT behave exactly as they do
    for a real spawn. Each runtime is resolved twice — against the service ``PATH``
    alone, then against ``PATH`` plus the contract's install dirs — which is what
    separates "on PATH" from "installed where your PATH cannot see it".
    """
    env_path = config.service_environment().get("PATH", "")
    extended = os.pathsep.join([p for p in [env_path, *recipe_bin_dirs()] if p])
    recorded_all = (manifest or Manifest.load(config.root)).agent_clis()
    selected = list(runtimes) if runtimes is not None else list(known_runtimes())
    report: list[AgentStatus] = []
    for runtime in selected:
        recipe = AGENT_RECIPES.get(runtime)
        command = recipe.command if recipe else runtime
        declared = _declared(config, recipe) if recipe else command
        status = AgentStatus(runtime=runtime, command=command, recipe=recipe,
                             recorded=dict(recorded_all.get(runtime) or {}))
        on_path = resolved_cli(declared, search_path=env_path, runtime=runtime)
        anywhere = resolved_cli(declared, search_path=extended, runtime=runtime)
        if _executable(on_path):
            status.present, status.on_path, status.path = True, True, on_path
        elif _executable(anywhere):
            status.present, status.on_path, status.path = True, False, anywhere
        if status.present and probe:
            status.version = probe_version(status.path)
        if not status.version:
            status.version = str(status.recorded.get("version", "") or "")
        report.append(status)
    return report


def known_runtimes() -> tuple[str, ...]:
    """Every runtime worth reporting: the observatory's set, plus any recipe it lacks."""
    ordered = list(crew_runtimes())
    ordered += [key for key in AGENT_RECIPES if key not in ordered]
    return tuple(ordered)


# --------------------------------------------------------------------------- #
# Selection                                                                     #
# --------------------------------------------------------------------------- #
def parse_spec(spec: Iterable[str] | str | None) -> list[str]:
    """Normalise ``--agents`` into a token list: ``all`` / ``none`` / ``ask`` / names."""
    if spec is None:
        return []
    items = [spec] if isinstance(spec, str) else list(spec)
    tokens: list[str] = []
    for item in items:
        for part in str(item).replace(os.pathsep, ",").split(","):
            part = part.strip().lower()
            if part and part not in tokens:
                tokens.append(part)
    return tokens


def select(statuses: Sequence[AgentStatus], tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    """Which runtimes to attempt, given the operator's tokens.

    Returns ``(chosen, unknown)``. Already-present CLIs are deliberately KEPT in the
    selection: the install path is what reports them as an idempotent skip, so that a
    re-run visibly says "already installed" instead of silently doing nothing.
    """
    by_name = {status.runtime: status for status in statuses}
    aliases = {status.command: status.runtime for status in statuses}
    if not tokens or SPEC_NONE in tokens:
        return [], []
    if SPEC_ALL in tokens:
        return [s.runtime for s in statuses if s.installable], []
    chosen: list[str] = []
    unknown: list[str] = []
    for token in tokens:
        if token == SPEC_ASK:
            continue
        name = token if token in by_name else aliases.get(token, "")
        if not name:
            unknown.append(token)
        elif name not in chosen:
            chosen.append(name)
    return chosen, unknown


def format_report(statuses: Sequence[AgentStatus]) -> list[str]:
    """The detected-vs-missing block, shared by ``agents``, the prompt and ``doctor``."""
    lines: list[str] = []
    for status in statuses:
        recipe = status.recipe
        if status.state == "installed":
            detail = status.path + (f"  ({status.version})" if status.version else "")
        elif status.state == "installed-off-path":
            # Name the dir it is ACTUALLY in, not the one the recipe would have used: an
            # npm/nvm install is nowhere near ``recipe.bin_dir``, and advice pointing at the
            # wrong directory is worse than none — the operator adds it and nothing changes.
            found_dir = os.path.dirname(status.path) or (recipe.bin_dir if recipe else "")
            detail = (f"{status.path}  (NOT on PATH — open a new shell, or add "
                      f"{found_dir} to suite.local.toml extra_path)")
        elif status.state == "missing":
            detail = f"install: {recipe.method if recipe else '?'}"
        else:
            detail = recipe.unsupported_reason if recipe else "no install recipe"
        lines.append(f"  {status.runtime:<12} {status.command:<10} {status.state:<19} {detail}")
    return lines


def prompt_selection(statuses: Sequence[AgentStatus], *, output=print, ask=input) -> list[str]:
    """Interactive per-CLI choice plus a select-all. ONLY called with a real TTY.

    Anything that is not an explicit choice — EOF, an interrupt, an empty answer, an
    unrecognised answer — selects NOTHING. The safe default is to install nothing.
    """
    missing = [s for s in statuses if s.state == "missing"]
    output("agent CLIs on this machine:")
    for line in format_report(statuses):
        output(line)
    if not missing:
        output("nothing to install — every installable agent CLI is already present.")
        return []
    names = ", ".join(s.runtime for s in missing)
    output(f"{len(missing)} installable CLI(s) are missing: {names}")
    output("  [a] all   [e] each (ask one by one)   [n] none   "
           "or a comma-separated list of runtimes")
    try:
        answer = str(ask("install which? [a/e/N] ")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        output("")
        return []
    if answer in {"a", "all"}:
        return [s.runtime for s in missing]
    if answer in {"", "n", "no", "none"}:
        return []
    if answer in {"e", "each"}:
        chosen: list[str] = []
        for status in missing:
            try:
                reply = str(ask(f"  install {status.runtime} ({status.command})? [y/N] ")).strip().lower()
            except (EOFError, KeyboardInterrupt):
                output("")
                break
            if reply in {"y", "yes"}:
                chosen.append(status.runtime)
        return chosen
    chosen, unknown = select(statuses, parse_spec(answer))
    for name in unknown:
        output(f"WARN: unknown runtime {name!r} — ignored")
    return [name for name in chosen if name in {s.runtime for s in missing}]


# --------------------------------------------------------------------------- #
# Install                                                                       #
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class AgentResult:
    runtime: str
    ok: bool
    action: str                 # installed | skipped | failed | refused | unsupported
    detail: str = ""
    version: str = ""
    path: str = ""
    log: str = ""


@dataclass(slots=True)
class AgentInstallResult:
    results: list[AgentResult] = field(default_factory=list)
    explicit: bool = False      # the operator NAMED the runtimes: none of them is best-effort

    @property
    def ok(self) -> bool:
        """Best-effort by default; strict only for an explicitly named selection.

        `--agents all` and the interactive picker are surveys of an optional, external,
        network-dependent surface: one vendor being down must not turn into a non-zero
        exit. `--agents codex` is a request for codex, so its failure is a failure.
        """
        return all(item.ok for item in self.results) if self.explicit else True


def _run_recipe(argv: list[str], *, env: dict[str, str], cwd: str, log: Path,
                timeout: float) -> tuple[int, str]:
    """Execute one vendor installer. The ONE seam tests replace — nothing else here
    reaches the network or the filesystem outside the log."""
    with log.open("ab", buffering=0) as handle:
        handle.write((f"$ {argv[-1]}\n").encode("utf-8", "replace"))
        try:
            completed = subprocess.run(
                argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=handle,
                stderr=subprocess.STDOUT, timeout=timeout, check=False,
                # No controlling terminal: a vendor script probing /dev/tty fails and
                # takes its non-interactive default instead of blocking forever.
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            handle.write(f"\n[timeout after {timeout:.0f}s]\n".encode("utf-8"))
            return 124, f"timed out after {timeout:.0f}s"
        except OSError as exc:
            handle.write(f"\n[could not launch: {exc}]\n".encode("utf-8", "replace"))
            return 127, f"could not launch the installer: {exc}"
    return completed.returncode, ""


class AgentInstaller:
    """The ``suitectl agents`` / ``suitectl install --agents`` step."""

    def __init__(self, config: SuiteConfig, *, output=print,
                 runner: Callable[..., tuple[int, str]] | None = None,
                 manifest: Manifest | None = None):
        self.config = config
        self.output = output
        self.runner = runner or _run_recipe
        self.manifest = manifest if manifest is not None else Manifest.load(config.root)

    # -- reporting ------------------------------------------------------------
    def detect(self, *, probe: bool = False,
               runtimes: Iterable[str] | None = None) -> list[AgentStatus]:
        return detect(self.config, runtimes=runtimes, probe=probe, manifest=self.manifest)

    def report(self, statuses: Sequence[AgentStatus]) -> None:
        self.output("agent CLIs:")
        for line in format_report(statuses):
            self.output(line)

    # -- gates ----------------------------------------------------------------
    def _log_dir(self) -> Path:
        path = self.config.root / ".suite_install_logs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def privilege_refusal(self) -> str:
        """Refuse a root-via-sudo run — every recipe installs under ``$HOME``.

        Under ``sudo`` that is ``/root``, so the operator's own shell would still not
        find the command. Plain root (a container, a root-only box) is a real home dir
        and is allowed. This step never escalates: it has no sudo path at all.
        """
        getuid = getattr(os, "geteuid", None)
        if getuid is None or getuid() != 0:
            return ""
        sudo_user = os.environ.get("SUDO_USER", "")
        if sudo_user and sudo_user != "root":
            return (f"refusing to install agent CLIs as root under sudo: every recipe installs "
                    f"into $HOME, which here is root's home, so {sudo_user} would still not have "
                    f"the command. Re-run without sudo.")
        return ""

    def platform_refusal(self, recipe: AgentRecipe) -> str:
        system = platform.system()
        if system in recipe.platforms:
            return ""
        if system == "Windows":
            return (f"{recipe.runtime} has no shell recipe on native Windows — use the vendor's "
                    f"PowerShell installer (see {recipe.source}) or run the suite under WSL2")
        return f"{recipe.runtime} has no verified install recipe for {system}"

    def link_onto_path(self, recipe: AgentRecipe, status: AgentStatus) -> str:
        """Symlink an off-PATH install into ``~/.local/bin`` so the CLI is reachable.

        Three of the vendors install into their own directory and append it to the
        operator's shell *rc* — which does nothing for the shell that ran the installer
        and nothing at all for the already-running observatory, whose spawn buttons
        resolve through the SERVICE PATH. The result is a CLI that is installed and
        still unusable from the dashboard.

        This is the vendors' own remedy, not an invention: grok's installer does exactly
        this (``ln -sf $BIN_DIR/grok ~/.local/bin/grok`` when ``~/.local/bin`` is on PATH
        and writable), and claude, codex and hermes all land there by design.  Deliberate
        limits, so it can only ever help:

        * only when ``~/.local/bin`` is ALREADY on the service PATH — if it is not, a link
          there would fix nothing, and inventing a new PATH entry is not ours to do;
        * never over an existing file or link, whoever made it. An operator's own shim,
          or a second install, is left exactly as it is and reported instead;
        * POSIX only — a Windows symlink needs a privilege this step will not ask for.

        Returns the link path, or ``""`` when nothing was (or should be) created.
        """
        if os.name == "nt" or not status.path:
            return ""
        local_bin = Path("~/.local/bin").expanduser()
        search = self.config.service_environment().get("PATH", "")
        entries = {Path(p).expanduser() for p in search.split(os.pathsep) if p}
        if local_bin not in entries or not local_bin.is_dir():
            return ""
        if not os.access(local_bin, os.W_OK):
            return ""
        link = local_bin / recipe.command
        if link.exists() or link.is_symlink():
            self.output(f"  {recipe.runtime}: {link} already exists — left untouched; "
                        f"add {recipe.bin_dir} to your PATH if that is the wrong one")
            return ""
        try:
            link.symlink_to(status.path)
        except OSError as exc:
            self.output(f"  WARN: could not link {link} -> {status.path}: {exc}")
            return ""
        return str(link)

    def missing_prerequisites(self, recipe: AgentRecipe) -> list[str]:
        search_path = self.config.service_environment().get("PATH")
        missing: list[str] = []
        for group in recipe.needs:
            if not any(shutil.which(name, path=search_path) for name in group):
                missing.append(" or ".join(group))
        return missing

    # -- the step -------------------------------------------------------------
    def install(self, spec: Iterable[str] | str | None, *, interactive: bool | None = None,
                dry_run: bool = False, timeout: float | None = None, link: bool = True,
                now: str | None = None, ask=input) -> AgentInstallResult:
        """Detect, select, install, record.

        ``interactive`` defaults to "only when BOTH stdin and stdout are a real TTY".
        A headless caller therefore never prompts, and with no explicit selection it
        does nothing at all — which is what keeps ``./install.sh`` and the CI workflow
        unchanged.
        """
        now = now or time.strftime("%Y-%m-%dT%H:%M:%S%z") or "unknown"
        tokens = parse_spec(spec)
        statuses = self.detect()
        by_name = {status.runtime: status for status in statuses}

        if interactive is None:
            interactive = tokens == [SPEC_ASK] and _is_tty()
        elif interactive:
            interactive = _is_tty()
        if tokens == [SPEC_ASK] and not interactive:
            self.report(statuses)
            self.output("no TTY — skipping the agent-CLI prompt and installing nothing "
                        "(use --agents all or --agents <name,…> to install headlessly)")
            return AgentInstallResult()

        explicit = bool(tokens) and not ({SPEC_ALL, SPEC_ASK} & set(tokens))
        unknown: list[str] = []
        if interactive:
            chosen = prompt_selection(statuses, output=self.output, ask=ask)
            explicit = False
        else:
            chosen, unknown = select(statuses, tokens)
            for name in unknown:
                self.output(f"WARN: unknown agent runtime {name!r} — "
                            f"known: {', '.join(s.runtime for s in statuses)}")
        # A typo is reported as a failure of THAT name, and never silently swallows the
        # names beside it: `--agents codex,typo` still installs codex, and still exits 1.
        result = AgentInstallResult(
            [AgentResult(name, False, "failed", "unknown agent runtime") for name in unknown],
            explicit=explicit)
        if not chosen:
            return result

        refusal = self.privilege_refusal()
        if refusal:
            self.output(f"REFUSED: {refusal}")
            result.results.extend(AgentResult(name, False, "refused", refusal)
                                  for name in chosen)
            return result

        for name in chosen:
            status = by_name.get(name)
            if status is None:
                result.results.append(AgentResult(name, False, "failed", "unknown agent runtime"))
                continue
            item = self._install_one(status, dry_run=dry_run, timeout=timeout,
                                     link=link, now=now)
            result.results.append(item)
            verb = {"installed": "installed", "skipped": "already present",
                    "failed": "FAILED", "refused": "REFUSED",
                    "unsupported": "unsupported", "would-install": "would install"}[item.action]
            self.output(f"[agents] {name}: {verb} — {item.detail}")
        # Only a real install changes the record: a no-op re-run must not rewrite the
        # manifest (or create one) just to say nothing happened.
        if any(item.action == "installed" for item in result.results):
            self.manifest.save(now=now)
        self._print_next_steps(result)
        return result

    def _install_one(self, status: AgentStatus, *, dry_run: bool, timeout: float | None,
                     link: bool, now: str) -> AgentResult:
        recipe = status.recipe
        if recipe is None or not recipe.installable:
            reason = (recipe.unsupported_reason if recipe else "no install recipe")
            return AgentResult(status.runtime, True, "unsupported", reason)
        if status.present:
            # Idempotent: re-running the same selection is a clean no-op — no download,
            # no vendor installer, no manifest churn. The ONE thing still worth doing is
            # making an already-installed-but-unreachable CLI reachable: without it, a
            # machine that installed opencode/kimi before this step existed (or with
            # --no-link) could never be repaired by re-running the same selection. The
            # link is guarded and never overwrites, so this stays a no-op once it holds.
            where = "" if status.on_path else " (not on PATH)"
            if not status.on_path and link and not dry_run:
                shim = self.link_onto_path(recipe, status)
                if shim:
                    where = f" (linked onto PATH: {shim} -> {status.path})"
            return AgentResult(status.runtime, True, "skipped",
                               f"{status.path}{where}", version=status.version,
                               path=status.path)
        refusal = self.platform_refusal(recipe)
        if refusal:
            return AgentResult(status.runtime, True, "unsupported", refusal)
        missing = self.missing_prerequisites(recipe)
        if missing:
            return AgentResult(status.runtime, False, "failed",
                               f"missing prerequisite(s): {', '.join(missing)} — "
                               f"install them and re-run")
        # BEFORE the dry-run return: a note is what the operator must know in advance
        # (hermes puts node/npm/npx on PATH; claude refuses sudo), and `--dry-run` is
        # exactly the command someone runs to find out what a recipe would do to them.
        if recipe.note:
            self.output(f"[agents] {status.runtime}: note — {recipe.note}")
        if dry_run:
            return AgentResult(status.runtime, True, "would-install", recipe.method)

        log = self._log_dir() / f"agent.{status.runtime}.log"
        env = self.config.service_environment()
        env.update(dict(recipe.env))
        env.setdefault("DEBIAN_FRONTEND", "noninteractive")
        # A vendor script that writes into its cwd must not litter the repo root.
        workdir = tempfile.mkdtemp(prefix=f"agent-{status.runtime}-", dir=str(self._log_dir()))
        shell = shutil.which("bash") or "/bin/bash"
        # pipefail: `curl … | bash` otherwise reports the SHELL's status and a failed
        # download would look like a successful install.
        argv = [shell, "-c", f"set -o pipefail; {recipe.method}"]
        self.output(f"[agents] {status.runtime}: {recipe.method}")
        try:
            code, detail = self.runner(argv, env=env, cwd=workdir, log=log,
                                       timeout=timeout or recipe.timeout)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        after = detect(self.config, runtimes=[status.runtime], probe=True,
                       manifest=self.manifest)[0]
        shim = ""
        # Where the vendor actually put it. Held across the re-detect below because that
        # probe resolves through PATH and would find the shim we just made, turning the
        # report into a self-referential `shim -> shim`. The re-detect is still wanted for
        # `on_path`/`version`, which the link legitimately changes.
        target = after.path
        if after.present and not after.on_path and link:
            shim = self.link_onto_path(recipe, after)
            if shim:
                after = detect(self.config, runtimes=[status.runtime], probe=True,
                               manifest=self.manifest)[0]
        if code != 0 and not after.present:
            return AgentResult(status.runtime, False, "failed",
                               detail or f"installer exited {code} — see {log}", log=str(log))
        if not after.present:
            return AgentResult(
                status.runtime, False, "failed",
                f"installer exited 0 but `{recipe.command}` still does not resolve "
                f"(expected it in {recipe.bin_dir}) — see {log}", log=str(log))
        entry = {
            "runtime": status.runtime, "command": recipe.command, "path": target,
            "version": after.version, "method": recipe.method, "source": recipe.source,
            "bin_dir": recipe.bin_dir, "on_path": after.on_path, "auth": recipe.auth,
            "installed_at": now, "log": str(log), "shim": shim,
        }
        self.manifest.record_agent_cli(status.runtime, entry)
        note = "" if after.on_path else " (installed, but NOT on your PATH)"
        if shim:
            note = f" (linked onto PATH: {shim} -> {target})"
        detail = f"{target}{note}"
        if code != 0:
            detail += f" — installer exited {code} but the CLI resolves; see {log}"
        return AgentResult(status.runtime, True, "installed", detail,
                           version=after.version, path=target, log=str(log))

    def _print_next_steps(self, result: AgentInstallResult) -> None:
        """Auth is out of scope — say exactly what the operator must still run."""
        installed = [item for item in result.results if item.action == "installed"]
        if not installed:
            return
        self.output("next steps (authentication is not installed for you):")
        for item in installed:
            recipe = AGENT_RECIPES.get(item.runtime)
            if recipe and recipe.auth:
                self.output(f"  {item.runtime:<12} {recipe.auth}")
        off_path = [item for item in installed if "NOT on your PATH" in item.detail]
        if off_path:
            dirs = sorted({AGENT_RECIPES[i.runtime].bin_dir for i in off_path
                           if i.runtime in AGENT_RECIPES})
            self.output(f"  PATH        open a new shell (the vendor installers appended "
                        f"{', '.join(dirs)} to your shell rc), or add them to "
                        f"suite.local.toml's [suite] extra_path so the dashboard's spawn "
                        f"buttons can find them")


def _is_tty() -> bool:
    """A prompt is allowed ONLY with a real terminal on BOTH ends.

    The headless installer and the CI workflow must never block on input, so this is
    the single gate every prompt in this module passes through.
    """
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False
