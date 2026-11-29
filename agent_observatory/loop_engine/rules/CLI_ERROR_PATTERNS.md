# CLI Error Patterns

Human-editable pattern file for CLI Guard.

Purpose:
- Store known CLI error variants.
- Add new transient or blocking error messages here.
- The supervisor should read all fenced `yaml` blocks from this file at runtime.
- Do not hardcode these patterns only inside Python.

## STRUCTURE, NOT TOKEN (2026-07-17 rules audit — read before adding a pattern)

Error detection matches a **per-CLI error BANNER structure in that CLI's context**, never a bare
keyword. Concretely, a pattern should key on one of:

| structural anchor | example |
| --- | --- |
| the CLI's banner glyph at line start | `^\s*⚠\s*Selected model is at capacity` (codex) |
| a framed API-error label | `\bAPI Error:\s*429\b` |
| a status code in a status position | `"status"\s*:\s*429`, `\bHTTP\s*5\d{2}\b` |
| a machine-readable error type | `"type"\s*:\s*"rate_limit_error"` |
| a complete CLI sentence | `\bPlease run /login\b` |

A bare substring is a **bug**. `'429'`, `'rate limit'`, `'capacity'`, `'overloaded'`, `'MCP'`,
`'permission denied'` and `'No such file or directory'` all appear in agent prose, in handoff
summaries, and in this repo's own scrolled test output — on 2026-07-17 that nudged a healthy crew
coder that was simply waiting for its auditor. Matching is **line-scoped**: each pattern is tested
against one screen line at a time, so `^`/`$` anchor to real line boundaries and a `.*` can never
bridge two unrelated parts of the screen. Use `match_mode: all` when a banner genuinely has two
halves (quota reached **and** when it resets) — that is far safer than a long OR-list.

Rule notes:
- `match` supports plain strings and optional regex patterns.
- `enabled: false` switches a rule off without deleting it (the Settings rules editor writes this).
- Matching should be case-insensitive.
- Even if a rule says `continue`, safety checks must still run before sending anything.
- `send_text:` is a **fallback**. The engine actually types the operator-configured
  `loop_engine.continue_word` (default `continue`, allowlist only).
- Transient errors use 6 total retries:
  - 30s
  - 2m
  - 5m
  - 3h
  - 6h
  - 12h

```yaml
- name: too_many_requests_json_429
  category: transient_error
  severity: medium
  # STRUCTURE not token. Dropped: "retrying in" / "attempt #" — that is NATIVE-RETRY vocabulary
  # (the CLI is recovering by itself; native_retry.py owns that window) and it also matches an agent
  # narrating its own retries. Kept only real HTTP/JSON error shapes and framed banners.
  regex: true
  match:
  - '"status"\s*:\s*429\b'
  - '"title"\s*:\s*"Too Many Requests"'
  - '"type"\s*:\s*"too_many_requests"'
  - '\bHTTP\s*(?:/\d\.\d\s+)?429\s+Too Many Requests\b'
  - '^\s*(?:[⚠✗✖×!]\s*)?(?:Error|API Error)\s*:?\s*.*\bToo Many Requests\b'
  action: retry_with_backoff
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 3h
  - 6h
  - 12h
  send_text: 'continue

    '
  message: HTTP 429 / Too Many Requests detected. Retry with backoff instead of hammering the CLI.
```

```yaml
- name: temporary_backend_failure
  category: transient_error
  severity: medium
  # STRUCTURE not token. Dropped bare '529', 'server error', 'internal error', 'backend error',
  # 'temporarily unavailable' and 'Waiting for API response' — all of which appear in agent prose and
  # in this repo's test output. A 5xx is now recognised as a STATUS CODE in a status position.
  regex: true
  match:
  - '\bAPI\s+Error:\s*5\d{2}\b'
  # a real HTTP RESPONSE line, not the bare code in a sentence ("returns HTTP 500 on failure")
  - '\bHTTP/\d\.\d\s+5\d{2}\b'
  - '^\s*5\d{2}\s+(?:Internal Server Error|Bad Gateway|Service Unavailable|Gateway Time-?out)\b'
  - '"status"\s*:\s*5\d{2}\b'
  - '\bstatus(?:_code)?\s*[:=]\s*5\d{2}\b'
  - '^\s*[⚠✗✖×!]\s*.*\b(?:internal server error|service unavailable|bad gateway|backend error)\b'
  - '^\s*Error:\s*.*\b(?:internal server error|service unavailable|bad gateway|temporarily unavailable)\b'
  - '"type"\s*:\s*"(?:api_error|overloaded_error)"'
  - '^\s*(?:agent )?execution terminated\b'
  - '^\s*Error ID:\s*\S'
  - '^\s*Trajectory ID:\s*\S'
  action: retry_with_backoff
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 3h
  - 6h
  - 12h
  send_text: 'continue

    '
  message: Temporary backend/server failure. Usually safe to retry with backoff.
```

