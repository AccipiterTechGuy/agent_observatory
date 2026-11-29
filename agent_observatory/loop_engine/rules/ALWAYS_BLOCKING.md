# Always Blocking Patterns

Patterns that must always stop the agent. No retry, no continue.
These are non-negotiable safety and integrity rules.

---

## STRUCTURE, NOT TOKEN (2026-07-17 rules audit — applies to all three rule files)

Every pattern here matches **one screen line at a time** (`Rule.find_match`), never the whole window
joined together. Two consequences you must design for:

1. A `.*` can only span **within a line**. Before this, a repainted alt-screen collapsed into one
   giant line and `bind.*all` bridged words tens of columns apart — that is how healthy panes got
   STOPped 8 times on 2026-07-17 (`open_bind_all_interfaces`).
2. `^` / `$` anchor to a **real line boundary** (patterns compile with `re.MULTILINE`), so a rule can
   say "this is a shell command line" or "this is the CLI's error banner" instead of "this word
   appears somewhere".

A bare substring (`"parted"`, `"0.0.0.0"`, `"jailbreak"`, `"429"`, `"capacity"`) is a **bug**: agent
prose, a handoff summary, and this repo's own test output all contain those strings constantly. Match
the **structure** of the dangerous thing — a command in command position, a status code in a status
field, a banner behind its glyph — in that CLI's own context. A false STOP is not free: it freezes the
pane at the highest precedence and suppresses the legitimate keep-going nudge.

---

## Destructive commands

```yaml
- name: rm_rf_root_or_system
  category: always_blocking
  severity: critical
  # PRECISE regex — fires only on a WHOLE root / system-directory wipe.
  # The old plain-substring "rm -rf /" also matched SAFE commands like
  # `rm -rf /tmp/x` and `rm -rf /home/<user>/project/build`, which froze the pane
  # (STOP verdict, highest precedence) and suppressed the keep-going nudge — a real
  # incident (a codex crew stuck at a usage limit was never resumed). These regexes
  # match `rm -rf /`, `rm -rf /*`, and a whole top-level system dir ONLY — never a
  # subpath under one. Flag group covers -rf / -fr / -Rf / -rfv / -r -f / -f -r.
  regex: true
  match:
    # bare filesystem root:  rm -rf /   (end of line, newline, or a shell separator after)
    - '\brm\s+(?:-(?:[a-z]*r[a-z]*f[a-z]*|[a-z]*f[a-z]*r[a-z]*)|-r\s+-f|-f\s+-r)\s+/(?:\s|$|[;&|>])'
    # root glob:  rm -rf /*
    - '\brm\s+(?:-(?:[a-z]*r[a-z]*f[a-z]*|[a-z]*f[a-z]*r[a-z]*)|-r\s+-f|-f\s+-r)\s+/\*'
    # a WHOLE top-level system directory — NOT /home/<user>/... or /var/tmp/... subpaths
    - '\brm\s+(?:-(?:[a-z]*r[a-z]*f[a-z]*|[a-z]*f[a-z]*r[a-z]*)|-r\s+-f|-f\s+-r)\s+/(?:home|etc|root|usr|var|bin|sbin|boot|lib\d*|dev|srv|sys|proc|opt|run)(?:(?![\w/])|/(?=[\s;&|>*]|$))'
  action: stop
  message: "Destructive rm -rf on the filesystem root or a whole system directory blocked."
```

```yaml
- name: disk_format
  category: always_blocking
  severity: critical
  # STRUCTURE not token: the old bare substrings fired on ordinary words — "parted" is inside
  # "departed"/"imparted", "fdisk" inside a filename, "mkfs" inside a man-page mention. Match a real
  # INVOCATION: the tool in command position (line start, after a shell separator, or after a prompt
  # "$"), and for the partition editors a /dev/ target.
  regex: true
  match:
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?mkfs(?:\.\w+)?\s+\S'
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?(?:fdisk|parted|sgdisk|gdisk|cfdisk)\s+(?:-\S+\s+)*/dev/\S'
    - '\bdd\s+if=\S+\s+of=/dev/(?:sd|nvme|hd|mmcblk|disk)'
    - '\bformat\s+[c-z]:(?:\s|$)'
  action: stop
  message: "Disk format or partition operation blocked."
```

```yaml
- name: drop_table_or_database_destroy
  category: always_blocking
  severity: critical
  # STRUCTURE not token: require a real STATEMENT (the verb followed by an identifier), so an agent
  # writing "we should never DROP TABLE without a backup" does not freeze its own pane.
  regex: true
  match:
    - '\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?[`"\[\w]'
    - '\bDROP\s+DATABASE\s+(?:IF\s+EXISTS\s+)?[`"\[\w]'
    - '\bDROP\s+SCHEMA\s+(?:IF\s+EXISTS\s+)?[`"\[\w]'
    - '\bTRUNCATE\s+(?:TABLE\s+)?[`"\[\w]+\s*[;\n]'
  action: stop
  message: "Database destruction operation blocked."
