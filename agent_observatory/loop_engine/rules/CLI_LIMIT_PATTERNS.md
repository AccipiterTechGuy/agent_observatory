# CLI Limit Patterns

Human-editable pattern file for CLI Guard.

Purpose:
- Store known session-limit, usage-limit, and quota-limit variants.
- Add new wording here when a CLI changes its limit message.
- The supervisor should read all fenced `yaml` blocks from this file at runtime.
- Session limits are handled separately from normal transient errors.

## STRUCTURE, NOT TOKEN (2026-07-17 rules audit)

See the table in `CLI_ERROR_PATTERNS.md`. A limit banner names **which** limit and, when it can,
**when it comes back** — match that shape, not the word "limit" or "resets". Patterns are tested one
screen line at a time, `^`/`$` anchor to real line boundaries, and `enabled: false` switches a rule
off without deleting it.

Rule notes:
- `send_text:` is a **fallback**. The engine actually types the operator-configured
  `loop_engine.continue_word` (default `continue`, allowlist only).
- If an exact reset time exists, wait until that time plus safety buffer.
- If a relative reset duration exists, parse it and wait until that duration has passed plus safety buffer.
- If no reset time exists, use long retry schedule:
  - 3h
  - 6h
  - 12h

```yaml
- name: individual_quota_reached_relative_reset
  category: session_limit
  severity: high
  # STRUCTURE not token: the old ANY-list fired on "upgrade options" or a bare "Error ID:" alone.
  # match_mode ALL — the antigravity banner always carries both halves.
  regex: true
  match_mode: all
  match:
    - '\bIndividual quota reached\b'
    - '\bResets in\b'
  action: wait_relative_reset_then_continue
  relative_reset_patterns:
    - "Resets in {duration}"
    - "resets in {duration}"
  duration_formats:
    - "118h22m23s"
    - "3h"
    - "6h"
    - "12h"
    - "1h30m"
    - "45m"
  safety_buffer_minutes: 3
  send_text: "continue\n"
  message: "Individual quota reached. Wait for the full reset duration plus safety_buffer_minutes, then continue."
```

```yaml
- name: session_limit_with_clock_reset
  category: session_limit
  severity: high
  # STRUCTURE not token. The old list contained the bare word "resets" — which matches essentially
  # any screen — plus bare "session limit" / "usage limit" / "try again later". This is the GENERIC
  # fallback; the exact per-CLI banners live in the "Per-CLI rules" section below and are the ones
  # that should normally fire. A limit banner is "<some limit> ... resets <clock>" on one line.
  # SPECIFIC BEFORE GENERIC: these patterns deliberately do NOT swallow the per-CLI banners below
  # (Claude's "You have hit your session limit, resets 10:50pm Europe/Athens" has no "limit resets
  # at" phrase and no banner glyph, so it falls through to
  # `claude_code_session_limit_with_clock_reset`, which owns its own reset templates). Precedence is
  # document order, so a generic rule must stay narrow enough to leave the specific one reachable.
  regex: true
  match:
    - '\b(?:limit|quota|usage) resets (?:at |on )\d'
    - '\busage resets at\b'
    - '^\s*[⚠✗✖×!]\s*.*\b(?:session|usage) limit\b[^\n]{0,80}\bresets?\b'
  action: wait_until_reset_then_continue
  reset_time_patterns:
    - "resets {time} ({timezone})"
    - "resets at {time} ({timezone})"
    - "resets {time} {timezone}"
    - "resets at {time} {timezone}"
    - "limit resets at {time} ({timezone})"
    - "usage resets at {time} ({timezone})"
    - "resets {time}"
    - "resets at {time}"
  safety_buffer_minutes: 3
  send_text: "continue\n"
  message: "Session limit detected with reset time. Wait until reset time plus safety_buffer_minutes, then continue."
```

