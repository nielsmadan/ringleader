# Usage analytics

`ringleader/usage/` reads local token accounting and quota captures, plus on-demand
subscription and OpenRouter reports.

## Purpose

Answer "where did my tokens go" without an API call, by parsing what each agent already wrote to
disk. Five readers normalize into one `UsageRecord` stream that the aggregation and rendering
layers treat identically.

Remote reports use provider-specific units and scopes. The CLI owns the remote fetch and cache.

## How it works

### The record

`UsageRecord` (`base.py`) is the normalized unit: source, session id, project, model, timestamp,
and the four token counts — `input`, `cache_read`, `cache_write`, `output`. They are kept
separate rather than summed because cache reads and writes price very differently;
`total_of()` combines them when a single number is wanted.
`reasoning` is also exposed as a breakdown field, but normalized as a subset of `output` so it is
never added twice. OpenCode stores reasoning separately from visible output, so its reader folds
the two together when constructing `UsageRecord.output`.

`UsageReader` is the protocol each harness implements. `aggregate.READERS` maps a source name to
its reader, and is the authority for `--source`'s valid values.

### Daily retrieval core

`daily_cli.py` expands the configured exclusion list (including registry forks, moved archives and
known transcript paths) plus any `--exclude-id` entries via `exclusions.full_list()`, writes it to
a temporary mode `0600` JSON file (unlinked on exit, error, `KeyboardInterrupt` and `SIGTERM`), and
sends every declared source together with `exclude_file` to the pinned Slugline reader (`>=0.9.0`)
in one call. Entries rejected by Slugline's stricter format stop the run without echoing configured
paths or IDs. It adapts native facts (including `parent_session_id` and resolved `root_session_id`) to the day partition in
`export_core.py`, drops any fact whose session ID or source path is covered by the configured
exclusion list or `--exclude-id` (for a listed session stored in a file named after another ID that
Slugline still opened, counting it once in `excluded_sessions` and warning on stderr without ID or
path to list its path too), and drops facts from subagents whose `parent`, `root_session`, or
transitive parent chain across the same read matches an excluded session (including parent session
IDs discovered inside list-excluded folders; case-insensitively and safely stopping on cycles,
without emitting the misnamed-file warning and without making `complete` or `day_complete` false;
where a parent chain cannot be followed because an intermediate session is absent or emitted no
usage facts and no root is recorded, the fact is kept). Diagnostics from files whose facts were all
excluded are suppressed alongside Slugline's list-excluded `excluded` diagnostics (files that emit
zero facts and only diagnostics cannot be attributed to an excluded session); covered paths on other
diagnostics are redacted to `null` per harness and path exclusion. It turns skipped sessions into
distinct `excluded_sessions` counts without exposing configured paths or IDs, preserves remaining
native coverage and structured diagnostics (including `record_timestamp_ms`) independently of date
and path selection, and classifies each source's diagnostics for the asked day using
`export_core.timestamp_on_day()` (the same zone rule as `partition_day()`). Except for Antigravity,
Slugline matches only file names and paths, so a Codex child thread, a Pi subagent, and a fork made
in the agent need their own entries on the exclusion list if Slugline
should not open their files at all. See [Daily export](../user/usage-analytics.md#daily-export) for
source admission requirements and invocations.

For an `exclusive` source, each `excluded` diagnostic with `source: null` counts as one skipped
session. The source and diagnostic positions keep these counts distinct when `--totals` merges
sources. Antigravity's `conversations/<id>.db` and `brain/<id>/` share a session key, so the parent
counts once. In other admissions, `excluded` remains a coverage gap.

For Antigravity, Slugline follows parent links in `conversation_summaries.db` and
`conversations/<id>.db`. Whenever the exclusion list has an entry, it withholds a conversation whose
links it cannot read, since an ancestor might be listed. With a list in use, a fault in the index or
the `conversations` folder can withhold every conversation, so it makes `day_complete` `false`. A
fault in one conversation's own database is one of `undated_gaps`, and also makes `day_complete`
`false` if the database changed during the read. Without a list, Slugline reports none of these
faults, and only the parent links are lost.

Agents of Claude workflows (`<uuid>/subagents/workflows/<run>/agent-*.jsonl`) count in both
`rl usage daily` and `rl usage local`. `<uuid>/subagents/workflows/step.jsonl` counts only in
`rl usage daily`.

### Daily export JSON v1

`rl usage daily` emits one JSON object. `version` remains `1`; `excluded_sessions`, `day_complete`,
`undated_gaps`, `day_missing_usage`, `undated_missing_usage` (at top level and on each `coverage`
row), diagnostic `record_timestamp_ms`, and fact `parent_session_id` / `root_session_id` are
additive fields that do not change the meaning of any existing field or exit code. These keys are
always present in a raw result:

| Field | Meaning |
| --- | --- |
| `version`, `kind` | `1`, `"usage_daily"`. |
| `day`, `zone` | Local ISO calendar date and zone name, or `"system-local"` when using the system zoneinfo file. No UTC bounds are implied: local dates can be non-contiguous. |
| `filter` | `null` or `{kind, path}`, where kind is `folder`, `tree`, or `repo`. |
| `complete` | Boolean for the requested reader scope. Stays `true` when nothing but listed sessions or their subagents was skipped; any other diagnostic or whole-root refusal makes it `false`. Does not promise coverage of omitted roots, every native format, every selected folder, or total spend. |
| `day_complete` | Boolean for the asked day in `zone` (converting diagnostic `record_timestamp_ms` with the same local-date zone rule as facts). `false` if any non-`missing_usage` reading gap lands on the asked day, or if any declared source as a whole was not read (refused admission, unsupported harness, invalid root, or unavailable/unsafe root or Codex `sessions`/`archived_sessions` or Antigravity `brain` store folder or, with an exclusion list in use, its `conversations` folder or `conversation_summaries.db` index), or if a session file was dropped because it changed during reading or disappeared before it could be opened; the latter applies to every day. `true` otherwise. Other undated gaps in single files, subdirectories, or records do not make `day_complete` false, so consumers must check both `day_complete` and `undated_gaps`. |
| `undated_gaps` | Total number of non-`missing_usage` reading gaps in single files, subdirectories, or records whose `record_timestamp_ms` is `null` (sum across `coverage`). Always inspect alongside `day_complete`. |
| `day_missing_usage` | Total number of `missing_usage` diagnostics whose `record_timestamp_ms` lands on the asked day (sum across `coverage`). Missing agent figures are not reading gaps and do not make `day_complete` false. |
| `undated_missing_usage` | Total number of `missing_usage` diagnostics with `record_timestamp_ms` `null` (sum across `coverage`), kept visible rather than dropped. |
| `excluded_sessions` | Distinct sessions skipped across all declared sources (integer, or `null` if a listed folder could not be listed to count its sessions). A session with multiple files or copies in two places counts once; a listed session absent from all sources does not count. Each distinct skipped subagent session with its own native ID counts once (matching directly listed subagents and derived forks), while a Claude `<uuid>/subagents/` folder skipped unopened by Slugline counts with its parent session. |
| `coverage` | One `{harness, root, admission, complete, day_complete, undated_gaps, day_missing_usage, undated_missing_usage, excluded_sessions, diagnostics}` per declared source, in request order. Each diagnostic is `{code, source, record_line, record_timestamp_ms}`; the last three may be null. List-excluded diagnostics and diagnostics from files whose facts were all excluded are omitted from `diagnostics`; other diagnostics come from Slugline, with `source` set to `null` if it is covered by a mixed-file exclusion or by that harness's exclusion list / `--exclude-id` or path exclusions. |
| `excluded_ids` | Exact requested `{harness, session_id}` entries from `--exclude-id`, in request order. Those sessions (and their subagents) are skipped alongside any configured exclusion list; configured list IDs are never echoed here. |
| `increments` | Timed native incremental-shaped observations whose event time lands on the target day. Two rows can describe overlapping work. |
| `observations` | Timed native cumulative snapshots on the target day, not deltas. A missing baseline or a decrease does not establish spend or prove a reset. |
| `unallocated` | Matching untimed observations (of any kind) and all matching whole-session totals, even when a total has a timestamp. These may recur in different day exports. The pinned reader emits no whole-session totals. |
| `unknown_folder_facts` | Number of facts in the selected day or unallocated groups omitted by a filter for missing or unusable native folder metadata. Zero without a filter. |

Each fact carries:

- `harness`, exact native `session_id` (join on both), nullable `parent_session_id` from
  Slugline's `UsageFact.parent` (`null` for top-level sessions, forks, resumes, or when the agent
  records no parent: Codex and Pi name the direct parent session, Claude names the containing
  top-level session, and Antigravity names the direct parent conversation), and nullable `root_session_id` (the top
  session of a subagent, taken from Slugline's `UsageFact.root_session` when present and distinct
  from the session, otherwise resolved by following parents across the read's lineage graph in
  canonical `(source, record_line)` order; returns an ancestor only when observed with no parent or
  root, or carrying an unambiguous `root_session`, and `null` on top-level sessions, forks,
  resumes, broken chains, cycles, or conflicting ancestor lineage while keeping
  `parent_session_id`). `native_field` and optional
  `native_event_id` identify the observed channel and event where the reader provides them.
  `source` and one-based `record_line` locate the observation, not the native session.
