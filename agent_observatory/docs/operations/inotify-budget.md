# Watcher budget and Kimi startup

Kimi Code's recursive repository watcher can fail during startup when Linux has no inotify
instance left for the process:

```text
Error: EMFILE: too many open files, watch '/srv/example/agent_observatory_clone'
```

The 2026-08-17 incident exhausted `fs.inotify.max_user_instances`, not
`fs.inotify.max_user_watches`: 123 of 128 instances were already in use. Agent Terminal Suite now
fixes this in the application layer. Both interactive and crew Kimi spawn plans set
`CHOKIDAR_USEPOLLING=1` and `CHOKIDAR_INTERVAL=1000`; the measured Kimi process used zero inotify
instances instead of one. A read-only preflight reports scarce capacity in the log and spawn
payload, but never refuses a pane.

No host tuning is required for acceptance or normal operation. The polling spawn plan is the
portable fix and must remain sufficient at the host's existing limits.

## Platform behavior

| Platform | Application behavior | Optional host hardening |
| --- | --- | --- |
| Linux | Reads the current user's inotify FD count and `/proc/sys/fs/inotify/max_user_instances`; warns when 16 or fewer instances remain; Kimi still spawns with polling. | The included sysctl drop-in may raise the shared instance ceiling as belt-and-braces capacity. It is not required. |
| WSL2 | Uses the same Linux `/proc` probe and polling spawn plan inside the distribution. | The same optional sysctl applies to the WSL2 kernel. Persistence follows that distribution's boot/systemd setup and is not assumed by the suite. |
| macOS | The probe reports `unknown` without warning; the Kimi environment is harmless. macOS uses kqueue/FSEvents and maxfiles limits rather than Linux inotify, so no inotify value is invented. | Not applicable; diagnose native file-descriptor or kqueue limits with macOS tools if a separate incident occurs. |
| Windows native | The probe reports `unknown` without warning; the Kimi environment is harmless. Native watchers use Windows facilities such as ReadDirectoryChangesW, not inotify. | Not applicable; the Linux sysctl has no Windows equivalent. |

## Optional Linux/WSL2 belt-and-braces setting

The repository includes `config/sysctl.d/60-agent-observatory-inotify.conf`, which raises
`fs.inotify.max_user_instances` to 1024. Installing it changes host-wide kernel policy and needs
administrator approval; it is optional operational advice, never an application install step or
an acceptance gate.

If an operator elects to apply it, record the current value first, install the drop-in under
`/etc/sysctl.d/`, and apply the new value with the host's normal privileged sysctl workflow. To
revert, remove only this suite-owned drop-in and restore the recorded value. The suite must keep
working before, during, and after that optional host change.