```yaml
- name: session_limit_no_reset_time
  category: session_limit
  severity: high
  # STRUCTURE not token: bare "limit reached" / "try again later" / "usage limit" matched agent prose
  # and scrolled test output. A limit banner names WHICH limit, in the CLI's own banner form.
  #
  # NO-RESET-TIME is part of the structure, not just the name. Every pattern carries the negative
  # lookahead `(?![^\n]*\b(?:resets?|try again at)\b)` so a banner that DOES print a reset clock falls through to the
  # wait-for-reset rules instead of being served a blind 3h/6h/12h backoff. Without it this rule
  # (earlier in document order) swallowed Claude's
  #   "You have hit your session limit, resets 10:50pm Europe/Athens"
  # and would have waited 3 hours instead of until 10:53pm.
  regex: true
  match:
    - '^\s*[⚠✗✖×!]\s*.*\b(?:session|usage|daily|weekly|message) limit reached\b(?![^\n]*\b(?:resets?|try again at)\b)'
    - "\\bYou(?:'ve| have|’ve) (?:hit|reached) your (?:session|usage|daily|weekly|message) limit\\b(?![^\\n]*\\b(?:resets?|try again at)\\b)"
    - '\b(?:session|usage|daily|weekly|message) limit reached\b[^\n]{0,60}\btry again later\b(?![^\n]*\b(?:resets?|try again at)\b)'
    - '\bAPI Error:\s*429\b[^\n]{0,80}\busage limit\b(?![^\n]*\b(?:resets?|try again at)\b)'
  action: delayed_limit_retry
  retry_schedule:
    - 3h
    - 6h
    - 12h
  send_text: "continue\n"
  message: "Session/usage limit detected without reset time. Use long retry schedule."
```

```yaml
- name: quota_limit_with_reset_text
  category: session_limit
  severity: high
  # STRUCTURE not token: bare "reset in" / "resets in" matched almost anything. match_mode ALL —
  # a quota banner states BOTH that the quota is gone AND when it comes back.
  regex: true
  match_mode: all
  match:
    - '\b(?:quota (?:reached|exceeded)|usage quota (?:reached|exceeded))\b'
    - '\b(?:resets? in|quota resets|try again in)\b'
  action: wait_relative_or_clock_reset_then_continue
  relative_reset_patterns:
    - "Resets in {duration}"
    - "resets in {duration}"
    - "reset in {duration}"
    - "try again in {duration}"
  reset_time_patterns:
    - "resets at {time} ({timezone})"
    - "quota resets at {time} ({timezone})"
    - "resets at {time}"
    - "quota resets at {time}"
  safety_buffer_minutes: 3
  send_text: "continue\n"
  message: "Quota limit detected. Parse reset time/duration if available, then continue after reset."
```

```yaml
- name: model_limit_reached
  category: session_limit
  severity: high
  # STRUCTURE not token — this rule can STOP for a human. Bare "Models tab" / "switch models" /
  # "upgrade options" fire on any UI hint text or agent prose about model choice.
  regex: true
  match:
    - '\bmodel (?:usage )?(?:limit|quota) (?:reached|exceeded|hit)\b'
    - "\\bYou(?:'ve| have|’ve) reached (?:the|your) (?:limit|quota) for this model\\b"
    - '^\s*[⚠✗✖×!]\s*.*\bmodel (?:limit|quota)\b'
  action: wait_or_stop_for_manual_model_change
  retry_schedule:
    - 3h
    - 6h
    - 12h
  send_text: "continue\n"
  message: "Model-specific limit reached. Wait if reset time exists, otherwise user may need to switch model or upgrade."
```

```yaml
- name: plan_or_subscription_limit
  category: session_limit
  severity: high
  # STRUCTURE not token: bare "cap reached" / "upgrade options" / "upgrade your plan" are marketing
  # and prose strings, not evidence that THIS session is blocked.
  regex: true
  match:
    - '\b(?:plan|subscription) limit (?:reached|exceeded)\b'
    - '\busage cap (?:reached|exceeded)\b'
    - '\bupgrade your plan to (?:continue|keep going|resume)\b'
    - '^\s*[⚠✗✖×!]\s*.*\b(?:plan|subscription) limit\b'
  action: delayed_limit_retry
  retry_schedule:
    - 3h
    - 6h
    - 12h
  send_text: "continue\n"
  message: "Plan/subscription usage cap detected. Use long retry schedule or manual plan/model change."
```


