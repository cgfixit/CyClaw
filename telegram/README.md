# `telegram/` — out-of-band notify/chat channel

Default-off Telegram Bot API adapter, running as `python -m telegram.cli`
outside core imports (I6). Chat reaches answers only via loopback
`POST /query`, retaining sanitizer, rate limits, routing, and audit.

Architecture, phase gates (T1–T4), and threat-model obligations live in
[`docs/channels/TELEGRAM_DESIGN.md`](../docs/channels/TELEGRAM_DESIGN.md) —
that document is the authority; this file is the in-tree map.

## Modules

| Module | Role |
|---|---|
| `cli.py` | `status` / `test` / `send` (T1) / `poll` (T2); `poll-plist` / `health-plist` (Darwin), `poll-task` / `health-task` (Windows). Generators never register/load jobs; keystore wrappers keep tokens out of artifacts. |
| `config.py` | Loads the `telegram:` block; `bot_token_env` names the env var holding the token — the token itself never appears in config. |
| `client.py` | Bot API HTTP client (outbound `sendMessage`, long-poll `getUpdates`); ignores ambient `HTTP(S)_PROXY`. |
| `runner.py` | `send_notify` (T1) and `poll_forever` (T2) orchestration, allowlist enforcement. A fatal bridge error partway through a batch still persists the offset of the updates already handled (`acked_offset`, #1821), so a restart retries only the failed update, and not even that one once part of its reply was delivered (#1873). |
| `ratelimit.py` | Channel-side op budget, separate from the gate's per-IP limiter. |
| `media.py` | T4 media staging (default off); writes only through the existing `agentic/fsconnect` write path. |
| `state.py` | Long-poll offset persistence and per-chat T3 hybrid-confirm session state (default off). Never stores bot tokens or message text. |
| `selftest.py` | Pre-flight checks behind `telegram test`. |

## Consent boundaries that matter

- Only allowlisted `chat_id`s are ever answered (`allowed_chat_ids`).
- T3 hybrid-confirm (`allow_hybrid_confirm`, default off) is the **only** way
  chat text can set `user_confirmed_online`, and only via the exact
  `/online on <grok|claude>` command — the core triple gate (I3) remains the
  final authority. This command works only in private chat and grants one
  next query message a provider-specific confirmation, expiring after
  `hybrid_confirm_ttl_sec`; it does not enable persistent online mode.
- T4 attachment staging requires a private-chat `/save --confirm <reason>`
  caption and the configured media/fsconnect gates. It uses fsconnect's
  writer, including that writer's refusal of Windows writes.
- With `auth.enabled`, `telegram.query.api_key_env` must name an environment
  variable containing a CyClaw device token authorized for `/query`.
  `CYCLAW_API_KEY` authorizes ops routes and does not replace that token.
- Exit codes match `sync`/`agentic`: `0` ok · `2` failed · `3` env/config.

## Related

- macOS token storage (Keychain wrapper): [`macos/README.md`](../macos/README.md)
- Threat-model amendment covering this channel: `docs/THREAT_MODEL.md`