```yaml
- name: rate_limit_or_quota_pressure
  category: transient_error
  severity: medium
  # ── THE 2026-07-17 INCIDENT RULE. Do not reintroduce bare tokens here. ──────────────────────────
  # It used to carry '429', 'rate limit', 'capacity', 'overloaded', 'high traffic' as bare
  # substrings. Consequences, both observed live (loop_engine/state/incidents.jsonl 17:51-19:28):
  #   * 19:28 — a HEALTHY crew coder that had filed its handoff and was waiting for the auditor got
  #     nudged, because one of these words sat in its prose/handoff text;
  #   * this repo's own suites print "429" and "rate limit" constantly, so scrolled test output on a
  #     pane's screen was indistinguishable from a real outage.
  # Now: per-CLI ERROR BANNER STRUCTURE only — the glyph the CLI prints its banner behind, an
  # API-error label, or a machine-readable error type/field. Never a word in a sentence.
  regex: true
  match:
  # codex CLI capacity banner. Match the sentence ANYWHERE on a line
  # (*Selected model is at capacity*) — the glyph in front keeps changing (⚠ → ■) and a train
  # auditor sat idle 2 h when it did. Accepted trade-off: a pane merely quoting this exact sentence
  # also gets a retry (only this one sentence; the rest of this rule stays banner-anchored).
  - 'Selected model is at capacity'
  - '^\s*[⚠✗✖×!■]\s*.*\b(?:rate[ _-]?limit(?:ed|s)?|overloaded|at capacity|high traffic)\b'
  # framed API errors (claude/codex/gemini print these verbatim)
  - '\bAPI\s+Error:\s*429\b'
  # a real HTTP RESPONSE line — "HTTP/1.1 429" or "429 Too Many Requests". NOT bare "HTTP 429",
  # which matches prose like "we back off on HTTP 429 responses".
  - '\bHTTP/\d\.\d\s+429\b'
  - '^\s*(?:HTTP\s+)?429\s+Too Many Requests\b'
  - '^\s*Error:\s*.*\brate limit\b'
  # machine-readable error bodies
  - '"type"\s*:\s*"(?:rate_limit_error|overloaded_error)"'
  - '"status"\s*:\s*429\b'
  - '\b(?:RateLimitError|OverloadedError|rate_limit_error)\b'
  # provider-specific quota telemetry lines
  - '\bTokens per Minute \(actual/limit\)'
  - '\bToo many tokens for team\b'
  - '\brate increased too quickly\b'
  action: retry_with_backoff
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 3h
  - 6h
  - 12h
  send_text: 'continue

    '
  message: Quota/rate/server pressure issue. Retry with backoff.
```

```yaml
- name: claude_server_temporarily_limiting
  category: transient_error
  severity: medium
  # STRUCTURE not token: dropped bare "Rate limited" and the fragment "not your usage limit" (which
  # matches an agent explaining the distinction). The full sentence IS the discriminator.
  regex: true
  match:
    - '\bServer is temporarily limiting requests\b'
    - '\btemporarily limiting requests \(not your usage limit\)'
  action: retry_with_backoff
  retry_schedule:
    - 30s
    - 2m
    - 5m
    - 3h
    - 6h
    - 12h
  send_text: "continue\n"
  # IMPORTANT: the "(not your usage limit)" wording is the discriminator — this is Anthropic's
  # SERVER-side throttle, NOT the operator's usage/quota/session limit. It MUST stay a transient_error
  # (retry with backoff) and must NOT be routed to CLI_LIMIT_PATTERNS / wait-for-reset handling.
  message: "Claude API: server temporarily limiting requests (server-side rate limit, NOT your usage limit). Retry with backoff; do not treat as a quota/session limit."
```

