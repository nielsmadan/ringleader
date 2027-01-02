# Usage analytics

Local usage reports work offline from the state your agents already write. Subscription
and OpenRouter reports can fetch provider data or read saved snapshots.

In `rl inbox`, press `7` for Usage. Click Local, Subscription or Token, or cycle through
them with `Tab` and `Shift+Tab`. Local shows token totals and captured quota windows.
Returning to Local restores its completed output. Press `r` to recalculate it.

Subscription and Token list every usage account (see `rl usage account list`), each under its
label, and open their saved reports. Press `r` to fetch and `c` to cancel a run.
While a refresh runs, each account's reports keep their last displayed data under
**Previous report**, with the original fetch time. Cancellation keeps those
snapshots visible. If a refresh returns a diagnostic without data for a report you've
already seen, the inbox keeps its previous snapshot under **Previous report**.

Token shows up to 30 OpenRouter activity rows in the inbox and indicates when more rows
are available, with the `rl usage token --account=<id> --report activity` command that reads the
full report.

### Usage accounts

An account is one place usage is read from. Some are detected: Claude Code (from the status-line
capture), Antigravity (via `agy` or [its capture](#antigravity)), your default Codex login, and
`FACTORY_API_KEY`, `OPENCODE_API_KEY`, `AI_GATEWAY_API_KEY`, `OPENROUTER_API_KEY` or
`OPENROUTER_MANAGEMENT_KEY` in your environment. Add
more with `rl usage account add`: a Codex profile (`--provider codex`, which on a terminal signs in
through `codex login` and prints the account's allowance; use `--device-auth` or
`--no-device-auth`, defaulting to `--device-auth` over SSH, or `rl usage account sign-in <id>`
later to finish or renew a login), or a Factory, OpenCode Go, Vercel AI Gateway
(`--provider vercel-token-pass`) or OpenRouter key, which
rl prompts for and keeps in the macOS Keychain. `rl usage account remove <id>` deletes an added
account and its key, or hides a detected one (`unhide` brings it back). Once a subscription report
has been saved for `FACTORY_API_KEY`, `OPENCODE_API_KEY` or `AI_GATEWAY_API_KEY`,
that detected account stays visible in `rl usage account list`, `rl usage limits`, `rl usage subscription --account=<id> --cached` and the
inbox even in processes without the variable, and can still be hidden or unhidden with `remove` and
`unhide`; online fetches (`rl usage subscription --account=<id>` or `--refresh`, and `r` in the
inbox) still report `missing_key` when the variable is unset. Read one account with
`rl usage subscription --account=<id>` or `rl usage token --account=<id>`.

### Every account at once

```sh
rl usage limits
rl usage limits --json
rl usage limits --refresh --older-than 9m
rl usage limits --refresh --older-than 9m --timeout 60s --json
rl usage limits --refresh --strict
```

One block for each subscription account: how much of each window is used and when it resets.
Without `--refresh`, it only reads saved data: it contacts no provider and opens no transcript,
credential file or keychain.

With `--refresh`, it fetches every visible subscription account that is due, saves what it
fetched, and then prints all accounts:

- `--older-than <duration>` (units `s`, `m`, `h`, `d`, `w`, for example `9m` or `1h`) fetches
  only accounts whose saved figure is older than that age (or missing) and leaves fresh accounts
  alone without opening the keychain or contacting their provider. Without `--older-than`,
  `--refresh` fetches every fetchable account. `--older-than` requires `--refresh`.
- `--timeout <duration>` sets the overall deadline for the whole refresh (default `60s`, requires
  `--refresh`). Fetches run side by side; at the deadline, any running child process is ended and
  reaped, results already fetched are kept, and unfinished accounts are reported as timed out.
- Claude Code is never fetched here; its figure comes from the status-line capture.
- Codex compares its session-end capture (for `~/.codex`) and its last fetched report and uses the
  newer time to decide whether it is due when `usage.codex_auth` is `agent`. With `usage.codex_auth`
  disabled, it shows the capture (if any) and reports `not_fetchable` (`opt_in_required`).
- Antigravity compares its status-line capture and its last fetch and uses the newer time to
  decide whether it is due.
- An account that fails keeps its last saved figure with its original fetch time and does not
  stop the others. Provider retry times (backoff) are honored.
- In `--refresh` mode, exit code `0` means no account failed (fresh and non-fetchable accounts
  are not failures) and exit code `1` means at least one account failed or the account list/config
  could not be read, in both text and `--json` output. `--json` adds a `refresh` array describing
  what the call did for each account (`refreshed`, `fresh`, `failed`, or `not_fetchable`).
- For scheduled runs, `--strict` (requires `--refresh`) also exits `1` when an account cannot be
  fetched because a program, login or key is missing (`not_configured`, `not_signed_in`,
  `missing_key`). Capture-only (`capture_only`) and opted-out (`opt_in_required`) accounts still
  exit `0`. The output is the same as without it. `--strict` cannot detect an account that is not
  listed (an environment-key account that was never fetched and has no key set, or the default
  Codex login once it is signed out and has no session-end capture) or a login reading you turned
  off by accident. A missing program, login or key also goes unnoticed while the saved figure is
  still fresh under `--older-than`. If you expect particular accounts or ages, check the `--json`
  output for them.

Each account's figures are the ones `rl usage subscription --account=<id> --cached` shows:

- Claude Code comes from its status-line capture. A capture over ten minutes old is marked
  stale.
- Antigravity shows whichever is newer of its status-line capture and the last on-demand fetch
  (`rl usage subscription --source antigravity` or `--account=<id> --refresh`, or `r` in the
  inbox), and its age decides whether it is stale. Reading the capture works without
  `usage.antigravity_auth agent`.
- Codex shows whichever is newer of the session-end capture for your default Codex home
  (`~/.codex`) and the last report fetched for that account (`rl usage subscription --account=<id>
  --refresh`, or `r` in the inbox). Because Codex rollouts name no account, the capture only covers
  `~/.codex` and ignores sessions from another `CODEX_HOME`. Added Codex profiles show only their
  own fetched report. Reading the capture works without `usage.codex_auth agent`; fetching live
  from the default login still needs `rl config set usage.codex_auth agent`. A figure saved by
  `rl usage subscription` without `--account` does not appear here for Codex.
- Key accounts show the last report fetched for that account. Fetch one with
  `rl usage subscription --account=<id> --refresh`, or press `r` in the inbox. For an environment
  subscription account (`FACTORY_API_KEY`, `OPENCODE_API_KEY`, `AI_GATEWAY_API_KEY`), setting
  the variable shows only figures fetched with that key; without the variable, `rl usage limits` shows the newest saved
  successful report for the account (whichever key fetched it), with its age and staleness, while
  an account that was never fetched stays absent. Hide it with `rl usage account remove <id>` when
  you no longer want it shown.
- On-demand fetches of your default Codex login need `rl config set usage.codex_auth agent`, and
  on-demand Antigravity fetches need `rl config set usage.antigravity_auth agent`.

An account with no saved figures, or with saved data that can't be read, says so. A reset time
that has passed reads as expired.

### Antigravity

Ringleader can read Antigravity quota on demand via `agy` 1.6.2 or newer (opt-in) or from its
status-line capture:

```sh
rl config set usage.antigravity_auth agent
rl usage subscription --source antigravity
```

To use another `HOME` directory for Antigravity, register it under `usage.homes` (`rl config
usage-home add <label> antigravity <path>`) or pass `--home antigravity[:label]=<path>`.

If you prefer the status-line capture instead (no opt-in required):

```sh
rl install statusline            # shows the change and asks
```

Restart Antigravity, and after it next draws its status line, `rl usage limits` shows how much of
each quota is used and when it resets. A status line you already have keeps printing what it did;
[Agent setup](agent-setup.md#antigravitys-status-line) says what is changed and what it costs.
To feed the capture from a script of your own instead, use
[`rl usage capture antigravity`](cli.md#rl-usage-capture-antigravity).

The account appears once `~/.gemini/antigravity-cli`, a configured `usage.homes` Antigravity
home, or the capture exists. A disabled quota, or one without a usable figure, reads as unknown.

The CLI and inbox automatically save and reuse local usage results. Each report still checks
which session files are present. It rereads new and edited files in range, including old
transcripts and sessions still in progress. Deleted files disappear from the report. A first
all-time report can take longer while it builds checkpoints across the full history. Large
amounts of usage data can also slow down repeat runs because large results are read from their
source each time.

## The basics

```sh
rl usage                          # last 7 days, by project
rl usage --by repo                # by git repository, its subdirectories merged
rl usage --by day                 # day by day
rl usage --by model --all         # all time, by model
rl usage --by session --limit 5   # the five most expensive sessions
rl usage --source codex --days 30
rl usage --breakdown              # add the input/output/cache split
```

`rl usage local` accepts these same flags and produces the same output. Its nested
`rl usage local session`, `rl usage local windows` and `rl usage local export` commands
are explicit local aliases. All of these commands work offline without provider credentials.

Covers **Claude Code, Codex, Devin CLI, Droid, OpenCode and Pi**. Default window is the trailing 7 days
grouped by project; `--all`, `--days N` or `--since`/`--until` widen it. `--archived` also counts
the transcripts `rl session archive` moved out of the agents' own stores.

## Daily export

With an [exclusion list](unattended-cleanup.md#sessions-that-must-never-be-opened) in use,
`rl usage daily` skips every listed session (including forks Ringleader made, moved archives, and
files named after another ID) without opening them, counts everything else, and reports how many
distinct sessions were left out in `excluded_sessions` (overall and per source in `coverage`).
Subagents of any excluded session (from the exclusion list or `--exclude-id`, including parents
inside an excluded folder) are also skipped via their recorded `parent` or `root_session` — and,
where no root is recorded (Pi always, Codex and Antigravity sometimes), by following parent links through the other
facts in the same read (stopping safely on cycles). Where a chain cannot be followed because an
intermediate session is absent or emitted no usage facts in the read and no root is recorded, the
fact is kept; likewise, an opened subagent or misnamed file that emits zero facts and only
diagnostics cannot be attributed to an excluded session. Each distinct skipped subagent session with
its own native ID counts once in `excluded_sessions` (while a Claude `<uuid>/subagents/` folder
skipped unopened by Slugline counts with its parent session). Skipped sessions and skipped subagents
do not make `complete` or `day_complete` false, their diagnostics are suppressed when all of the
file's facts are excluded, and no path or ID from the configured list appears in stdout, stderr, or
diagnostics. If a listed folder cannot be listed to count the sessions inside
it, `excluded_sessions` is `null` for that source and in the total while `complete` stays unchanged.
An unreadable or malformed exclusion list still stops the command before any store is opened.

For an `exclusive` source, `rl usage daily` counts each subagent that Slugline reports as excluded
without a path. An Antigravity conversation counts once even when Slugline reports both its
database and its transcript. With `--totals`, the count includes skipped subagents from every
source of the same harness.

With a list in use, Antigravity usage also depends on the agent's own conversation databases, which
name each conversation's parent. A conversation whose parents cannot be checked is left out and
reported as a gap. If the shared index is damaged, cannot be read or changes during the read, any or
all Antigravity conversations can be missing and `day_complete` is `false`; read the day again later.

Except for Antigravity, Slugline matches only file names and paths, so a Codex child thread, a Pi
subagent, and a fork made in the agent need their own entries on the list if Slugline should not open their files at all.
Likewise, if a listed session's rows live in a file named after another ID (and not recorded in
Ringleader's registry), Slugline still opens that file; `rl usage daily` drops those facts from the
output, counts the session once in `excluded_sessions`, and warns on stderr (without naming the ID or
path) so you can list its path too (this warning is not emitted for subagents skipped via an
excluded parent or root).

Use `rl usage daily` to retrieve native usage observations as versioned JSON (without pricing), or
pass `--totals` for deduplicated, non-overlapping per-session and per-model totals with list-price
cost estimates for that day. For example, with verified synthetic stores:

```sh
rl usage daily --zone Europe/Berlin --day 2026-07-02 \
  --source claude exclusive /synthetic/claude/projects \
  --source pi exclusive /synthetic/pi/sessions \
  --repo /synthetic/work/checkout

rl usage daily --totals --zone Europe/Berlin --day 2026-07-02 \
  --source claude exclusive /synthetic/claude/projects \
  --source pi exclusive /synthetic/pi/sessions
```

With no `--day`, the target is yesterday in the caller's local time zone. `--zone` selects
an IANA time zone for scheduled reports; historical offset rules apply even when querying
a different season. With no override, the command uses the caller's `TZ` zone name when set,
otherwise the system zoneinfo file. Supply `--zone` if local zone rules cannot be loaded.
Dates near Python's calendar endpoints (`0001-01-01`, `0001-01-02`, `9999-12-30`,
and `9999-12-31`) are not fully supported: a nearby usage timestamp or time-zone
conversion can overflow and abort the export without JSON. Use a date away from those endpoints.

Each source must be named with an **absolute physical store root** and one whole-root
declaration. There are no defaults from your home, registry, environment or transcripts.

| Declaration | When to use it |
| --- | --- |
| `exclusive` | Trusted path provenance verifies that the entire root is free of excluded content (including forks, resumes, copies and any inherited content), apart from what the exclusion list covers. |
| `excluded` | The entire root is excluded. |
| `mixed_or_unknown` | You cannot rule out excluded lineage using path provenance alone. Declare the entire home this way, including any related stores. |

Use actual store roots, not arbitrary ancestors or symlink or volume aliases. The command
cannot verify your attestation. Name every related root in the same invocation: if any is
excluded or mixed, **none are read**. Do not retry with a subset or read transcripts or
metadata to work around an uncertain declaration. The command also accepts repeatable
`--exclude-id HARNESS NATIVE_ID`, which skips those sessions alongside any configured exclusion
list and echoes the requested IDs in `excluded_ids`.

The supported plain JSONL roots are Antigravity's CLI app data directory (`brain/<uuid>`), Claude
Code's `projects` directory, the Codex home (`sessions` and `archived_sessions`, each
also with `worker-<32 lowercase hex digits>` folders directly inside), and the Pi sessions directory. Cursor, Devin, Droid and OpenCode are reported as unsupported. Compressed or
custom layouts are not covered.

Optional filters use only the recorded working directory: `--folder PATH` matches exactly;
`--tree PATH` includes the path and its descendants; `--repo ROOT` treats the supplied
checkout root as a tree. Supply absolute POSIX paths. Filters do not look up Git identity,
follow links, detect nested repositories, or scan fewer source files. A missing or unusable
working directory cannot match; the export reports how many selected facts lacked usable
folder metadata. Without a filter those facts are included.

Exit `0` means the reader reports complete coverage for the requested supported scope; an
empty match can still have exit `0`. Exit `1` returns JSON with incomplete coverage or a whole-root
admission refusal (even if it contains no facts), or prints an error on stderr with no JSON when the
exclusion list cannot be used or is rejected. Because `complete` covers each store's whole history,
one old gap makes `complete` false and exits `1` for every day; use `day_complete` and
`undated_gaps` together (at top level and per `coverage` row) to tell whether the asked day was read
cleanly. `day_complete` is `false` only when a reading gap falls on the asked day (by `record_timestamp_ms`
in the call's time zone) or a declared source as a whole was not read (refused, unsupported, or an
unreadable or missing root or top-level store folder); undated gaps in single files, subdirectories,
or records stay in `undated_gaps` without turning `day_complete` false, so a consumer must inspect
both. Missing usage
figures written by an agent (`missing_usage`) are not reading gaps and leave `day_complete` true;
they are counted in `day_missing_usage` (for the asked day) and `undated_missing_usage` (when
undated). Each fact also carries `parent_session_id` (the direct parent for Codex, Pi and
Antigravity, the top session for Claude, and `null` for forks, resumes, and top-level sessions) and
`root_session_id` (the top-level session of a subagent, or `null` for top-level sessions, forks,
resumes, or a broken/cyclic parent chain whose top session cannot be confirmed).

### Daily totals (`--totals`)

Passing `--totals` switches the output to `"kind": "usage_daily_totals"` (`version: 1`) with
deduplicated, non-overlapping integer token counts (`input`, `output`, `cache_read`, `cache_write`),
`requests`, and list-price cost estimates (`cost`, `cost_partial`) grouped by
`(harness, session_id, model)` in fixed order, along with each session's `parent_session_id` and
`root_session_id` and a per-harness `coverage` summary (containing no file or directory paths).

- **Counting per agent:**
  - **Claude:** streaming blocks sharing a `message.id` within one file collapse to the final line.
    When the same `message.id` appears in multiple session files, rows marked as copied from
    another session (`requestSessionId` or `forkedFrom.sessionId` naming a different session) yield
    to an unmarked row so the message is credited to the session where it was first written; when
    the original is missing or excluded, or when multiple files carry no copy marker, the tie
    breaks stably by sorted file path order. `input`, `cache_read`, and `cache_write` are already
    disjoint; `5m`/`1h` cache-write subsets are not added again.
  - **Codex:** counts incremental `codex_last_token_usage` only, subtracting `cached_input_tokens`
    from `input_tokens` so `input` and `cache_read` do not overlap (records with
    `cached_input_tokens > input_tokens` are skipped and mark `invalid_usage`). Paired
    `codex_total_token_usage` snapshots deduplicate repeated rate-limit emissions and archived
    copies without being added; unmatched non-zero cumulative snapshots mark `cumulative_only`.
    The carry-over seed row written into a Ringleader Codex fork counts zero requests, and its
    all-zero cumulative baseline does not mark `cumulative_only`.
  - **Pi and Antigravity:** incremental entries are deduplicated by
    `(session_id, native_field, native_event_id)` in sorted `(source, record_line)` order.
    Untimed and whole-session facts are never added to totals and mark `unallocated_facts`.
- **Filters:** `--folder`, `--tree`, and `--repo` run **after** deduplication, so a duplicate copy
  in another folder is already removed and only the surviving occurrence's recorded folder decides
  whether the request matches. `unknown_folder_facts` counts deduplicated day requests omitted for
  missing or unusable folder metadata.
- **Costs (`cost`, `cost_partial`):** Every row in `totals` includes `cost` and `cost_partial`.
  `cost` is an unrounded USD estimate by model family at published list prices — without discounts,
  subscription pricing, or surcharges — computed from the same surviving deduplicated observations
  as the row's tokens (never from skipped, duplicate, out-of-scope, or fork-seed facts). One-hour
  cache writes are priced at their higher rate per observation while five-minute writes — and any
  cache-write total without a 5m/1h split — use the five-minute rate. Unknown or `null` models and
  routed providers (such as Factory or Devin) have no list price: a row with nothing priced reports
  `cost: null` (never `0`) and `cost_partial: false`; a row mixing priced and unpriced providers on
  the same model reports the priced floor and `cost_partial: true`. Small priced rows keep full
  precision and are not rounded to `0`. When summing `cost` across rows, show unpriced tokens
  separately rather than treating `null` or partial rows as zero. The raw `rl usage daily` output
  without `--totals` stays free of prices.
- **Coverage and exit codes:** `coverage` has one row per requested harness across all of its
  sources, in sorted harness order, with distinct `excluded_sessions` (`null` if an excluded folder
  could not be listed), `complete`, `day_complete`, `undated_gaps`, `day_missing_usage`,
  `undated_missing_usage`, a single `reason` (`null` when `complete`, else the highest-precedence
  gap code, with `missing_usage` lowest), and `gaps` counting every diagnostic and counting-stage
  issue code. Problems found while counting (`invalid_usage`, `cumulative_only`,
  `unallocated_facts`, `unsupported_format`, `missing_session_id`, `invalid_timestamp`) make both
  `complete` and `day_complete` false and count in `gaps`. Exit codes (`0`, `1`, `2`) and messages
  match the raw form.

Exit `2` means invalid arguments, with no JSON. See the [schema and interpretation
notes](../tech/usage.md#daily-export-json-v1) before using facts or totals as input to another tool.

## One session

```sh
rl usage session <id>
```

Turn count, the full token split, cache hit rate, the top turns, and context growth. Totals
include subagent turns; the top turns and context growth cover the main thread only, and say so
when the session has subagents (`main_turns` in the JSON). An id
prefix matching several sessions is refused rather than silently merged. OpenCode detail uses the
per-response token, model, cost and timestamp data in its database, so day and model grouping do
not shift when an old session is resumed. **Droid has no per-turn detail to show** — its counts
are a single per-session total — so a droid session reports one "turn" holding the whole spend.

For advice rather than numbers, the `ringleader-usage` skill surveys usage, drills into the
heavy sessions, reads the transcript around the expensive turns, and tells you what to do
differently. Read-only.

## Costs are estimates

Tokens are the primary unit. A cost column appears only where cost is known — on disk for
OpenCode and Pi, a list-price estimate for Claude. **Codex publishes no prices**, and **droid and
Devin are never priced at all**: Factory and Cognition route your requests and bill their own
credits, so the model vendor's list price would be a confident wrong number rather than an
estimate. A scope mixing
either with a priced source reports a floor, flagged `cost_partial` in JSON and `(partial: …)` in
text. A scope with nothing priced reports `null`, never `0`.

## Captured subscription windows

```sh
rl usage windows
```

5-hour and weekly consumption.

- **Codex** needs no setup — it persists its rate limits to disk.
- **Claude** needs a one-time `rl install statusline` (re-run it to upgrade an older snippet).
  Claude Code (**v2.1.251+, Pro/Max only**) provides `rate_limits` and `prompt_cache` through the
  statusLine hook payload after the first API response in a session. Earlier Claude Code versions
  do not send `prompt_cache`, so nothing is saved.

Each window can independently be present or absent. Only snapshots whose window hasn't reset are
reported as current; expired ones are listed under `codex_expired` / `claude_expired` in JSON
and "no current snapshot" in text. OpenCode and Pi have no subscription-window concept, and
droid's limits live only behind Factory's API — nothing on disk to read, so `rl usage windows`
does not cover it.

- **Freshness is bounded by usage.** Claude's local numbers are dated by the request time derived
  from `prompt_cache` (not the last statusLine redraw), with a 10-minute TTL; an older session will
  not overwrite a newer capture. Subagent requests do not move `prompt_cache`, so the timestamp
  reflects the parent session's last request. A stale capture reports "no current snapshot".
- **Multi-account ambiguity.** The statusLine payload carries no account identity. With several
  Claude accounts on one machine, the capture reflects whichever made the most recent API request.

## On-demand subscription quotas

```sh
rl usage subscription --cached
rl usage subscription --source claude --refresh
rl usage subscription --source codex --refresh --json
```

The report shows each provider's quota windows with utilization and reset time when available.
Claude model-specific windows and Codex metered buckets have their own labels. A missing value
displays as unknown, and an elapsed reset time displays as expired.

| Provider | Setup |
| --- | --- |
| Claude environment auth (default) | Supply `CLAUDE_CODE_OAUTH_TOKEN` with the `user:profile` OAuth scope. |
| Claude agent auth | Set `rl config set usage.claude_auth agent` to reuse the selected signed-in profile. Sign in again in Claude Code if the profile credential expires. |
| Codex agent auth (opt-in) | Set `rl config set usage.codex_auth agent` and use Codex CLI 0.170.0 or newer with an existing login. |
| Antigravity agent auth (opt-in) | Set `rl config set usage.antigravity_auth agent` and use Antigravity CLI (`agy`) 1.6.2 or newer with an existing login. |

Claude agent auth uses the profile at `CLAUDE_SECURESTORAGE_CONFIG_DIR`, then
`CLAUDE_CONFIG_DIR`, then `~/.claude`. On macOS, the default login profile can use Keychain
when both overrides are unset and the OS permits prompt-free access. An overridden profile
uses its own `.credentials.json`. If Keychain denies access, choose a profile with a usable
credentials file or return to `rl config set usage.claude_auth env` and supply the scoped token.

Codex starts its local app-server to query account quota. Startup can load Codex plugins
and configuration, and Codex can persist its normal auth refresh. `rl config set
usage.codex_auth disabled` turns off Codex usage access, and `rl config set
usage.antigravity_auth disabled` turns off on-demand Antigravity fetches.

`--source` can be repeated to request more than one provider. Without it, both providers
are reported and one successful provider can make missing setup for the other informational.

## OpenRouter

```sh
rl usage token --cached
rl usage token --report key
rl usage token --report activity --days 7 --json
rl usage token --report credits --refresh
```

- **Key** uses `OPENROUTER_API_KEY` for that API key's spend, external BYOK spend, and
  spending cap. It shows all-time, daily, weekly, and monthly figures and the key's
  remaining cap and reset when available.
- **Activity** uses `OPENROUTER_MANAGEMENT_KEY` for endpoint activity visible to the
  management key's account or workspace. It defaults to the last 30 completed UTC days.
  `--days 1..30` narrows that period. Each row keeps OpenRouter and BYOK spend and the
  reported prompt, completion, cached, and reasoning counters, which can overlap.
- **Credits** uses `OPENROUTER_MANAGEMENT_KEY` for the authenticated user's purchased
  and used credits. Balance is purchased minus used and can be negative.

Supply the keys through the environment. Each report has its own scope and the two
credentials may belong to different accounts. The command presents separate figures for
each scope.

The default and `--report all` show all three reports. Missing credentials are
informational if another report succeeds. Selecting a single report requires its key
for online use. `--source openrouter` selects the only supported provider.

## Saved reports, refresh, and JSON

`--cached` reads the last fetched snapshot for each scope without looking up
credentials, starting app-server, or contacting a provider. The report shows when each
snapshot was fetched. Activity looks up the requested day count and shows the original dates.
A cold cache reports `uncached` and exits 0.

Online Claude and OpenRouter calls reuse a fresh snapshot for the same credential and query.
Set `usage.cache_seconds` to change the default of 60 seconds (range 0–3600). Each online
Codex call retrieves quota because account identification depends on the app-server response.
If `accountId` is missing or empty, the saved quota snapshot has an unknown identity. `--refresh`
bypasses cache freshness and honors provider retry times. If a failed fetch can attach an
older snapshot for the same verified scope, the snapshot keeps its original timestamp and
is marked stale.

Remote commands exit 1 on a report error, a cache read error, missing credentials for an
explicit subscription source or single OpenRouter report, or when an online invocation has
no successful reports.
Any independently successful results still appear. A fresh result can carry a warning if its
cache write failed. A successful refresh that repairs an invalid cache reports `cache_repaired`.
Invalid arguments exit 2.

Remote `--json` returns a standalone version 1 document with `kind` (`subscription` or
`token`) and a `results` array. Each result has `provider`, `scope`, opaque `identity`,
`status`, `fetched_at`, `cached`, `stale`, `data` and `diagnostic`. Status is `ok`,
`not_configured`, `uncached` or `error`. Unknown data uses `null`. See the
[technical reference](../tech/usage.md#remote-reporting-foundations) for scope-specific
schemas and fixture examples.

## Combining machines

```sh
rl usage export --out usage-laptop.json     # on each machine
rl usage --merge <dir>                      # combined report
```

File-based, no sync service. Records carry a machine id and are de-duplicated on merge.
Exports from this version need this version (or newer) to merge: every record now carries
`cache_write_1h` and `nested`, and an older rl drops every record of such an export. When merging
across machines, upgrade them all, or the newer machine shows zero usage on the older one.

To see where sessions went wrong rather than where tokens went, use `rl analyze`
([analysis](../features/analysis.md)).

## Known reporting artifacts

One quirk in the **project** column. It does not double-count tokens — the totals are right, only
the grouping splits:

- Where a project name is recovered from an encoded directory name rather than a recorded cwd, a
  directory containing a hyphen can't be told apart from a nested path — `foo-bar` and `foo/bar`
  encode identically — so one project can appear as two rows.

OpenCode projects come from the database's `session.project_id` → `project.worktree` join; the
opaque id is never reconstructed from a path.

Claude subagent transcripts (including workflow subagents) and pi nested runs are counted too, credited to the session that spawned them, so those totals are higher
than before. Copied Claude messages in forked sessions (marked by `requestSessionId` or
`forkedFrom.sessionId` naming another session) are credited to the original session across
`rl usage local`, `rl usage session`, `rl data tokens`, `rl usage daily --totals`, and
`rl analyze`; filtering `rl analyze` to a fork's project leaves out copied messages credited to
another project (matching `rl usage daily --totals`), and if the original file is missing or
excluded, the usage still counts once for the first remaining fork in sorted path order. Codex totals can be lower: a forked or spawned rollout replays its parent's history,
and only the rollout's own token counts are counted. The carry-over token-count row Ringleader writes into a Codex fork to prime compaction is skipped across local usage, daily export, and analysis so an unused fork counts zero requests. Codex records now carry the model from the
rollout's `turn_context`.

Claude cost prices one-hour cache writes at 2x the input price and five-minute writes at 1.25x,
so cost estimates for sessions using the one-hour cache are higher than before.

OpenCode usage includes child/sub-agent session rows because their token totals are separate from
the parent. Those rows do not appear in session overview or triage, which only curate top-level
resumable sessions. Droid counts subagent spend the same way: every droid thread reports its own
total, top-level or subagent. Droid's sidecars also record an inclusive figure covering a thread's
whole subtree, which ringleader ignores — archiving a top-level session separates it from its
subagents, and the inclusive figure would then count their tokens a second time.

**Droid counts are per session, not per turn.** Droid records no per-turn numbers, only a total
per session, so a droid session's entire spend is stamped at the time the transcript was last
touched. `--by day` therefore mixes per-turn sources with per-session lumps, and `--by model`
credits a whole auto-routed session to whichever model the router last chose. The totals are
right; the *grouping* is an approximation.

## `rl data tokens`

This runs the local usage summary with `--source claude` preselected. It accepts the local
summary flags. For example, `rl data tokens --source codex --json` reports both Claude Code
and Codex.
