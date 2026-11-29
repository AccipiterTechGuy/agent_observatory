# Running the tests

Back to the [README](../README.md).

**The gates run on the SYSTEM `python3` — never on a component venv.** The venvs under
`pty_terminal/.venv` and `agent_observatory/.venv` are production service venvs built by
`suitectl install` and carry **no test runner** on purpose. Asking a venv's python for
`-m pytest` fails rc=1 with `No module named pytest`: an INTERPRETER ERROR, not a gate
result — never record it as a red gate. (Each component ships a `requirements-dev.txt`
for the optional lane of running its own tests under its own venv. That lane is not the
gate — and a fresh checkout has no venvs at all.)

The three canonical gates — run with the suite's services **DOWN**, each on its own, and
graded by EXIT STATUS (`agent_observatory/tests/conftest.py` fingerprints the live
`pane_logs/` store; a running dashboard writing to it during the run trips that guard as
teardown errors):

```bash
python3 -m pip install pytest-xdist      # REQUIRED by the observatory gate — see below
python3 -m pytest pty_terminal/tests -q
cd agent_observatory && python3 -m pytest -q && cd ..
python3 -m pytest -q tests
```

**On macOS** there is no usable system `python3` for this (Apple's is 3.9, and the uv Python
from Setup step 1 is a managed install without a test runner). Use a separate development
Python ≥ 3.11 that has `pytest`, `pytest-xdist` and `psutil` — never `.suite-controller/`,
which is the production controller. The root suite keeps its `suitectl.py` child processes on
that interpreter (`tests/conftest.py` sets `SUITECTL_NO_CONTROLLER_REEXEC=1`), so the result is
the same in an installed checkout and in a clean clone. Tests of Linux-only features (WSL,
XDG launchers, systemd, `/proc`, Linux's terminal line editing) skip on a Mac with the reason
in the skip line, and each has a macOS counterpart where one exists.

The observatory gate is **parallel by default**: `agent_observatory/pytest.ini` carries
`-n 4 --dist loadfile`, which is why `pytest-xdist` is installed above rather than listed as
an optional extra — pytest rejects an unknown `-n` at startup, so a checkout without it gets
`unrecognized arguments: -n`, an INTERPRETER-CLASS error like the venv case above, not a red
gate. Measured on this box: **100s parallel vs 365s serial**, same 5645 passed / 7 skipped /
2 xfailed. Add `-n 0` to any command here to force the old serial behaviour, which is what you
want when debugging with `-s`, stopping at a breakpoint, or timing a single test honestly.

The observatory gate takes **no path argument**: `agent_observatory/pytest.ini` sets
`testpaths = tests loop_engine/tests`, and naming a path on the command line overrides
testpaths, silently dropping the loop_engine tests (which were added to testpaths
precisely because a bare run missed them); its conftest blocks any run that misses a
root. The root `tests/` suite has no pytest.ini of its own, so ITS path argument is
required, not optional.

The ARENA lane is deselected by default and NOT covered by the gates above:
`cd agent_observatory && python3 -m pytest -q -m arena` drives a real bwrap jail against
a live model server on :8090 and skips loudly without one. It is Linux only.

Tests that need something optional **skip and name what is missing** — they never fail for it:

- an **agent CLI** (`claude`, `codex`, `grok`, `hermes`, `qwen`, `agy`, `opencode`, …):
  `python3 suitectl.py agents --agents all` installs them
  (see [`agent-cli-install.md`](agent-cli-install.md));
- **`node`**, for the two tests that run a browser module under it (`sudo apt install -y nodejs`
  on Linux; installing the `hermes` CLI also provides one);
- a **running suite**: the LIVE-SUITE lane (`cd agent_observatory && python3 -m pytest -q -m
  live_suite`, left out of the default run like the ARENA lane) holds
  `tests/test_mt_concurrent.py`, the real multi-terminal end-to-end test. It drives THIS
  checkout's `:8131`/`:8132` (resolved by `agent_observatory/tests/live_suite_target.py`, which
  refuses the ports of the retired first-generation suite, "V1", outright), skips while the suite
  is stopped or `claude`/`codex` is not installed, and needs a signed-in `codex`;
- a **live model server** on `:8090`, for the ARENA lane above.

`test_ptyd_client.py::test_control_bytes_interrupt` can fail intermittently under `-n 4` (a
live-ptyd timing race) and passes in isolation. Re-run it alone before believing it.

`pty_terminal/tests/test_manager.py` passes, but can intermittently be killed when its output is
piped (its process-group teardown races the pipe). Run it without a pipe if you see that.