```yaml
- name: network_or_timeout_error
  category: transient_error
  severity: medium
  # STRUCTURE not bare token: bare "timeout"/"timed out"/"network error"/"connection reset" appear in
  # agents' normal PROSE (auditors discussing tests) and caused false nudges. Match only error-specific
  # signatures — codes and framed phrases an agent doesn't type in conversation.
  regex: true
  match:
    - '\bECONNRESET\b'
    - '\bETIMEDOUT\b'
    - '\bENOTFOUND\b'
    - "socket hang up"
    - "connection reset by peer"
    - "connection refused"
    - "(request|read|connection|handshake|operation|gateway) timed out"
    - "network error:"
  action: retry_with_backoff
  retry_schedule:
    - 30s
    - 2m
    - 5m
    - 3h
    - 6h
    - 12h
  send_text: "continue\n"
  message: "Network/timeout issue. Retry with backoff."
```

```yaml
- name: tool_or_mcp_failure
  category: tool_error
  severity: low
  # STRUCTURE not token: bare "MCP" / "tool error" matched constantly, and because the matcher is
  # first-hit-wins this rule SHADOWED the real limit/error rule further down the list — a
  # print_hint no-op where a keep-going was due.
  regex: true
  match:
  - '^\s*[⚠✗✖×!]\s*.*\b(?:tool call failed|tool execution failed|failed to call tool)\b'
  - '^\s*Error:\s*.*\b(?:tool call failed|failed to call tool|plugin error|extension error)\b'
  - '\bMCP\s+(?:server\s+)?["'']?[\w.-]+["'']?\s+(?:failed|error|disconnected|not connected)\b'
  - '\bMCP error\b'
  - '\bfailed to (?:start|connect to) MCP server\b'
  - '\bshell_command always times out\b'
  action: print_hint
  message: Tool/MCP/plugin failure detected. Usually needs inspection unless it is clearly temporary.
```

```yaml
- name: auth_or_project_problem
  category: blocking_error
  severity: high
  # STRUCTURE not token — this rule STOPS a pane, the highest-cost false positive there is (a frozen
  # pane never gets its legitimate keep-going). Bare 'oauth', 'forbidden', 'permission denied',
  # 'project id', 'unauthorized' and 'access denied' all occur in ordinary agent prose and in test
  # output. Match auth STATUS CODES, framed banners, and full CLI sentences only.
  regex: true
  match:
  - '\bAPI\s+Error:\s*40[13]\b'
  - '\bHTTP\s*(?:/\d\.\d\s+)?40[13]\b'
  - '"status"\s*:\s*40[13]\b'
  - '"type"\s*:\s*"(?:authentication_error|permission_error)"'
  - '\b401 Missing Bearer Authentication\b'
  - '\bInvalid API key\b'
  - '\bPlease run /login\b'
  - '^\s*(?:[⚠✗✖×!]\s*)?(?:Error:\s*)?Not logged in\b'
  - '\bauthentication failed\b'
  - '\bCould not resolve authentication method\b'
  - '\bdisabled (?:API key authentication|Claude subscription access)\b'
  - '\bOAuth (?:token|authentication)\b[^\n]{0,40}\b(?:expired|failed|invalid|revoked)\b'
  - '\b(?:please )?sign in again\b'
  - '\binvalid project\b[^\n]{0,40}\bid\b|\bproject id\b[^\n]{0,20}\b(?:invalid|not found|missing)\b'
  action: stop
  message: Authentication/account/project problem. Manual login or project selection required.
```