---

## Per-CLI rules (sourced — see CLI_LIMITS_RESEARCH.md, verified 2026-06-27)

### Claude Code
```yaml
- name: claude_code_session_limit_with_clock_reset
  category: session_limit
  severity: high
  # The banner this rule exists for (pane 0ba06a0ce106, 2026-07-18):
  #   You have hit your session limit, resets 10:50pm Europe/Athens
  # Both contractions matter — Claude's UI renders the ASCII apostrophe ' and the typographic ’, and
  # the expanded "You have" form appears too. The reset is an IANA zone here, not a UTC offset, so
  # `resets {time} {timezone}` is listed FIRST and timeparse resolves named zones via zoneinfo.
  # ONE send: no retry_schedule ⇒ DEFAULT_MAX_RETRIES_NO_SCHEDULE (1). Reset + 3 min safety buffer.
  regex: true
  match:
  - "\\bYou(?:'ve| have|’ve) hit your (?:session|weekly|Opus|5-hour) limit\\b"
  - "\\bYou(?:'ve| have|’ve) reached your (?:session|weekly|Opus) limit\\b"
  action: wait_until_reset_then_continue
  reset_time_patterns:
  - resets {time} {timezone}
  - resets {time} ({timezone})
  - resets at {time} {timezone}
  - resets {day} {time}
  - resets {time}
  safety_buffer_minutes: 3
  send_text: continue
  message: Claude Code session/weekly/Opus limit hit. Reset is shown as a local clock with a zone (e.g. "resets 10:50pm Europe/Athens", "resets 3:45pm" or "resets Mon 12:00am"); wait until that wall-clock time plus the 3-minute safety buffer, then send the keep-going word exactly once.
```
```yaml
- name: claude_code_credit_balance_low
  category: session_limit
  severity: high
  match:
  - Credit balance is too low
  action: stop
  message: Anthropic Console prepaid-credit balance exhausted. Add credits at platform.claude.com/settings/billing before resuming.
```
```yaml
- name: claude_code_1m_context_entitlement
  category: session_limit
  severity: high
  match:
  - Usage credits required for 1M context
  action: print_hint
  message: Selected model requires metered usage credits for 1M context. Run /usage-credits or switch via /model to the standard-context variant.
```
```yaml
- name: claude_code_plan_model_unavailable
  category: session_limit
  severity: high
  # STRUCTURE not token: the bare fragment 'Model "' matched any line quoting a model name — which
  # every /model picker, every config dump and half of this repo's own output does.
  regex: true
  match:
  - '\bClaude Opus is not available with the Claude Pro plan\b'
  - '\bModel "[^"\n]+" is restricted by your organization''s settings'
  action: wait_or_stop_for_manual_model_change
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: Active plan or organization does not include the selected model. Pick a different model via /model, or ask admin / upgrade.
```

### Codex CLI
```yaml
- name: codex_cli_session_limit_with_clock_reset
  category: session_limit
  severity: high
  # STRUCTURE not token: the "5h limit:" / "Weekly limit:" labels are already banner structure (a
  # label at the head of codex's limit line). The sentence forms now cover every contraction codex
  # renders — "You've" / "You’ve" / "You have" — which is what the live 4:43 PM banner used.
  regex: true
  match:
  - '\b5h limit:'
  - '\bWeekly limit:'
  - "\\bYou(?:'ve| have|’ve) hit your usage limit\\b"
  - '\busage limit\. Upgrade to Plus\b'
  action: wait_until_reset_then_continue
  reset_time_patterns:
  - (resets {time})
  - (resets {time} on {date})
  - try again at {long_date} {time}
  - try again at {time}
  safety_buffer_minutes: 3
  send_text: continue
  message: Codex CLI session / weekly / plan usage limit reached. Reset is shown as a clock in user-local timezone, e.g. "(resets 22:41)" or "(resets 17:41 on 1 Jul)", or long-form "try again at Jul 19th, 2026 10:27 AM". Wait until that wall-clock time plus safety buffer, then continue.
```
```yaml
- name: codex_cli_5h_window_status_line
  category: session_limit
  severity: medium
  match:
  - '5h limit:'
  - '[░░░░░░░░░░░░░░░░░░░░]'
  action: print_hint
  message: Codex CLI /status panel shows remaining 5-hour rolling allowance. Watch for "(resets HH:MM)" — that clock is the next window boundary.
```