- `kind` (`incremental`, `cumulative`, `whole_session`); `timestamp_ms` is the event time
  in Unix milliseconds or null. `record_timestamp_ms` is separately preserved, not another
  event or a fallback for date selection. Pi request start can precede its recording day.
- Optional `folder`, `model`, `provider`, `effort`, `provider_effort`, and `counter_scope`.
  `counter_series` is null or `{harness, session_id, source, scope}`; it identifies a
  series, not a continuity or reset guarantee. Model and effort on a cumulative observation
  describe its context, not attribution of the snapshot's total.
- `tokens`, with nullable integer keys `input_tokens`, `output_tokens`,
  `cache_read_input_tokens`, `cache_write_input_tokens`, `cache_write_5m_input_tokens`,
  `cache_write_1h_input_tokens`, `reasoning_output_tokens`, `image_output_tokens`, and
  `total_tokens`. Null means absent, distinct from a native zero.

In the raw form, rows are not globally time-ordered and no totals, snapshot deltas, prices, or
deduplication are performed. Do not add cumulative and incremental channels, repeat observations,
or overlapping token buckets (for example, Codex cached input is included in input).

### Daily totals JSON v1 (`--totals`)

`ringleader/usage/daily_totals.py` implements `rl usage daily --totals` as pure functions from
`DayFacts` and `SourceCoverageInput` to `DailyTotalsResult` without I/O. It emits one JSON object
with `version: 1` and `kind: "usage_daily_totals"`:

| Field | Meaning |
| --- | --- |
| `version`, `kind` | `1`, `"usage_daily_totals"`. |
| `day`, `zone`, `filter` | Same as `usage_daily` (`filter.path` is the caller's own CLI argument when set). |
| `complete`, `day_complete` | `true` iff every row in `coverage` has `complete` / `day_complete` true. Exit code is `0` when `complete` is `true`, else `1`. |
| `excluded_sessions` | Distinct sessions skipped across all declared sources, or `null` if an excluded folder could not be listed. |
| `totals` | Non-overlapping rows `{harness, session_id, parent_session_id, root_session_id, model, input, output, cache_read, cache_write, requests, cost, cost_partial}`, one per `(harness, session_id, model)`, sorted by `(harness, session_id, model is None, model or "")`. All token counts and `requests` are integers `>= 0`; `model` is kept verbatim as recorded or `null`; `requests` is the count of surviving deduplicated observations. `cost` is an unrounded float USD estimate at list prices by model family (no discounts or surcharges), or `null` when no surviving observation in the row has a price (never `0` for "no price"); `cost_partial` is `true` iff the row mixes priced and unpriced surviving observations (making `cost` a floor) and `false` when `cost` is `null`. When records of one `(harness, session_id)` disagree on `parent_session_id` or `root_session_id`, the first non-null `parent_session_id` in sorted `(source, record_line)` order wins and `root_session_id` is taken from the first event matching that parent (falling back only to events with `parent_session_id` `null`). |
| `coverage` | One `{harness, complete, reason, day_complete, undated_gaps, day_missing_usage, undated_missing_usage, excluded_sessions, gaps}` per requested harness across all of its sources, sorted by `harness`, with no filesystem paths. `excluded_sessions` is the distinct count across all sources of the harness (or `null` if any source's excluded count is unknown). `day_complete` is false when a session file changed during reading or disappeared before it could be opened, regardless of the requested day. `complete` is `true` iff `gaps` is empty; `reason` is `null` when `complete`, else the highest-precedence code in `REASON_PRIORITY`. `gaps` maps every diagnostic and counting-stage gap code to its integer count. |
| `excluded_ids` | Exact requested `{harness, session_id}` entries from `--exclude-id`, in request order. |
| `unknown_folder_facts` | Number of deduplicated day requests omitted by a scope filter for missing or unusable folder metadata (`0` without a filter). |

Counting and non-overlap rules applied by `count_day()`:

- **Only timed incremental observations on `day` in `zone` contribute to `totals`.** Cumulative
  observations and untimed or whole-session facts in `unallocated` are never summed; every fact in
  `unallocated` records `unallocated_facts` and makes `complete` and `day_complete` false.
- **Validation runs before deduplication and fork-seed dropping.** Non-integer, boolean, or
  negative token counts (across all nine `UsageCounts` fields), Codex `cache_read > input_tokens`,
  missing `session_id`, unrecognized `native_field` / `kind`, and out-of-day timestamps skip the
  offending fact and record `invalid_usage`, `missing_session_id`, `unsupported_format`, or
  `invalid_timestamp` in `gaps` (setting `complete` and `day_complete` false). Rejected paired
  Codex increment lines are tracked so their valid paired cumulative observation does not also
  emit `cumulative_only`.
- **Claude:** `claude_message_usage` events are sorted by `(source, record_line)`. Within a file,
  streaming rows sharing a `native_event_id` (`message.id`) collapse to the last line. Across
  files, when a `native_event_id` appears in two or more kept files, `daily_cli.py` inspects only
  those targeted lines in the already-kept regular files (never following symlinks and never
  reopening excluded or mixed-excluded files) and marks a row as a copy when `requestSessionId` or
  `forkedFrom.sessionId` names another session than the row's own (if any candidate file is
  skipped, disappears, or changes at that second look, that `native_event_id` falls back to path
  order without crashing or adding a gap). For each `native_event_id`, unmarked rows take
  precedence over marked copies, and ties — including when the original is missing or excluded so
  every copy is marked, or when no copy marker is present — break stably by sorted file path order.
  Unkeyed rows deduplicate by `(source, record_line)`. `input`, `cache_read`, and `cache_write` are
  already disjoint; `5m`/`1h` cache-write subsets are not added again.
- **Codex:** `codex_last_token_usage` events subtract `cache_read_input_tokens` from `input_tokens`
  so `input` and `cache_read` do not overlap (`reasoning_output_tokens` is not added again). Events
  paired on `(source, record_line)` with a validated all-zero `codex_total_token_usage` observation
  and any positive count (Ringleader's Codex fork carry-over seed) are dropped as zero requests.
  Remaining paired events deduplicate by `(session_id, obs_signature, inc_signature)` in sorted
  `(source, record_line)` order; unpaired events deduplicate by
  `(session_id, timestamp_ms, inc_signature)`. Unmatched `codex_total_token_usage` observations
  that are not all-zero baselines record `cumulative_only` (setting `complete` and `day_complete`
  false).
- **Pi and Antigravity:** incremental entries (`pi_message_usage`, `pi_usage_entry`,
  `pi_compaction_usage`, `pi_branch_summary_usage`, `pi_tool_result_usage`,
  `antigravity_planner_response_usage`, `antigravity_checkpoint_usage`) deduplicate by
  `(session_id, native_field, native_event_id)` in sorted `(source, record_line)` order, falling
  back to `(source, record_line, native_field)` when `native_event_id` is absent.
- **Folder filtering runs after deduplication.** A duplicate copy in another folder is already
  dropped, so the surviving occurrence's recorded folder decides scope membership and disjoint
  folder filters never double-count a copied request. Counting-stage gaps remain store-wide per
  harness before folder filtering.
- **Pricing runs per surviving observation via `pricing.estimate()`.** Skipped, duplicate,
  out-of-scope, and Codex fork-seed facts never contribute to `cost` or `cost_partial`. Each
  observation is estimated by model family at list prices (no discounts or surcharges) using the
  already-separated non-overlapping counts (so Codex cached input is never charged twice).
  One-hour cache writes (`cache_write_1h_input_tokens`) are priced at `2x` input while remaining
  cache writes use the 5-minute rate; when a fact carries `cache_write_input_tokens` without a
  5m/1h split, all of it is treated as 5-minute cache writes (matching `pricing.estimate()`).
  Unknown or `null` models and observations whose provider is in `ROUTED_PROVIDERS` (matched
  case-insensitively) yield no price (`None`); because rows group by `(harness, session_id, model)`,
  a single row can mix priced and unpriced providers and report a floor with `cost_partial: true`.
  Costs are kept as unrounded floats so small priced rows are never rounded to `0`. Any consumer
  summing `cost` across rows must report unpriced tokens separately rather than treating `null` or
  partial rows as `$0`.
- **`REASON_PRIORITY`:** `source_unavailable`, `invalid_root`, `unsafe_path`,
  `unsupported_harness`, `unsupported_format`, `excluded`, `mixed_or_unknown`,
  `conflicting_admission`, `source_changed`, `malformed_record`, `incomplete_record`,
  `missing_session_id`, `invalid_timestamp`, `invalid_usage`, `unallocated_facts`,
  `cumulative_only`, `incomplete`, `missing_usage`. Any unknown gap code resolves to `incomplete`
  ahead of `missing_usage`, so real gaps always take precedence over `missing_usage`.

### Readers

| Module | Reads |
|---|---|
| `claude.py` | `~/.claude/projects/*.jsonl` usage records |
| `codex.py` | `~/.codex/sessions/**/*.jsonl` and `.jsonl.zst` (plain wins when both exist); record ids keep the plain path, so compression changes no id |
| `devin.py` | `$XDG_DATA_HOME/devin/cli/sessions.db` assistant `message_nodes`, SQLite read-only |
| `droid.py` | `~/.factory/sessions/*/<uuid>.settings.json` sidecars, not the transcripts |
| `opencode.py` | `$XDG_DATA_HOME/opencode/opencode.db` in SQLite read-only mode |
| `pi.py` | `~/.pi/agent/sessions/**` |

### Local checkpoints

[`checkpoint.py`](../../ringleader/usage/checkpoint.py) keeps parsed usage in
`usage/local-v4.sqlite` under the state directory. Each namespace includes the reader and both
the absolute path and original spelling of the configured source root. This keeps live and
archived sources independent and preserves path-based export identities for relative roots.
Within a namespace, a checkpoint matches an absolute input path, a variant and the input
fingerprint. Fingerprints use device, inode, size, nanosecond mtime and ctime, and include
companion files where applicable. A missing companion has its own signature value.

- Claude keeps the last assistant row with usable token counts for each `(message.id, requestId)`
  pair in a file, along with whether that row is a fork copy (`is_copied_row`: `requestSessionId`
  or `forkedFrom.sessionId` naming another session than the row's own). That row supplies the
  timestamp and all counts. Across files, unmarked rows win over marked copies, and ties break by
  sorted path order (`prefer_original`), matching `daily_totals.py` and `analysis/rollups.py`. A
  growing file is read again so a later row can replace an earlier count.
- Codex usage variants include `REPLAY_VERSION`. Latest captured windows use a separate
  namespace and store only the latest snapshot per window kind within each rollout.
  An I/O failure reading project metadata still yields uncached usage with an unknown
  project. Transient failures in fork detection or window extraction also leave the
  rollout eligible for retry.
- Droid fingerprints both the transcript and settings sidecar. It stores the header session ID
  and the optional normalized record. If sidecar data is unreadable, malformed or has a
  counter that fails integer conversion, the first sorted path still owns the session when
  its header is readable. A later scan retries that read. Each yielded record is a copy of
  the reader's memoized record.
- OpenCode fingerprints the resolved database and its actual `-wal`, including when the
  configured database path is a symlink. Reads keep their SQL date and session filters.
  Summary and session-prefix queries each retain up to four recently written filter variants
  per database, so one-off session lookups cannot evict recurring summaries. The latest
  response has a separate namespace.

Readers rediscover source files on each invocation. They read selected changed files from the
start and stream records as they parse. Results over 1 MiB of encoded payload still stream and
are read again next time. Completed entries flush in short transactions at 64 entries or 1 MiB
of pending payload. Context exit flushes completed entries and closes SQLite, including on
early iterator exit. A completed read must pass a fingerprint check at the end of parsing and
again under the SQLite write lock. The next scan retries any incomplete input. Cleanup takes
the same lock before confirming that source paths are missing and pruning their entries in
the active namespace. Vacuuming runs when SQLite has free pages to reclaim. Warm hits with
no pending cleanup use read queries alone.

The configured and resolved state paths must have ancestors owned by the current user or root.
Group or world writable ancestors require the sticky bit. The cache verifies ownership and
applies directory mode `0700` and database mode `0600` through open descriptors. Existing cache
files must be singly linked regular files with a SQLite header and the cache application ID.
New databases get their identity, schema and incremental autovacuum setting in a private
temporary file before an atomic link publishes them at the cache path.

SQLite waits up to 100 ms for a busy lock. An unavailable cache falls back to source reads.
Checksums and typed decoders make an invalid entry a cache miss and a successful reread can
replace it.

Bump `checkpoint.VERSION` when changing persisted shapes or extraction semantics. The
[version pin](../../tests/test_usage_checkpoint.py) covers the schema, stored record fields and
typed decoders. Each version uses its own file. Removing `usage/local-v4.sqlite` while usage
commands are idle forces a cold read. The cache stores derived data and leaves agent inputs
intact. See the [repeatable checkpoint benchmark](../tests/local-usage-checkpoints/README.md).

### Aggregation

`rollup(records, key)` buckets a record stream by any key function into `Bucket` totals;
`base.record_day()` and the `_KEYS` map in `commands/usage.py` supply the `--by day|home|model|project|
session|source` options; `--by repo` resolves each distinct working directory once through
`gitinfo.resolve_many` and keeps the directory when the lookup fails. `in_window()` applies `--since` / `--until`, which argparse parses into
`date`s at the CLI edge (anything but `YYYY-MM-DD` exits 2); readers' `records(since=...)` take
that `date`, never a string. `record_day()` is the date part of the record's UTC timestamp, so
every day here is a UTC date.

`pricing.py` maps a model string to a family (`model_family()`) and estimates cost
(`estimate()`). Prices are a hardcoded table — deliberately, so the tool needs no network — and
therefore go stale when a provider reprices. An unrecognized model yields `None` rather than a
wrong number.

`estimate()` prices `cache_write_1h` (a subset of `cache_write`, read from
`usage.cache_creation.ephemeral_1h_input_tokens`) at 2x the input price and the remaining cache
writes at the table's cache-write price (1.25x). `model_family()` covers Claude (`opus`, `sonnet`,
`haiku`, `fable` and `mythos`), OpenAI GPT-6 variants (`gpt-6-astra`, `gpt-6.2/6.3-astra`,
`gpt-6/6.1/6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`), Google Gemini (`gemini-4-argon`,
`gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-helium`), and Meta Muse Wonder
(`muse-wonder*`), stripping provider prefixes and `:thinking` suffixes. Exports written before
`cache_write_1h` existed load with it at 0.

`ROUTED_PROVIDERS` is the short-circuit before the table is consulted at all: a provider that
routes requests and bills its own units cannot be priced from the model vendor's list price.
`factory` and `devin` are the members, so no droid or devin record reports a cost, even when
Devin names a Claude model (`claude-opus-5-5-high`): Cognition bills ACUs.

### Droid, and its two approximations

`droid.py` is the one reader whose numbers are not in the transcript. Each session's
`<uuid>.settings.json` sidecar holds the totals, so the reader emits **one record per session**,
stamped at the transcript's mtime. Two consequences are worth stating rather than hiding:

- **`--by day` mixes granularities.** A long droid session's whole spend lands on the day it was
  last touched, beside per-turn records from every other source.
- **`--by model` attributes a whole session to one model.** Droid transcripts carry no per-message
  model, so an auto-routed session is credited to whichever model `effectiveFactoryRouterModel`
  last recorded.

Every droid thread reports its **own** `tokenUsage`, subagents included. The sidecar also carries
`inclusiveTokenUsage` and `childInclusiveTokenUsageBySessionId`, which would let one top-level
session stand for its whole subtree, but that attribution depends on which threads happen to share
a store. `rl session archive` moves a parent into `archive/` and leaves its subagents in
`~/.factory/sessions`, so `rl usage --archived` would then count a subagent once on its own and
again inside its parent's inclusive figure. Own-usage sums to the same total by construction and
does not shift when a session is archived, deleted or pruned.

### Subscription windows

`WindowSnapshot` carries a window's label, percentage used, and reset time.

- **Codex** writes its window state to disk, so `collect_windows()` just reads it.
- **Claude Code** does not. `claude_limits.py` reads a capture file written by a `statusLine`
  hook that `rl install statusline` wires in — Claude Code hands the status line a JSON payload
  containing the limits, and the snippet saves it.

`_WINDOWS` maps `five_hour` → `("5h", 300 minutes)` and `seven_day` → `("weekly", 10080)`.
`_EPOCH_LEAK_FLOOR` guards a real upstream quirk: a field documented as a percentage sometimes
carries a `resets_at` epoch instead, so any "percentage" above 1000 is reinterpreted as a
timestamp.

### Archived usage

`collect_archived()` in `commands/usage.py` reads the same `UsageRecord` stream out of
`archive_root()` (`~/.local/share/ringleader/archive/<slug>/*.jsonl`). It dispatches
through `aggregate.READERS` so every archivable source is included, and respects
`--source` filtering; each reader only emits records matching its own JSON shape
(`"token_count"` events vs `"assistant"` messages), so a codex `**/*.jsonl` glob
matching Claude's `*/*.jsonl` paths still produces no double-counting. `rl usage
--archived` merges that stream with live records and then `dedupe()`s. Claude, Codex and Droid
produce archivable transcripts today — OpenCode and Pi use separate stores. Droid's archived
figures still come from its `.settings.json` sidecars, which archiving carries along as
companion files.

### Cross-machine merge

`transfer.py` handles multi-machine totals. `write_export()` dumps records tagged with a
`machine_id()`; `load_exports(dir)` reads a directory of them; `dedupe()` drops records seen
twice. `rl usage --merge <dir>` is the consumer.

## Key entry points

- `usage/base.py` — `UsageRecord`, `WindowSnapshot`, `UsageReader`.
- `usage/aggregate.py` — `READERS`, `rollup()`, `in_window()`.
- `usage/pricing.py` — `PRICES`, `estimate()`.
- `usage/capture.py` — shared status-line capture reader (`read_capture_json()`, `parse_captured_at()`, `CaptureError`, 64 KiB cap, non-blocking regular-file check, 60s future-timestamp tolerance).
- `usage/claude_limits.py` — `read_windows()`, `read_windows_report()`, `read_capture()`, `default_capture_path()`.
- `usage/codex_capture.py` — `capture_from_hook_payload()` and `rl usage capture codex`, capturing rate limits from one ended default-home Codex rollout (backward chunk scan on `.jsonl`).
- `usage/codex_limits.py` — `read_capture()`, `read_capture_report()`, `default_capture_path()`.
- `usage/antigravity_limits.py` — `read_capture()`, `default_capture_path()`.
- `usage/antigravity_subscription.py` — `read_usage()`, `parse_usage()`, bounded `agy usage --json` runner.
- `usage/antigravity_capture.py` — `rl usage capture antigravity`, the capture's writer. `cli.main`
  dispatches it before the other imports, because it runs on every status-line redraw.
- `commands/usage.py` — local accounting and remote command routing.

### Remote reporting foundations

Bare `rl usage`, `rl usage local` and `rl data tokens` share `local_summary()`.
The remote models in `remote_types.py` are separate from `UsageRecord` and
`WindowSnapshot`. Their version 1 JSON explicitly serializes validated data, preserves
unknown values as null, rejects boolean/nonfinite numbers and uses opaque identity labels.
The standalone document has `version: 1`, `kind: subscription|token` and a `results` array.
Every result carries provider, scope, identity, status, fetched_at, cached, stale, data and
diagnostic fields. Status is `ok`, `not_configured`, `uncached` or `error`; diagnostics carry
code, message and nullable retry_at. Data follows the scope's dataclass in `remote_types.py`.
The JSON goldens in `tests/goldens/usage/` pin subscription window fields and the three
OpenRouter report shapes, including null versus zero. Legacy local JSON retains its existing
shape.

`remote_http.py` launches an internal fixed-endpoint GET worker with a 15-second parent
deadline. The parent and worker both check the production endpoint allowlist. Fixture tests
inject a transport or connection. Request headers travel through framed private
stdin and bounded stdout carries the reply. The HTTP and Keychain helpers receive an allowlisted
environment. The worker verifies TLS, refuses redirects and reads bodies for successful responses.
Throttling replies return their status and Retry-After headers without a body read. Ringleader
maps failures to fixed diagnostics and discards subprocess stderr. Timeout and
cancellation kill and reap the child.

`remote_cache.py` stores normalized snapshots in `usage/remote-v1.json` under the state dir.
Snapshots are partitioned by provider, report, credential/profile fingerprint and query bounds.
`Retry-After` on HTTP 429 or 503 sets endpoint backoff for up to 24 hours, across query ranges
and explicit refreshes. The retry time tells the user when to run the command again. Successful
snapshots survive failed refreshes, whose attached data remains explicitly stale. Cache-only
commands read the cache once and select the last fetched scope without consulting credentials.
The compact internal format remains version 1 and reads earlier version 1 snapshots. Older
development builds require the earlier encoding. A dedicated nonblocking lock waits at most
one second and protects reload/merge plus owner-only atomic replacement.
The cache validates stored timestamps against the wall clock after reading them. Writes
keep the original attempt time for ordering, so overlapping attempts can save independent
results and late older successes cannot replace newer ones. A successful replacement of an
invalid cache reports `cache_repaired`. An unsupported cache version is preserved and reported safely.
An ordinary endpoint failure preserves overlapping Retry-After instructions. A newer success
clears earlier instructions for that endpoint.

The config stores only `usage.claude_auth`, `usage.codex_auth`, `usage.antigravity_auth` and
`usage.cache_seconds` preferences. Validation is lazy at the remote command boundary, so malformed remote settings
cannot break local accounting; `rl config set` validates values before saving them.

### Subscription providers

`subscription.py` coordinates independent Claude, Codex and Antigravity quota reports (plain
`rl usage subscription` defaults to Claude and Codex; Antigravity runs with `--source antigravity`).
Claude can reuse a fresh snapshot for the resolved OAuth credential and profile. Each online Codex
call fetches because the account ID is only available from the app-server response. If a
successful reply has a missing or empty `accountId`, the snapshot uses the `unknown`
cache key and a null report identity. Cached output shows the last fetched identity and
marks elapsed reset times as expired without showing them as current utilization.

`claude_credentials.py` reads the environment token or the selected agent profile.
Agent credentials require a future expiry and the `user:profile` OAuth scope. On macOS the
native Keychain path requires both Claude profile overrides to be unset and `HOME` to match the
real UID's account home. `claude_keychain.py` uses an exact service query in a bounded,
noninteractive helper and reports access denials or multiple matches. Custom profiles use
the exact credentials file. Tests isolate profile state and stub the native credential reader.
The OAuth adapter makes one GET to the fixed usage endpoint and normalizes overall and
model-scoped quota windows. Flat model windows fill missing scoped fields by exact normalized
model ID first, then by a display alias with a single owner. Ambiguous flat windows stay separate.
The credential path, request headers and quota parser adapt CodexBar at the revision
and source paths recorded in [Third-party notices](../../THIRD_PARTY_NOTICES.md).

`codex_subscription.py` verifies Codex CLI 0.170.0 or newer, initializes its bounded
stdio app-server client with explicit gateway OAuth, and requests only account quota.
It prefers current metered buckets over the legacy single-bucket reply. The subprocess
uses normal Codex configuration with Claude and OpenRouter report credentials removed from its
environment. Startup may load plugins and Codex may persist its ordinary auth refresh.
Ringleader sends no login or inference requests.

### OpenRouter reports

`token.py` coordinates independent key, activity, and credits reports. `openrouter.py`
uses the fixed `/api/v1/key` endpoint with the ordinary API key and the fixed
`/api/v1/activity` and `/api/v1/credits` endpoints with the management key. Results use
a credential fingerprint for identity and keep the scopes and OpenRouter and external BYOK
figures separate. [Key API](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-api-key)
[Activity API](https://openrouter.ai/docs/api/api-reference/analytics/get-user-activity-grouped-by-endpoint)
[Credits API](https://openrouter.ai/docs/api/api-reference/credits/get-remaining-credits)

Activity uses one request for the provider's rolling 30 completed UTC days, validates
calendar dates, and filters rows to the inclusive requested range. If the UTC date
changes during the request, the report returns a diagnostic and a subsequent invocation
can request the new period. Cache lookup uses exact dates online and the requested day
count offline. Endpoint backoff applies across date ranges for the same credential.
Allowed fields are validated and strings containing supplied credentials are rejected
before any output or cache write.

An actual report error returns exit 1 with other results intact. Cache-only read errors
also return exit 1. A successful live report with a cache warning retains status `ok`
and is usable. Cold cache-only lookups carry status `uncached` and are informational.

### Usage accounts

`accounts.py` keeps the account list in `usage/accounts.json` under the state dir and the rules
for adding, updating, removing and hiding accounts; `account_cli.py` is `rl usage account`.
An added account is a key account (keys in the credential store) or a Codex profile folder under
`usage/codex-homes/<id>`. Detected accounts are computed on every call and never stored: the
default Claude Code profile when anything is at `claude-limits.json`, the default Codex home when it holds
`auth.json` or anything is at `codex-limits.json`, Antigravity when anything is at its capture path, and one account per provider whose key
variable is set in rl's environment — or, for environment subscription providers (`droid`, `opencode-go`,
`vercel-token-pass`) whose variable is unset, when `usage/remote-v2.json` already holds a saved
successful subscription report for that account (an unreadable cache is ignored during detection so other accounts remain intact). A
capture that is not a readable regular file therefore stays
listed, and its report is `capture_invalid`. Only hidden detected ids are stored. Detected ids hash what was detected, so they are stable without a
write.

`secret_store.py` writes keys to the macOS Keychain through `/usr/bin/security` only: `security
-i` with `add-generic-password -U` on stdin (read back to confirm), `find-generic-password -w`,
`delete-generic-password`, no `-T`/`-A`, a minimal environment and a 10 s timeout. Keys are
printable ASCII without spaces, quotes or backslashes, because `security -i` tokenizes its own
command line. `FileStore` replaces the Keychain for tests and `gui_world`; `open_store` honours
`RINGLEADER_USAGE_SECRET_FILE` only for an absolute path under a directory with a `.gui-world`
marker, and refuses otherwise rather than falling back to the Keychain. The test suite replaces
`run_security` with a function that fails the test.

Every list write holds `usage/accounts.lock` (2 s, else `busy`) with SIGTERM blocked. An add
appends an intent, stores the keys or creates the folder, then writes the account and drops the
intent; a failed step deletes what it stored. Remove writes the list without the account (plus an
intent), then deletes the keys and a managed folder, then drops the intent. `list` deletes the keys
and managed folders of intents whose account is not listed, which is what a crash leaves behind.
Each Codex profile has a lock under `usage/locks/`; `remove` refuses with `busy` while another rl
process holds it, and `add` (on a terminal) and `sign-in` hold it across the `codex login` child
process (letting the child inherit the descriptor) and release it before fetching the account's
allowance. Both default to `--device-auth` when `SSH_CONNECTION`, `SSH_CLIENT` or `SSH_TTY` is set
and accept `--device-auth` / `--no-device-auth`. The list stores a SHA-256
fingerprint per key for report caching. See [ADR 0019](../decisions/0019-store-usage-account-credentials-in-the-keychain.md)
and the [contract](json-contract.md#usage-json-version-1).

### Per-account reports

`account_reports.py` answers `--account=ID`. It resolves the account through the list, so a
report is always found by account id, and builds one result per report with the `AccountRef`
attached. The Claude account reads `claude_limits.read_capture()` from the path its detected
entry carries (no TTL; staleness is a flag, not a cutoff). A Codex profile runs the same
app-server client as the legacy report with `CODEX_HOME` passed explicitly, while holding the
folder's lock from `accounts.home_lock`, so two rl processes never share one profile's refresh
token. Key accounts go through `_keyed`, which mirrors the legacy OpenRouter flow (snapshot reuse,
endpoint backoff, stale data after a failure, secret scrubbing) but keys the cache by account.
The detected default Codex account combines on-demand `codex app-server` fetches (when
`usage.codex_auth` is `agent`) with `codex_limits.read_capture_report()`, picking whichever figure
is newer and deriving staleness from its age. Because rollouts name no account, `codex-limits.json`
is only written for and attached to `~/.codex` (never another `CODEX_HOME` or an added profile
account). In `codex_capture.py`, `rl session sweep --from-hook` captures every ended session (not
only `finishOnExit`) within a 0.5 s deadline and a 0.25 s lock wait so the sweep keeps its budget
inside Codex's 3 s hook timeout. Captured windows keep Codex's `limit_id:slot` keys and real
`window_minutes` so they match `codex app-server` results. See the
[capture contract](json-contract.md#codex-session-end-capture).
The Antigravity account combines on-demand `agy usage --json` fetches (when
`usage.antigravity_auth` is `agent`) with `antigravity_limits.read_capture()`, picking whichever
figure is newer and deriving staleness from its age. Its detected id
hashes a constant so both sources report under the same account, and configured `usage.homes`
Antigravity entries get their own account ids without sharing the default capture. See the
[capture contract](json-contract.md#antigravity-status-line-capture).

`account_reports.saved_limits()` is `rl usage limits`: it lists accounts with
`accounts.saved_accounts()`, which never finishes an interrupted add or remove, and runs the same
report code as `--account=ID --cached` for each subscription account. One account's failure is
caught there and becomes that account's error result.

`account_refresh.refresh_limits()` is `rl usage limits --refresh`: it runs an offline pre-check
per visible subscription account (leaving Claude as `not_fetchable`/`capture_only`, leaving fresh
accounts untouched without opening the keychain or starting a process, honoring backoff, and
marking missing opt-in/login/key as `not_fetchable`), then fetches due accounts concurrently in a
thread pool under one shared monotonic deadline (`--timeout`, default `60s`). The deadline and a
shared cancellation event propagate into `codex_subscription`, `antigravity_subscription`,
`remote_http`, `KeychainStore` and `RemoteCache._lock`; the main thread handles `SIGINT`/`SIGTERM`
to cancel all workers and reap every child process before exiting, and cache writes are serialized
so parallel saves lose no result. The exit code comes from `RefreshLimitsDocument.has_failures`, or
from `has_strict_failures` with `--strict`.

`--cached` uses the fingerprint stored in the list (or derived from the environment value), so
an offline read never touches the Keychain. When an environment subscription account's variable is
unset, `--cached` (including `rl usage limits` and the inbox's initial load) queries
`RemoteCache.latest_for` without a fingerprint so the newest saved successful report is returned
regardless of which key fetched it; default and `--refresh` calls still return `missing_key`, and
`rl usage account list`, `remove` and `unhide` work without the variable.

`RemoteCache(version=2)` stores these in `usage/remote-v2.json`: the same entry format with an
`account` field in each key, a `latest_for(AccountQuery)` lookup and `purge_account()`, which
`account remove` calls to drop an account's entries and the backoffs of every key it used.
Version 1 entries never carry an account and version 2 entries always do; `save` refuses a key of
the wrong kind. The commands without `--account` are unchanged and keep `remote-v1.json`.

### Key subscription providers

`factory.py` (droid), `opencode_go.py` (opencode-go) and `vercel_token_pass.py`
(vercel-token-pass) each make one bearer-key GET through
`key_http.get_json`, which maps 401, 403, 429 and 503 to `auth_denied`, `scope_denied`,
`rate_limited` and `service_unavailable` (with `retry_at` from `Retry-After`) and never puts the key
in a message. The endpoints are in `remote_http`'s allowlist, so they go through the same worker
as the other providers. A response that contains the key is rejected as invalid. They run only
for usage accounts, through `account_reports._keyed`, with endpoint backoff under the
`subscription` endpoint name. See the [provider reference](../reference/provider-usage.md) for
what is and is not verified.

### Inbox usage views

`home/screens/usage.py` uses the same cancellable CLI runner as the command palette.
Local runs the two offline reports in sequence, restores completed output on return to the
view, and reruns them on `r`. Subscription and Token list every visible usage account of their
scope: they run `rl usage <view> --cached --_inbox --_accounts` on activation, which answers
each account's report in account order (`account_reports.all_accounts`), and the screen renders
them grouped under the account label (`remote_render.inbox_reports_text`). With no accounts the
view says how to add one; adding accounts stays with the CLI and the circus app.
`r` starts a remote refresh, `c` cancels, and switching views invalidates the previous job's
generation. The private `--_inbox` flag returns a bounded, structured subprocess reply and is
mutually exclusive with public `--json`. The screen retains the last displayed data by account,
provider and scope, so two accounts of one provider keep separate previous reports. Retained snapshots keep their original identity and fetch time under **Previous report**
while loading or after cancellation. They also appear when completion does not supply a snapshot
at least as recent as the retained one. The inbox displays at most 30 activity rows and reports the
full row count. It offers the cache-only command for the latest saved report or an explicit fetch
command when saving the preview failed. The public CLI renders the full activity report in text
and JSON.
The CLI manages the cache and the runner manages processes. Usage reads run outside the registry
writer queue.

Strict Textual tests cover navigation, cancellation, late completion, narrow rendering,
and CLI output through an injected fixture transport. The real PTY scenario exercises the
same CLI with isolated stores and empty credentials. For provider documentation and opt-in
manual checks, see [provider usage](../reference/provider-usage.md).

## Gotchas

- **Captured Claude windows need `rl install statusline` first**, and only populate after the first API
  response in a session. Before that, `rl usage windows` reports nothing for Claude and says so.
  Pro/Max only, Claude Code v2.1.251+ (earlier versions do not send `prompt_cache`, which the snippet
  uses to date the capture; subagent requests do not move `prompt_cache`).
- **A percentage over 1000 is an epoch**, not a percentage — see `_EPOCH_LEAK_FLOOR`.
- **`PRICES` is a static table.** Cost figures are estimates and drift with provider pricing.
- **`--days` defaults to 7**, so a bare `rl usage` is a week, not all time. `--all` widens it.
- **Local usage discovers files on every run and reuses eligible checkpoints.** The default
  seven-day window is anchored on `latest_day()`; file readers retain their mtime prefilter.
  `--archived` and `--merge` anchor on pooled records and deduplicate the combined set. Droid
  considers every header/sidecar checkpoint because its first-path session ownership must stay
  stable. OpenCode retains its SQL response-date filter when refreshing a query checkpoint.
  A cold `--all` run still reads the whole selected history.
- **Claude subagents count toward the parent.** `*/<sid>/subagents/agent-*.jsonl` and
  `*/<sid>/subagents/workflows/*/agent-*.jsonl` are read with the main transcripts, and
  `claude.session_of()` credits them to `<sid>`. Files are ordered by `str(path)` before the
  shared `(message id, requestId)` dedupe, so `<sid>.jsonl` is read before `<sid>/subagents/...`.
- **Codex forks count once.** A forked or spawned rollout replays its parent's history before its
  own events. `codex.own_events_start()` finds where they begin (the `subagent_history_start_ordinal`
  in `session_meta`, else the first `thread_settings_applied` carrying the rollout's own id; 0
  when the rollout is not a fork) and earlier lines are skipped. An ordinal at or past the last
  line is not trusted: the start is then the first event stamped more than a second after
  `session_meta`. In observed rollouts `token_count`
  events carry no thread id, so `own_thread()` only filters payloads that do. The carry-over
  `token_count` row Ringleader writes into a Codex fork (`total_token_usage` present and all zero
  while `last_token_usage` is non-zero) is ignored by local usage and analysis; in `rl usage daily`,
  its `codex_last_token_usage` increment is dropped while its zero `codex_total_token_usage`
  observation stays as the fork's cumulative baseline. Each token_count takes
  the model of the latest `turn_context` after the start. `windows()` is unaffected.
  Each fork's start is cached in `analysis/codex-own-starts.json` under the state dir
  (`StartCache`, keyed by path and stat fingerprint, versioned by `REPLAY_VERSION`), so a later run
  re-reads a fork's head only when the file changed. A reader loads the cache on first use and
  keeps it for `latest_day` and `records`; `rl usage` writes it once, at the end of the command,
  with a private atomic write. `rl analyze` reads the same file and never writes it; see
  [analysis](analysis.md#codex-start-cache).
- **Pi nested runs** (`<proj>/<stem>/<hash>/run-N/session.jsonl`) take the parent session's id. Reviewer transcripts
  (`<proj>/subagent-artifacts/<uuid>_reviewer_transcript.jsonl`) are not read: each duplicates a
  nested run, so counting both double-counts the reviewer's tokens.
- **`rl usage session <id>` must agree with `--by session`.** Claude records are deduped by
  `(message.id, requestId)` using the shared rule (`is_copied_row` / `prefer_original`): unmarked
  rows win over marked copies (`requestSessionId` or `forkedFrom.sessionId` naming another
  session), then sorted file path order. For Claude, the command first reads transcripts in the
  target's own project directory up to the target; only if a target row still remains marked as a
  copy after that pass does it scan the remaining visible files so an unmarked original sorting
  later (or in another project directory) still wins. `rl usage local --archived` preserves copy
  status across the live-and-archived merge so an archived unmarked original beats a live fork
  copy. Excluded files are never opened. The other readers open only files whose name carries the
  id prefix.
- **`rl usage windows` reads Codex rollouts newest first.** It stops once both windows have their
  latest snapshot, or, while one kind is still missing, once the files are more than a week older
  than the newest snapshot found. A kind last seen over a week before the newest snapshot is
  therefore not reported, even as expired.
- **Droid records are never priced**, and `rl usage windows` does not cover droid. Factory bills
  credits, and its window state is API-only — deliberately deferred, not overlooked.
- **The droid reader skips `sessions/btw/`**, droid's fork layout, exactly as the Source does. A
  fork filed there is never re-filed under a launch-dir slug, so its tokens are left out for good
  rather than counted later. Droid's third layout, `sessions/<uuid>.jsonl` at the global root, is
  read like any project directory.
- **Devin usage is one record per request, counted once store-wide.** Compaction re-sends
  assistant nodes and a fork copies its origin's, so one `request_id` can sit on many nodes and in
  two sessions (24,197 nodes, 6,944 requests locally). The reader reads every branch and subagent
  in `ORDER BY` session age and keeps each request's first row, so a copy lands on the older
  session. Filtering by `--since` or a session prefix happens after that, so a fork made after the
  window opens cannot claim a request its origin paid for. The one query is checkpointed whole and
  reruns when the database or its WAL changes.
- **OpenCode usage comes from assistant message rows.** The reader emits one immutable record per
  response so date windows and model grouping reflect when each response happened. It joins the
  owning session's opaque `project_id` to `project.worktree`, and includes child/sub-agent rows
  because their spend is separate from the parent. The curation Source excludes those rows because
  they are not user-owned resumable sessions. The reader never derives a project id from a path or
  writes the database.

## Why

Parsing local agent state rather than querying a billing API: it needs no credential, works
offline, covers agents that expose no API at all, and keeps working when a provider changes its
reporting surface. The cost is that pricing is a table we maintain.

## Related

- [features/usage-analytics.md](../features/usage-analytics.md)
- [reference/provider-usage.md](../reference/provider-usage.md)
- [reference/agent-session-management.md](../reference/agent-session-management.md) — where each
  agent puts its transcripts