```yaml
- name: linux_keyring_problem
  category: blocking_error
  severity: high
  # STRUCTURE not token: bare "keyring" / "credential store" fire whenever an agent discusses auth.
  regex: true
  match:
    - '\bfailed to (?:store|retrieve|read|unlock) (?:credentials|password|secret)\b'
    - '\b(?:keyring|libsecret|gnome-keyring|credential store)\b[^\n]{0,60}\b(?:error|failed|not available|unavailable|locked|no such interface)\b'
    - '\borg\.freedesktop\.secrets\b'
    - '\bSecretService\b[^\n]{0,60}\b(?:not available|unavailable|failed)\b'
  action: stop
  message: "Linux keyring/credential-store problem. Manual fix required before retry."
```

```yaml
- name: missing_command_or_package
  category: blocking_error
  severity: high
  # STRUCTURE not token — and this rule STOPS. Bare "No such file or directory" / "ImportError" /
  # "ModuleNotFoundError" appear in EVERY scrolled pytest traceback this repo produces, so the old
  # form froze panes that were merely running their tests. Match the shell's / runtime's actual
  # error LINE (line-anchored), not the words.
  regex: true
  match:
    - '^\s*(?:ba|z|d|k)?sh:\s*(?:line\s+\d+:\s*)?\S+:\s*command not found\s*$'
    - '^\s*command not found:\s*\S+'
    - '^\s*ModuleNotFoundError:\s*No module named\b'
    - '^\s*ImportError:\s*cannot import name\b'
    - '^\s*Error:\s*Cannot find module\b'
    - '^\s*npm ERR!\s*(?:code\s+)?E404\b'
  action: stop
  message: "Missing command/package/dependency. Install or fix path before continuing."
```

```yaml
- name: permission_or_filesystem_problem
  category: blocking_error
  severity: high
  # STRUCTURE not token: bare "permission denied" / "EACCES" fire on prose and on test fixtures that
  # deliberately assert those strings. Match a real OS error line.
  regex: true
  match:
    - '^\s*(?:[\w./ -]+:\s*)?[^\n]{0,120}:\s*Permission denied\s*$'
    - '\bPermissionError:\s*\[Errno 13\]'
    - '\b(?:EACCES|EPERM)\b[^\n]{0,60}\bpermission denied\b'
    - '\bNo space left on device\b'
    - '\bRead-only file system\b'
    - '\bOSError:\s*\[Errno 28\]'
  action: stop
  message: "Filesystem or permission problem. Manual fix required."
```

---

### No guard / no-keyword rules — the engine is KEYWORD-ONLY

There are **no `guard:` rules**. The engine acts **only** on a text/keyword match against on-screen
output (the LIMIT / ERROR / ALWAYS_BLOCKING rules). It does **not** nudge a pane merely because it has
been idle — a bare idle pane (e.g. an interactive REPL you left sitting) has no error/limit keyword, so
it is never touched.

> Why: a "delay" guard that fired on long-idle alone poked idle interactive sessions into inventing
> work (two token-burn incidents). Idleness is indistinguishable from "a human left this open," so the
> engine never treats it as actionable. `visual_state` is still used as a **gate** (skip busy/ASKING
> panes) — never as a **trigger**. The loader **rejects** any rule carrying a `guard:` block.

---

### Session-limit reset-timing discipline

`safety_buffer_minutes` is **added to** the parsed reset time, never subtracted.

```
CLI output:  "Resets in 4h13m"          →  parsed reset = now + 4h13m
safety_buffer_minutes = 3

Correct:     sleep 4h13m + 3min = 4h16m   (retries AFTER the limit has reset)
Wrong:       sleep 4h13m - 3min = 4h10m   (retries BEFORE reset → still blocked)
```

Named-clock example:

```
CLI output:  "limit resets at 17:10 UTC"
safety_buffer_minutes = 3

Target retry time  = 17:10 + 3 min = 17:13 UTC   (not 17:07)
```

The buffer gives the backend a small window to finish applying the reset before the agent
reconnects. Always round **UP** — never round down.

#### Real-world example: antigravity quota

```yaml
- name: antigravity_quota_reset_time
  category: session_limit
  severity: high
  regex: true
  match_mode: all       # STRUCTURE: both halves of the banner, never either alone
  match:
    - '\bIndividual quota reached\b'
    - '\bResets in\b'
  action: wait_relative_reset_then_continue
  relative_reset_patterns:
    - "Resets in {duration}"
  duration_formats:
    - "118h22m23s"
    - "3h"
    - "6h"
  safety_buffer_minutes: 3  # added to parsed reset — NOT subtracted
  send_text: "continue\n"
  message: >-
    Antigravity individual quota reached.
    Wait for the full duration plus safety buffer, then retry.
    Example: reset after 4h13m + 3 min → retry at 4h16m (not 4h10m).
```