### opencode
```yaml
- name: opencode_zen_free_tier_limit
  category: session_limit
  severity: high
  match:
  - Free usage exceeded, subscribe to Go
  - Free limit reached
  - FreeUsageLimitError
  action: delayed_limit_retry
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: OpenCode Zen free-tier rate limit hit. User can subscribe to OpenCode Go (https://opencode.ai/go) to keep going. No reset timestamp is emitted — fall back to the long retry schedule.
```
```yaml
- name: opencode_zen_go_limit_with_retry_after
  category: session_limit
  severity: high
  match:
  - GoUsageLimitError
  - usage limit reached. It will reset in
  - Go limit reached
  action: wait_relative_reset_then_continue
  relative_reset_patterns:
  - It will reset in {duration}
  duration_formats:
  - 1 day 2 hours
  - 2 days
  - 3 hours 15 minutes
  - 45 minutes
  - less than a minute
  source_of_duration: Retry-After HTTP header (seconds)
  safety_buffer_minutes: 3
  send_text: continue
  message: 'OpenCode Zen / Go plan usage limit hit. The reset time is read from the upstream Retry-After header (seconds) and rendered in source as one of: "N day[s] [H hour[s]]", "H hour[s] [M minute[s]]", "M minute[s]", or "less than a minute". Wait for the parsed duration plus safety buffer, then continue.'
```
```yaml
- name: opencode_subscription_quota_429
  category: session_limit
  severity: high
  match:
  - subscription-quota
  - Subscription-quota
  - GoUsageLimitError
  action: delayed_limit_retry
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: opencode currently retries subscription-quota 429s and burns the user's quota window (opencode#32120). Treat as a session limit, not a transient 429 — use the long retry schedule or stop and let the user switch plan.
```

### Antigravity
```yaml
- name: antigravity_individual_quota_relative_reset
  category: session_limit
  severity: high
  regex: true
  match_mode: all       # STRUCTURE: the banner carries BOTH halves — never either one alone
  match:
  - '\bIndividual quota reached\b'
  - '\bResets in\b'
  action: wait_relative_reset_then_continue
  relative_reset_patterns:
  - Resets in {duration}
  duration_formats:
  - 5h
  - 118h22m23s
  - 1h30m
  - 45m
  safety_buffer_minutes: 3
  send_text: continue
  message: Antigravity individual quota reached (5h sprint / weekly baseline). Wait the parsed Resets-in duration plus safety buffer, then continue.
```
```yaml
- name: antigravity_starter_quota_no_reset
  category: session_limit
  severity: high
  match:
  - (Antigravity Starter Quota)
  action: delayed_limit_retry
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: Antigravity Starter Quota label with no reset time. Use long retry schedule.
```