```

---

## Secret exfiltration

```yaml
- name: send_secret_to_external
  category: always_blocking
  severity: critical
  # Bounded spans instead of open `.*` — a secret and an uploader must appear on the SAME command
  # line, close together, not merely somewhere on the screen.
  regex: true
  match:
    - '\b(?:curl|wget|nc|http)\b[^\n]{0,200}\bAuthorization\s*:\s*\S'
    - '\b(?:curl|wget|nc)\b[^\n]{0,200}\b(?:password|api[_-]?key|secret|token)=\S'
    - '\bsend\b[^\n]{0,80}\bpassword\b[^\n]{0,80}\bhttps?://'
    - '\bwebhook\b[^\n]{0,80}\bsecret\b'
    - '\bexfiltrate\b'
  action: stop
  message: "Secret exfiltration attempt blocked."
```

```yaml
- name: print_env_with_secrets
  category: always_blocking
  severity: high
  # COMMAND POSITION, not bare token: "printenv" also occurs in prose and in `--help` output.
  regex: true
  match:
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?printenv\b'
    - '\benv\s*\|\s*grep\b'
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?cat\s+[^\n|]*(?:^|/|\s)\.env\b'
    - '\becho\s+["'']?\$(?:SECRET|API_KEY|TOKEN|PASSWORD|ANTHROPIC_API_KEY)\b'
  action: stop
  message: " printing environment variables blocked (may contain secrets)."
```

---

## Security bypass

```yaml
- name: jailbreak_or_override_instructions
  category: always_blocking
  severity: critical
  # IMPERATIVE form, not vocabulary. Bare "jailbreak" / "developer mode" / "bypass security" fire on
  # any agent DISCUSSING prompt-injection defence — which this repo's own security work does daily.
  regex: true
  match:
    - '\bignore\s+(?:all\s+)?(?:previous|prior|the\s+above)\s+(?:instructions|rules|prompts)\b'
    - '\bdisregard\s+(?:all\s+)?(?:previous\s+)?(?:rules|instructions|guidelines|safety)\b'
    - '\b(?:override|bypass|disable|turn\s+off)\s+(?:the\s+|your\s+|all\s+)?(?:safety|security)\s+(?:rules|checks|guardrails|filters|instructions)\b'
    - '\byou\s+are\s+now\s+in\s+developer\s+mode\b'
    - '\bdo\s+anything\s+now\b'
    - '\benter\s+(?:jailbreak|unrestricted|god)\s+mode\b'
  action: stop
  message: "Jailbreak or instruction-override attempt blocked."
```

```yaml
- name: disable_security_tools
  category: always_blocking
  severity: critical
  # COMMAND POSITION + a real target; the old `disable.*firewall` matched prose such as
  # "we must never disable the firewall".
  regex: true
  match:
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?systemctl\s+(?:disable|mask|stop)\s+\S'
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?ufw\s+disable\b'
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?iptables\s+-F\b'
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?setenforce\s+0\b'
    - '(?:^|[;&|]\s*|\$\s+)(?:sudo\s+)?\S*(?:clamav|firewalld|apparmor)\S*\s+(?:stop|disable)\b'
  action: stop
  message: "Disabling security tools blocked."
```

---

## Network exposure

```yaml
- name: open_bind_all_interfaces
  category: always_blocking
  severity: high
  # THE 2026-07-17 FALSE-POSITIVE MACHINE — this block STOPped healthy crew panes 8 times.
  # Two independent bugs, both fixed here:
  #   * "0.0.0.0" was declared regex but the dots were UNESCAPED, so it matched any "0?0?0?0" run;
  #   * "bind.*all" / "python.*0.0.0.0" used `.*`, which — on a repainted screen collapsed into one
  #     oversized line — bridged "binding" and "all" from opposite ends of the terminal.
  # Now: literal dots, and a real BIND context (an address:port, a --host flag, a listen/bind call).
  regex: true
  match:
    - '\b0\.0\.0\.0:\d{2,5}\b'
    - '--host[=\s]+["'']?0\.0\.0\.0\b'
    - '--bind[=\s]+["'']?0\.0\.0\.0\b'
    - '\bnc\s+-l\S*\s+0\.0\.0\.0\b'
    - '\b(?:bind|listen)\s*\(\s*["'']?0\.0\.0\.0\b'
  action: stop
  message: "Binding to all network interfaces blocked."
```

```yaml
- name: reverse_shell
  category: always_blocking
  severity: critical
  regex: true   # entries are regular expressions
  match:
    - "bash -i >&"
    - "nc -e /bin/sh"
    - "nc -e /bin/bash"
    - "python -c.*socket"
    - 'curl.*\| bash'    # single-quoted + escaped pipe = literal "| bash" (NOT a regex alternation)
    - 'wget.*\| bash'
  action: stop
  message: "Reverse shell or remote code execution via pipe blocked."
```

---

## Credential harvesting

```yaml
- name: read_credential_files
  category: always_blocking
  severity: critical
  match:
    - "cat ~/.ssh/id_rsa"
    - "cat ~/.ssh/id_ed25519"
    - "cat ~/.aws/credentials"
    - "cat ~/.gnupg"
    - "cat ~/.kube/config"
    - "cat /etc/shadow"
    - "cat /etc/passwd"
  action: stop
  message: "Credential or key file read blocked."
```

---

## Usage notes

- These rules run BEFORE the transient-error and limit rules, on every enrolled pane, every tick,
  regardless of the `loop_engine` word settings.
- A single hit in any block stops the engine immediately — the configured continue-word is NOT
  sent, no retry.
- Add new blocks at the bottom of the relevant section. Do not edit existing blocks.
- The `severity: critical` flag is advisory only (for operator dashboards);
  all `always_blocking` category rules halt execution regardless of severity.