```yaml
- name: antigravity_starter_quota
  category: session_limit
  severity: high
  match:
    - "(Antigravity Starter Quota)"
  action: delayed_limit_retry
  retry_schedule:
    - 3h
    - 6h
    - 12h
  send_text: "continue\n"
  message: >-
    Antigravity Starter Quota label detected with no reset time.
    Use long retry schedule.
```

---

## Per-CLI rules (sourced — see CLI_LIMITS_RESEARCH.md, verified 2026-06-27)

### opencode

```yaml
- name: opencode_provider_init_or_model_not_found
  category: blocking_error
  severity: high
  match:
  - ProviderInitError
  - ProviderModelNotFoundError
  - Model not available
  action: stop
  message: opencode config or model-id is wrong. Verify provider setup (https://opencode.ai/docs/providers) and use the <providerId>/<modelId> reference form (e.g. openai/gpt-4.1).
```

### Qwen Code

```yaml
- name: qwen_code_tls_corporate_proxy
  category: transient_error
  severity: medium
  match:
  - UNABLE_TO_GET_ISSUER_CERT_LOCALLY
  - UNABLE_TO_VERIFY_LEAF_SIGNATURE
  - unable to get local issuer certificate
  action: print_hint
  message: TLS interception by a corporate proxy. Set NODE_EXTRA_CA_CERTS to the corporate root CA bundle path.
```
```yaml
- name: qwen_code_oauth_device_flow_network
  category: blocking_error
  severity: medium
  match:
  - 'Device authorization flow failed: fetch failed'
  action: print_hint
  message: Qwen OAuth device flow failed to reach the OAuth endpoint (proxy / TLS). Switch to API Key or Coding Plan via /auth, or set qwen --proxy <url>.
```

```yaml
- name: qwen_code_mcp_addr_in_use
  category: blocking_error
  severity: high
  match:
  - EADDRINUSE
  action: stop
  message: 'MCP server failed to bind: another process owns the port. Stop the colliding process or change the MCP server''s port.'
```
```yaml
- name: qwen_code_exit_codes_fatal
  category: blocking_error
  severity: high
  match:
  - FatalAuthenticationError
  - FatalInputError
  - FatalSandboxError
  - FatalConfigError
  - FatalTurnLimitedError
  action: stop
  message: Qwen Code CLI printed a fatal error (FatalAuthenticationError / FatalInputError / FatalSandboxError / FatalConfigError / FatalTurnLimitedError). Inspect logs; manual fix required.
```

### Hermes

```yaml
- name: hermes_non_retryable_fallback
  category: tool_error
  severity: medium
  match:
  - non-retryable error
  action: print_hint
  message: Hermes classified a 429 as non-retryable on a fallback attempt (the chain was exhausted). Surface the upstream provider error and stop.
```

```yaml
- name: hermes_api_call_failed_after_retries
  category: transient_error
  severity: medium
  # Observed 2026-07-27 inside a `╭─ Hermes ─╮` box, pane left dead after it:
  #   "API call failed after 3 retries: HTTP 529: The server cluster is currently under high load.
  #    Please retry after a short wait and thank you for your patience. (2064) (529)"
  # STRUCTURE not token: this is Hermes' own EXHAUSTED-native-retry banner ("failed after N retries"),
  # so native_retry.py's observe window does NOT apply — the client has already given up and the pane
  # sits idle forever. Anchored on the complete banner sentence and on the provider's complete
  # sentence, never on a bare '529' / 'high load' (those appear in agent prose — see the 2026-07-17
  # incident rule above). Two alternatives so a line-wrapped screen still matches on one of them.
  regex: true
  match:
  - '\bAPI call failed after \d+ retr(?:y|ies)\b'
  - '\bThe server cluster is currently under high load\b'
  action: retry_with_backoff
  # Deliberately NOT the house 30s/2m/5m/3h/6h/12h ladder: a 529 is an upstream capacity blip that
  # clears in minutes, so the tail stays in minutes/hours instead of jumping to 3h after the 3rd try.
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 15m
  - 45m
  - 3h
  send_text: 'continue

    '
  message: Hermes exhausted its own retries on an upstream 529 (server cluster under high load). Transient — resume the pane with backoff.
```