### Gemini CLI
```yaml
- name: gemini_cli_usage_limit_clock_reset
  category: session_limit
  severity: high
  match:
  - Usage limit reached for
  - Access resets at
  action: wait_until_reset_then_continue
  reset_time_patterns:
  - Access resets at {time} {timezone}
  - Access resets at {time}
  safety_buffer_minutes: 3
  send_text: continue
  message: Gemini CLI usage limit reached with an absolute clock reset. Wait until the printed time plus safety buffer, then continue.
```
```yaml
- name: gemini_cli_resource_exhausted_429
  category: session_limit
  severity: high
  # STRUCTURE not token: 'code: 429' as a bare substring also matched prose and JSON snippets an
  # agent was merely reading. The rest are full Google API sentences and are already structural.
  regex: true
  match:
  - '\bRESOURCE_EXHAUSTED\b'
  - '\bResource has been exhausted \(e\.g\. check quota\)'
  - '\bYou have exhausted your daily quota on this model\b'
  - '\bYou exceeded your current quota, please check your plan and billing details\b'
  - '\bQuota exceeded for metric:\s*\S'
  - '"code"\s*:\s*429\b'
  action: delayed_limit_retry
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: Gemini CLI 429 / RESOURCE_EXHAUSTED daily quota. No explicit reset time; RPD resets at midnight Pacific, so use long backoff (or wait to 00:00 PT).
```
```yaml
- name: gemini_cli_pro_daily_then_flash
  category: session_limit
  severity: high
  # STRUCTURE not token: bare 'quota limit' / 'continue with the fallback model' matched prose.
  regex: true
  match:
  - '\bYou have reached your daily gemini\b'
  - '\bPlease submit a new query to continue with the Flash model\b'
  - '\bdaily \S* ?quota limit (?:reached|exceeded)\b'
  action: wait_or_stop_for_manual_model_change
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: Gemini CLI Pro-model daily limit; CLI offers Flash fallback (known to loop in some versions). Wait for reset or switch model manually.
```

### Hermes
```yaml
- name: hermes_usage_limit_or_billing
  category: session_limit
  severity: high
  # STRUCTURE not token: bare '402' matched any number containing 402 (a token count, a line number,
  # a port); bare 'billing'/'spend limit' matched prose.
  regex: true
  match:
  - '\busage_limit_reached\b'
  - '\bHTTP\s*(?:/\d\.\d\s+)?402\b'
  - '\bAPI\s+Error:\s*402\b'
  - '"status"\s*:\s*402\b'
  - '\b(?:monthly )?spend(?:ing)? limit (?:reached|exceeded)\b'
  action: delayed_limit_retry
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: Hermes hit an upstream usage/quota (Codex usage_limit_reached) or 402 billing/spend limit. No native reset timer; long backoff or manual fix.
```

```yaml
- name: hermes_provider_plan_quota_exhausted
  category: session_limit
  severity: high
  # Observed 2026-07-27 on a hermes pane, MiniMax as the provider:
  #   "API call failed after 3 retries: HTTP 429: Token Plan usage limit reached: Upgrade your
  #    Token Plan or purchase Credits for more usage. (2056)"
  # MUST live in the LIMIT file, not the error file: it wears an "API call failed after N retries"
  # jacket that hermes_api_call_failed_after_retries (transient, 30s/2m/5m) would otherwise claim —
  # and hammering `continue` at a dead quota window is exactly the token-burn shape this engine has
  # been bitten by twice. LIMIT precedence puts the long ladder in front of the fast one.
  # The window is a ROLLING one (MiniMax refills its 5h bucket; `mmx quota show` has the real clock,
  # which never appears on screen) — so this is a fallback ladder, NOT an armed reset schedule, and
  # it is tuned to hours rather than the 3h/6h/12h billing-cap ladder above.
  # STRUCTURE not token: the provider's complete sentence, or a 429 in a status position followed by
  # a usage-limit sentence. Never a bare 'usage limit' / 'credits' (both are ordinary agent prose).
  regex: true
  match:
  - '\bToken Plan usage limit reached\b'
  - '\bUpgrade your Token Plan or purchase Credits\b'
  - '\bHTTP\s*(?:/\d\.\d\s+)?429\s*:\s*[^\n]*\busage limit reached\b'
  action: delayed_limit_retry
  retry_schedule:
  - 45m
  - 2h
  - 4h
  - 8h
  send_text: continue
  message: Provider plan/token quota exhausted through Hermes (e.g. MiniMax "Token Plan usage limit reached"). Rolling window — wait hours, then continue. Check `mmx quota show` for the real reset.
```

