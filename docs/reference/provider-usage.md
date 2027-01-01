# Provider usage protocols

Provider behavior checked on 2026-11-19 and 2026-11-20 against the revisions and
schemas below. Automated checks use isolated profiles, subprocesses, and reply fixtures.

## Claude Code subscription

The Claude adapter uses `GET https://api.anthropic.com/api/oauth/usage` with a bearer
OAuth access token and `anthropic-beta: oauth-2025-04-20`. It reads the overall five-hour
and weekly windows and model-specific weekly windows. The app uses `user:profile` OAuth
access. An inference-only token cannot supply profile access. The endpoint and credential
format are observed from CodexBar, so compatibility depends on Claude Code and Anthropic's
service behavior. [Claude Code authentication](https://code.claude.com/docs/en/authentication)
[CodexBar adaptation and revision](../../THIRD_PARTY_NOTICES.md)

Agent mode checks `claudeAiOauth` in the selected profile, including `expiresAt` in epoch
milliseconds and the `scopes` list. A custom profile uses its exact `.credentials.json`.
On macOS, the native lookup is limited to the login user's default profile with both
Claude directory overrides unset. It uses the service `Claude Code-credentials` and sets
`kSecUseAuthenticationUI` to `kSecUseAuthenticationUIFail`. If macOS requires a prompt, the
adapter reports the denial. Multiple matches are ambiguous and require another credential
source. Expired credentials require renewal in Claude Code. [Apple Security constant](https://developer.apple.com/documentation/security/ksecuseauthenticationuifail)

## Codex subscription

Codex CLI 0.170.0's generated protocol was checked offline. The adapter starts
`codex app-server --listen stdio:// -c analytics.enabled=false` and sends `initialize`
with `experimentalApi: false`, `requestAttestation: false`, and
`explicitGatewayOauth: true`. After `initialized`, it sends `account/rateLimits/read`
with `excludeResetCreditDetails: true`. It reads `rateLimitsByLimitId` when present and
can interpret the legacy `rateLimits` reply. A nonempty `accountId` and the selected
profile scope the saved snapshot. If `accountId` is missing or empty, any quota snapshot
is saved with an unknown identity. [Pinned account protocol](https://github.com/openai/codex/blob/29eb79e9866b3262a777fdf8195c1b9e63684c91/codex-rs/app-server-protocol/src/protocol/v2/account.rs)
[Pinned request processor](https://github.com/openai/codex/blob/29eb79e9866b3262a777fdf8195c1b9e63684c91/codex-rs/app-server/src/request_processors/account_processor.rs)

The running server inherits the user's `CODEX_HOME` and configuration. It can load
plugins and refresh its existing sign-in as part of normal Codex startup and account
access. The version probe and app-server exchange share a 20-second budget.

## Antigravity

Ringleader reads Antigravity quota in two ways:

1. **On-demand (`agy usage --json`)** in `ringleader/usage/antigravity_subscription.py` when
   `usage.antigravity_auth` is `agent`. It spawns `agy usage --json` with stdin closed,
   `REPORT_CREDENTIALS` removed from the environment, `HOME` set to the selected home when
   configured, a 20-second deadline and bounded stdout/stderr, killing and reaping the child on
   timeout or signal. Requires `agy` 1.6.2 or newer. Only bucket `id`, `window`, `remaining_fraction`,
   `reset_time` and `disabled` are read; description texts and stderr are discarded.
2. **Status-line capture**: Antigravity passes its status line a JSON payload with `quota.<bucket>`,
   each holding `remaining_fraction` (0 to 1), `reset_time` (ISO 8601) and sometimes `disabled`.
   The known buckets are `gemini-weekly` and `3p-weekly`. Ringleader reads the
   [capture file](../tech/json-contract.md#antigravity-status-line-capture) written from it.

Its [status line documentation](https://antigravity.google/docs/cli/statusline), read on
2026-12-25, says: "the CLI runs your command with `sh -c` (`cmd /c` on Windows), pipes the session
state as JSON to its `stdin`". `statusLine.stack_with_default` (default `false`): "When `true`,
shows your status line below the built-in one instead of replacing it." `statusLine.enabled`
(default `true`): `false` stops the command and shows the built-in line.

Not documented, and observed with `agy` 1.6.2 on macOS on 2026-12-25: it kills only the process it
started, after about 4 to 5 seconds or when a newer redraw supersedes it, not that process's
group. A background job survives, and a grandchild that still holds stdout runs on. It also adds
keys to its settings file during a session. Its
[example script](https://github.com/google-antigravity/antigravity-cli/blob/main/examples/statusline/statusline.sh)
reads stdin to its end with `jq`. The installed command does the same before it runs the previous
command, so it relies on Antigravity closing stdin.

## OpenRouter

| Report | GET endpoint at `https://openrouter.ai` | Credential and scope |
| --- | --- | --- |
| Key | `/api/v1/key` | `OPENROUTER_API_KEY` for that key's spend, BYOK spend and limit. [Key API](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-api-key) |
| Activity | `/api/v1/activity` | `OPENROUTER_MANAGEMENT_KEY` for the account or workspace visible to the management key. [Activity API](https://openrouter.ai/docs/api/api-reference/analytics/get-user-activity-grouped-by-endpoint) |
| Credits | `/api/v1/credits` | `OPENROUTER_MANAGEMENT_KEY` for the authenticated user's purchased and used credits. [Credits API](https://openrouter.ai/docs/api/api-reference/credits/get-remaining-credits) |

The activity schema describes `date` as “Date of the activity (YYYY-MM-DD format)”.
The endpoint returns the last 30 completed UTC days, grouped by date, model and endpoint.
Ringleader uses a single response and narrows that period locally for `--days`. If the
request spans UTC midnight, a later invocation can obtain a snapshot for the new period.
Amounts for OpenRouter and external BYOK stay separate. Prompt and completion counts
can overlap cached and reasoning counts. Credits balance is purchased minus used.
[Activity API](https://openrouter.ai/docs/api/api-reference/analytics/get-user-activity-grouped-by-endpoint)

## Factory (Droid)

`GET https://api.factory.ai/api/billing/limits` with `Authorization: Bearer fk-…`, read by
`ringleader/usage/factory.py` for droid accounts. Factory does not document this endpoint. The
schema comes from CodexBar ([`FactoryStatusProbe.swift`](https://github.com/steipete/CodexBar/blob/a26ca57b518667a659d69524c473af2735069612/Sources/CodexBarCore/Providers/Factory/FactoryStatusProbe.swift)
and its API-key test at revision `a26ca57`): `limits.standard` and an optional `limits.core`
(Droid Core), each with `fiveHour`, `weekly` and `monthly` windows of `usedPercent`,
`secondsRemaining` and `windowEnd`. A window resets at now plus `secondsRemaining`, else at a
future `windowEnd`; a window whose `windowEnd` has passed is shown as reset (0 %), as Factory's
web app does. Without `limits` (accounts not on token rate-limit billing) the report has no windows.

**Unverified:** CodexBar sends API keys to this endpoint, but the
[`pi-provider-factory`](https://github.com/tjboudreaux/pi-provider-factory) README reports that a
live probe with an `fk-` key returns 401 and that billing limits are OAuth-only. If that holds,
droid accounts report `auth_denied` with any API key.

## OpenCode Go

`GET https://opencode.ai/inference/go/v1/usage` with `Authorization: Bearer <Go key>`, read by
`ringleader/usage/opencode_go.py` for opencode-go accounts. OpenCode's own
[Go guide](https://opencode.ai/docs/console/go) documents it: “Use the same key you use for Go”,
and “The response has one meter for each limit: `rolling` for the 5-hour limit, `weekly`, and
`monthly`.” Each meter has `status` (`ok` or `rate-limited`), `percent` (0 to 100) and
`resetsAt` (ISO 8601). The `/zen/go/v1/usage` path some tools use is not allowlisted.

## Vercel Token Pass

`GET https://ai-gateway.vercel.sh/v1/credits` with `Authorization: Bearer <AI Gateway key>`, read
by `ringleader/usage/vercel_token_pass.py` for vercel-token-pass accounts. Checked on 2027-01-01.
Vercel's [REST reference](https://vercel.com/docs/ai-gateway/sdks-and-apis/rest-api#check-credit-balance)
describes `token_pass` as “The team's Token Pass credit, or `null` if the team has no active Token
Pass”, with `remaining`, `resets_at` and `window`. Amounts are decimal strings.

- `monthly`: the percent used is `(granted - remaining) / granted`, kept between 0 and 100. `granted`
  was seen in real answers but is not documented. Without it the percent is unknown
  (`used_percent: null`) and the reset time stays.
- `remaining` is `null` “if AI Gateway can't read the balance right now”. That reply is
  `invalid_payload`, so the last saved figure stays.
- `rolling`: `window` is the “Fixed 5-hour window state for Token Pass ($5 per month), or `null` for
  Token Pass Plus, legacy plans, or when no window limit is active”. The percent used is
  `used / limit`. With `null` or no `window` only `monthly` is reported.
- Without `token_pass`, or with `null`, the report is `ok` with no plan and no windows.
- An amount that is present but not a number, a `granted` or `limit` of zero or less, or any other
  form is `invalid_payload`.
- `balance` (“It doesn't include Token Pass credit”) and `total_used` (“Total credits used to
  date”) are not reported.

## Manual checks with configured credentials

Use a terminal with the intended profile and credentials supplied by your environment or
secret manager. Cached commands work in any terminal. They show the last fetched scope
and timestamp when one exists.

```sh
rl usage local windows --json
rl usage subscription --cached --json
rl usage token --cached --json
```

For Claude environment auth, select `env` (the default) and supply
`CLAUDE_CODE_OAUTH_TOKEN` with `user:profile`. The value shown here is a placeholder.

```sh
rl config set usage.claude_auth env
export CLAUDE_CODE_OAUTH_TOKEN='<OAuth access token with user:profile>'
rl usage subscription --source claude --refresh --json
```

To check agent auth, select the desired signed-in profile before starting the command.
On macOS, the default Claude profile with both directory overrides unset exercises the
native Keychain path. Successful access yields Claude windows. A Keychain denial or an
expired credential should produce a scoped diagnostic.

```sh
rl config set usage.claude_auth agent
rl usage subscription --source claude --refresh --json
rl config set usage.codex_auth agent
rl usage subscription --source codex --refresh --json
rl config set usage.antigravity_auth agent
rl usage subscription --source antigravity --refresh --json
```

For OpenRouter, supply the ordinary and management keys independently. These example
values are placeholders.

```sh
export OPENROUTER_API_KEY='<ordinary API key>'
export OPENROUTER_MANAGEMENT_KEY='<management key>'
rl usage token --report key --refresh --json
rl usage token --report activity --days 7 --refresh --json
rl usage token --report credits --refresh --json
```

Check `fetched_at`, the opaque `identity` and the report's scope. For activity, confirm
the date range ends at yesterday UTC. Then open `rl inbox`, press `7`, and select
Subscription or Token. Confirm the saved report appears and `r` starts a refresh.

To restore the default login preferences after an agent-auth check, use
`rl config set usage.claude_auth env`, `rl config set usage.codex_auth disabled` and
`rl config set usage.antigravity_auth disabled`.

For usage accounts, add a key and read it per account. These read real keys, so run them
yourself, not through an agent:

```sh
rl usage account add --provider droid --label Factory        # prompts for the fk- key
rl usage account add --provider opencode-go --label Go       # prompts for the Go key
rl usage account add --provider vercel-token-pass --label Vercel  # prompts for the AI Gateway key
rl usage account list --json
rl usage subscription --account=<id> --refresh --json
```