```yaml
# MUST stay ABOVE hermes_turn_stalled_no_reply: it is the ONE branch of the same "⚠️ No reply:"
# family that a `continue` cannot fix (the operator has to change model/context size), and first
# hit wins within a file.
- name: hermes_no_reply_context_too_small
  category: blocking_error
  severity: high
  regex: true
  match:
  - '\bthe local model.s context window was too small to finish\b'
  action: stop
  message: Hermes stopped — the local (ollama) model's context window is too small to finish the turn. A nudge cannot fix it; raise num_ctx or use a larger model.
```

```yaml
- name: hermes_turn_stalled_no_reply
  category: transient_error
  severity: medium
  # Hermes' OWN "the turn ended without a usable reply" family. run_agent.py
  # _format_turn_completion_explanation() renders one of these as the turn's final_response, so it
  # shows up as ordinary assistant text inside the `╭─ ⚕ Hermes ─╮` box and the pane then sits idle
  # forever. Hermes literally prescribes the remedy in the message ("Send `continue` to keep going"),
  # which is exactly what this engine types. Covered reasons: budget_exhausted,
  # max_iterations_reached, error_near_max_iterations, all_retries_exhausted_no_response,
  # empty_response_exhausted, partial_stream_recovery, fallback_prior_turn_content,
  # interrupted_during_api_call, pending_tool_result — plus the max-iteration summary path in
  # agent/chat_completion_helpers.py.
  # STRUCTURE not token: the banner is anchored at line start behind its ⚠ glyph (⚠ = U+26A0, the
  # optional ️ is the emoji variation selector Hermes emits), and every other entry is a
  # COMPLETE Hermes sentence — never a bare word like 'exhausted' or 'iteration limit', both of
  # which appear constantly in agent prose about scheduler/budget code.
  regex: true
  match:
  - '^\s*(?:[⚠✗✖×!]️?\s*)?No reply:\s'
  - '\bthe per-turn iteration/cost budget was exhausted\b'
  - '\bthe maximum tool-iteration limit was reached before a\b'
  - '\ban error occurred near the iteration limit before a final\b'
  - '\ball API retries were exhausted before a response was\b'
  - '\bthe model returned empty content after retries and any\b'
  - '\bstreaming stopped early and only a partial response was\b'
  - '\bthe turn stopped while a tool result was still pending\b'
  - '^\s*[⚠✗✖×!]️?\s*Reached maximum iterations \(\d+\)'
  - '\bI reached the (?:iteration limit and couldn.t generate a summary|maximum iterations \(\d+\) but couldn.t summarize)\b'
  action: retry_with_backoff
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 15m
  - 45m
  - 3h
  send_text: 'continue

    '
  message: Hermes ended a turn with no usable reply (iteration/cost budget exhausted, retries exhausted, partial stream, pending tool result…). Hermes' own guidance is to send `continue` — nudge with backoff.
```

### Kimi
```yaml
- name: kimi_native_retry_banner
  category: transient_error
  match:
  - 'Retrying after rate limit · attempt'
  - 'Retrying after server error · attempt'
  - 'Retrying after timeout · attempt'
  - 'Retrying after connection issue · attempt'
  - 'Retrying after empty response · attempt'
  action: retry_with_backoff
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: Kimi CLI native-retry banner (the CLI is already retrying). Native-retry awareness owns the observe window; do not pre-empt.
```