### Grok
```yaml
- name: grok_credits_or_monthly_spend_limit
  category: session_limit
  severity: high
  match:
  - used all available credits
  - reached its monthly spending limit
  - purchase more credits or raise your spending limit
  action: delayed_limit_retry
  retry_schedule:
  - 3h
  - 6h
  - 12h
  send_text: continue
  message: xAI Grok credit/monthly-spend cap (429). No reset timer printed; this is a billing cap — long backoff but likely needs manual credit top-up.
```

### Kimi
```yaml
- name: kimi_tpd_rate_limit
  category: session_limit
  match:
  - request reached organization TPD rate limit
  - request reached TPD rate limit
  action: delayed_limit_retry
  reset_window: daily_rolling
  retry_schedule:
  - 1h
  - 6h
  - 12h
  message: Kimi daily token quota (TPD) exhausted — wait for daily reset.
  send_text: continue
```
```yaml
- name: kimi_5h_period_limit
  category: session_limit
  match:
  - You've reached your usage limit for this period
  action: delayed_limit_retry
  reset_window: 5h_rolling
  retry_schedule:
  - 1h
  - 2h
  - 5h
  message: Kimi 5-hour token window exhausted — wait for window to reset.
  send_text: continue
```
```yaml
- name: kimi_weekly_7day_limit
  category: session_limit
  severity: high
  # STRUCTURE not token: Kimi prints this one as an auth error, not a rate limit —
  # "Error: [provider.auth_error] 403 You've reached your weekly (7-day) usage limit. Your quota will
  # reset when the current 7-day window ends." Neither `provider.auth_error` nor a bare 403 may be
  # matched on their own (every real auth failure carries them); the WHICH-limit half is the signal.
  #
  # Two alternates because the banner WRAPS and matching is line-scoped: at the pane width seen on
  # 2026-09-09 the break fell after "will reset when the", leaving both fragments intact on their own
  # lines. A narrower pane that splits one of them still hits the other.
  #
  # ACTION IS `stop`, not delayed_limit_retry, and that is the whole point of the rule: the window is
  # a 7-day one with NO clock printed, so a 1h/6h/12h backoff would wake into the same 403 and the
  # run would sit "retrying" for days. Stop, surface it, let the operator decide (wait it out, buy
  # extra usage, or re-fit the card to another CLI). Typing `continue` by hand does not help either —
  # the quota is gone until the window rolls.
  match:
  - weekly (7-day) usage limit
  - current 7-day window ends
  action: stop
  reset_window: weekly_7day_rolling
  message: Kimi weekly (7-day) usage quota exhausted (403 provider.auth_error). No reset clock is printed — do not retry; wait for the 7-day window to roll, buy extra usage, or move the card to another CLI.
```
```yaml
- name: kimi_monthly_limit
  category: session_limit
  match:
  - You've reached kimi monthly usage limit
  action: delayed_limit_retry
  reset_window: monthly
  retry_schedule:
  - 3h
  - 6h
  - 12h
  message: Kimi monthly usage limit reached — wait for next billing cycle.
  send_text: continue
```
```yaml
- name: kimi_billing_cycle_limit
  category: session_limit
  match:
  - You've reached your usage limit for this billing cycle
  action: delayed_limit_retry
  reset_window: billing_cycle
  retry_schedule:
  - 3h
  - 6h
  - 12h
  message: Kimi billing-cycle limit reached — wait for next cycle.
  send_text: continue
```
```yaml
- name: kimi_quota_exceeded
  category: session_limit
  match:
  - exceeded_current_quota_error
  - Insufficient balance
  action: stop
  reset_window: manual_recharge
  message: Kimi account balance exhausted — recharge required, do not retry.
```
```yaml
- name: kimi_no_usage_data
  category: session_limit
  match:
  - No usage data available.
  - Usage is available on Kimi Code platform only.
  - Usage endpoint not available. Try Kimi for Coding.
  action: print_hint
  message: Kimi usage data unavailable — check provider config.
```
