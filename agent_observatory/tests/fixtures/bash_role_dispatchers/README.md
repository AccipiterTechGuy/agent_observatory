# The retired bash role dispatchers (parity fixtures)

Verbatim copies of the last bash dispatchers the observatory generated into a run's `bin/`:

- `train_dispatcher.bash` — `conveyor_engine/runs.py _TRAIN_DISPATCHER` (`<run>/bin/train`),
  with its `__OBS_ROOT__` placeholder still in place.
- `crew_dispatcher.bash` — `crew/manifest.py _CREW_DISPATCHER` (`<crew>/bin/crew`).

They were replaced by ONE stdlib-only Python dispatcher, `common/role_cli.py` (portable role
scripts card, 2026-10-26). Runs created before that still carry these scripts in their own
`bin/`, so they stay the reference for Linux behaviour: `tests/test_role_cli_parity.py` runs
each one side by side with the Python dispatcher and asserts identical log lines, exit codes,
stdout, stderr and side files. Do not edit them.