```yaml
- name: kimi_provider_rate_limit_overloaded
  category: transient_error
  # STRUCTURE not token. Kimi frames provider faults as `Error: [provider.<code>] <http> <text>` on
  # its own line (followed by the /export-debug-zip hint) and then simply ENDS THE TURN — no
  # `Retrying after rate limit · attempt` banner, so kimi_native_retry_banner never claims it and
  # (until 2026-08-10) nothing else did either: pane 267576cdfcfd sat idle after a cargo check. The
  # generic rate_limit_or_quota_pressure rule does NOT cover it — its `\brate limit\b` needs a space,
  # the code is `rate_limit`. The framed label at line start IS the discriminator: bare "429 the
  # engine is currently overloaded" is prose, and a leading `#` (a code comment, or this repo's own
  # docs quoting the banner) must never match. The gutter/glyph prefix keeps a boxed repaint matching.
  #   Error: [provider.rate_limit] 429 The engine is currently overloaded, please try again later
  regex: true
  match:
  - '^[\s│|]*(?:[⚠✗✖×!●◍]\s*)?Error:\s*\[provider\.(?:rate_limit|overloaded)\]'
  action: retry_with_backoff
  retry_schedule:
  - 30s
  - 2m
  - 5m
  - 15m
  - 45m
  send_text: continue
  message: Kimi provider rate-limit/overload (429 upstream) that ended the turn with no native retry banner. No reset clock — short backoff ladder, not a limit.
```

```yaml
- name: kimi_cache_expired_panel
  category: transient_error
  # STRUCTURE not token. Kimi parks a blocking cost menu after a long idle ("Cache expired — the next
  # message re-sends the entire history at full price") and will not send anything until an option is
  # picked. cli_quirks answers it with Enter on "Compact and continue"; this rule owns the follow-up
  # word, so the turn actually resumes after the compaction. Both patterns are line-anchored panel
  # shapes — an agent discussing cache expiry in prose does not match.
  regex: true
  match:
  - '^[\s│|]*(?:[⚠✗✖×!●•◍◆▲]\s*)?Cache expired\b[^\n]*re-sends the entire history'
  - '^[\s│|]*[›❯>▸▶➤]\s*Compact and continue\b'
  action: retry_with_backoff
  retry_schedule:
  - 1m
  - 5m
  - 15m
  send_text: continue
  message: Kimi cache-expired panel — answered with "Compact and continue", then nudged once the pane is idle again.
```

```yaml
- name: kimi_max_request
  category: transient_error
  match:
  - Your account reached max request
  action: retry_with_backoff
  retry_schedule:
  - 1m
  - 2m
  - 5m
  message: Kimi max-request quota hit — backing off.
  send_text: continue
```

```yaml
- name: kimi_invalid_api_key
  category: blocking_error
  match:
  - The API Key appears to be invalid or may have expired
  - Invalid Authentication
  - incorrect API KEY
  - Authorization failed. Please check your API key.
  action: stop
  message: Kimi API key invalid or expired — user action required.
```
```yaml
- name: kimi_membership_unverified
  category: blocking_error
  match:
  - We're unable to verify your membership benefits at this time
  action: retry_with_backoff
  retry_schedule:
  - 1m
  - 5m
  - 15m
  message: Kimi membership verification failed — transient, retrying.
  send_text: continue
```
```yaml
- name: kimi_client_whitelist
  category: blocking_error
  match:
  - Kimi For Coding is currently only available for Coding Agents
  action: stop
  message: Kimi For Coding not permitted for this client type.
```
```yaml
- name: kimi_account_terminated
  category: blocking_error
  match:
  - Access terminated
  action: stop
  message: Kimi account terminated.
```
```yaml
- name: kimi_content_filter
  category: tool_error
  match:
  - 'content_filter: The request was rejected because it was considered high risk'
  - content_filter
  action: stop
  message: Kimi content policy rejection.
```
```yaml
- name: kimi_empty_api_response
  category: transient_error
  match:
  - The API returned an empty response.
  - The API returned a response containing only thinking content
  - stream was interrupted or the output token budget was exhausted
  action: retry_with_backoff
  retry_schedule:
  - 10s
  - 30s
  - 2m
  message: Kimi returned empty response — retrying.
  send_text: continue
```

```yaml
- name: kimi_llm_not_set
  category: blocking_error
  match:
  - LLM not set. Please run /login first.
  - LLM is not set
  - LLM provider configuration not found.
  action: stop
  message: Kimi LLM not configured — user must /login.
```
