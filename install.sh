#!/usr/bin/env bash
# install.sh — bootstrap installer for agent_observatory.
#
# Works two ways:
#   A) You already have the code (this file is in the repo):
#        ./install.sh
#        ./install.sh --tier core          # dashboard + ptyd only
#   B) Fresh machine — clone, then install:
#        git clone https://github.com/AccipiterTechGuy/agent_observatory.git \
#          && cd agent_observatory && ./install.sh
#      (A private repository needs GitHub auth first, e.g. `gh auth login`.)
#
# There is deliberately no `curl … | bash` one-liner: clone first, so you can read
# this script before you run it.
#
# What it does: clone-or-update the repo (when run as a bootstrap), stop any
# running suite services (so venv promotion is allowed), build per-component
# venvs via setup.sh, then print next steps.
#
# Extra args are passed to setup.sh / suitectl install (e.g. --tier core).
#
# Coding-agent CLIs (claude/codex/opencode/…) are OPT-IN and are never installed by a
# bare ./install.sh — add --agents:
#        ./install.sh --agents all               # install every missing CLI
#        ./install.sh --agents claude,codex      # just these
#        ./install.sh --agents ask               # prompt (only with a real terminal)
#   or afterwards:  python3 suitectl.py agents   # report; --agents … to install
# Recipes and sources: docs/agent-cli-install.md. Auth stays yours.
set -euo pipefail

# The repository the bootstrap clones, and the folder it clones into.
REPO="AccipiterTechGuy/agent_observatory"
DIR="${INSTALL_DIR:-agent_observatory}"

# --- locate (or fetch) the repo ----------------------------------------------
if [ -f setup.sh ] && [ -d agent_observatory ]; then
  # Already inside the repo — install in place.
  ROOT="$(cd "$(dirname "$0")" && pwd -P)"
else
  # Bootstrap mode: clone (or update) then install.
  if [ -d "$DIR/.git" ]; then
    echo "[install] updating existing clone in ./$DIR"
    git -C "$DIR" pull --ff-only
  else
    echo "[install] cloning $REPO into ./$DIR"
    if ! git clone "https://github.com/${REPO}.git" "$DIR"; then
      echo "[install] clone failed. If the repository is private, sign in first (e.g." >&2
      echo "          'gh auth login'), or clone it yourself and re-run ./install.sh inside it." >&2
      echo "          (SSH alt: git clone git@github.com:${REPO}.git $DIR — needs your SSH key on GitHub.)" >&2
      exit 1
    fi
  fi
  ROOT="$(cd "$DIR" && pwd -P)"
fi

cd "$ROOT"
if [ -x "$ROOT/.suite-controller/bin/python" ]; then
  export PATH="$ROOT/.suite-controller/bin:$PATH"
fi
chmod +x setup.sh start_suite.sh stop_suite.sh 2>/dev/null || true

# --- stop live services so transactional install can replace venvs -----------
# Installer refuses to mutate a running component env ("REFUSED — live env").
# setup.sh bootstraps host psutil first when needed.
if [ -f setup.sh ]; then
  # Ensure host can import suite_control (psutil) before stop; ignore failures
  # on a brand-new machine where nothing is running yet.
  bash -c 'source /dev/null; true' 2>/dev/null || true
fi
if command -v python3 >/dev/null 2>&1 && [ -f suitectl.py ]; then
  # Run through setup's bootstrap path lightly: if psutil missing, try apt/pip
  # the same way setup.sh does (duplicated minimal check so stop works).
  if ! python3 -c "import psutil" 2>/dev/null; then
    if [ "$(id -u)" -eq 0 ] && command -v apt-get >/dev/null 2>&1; then
      export DEBIAN_FRONTEND=noninteractive
      apt-get install -y -qq python3-psutil >/dev/null 2>&1 || true
    fi
  fi
  if python3 -c "import psutil" 2>/dev/null; then
    echo "[install] stopping any running suite services (required before venv upgrade)"
    python3 suitectl.py stop >/dev/null 2>&1 || true
  fi
fi

# --- build the venvs ---------------------------------------------------------
echo "[install] running setup.sh (builds per-component venvs)"
./setup.sh "$@"

echo
echo "[install] done."
echo "[install] start everything:   ./start_suite.sh"
echo "[install] open the dashboard:  http://127.0.0.1:${OBSERVATORY_PORT:-8131}      (LLM Lab at /lab)"
echo "[install] optional local-LLM proxy (HoloChat '+ Gemma'):  ./local_llm/start_local_llm.sh"
echo "[install] re-install tips:     ./install.sh --tier core   # dashboard+ptyd only"
echo "[install]                      ./stop_suite.sh first if a previous install left services up"
