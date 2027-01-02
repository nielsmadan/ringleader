# JSON contract (version 1)

Modules: `ringleader/contract.py` (pure documents), `ringleader/contract_io.py` (list, scan, tail,
the JSON emitter and the guarded-path runner), `ringleader/guarded.py` (the guarded decisions),
`ringleader/guard_args.py` (the shared `--json` / `--if-*` flags), `ringleader/handoff.py` (the
agent handoff plan), `ringleader/devtools/gui_world.py` (a synthetic world for development and
QA, shipped in the wheel).

## Purpose

Some `rl` commands have a machine mode for the circus desktop app. In machine mode a command
prints exactly one JSON document on stdout and nothing else. The mode is for programs, not hands,
and is versioned: every document carries `"version": 1`. It exists to keep the app's logic out of
ringleader (the client decides what to show) while keeping ringleader's rules (revalidation,
presence, lifecycle, locks) in one place.

## Commands

```text
rl --version
rl inbox --json [--scan] [--registry=PATH]
rl data export ID [ID ...] --json [--max-chars=N] [--registry=PATH]
rl handoff triage --project=KEY --agent=AGENT --dry-run --json [--registry=PATH]
rl session locate --source {claude-code,codex,pi} ID --json [--registry=PATH]

rl session archive       ID GUARD
rl session delete        ID GUARD
rl session harvest       ID --archive GUARD
rl session snooze        ID --until=ISO GUARD
rl session keep          ID GUARD
rl session unkeep        ID GUARD
rl session wake          ID GUARD
rl session mark reviewed ID GUARD

GUARD := [--json] --if-mtime=MTIME [--if-fingerprint=FP] [--registry=PATH]
```

`--registry` defaults to the registry under `$XDG_DATA_HOME/ringleader`. IDs are qualified:
`<source>:<sessionId>` (for example `claude-code:3f2a…`), the same form as `SessionRow.id`.

- **`rl --version`** prints `rl X.Y.Z` (the installed package version, from `pyproject.toml`)
  and exits 0. It is plain text, not a document. An `rl` older than 0.2.0 exits 2 with `unknown
  command '--version'`, which a client can read as "needs an update".
- **`rl inbox --json`** reads the registry once and prints the inbox rows (see Documents). With
  `--scan` it first runs `refresh.refresh_registry` (persisting) and the list it prints carries a
  `scan` summary. Without `--scan` it never scans.
- **`rl data export --json`** takes 1 to 16 distinct IDs; more, or a repeated ID, is a usage
  error. `--max-chars` applies per item (default 200000, allowed 1000 to 2000000). Items come back
  in request order. One unreadable item never fails the batch: its `unavailable` field says why
  and its `text` is `""`. Each item also carries the registry thread's `mtime` and
  `file_fingerprint` at read time (both `null` when the ID is not in the registry). A client caches
  a tail under the item's own `(id, mtime, file_fingerprint)`, so a tail read after a rescan
  changed the thread never poses as the old row's tail.
- **`rl handoff triage --dry-run --json`** plans the TUI's "triage with an agent" (`t`) for one
  project and prints the directory and argv without launching anything (see `handoff` below). The
  client launches the same command without `--dry-run --json` in a terminal: `rl` then `chdir`s
  to that directory and `execvpe`s the agent, as `rl resume` does.
- **`rl session locate --source {claude-code,codex,pi} ID --json`** reports where a session's
  transcript files live without opening any transcript or agent database and without writing,
  scanning, unarchiving, or creating a lock file (see `session_location` below). Exit 0 for every
  state; exit 1 with an `error` document when the registry or exclusion list cannot be read; exit 2
  with nothing on stdout for usage errors.
- **The seven session verbs** apply one decision to one session when called with the guard; see
  Guarded decisions. Without `--json` and without any `--if-*` flag they are the plain verbs and
  behave as they always did.

## Argument rules

Each violation is a usage error: exit 2, usage on stderr, nothing on stdout.

- `inbox`: `--scan` needs `--json`; `--json` cannot be combined with `--read-only`.
- `handoff triage`: `--project` and `--agent` are required; `--project` is a `project_key`, or a
  project label that exactly one waiting project has; `--agent` is one of the launchable agents,
  by source name or display name (`claude-code` or `claude`); `--json` needs `--dry-run`.
- `data export`: the positional is `ID [ID ...]`. Two or more IDs without `--json` is
  `more than one ID needs --json`, and `--max-chars` without `--json` is `--max-chars needs
  --json`; a single ID without `--json` is the plain export, unchanged. `--out` cannot be
  combined with `--json`. With `--json`: 1 to 16 distinct IDs and `--max-chars` within range.
- Guarded path (selected by `--json`, `--if-mtime` or `--if-fingerprint` on a session verb):
  `--if-mtime` is required (`--json` or `--if-fingerprint` alone is a usage error; an empty
  `--if-mtime=` counts as given). The ID is required and must contain `:`.
- Rejected on the guarded path: `archive --archive-root` and `--summary-file`; `harvest
  --current`, `--from-file` and `--dry-run`; `snooze --for`. The error names the flag.
- `harvest` needs `--archive` on the guarded path (the guarded harvest saves and archives), and
  `--archive` without `--if-mtime` is a usage error. `snooze` needs `--until`.
- `keep --yes` is accepted and ignored on the guarded path. `snooze`, `keep`, `unkeep`, `wake`
  and `mark reviewed` accept `--if-fingerprint` and do not use it.
- `--until` that is unparsable, naive or in the past is a `refused` outcome, not a usage error.

## Output and exit codes

- stdout holds one document, written by one emitter (`contract_io.emit`): `sys.stdout.flush()`,
  then `sys.stdout.buffer.write(contract.encode_document(doc))`, then flush. `encode_document` is
  `(json.dumps(doc, ensure_ascii=False) + "\n").encode("utf-8", "replace")`, so a lone UTF-16
  surrogate from a transcript becomes `?` instead of crashing the process.
- All work runs inside `contextlib.redirect_stdout(sys.stderr)` (`contract_io.run_json`), so stray
  prints from library code go to stderr. The emitter runs after that block.
- Exit 0 when the requested document was printed, including a guarded outcome whose status is
  `refused`, `empty` or `failed`.
- Exit 1 with `{"version": 1, "kind": "error", "message": …}` for an expected failure:
  `OSError`, `ValueError` (which covers `AmbiguousSession`), `KeyError`, `RuntimeError` (which
  covers `RegistryConflict`). Registry loads, presence probes and refreshes all run inside
  `run_json`, so the router's own `rl: …` handler never sees them.
- Exit 2 for usage errors: usage on stderr, no JSON. An `rl` that predates the contract exits 2
  with `unrecognized arguments: --json` or `unknown command` for `rl inbox --json`.
- SIGTERM during a guarded decision exits 143 (see Guarded decisions).

Without `--json` a guarded verb prints for humans:

- `ok` and `empty`: the message on stdout, then `path` on stdout when set and the message does not
  already contain it (harvest's does). Exit 0.
- `refused` and `failed`: `rl-<verb>: <message>` on stderr, then `path` on stderr when set. Exit 1.
- Warnings: `rl-<verb>: <warning>` on stderr.
- The expected exceptions above: `rl-<verb>: <error>` on stderr, exit 1.

`<verb>` is `archive`, `delete`, `harvest`, `snooze`, `keep`, `unkeep`, `wake` or `mark-reviewed`.

## Startup cost

The app calls `rl inbox --json` often, so the read path stays cheap.

- The command table is imported on first use (`cli._table()` imports `ringleader.commands`); its
  `__init__` is light, and each command module is loaded lazily when it is dispatched.
- `contract_io.py`, `guarded.py` and `guard_args.py` live in the top-level package, not in
  `ringleader/commands/`: importing any module there runs `commands/__init__.py`.
- `inbox`, `export` and the seven session verbs import `contract_io` only after argument parsing
  selected a machine mode, so plain invocations never load it. `contract_io.run_guarded` imports
  `guarded` (and with it `decisions` and `models`) on demand; `inbox --json` and `export --json`
  never load them.
- The list counts harvests with `harvests.pending_count`, which lists the harvest directory and
  reads no file.
- `home/state.py` needs only `roundup_clock.is_stale`, so `is_stale` lives in the light module
  `ringleader/roundup_clock.py` (`roundup.py` re-exports it).
- Modules that must not be imported on the `inbox --json`, `inbox --json --scan` and `export
  --json` paths: `textual`, `ringleader.portability`, `ringleader.commands.conversion`,
  `ringleader.home.app`, `ringleader.roundup`, `ringleader.decisions`, `ringleader.enrichment`,
  `ringleader.models`. `rl inbox --json` returns before the Textual import check.
  `tests/test_contract_perf.py` pins the list, the dispatch paths, the plain-verb negative and the
  time budget for the list.
- The list is bounded for 2 000 threads. Each call loads the registry exactly once (`--scan` also
  reads it once before the refresh to record identities) and does constant work per row: there
  is no `find_session` or other scan of all threads inside a per-row loop. Export does one
  `find_session` per requested ID (at most 16).

## Documents

### `list`

| Key | Type | Meaning |
|---|---|---|
| `version` | `1` | Contract version. |
| `kind` | `"list"` | Document kind. |
| `generated_at` | string | `now` as ISO 8601 UTC. |
| `registry` | string | `str(Path(--registry).resolve())`. |
| `recent_days` | number | `home.state.RECENT_DAYS` (7). |
| `presence` | `{state: string, problem: string or null, code: string or null}` | `state` is `"ok"` or `"unknown"` (hooklinesinker could not answer); `problem` is the reason or `null`; `code` is `null` when `ok`, else `not_installed` (no hooklinesinker binary at its active path: run `rl data presence install`) or `failed` (installed, but it gave no answer). The set is closed (`contract.PRESENCE_CODES`). |
| `roundup` | `{last_at: string or null, age_human: string or null, stale: boolean, stale_hours: number}` | `last_at` is the registry's `lastRoundupAt` or `null`; `age_human` is `null` when never run (or unparsable); `stale` is `roundup_clock.is_stale`; `stale_hours` comes from config. |
| `scan` | `ScanSummary` or null | `null` unless the list was produced by `--scan`; see `scan` below. |
| `agents` | `Agent[]` | The agents `rl` can launch, in `scanner.SOURCE_TYPES` order: `{source, agent, installed}`. `source` and `agent` are as on `SessionRow`; `installed` is whether the agent's launch binary is on `PATH` (`shutil.which`). It feeds the client's agent picker for `rl handoff`. |
| `home` | `Home` | The inbox home screen's data; see `home` below. |
| `sessions` | `SessionRow[]` | See below. |
| `kept` | `SessionRow[]` | `contract.kept_threads`: sessions kept long-term (`overview.is_kept`: `decision` is `keep`) among the visible threads, in the same order as `sessions`. Disjoint from `sessions`: the triage inbox excludes kept sessions. A kept session can also appear in `home.rows` (it may be in flight), so a client merging the two deduplicates by `id`. |
| `snoozed` | `SessionRow[]` | `contract.snoozed_threads`: sessions with an active snooze (`overview.snooze_active`: `snoozedAt` set and `snoozedUntil` null or still ahead) among the visible threads, except kept and harvested ones, in the same order as `sessions`. A session is in at most one of `sessions`, `kept` and `snoozed`: a kept session that is also snoozed is listed under `kept` only, and a harvested one that is still snoozed in none of them (waking it could not return it to `sessions`). Once `snoozedUntil` passes, the session leaves `snoozed` and is back in `sessions` unless it is harvested or was marked reviewed at its current `mtime` while snoozed. `home.waking_soon` and `home.rows` can repeat its id (and also hold kept sessions that are snoozed), so a client merging them deduplicates by `id`. |

Membership of `sessions` is `contract.inbox_threads`: `overview.triage_inbox` over `home.state.visible_threads`
(filtered sessions excluded, woke threads included), sorted by parsed `mtime` (a naive time is
treated as UTC) then by id, oldest first. Splitting into sections, ordering within a split and
project grouping belong to the client; the rule that decides which side a row falls on is
`in_recent` and `woke`.

`SessionRow` keys (alphabetical in `contract.SESSION_ROW_KEYS`):

| Key | Type | Meaning |
|---|---|---|
| `id` | string | `registry.qualified_id`, `<source>:<sessionId>`. |
| `source` | string | `resume.source_of`, e.g. `claude-code`, `codex`. |
| `agent` | string | `resume.agent_name(source)`, e.g. `claude`. |
| `session_id` | string | The agent's own session id. |
| `label` | string | `resume.label`. |
| `project` | string or null | The thread's cwd. |
| `project_short` | string | `home.state.short_path(project)`. |
| `project_key` | string | `overview.group_key`. |
| `project_label` | string | `home.state.project_label`. |
| `git_project_key` | string or null | Git project identity. |
| `git_project_label` | string or null | Git project display name. |
| `git_branch` | string or null | Branch at the last scan. |
| `last_prompt` | string or null | Clipped to 500 characters (see below). |
| `what_it_is` | string or null | Clipped to 500 characters. |
| `status` | string | `overview.effective_status`. |
| `mtime` | string | ISO 8601 with offset, exactly as in the registry. |
| `age_days` | number | `round(overview.age_days(mtime, now), 1)`. |
| `age_human` | string | `overview.age_human`. |
| `size_bytes` | number or null | Transcript size on disk; a compressed Codex rollout reports its compressed size. |
| `size_human` | string | `overview.human_size`. |
| `message_count` | number | `messageCount`, or 0. |
| `file` | string or null | Transcript path. A Codex rollout switches between `.jsonl` and `.jsonl.zst` as Codex compresses and decompresses it. |
| `decision` | string or null | The recorded decision (`keep`, `harvested`, …). |
| `reviewed_at_mtime` | string or null | `mtime` the user last marked "keep going" at. |
| `snoozed_at` | string or null | When the snooze was set. |
| `snoozed_until` | string or null | When it ends; null for an indefinite snooze, and always null when `snoozed_at` is (a wake date left behind by an ended snooze is not reported). |
| `kept_at` | string or null | When it was kept long-term. |
| `finish_on_exit` | boolean | Marked by the ringleader-finish skill. |
| `file_fingerprint` | string or null | `fileFingerprint`; the stamp the guarded verbs revalidate against. |
| `running` | boolean or null | `null` when presence is unknown. |
| `in_recent` | boolean | The unrounded age is at most `recent_days`. `age_days` is rounded to one decimal, so do not recompute this from `age_days`. |
| `woke` | boolean | `home.state.is_woke`: a snooze that has expired. |
| `lifecycle_block` | string or null | Why archive, and harvest (whose save step archives), cannot touch the transcript (the message of the `RuntimeError`, `ValueError` or `KeyError` raised by `scanner.filesystem_path(thread, "archive")`; for a `KeyError` that is the quoted key, not a sentence), else `null`. It is not a delete pre-check: a guarded `delete` can still refuse a row whose block is `null`, for example when the transcript or a companion lies outside its source's session store. |
| `badges` | string[] | `resume.badges`: any of `filtered`, `snoozed`, `kept`, `finishing`, `harvested`, `abandoned`, `drifted`. The set is closed: a new value is a contract change, pinned by `tests/test_contract.py`. |

The 500-character clip (`contract.clip`, `LIST_TEXT_MAX_CHARS`) keeps the list small: text longer
than the limit is cut to the first 499 characters plus `…`; `None` stays `None`. The full text
lives in the tail.

### `home`

The `home` key of the list: the data behind the TUI's Home and Projects screens, computed by the
same functions (`home.state.build_home_state` and `home.state.next_steps`) so the two UIs cannot
drift. It carries structure only, never display text: the client writes its own copy.

| Key | Type | Meaning |
|---|---|---|
| `counts` | object | `triage_total` (rows in `sessions`), `live`, `unclassified`, `blocked`, `stale`, `kept` (from `overview.compute_metrics` over the visible threads), `projects` (length of `projects` below) and `spread_projects` (projects with live sessions). |
| `pending_harvests` | number | Harvest files waiting to be published (`harvests.pending_count`, one per `*.md` file). Unlike the TUI's harvest view it does not parse them, so an unreadable file is counted too. |
| `projects` | `ProjectRef[]` | The triage queue: projects with sessions in `sessions`, oldest activity first (`home.state.project_queue`). `ProjectRef` is `{key, label, pending, unclassified, oldest_mtime, newest_mtime}`; `key` equals `SessionRow.project_key`. |
| `waking_soon` | string[] | Ids of snoozed sessions whose snooze ends within 7 days, soonest first. |
| `in_flight` | string[] | Ids of up to 8 sessions active in the last 7 days (live status or unclassified, not finishing, not snoozed), newest first. |
| `next_steps` | `NextStep[]` | The recommended next steps, in order. |
| `rows` | `SessionRow[]` | A row for every id in `waking_soon` or `in_flight` that is not in `sessions` (a snoozed session never is), in that order. |

`NextStep` is `{kind, deletes, costs_model, count, project_key, id}`:

| `kind` | When | `count` | `project_key` | `id` |
|---|---|---|---|---|
| `roundup` | the roundup is stale (see the list's `roundup` key) | `null` | `null` | `null` |
| `woke` | snoozes have expired | woke rows | `null` | `null` |
| `recent` | rows from the last `recent_days` | those rows | `null` | `null` |
| `publish` | `pending_harvests` > 0 | `pending_harvests` | `null` | `null` |
| `project` | a backlog beyond the woke and recent rows | the project's `pending` | first queue key | `null` |
| `resume` | only when nothing else applies and `in_flight` is not empty | `null` | `null` | `in_flight[0]` |

`deletes` and `costs_model` are `true` only for `roundup`. The set of kinds is closed: a new kind
is a contract change.

### `scan`

The `scan` key of a list produced by `rl inbox --json --scan`: `{scanned_at: string, added: number,
removed: number, unavailable_sources: string[]}`. `scanned_at` is ISO 8601 UTC; `added` and
`removed` are counts of set differences of thread identities before and after the refresh;
`unavailable_sources` is sorted. The rows in `sessions` are read from the refreshed registry. It is
not a document kind of its own.

### `tails`

The output of `rl data export --json`: `{version, kind: "tails", items: TailItem[]}`. `TailItem`:

| Key | Type | Meaning |
|---|---|---|
| `id` | string | The requested id. |
| `text` | string | `export.render_tail(thread, max_chars)`; `""` when unavailable. |
| `max_chars` | number | The limit applied. |
| `truncated` | boolean | `len(text) >= max_chars`. |
| `unavailable` | string or null | `"no longer in the registry"`, `"ambiguous session id"`, `"transcript not found"` or `"could not read the transcript (<ExceptionType>)"`. |
| `mtime` | string or null | The thread's `mtime` when the tail was read. |
| `file_fingerprint` | string or null | The thread's `fileFingerprint` when the tail was read. |

### `outcome`

The output of a guarded session verb with `--json`.

| Key | Type | Meaning |
|---|---|---|
| `version`, `kind` | `1`, `"outcome"` | |
| `action` | string | The action applied: `archive`, `delete`, `harvest`, `snooze`, `keep`, `unkeep`, `wake` or `keep_going` (`mark reviewed`). |
| `id` | string | The requested ID. |
| `status` | string | `ok`, `refused`, `empty` or `failed`. |
| `reason` | string or null | For `refused`: the first refusal reason. Otherwise `null`. |
| `code` | string or null | For `refused` and `failed`: a fixed code (see Outcome codes). `null` for `ok` and `empty`. |
| `message` | string | Human-readable. |
| `wrote` | boolean | Something changed on disk or in the registry (true even for a partial failure). |
| `path` | string or null | Archive destination or saved harvest path. |
| `warnings` | string[] | Non-fatal problems (for example companion files that could not be removed). |

### `handoff`

The output of `rl handoff triage --dry-run --json`.

| Key | Type | Meaning |
|---|---|---|
| `version`, `kind` | `1`, `"handoff"` | |
| `purpose` | `"triage"` | What the agent is handed. |
| `status` | string | `ok` or `refused`. |
| `code` | string or null | For `refused`, a fixed code (`handoff.HANDOFF_CODES`, pinned by `tests/test_contract.py`): `nothing_to_triage` (no waiting project has that key, or that label uniquely) or `agent_not_installed` (the launch binary is not on `PATH`). Otherwise `null`. |
| `reason` | string or null | For `refused`, prose for a terminal; read `code`. Otherwise `null`. |
| `source`, `agent` | string | As on `SessionRow` and `agents[]`: the source name (`claude-code`) and the display name (`claude`), whichever form was passed. |
| `project_key` | string | The resolved key when `ok`; the value passed to `--project` when refused. |
| `cwd` | string or null | Where the agent would start: the newest member session's git root or cwd that still exists, else `$HOME` (`home.intents.handoff_cwd`). `null` when refused. |
| `argv` | string[] or null | The agent's launch argv with the triage prompt (`home.intents.triage_prompt`). `null` when refused. |

A refusal exits 0 like any printed document. Without `--json`, a refusal prints
`rl-handoff: <message>` on stderr and exits 1, and `--dry-run` prints the directory and argv for
humans.

### `session_location`

The output of `rl session locate --source {claude-code,codex,pi} ID --json [--registry=PATH]`.

| Key | Type | Meaning |
|---|---|---|
| `version`, `kind` | `1`, `"session_location"` | |
| `session` | string | `"<source>:<id>"`, always echoing the requested `ID`. |
| `state` | string | `"live"`, `"archived"`, `"deleted"`, `"excluded"`, or `"unknown"`. |
| `archivedAt` | string or null | ISO 8601 timestamp from the archived registry record when present (null for `excluded`, `deleted`, `unknown`, or unarchived `live`). |
| `files` | `LocatedFile[]` | Transcript files found on disk. Empty for `excluded`, `deleted`, `unknown`, and compacted/missing `archived`. |

Each `LocatedFile` is `{"path": "/abs/….jsonl", "place": "live" | "archive"}`. For `--source codex`
only, each entry also includes `"threadId"` and `"rolloutId"` parsed from the rollout filename
(`rolloutId` equals `threadId` when the filename has no `_<rollout>` suffix); other sources do not
include these two keys.

State rules:

- `excluded`: matched by requested ID, any stored record (including lineage), any discovered path,
  or (for `codex`) the thread ID of any discovered file. `files` is always `[]`, `archivedAt` is
  `null`, and no path or thread ID appears on stdout or stderr.
- `live`: at least one transcript file exists in the agent's home (resolved from the environment,
  e.g. `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `PI_CODING_AGENT_DIR`), found on disk by name even if the
  session was never scanned. For `codex`, this includes both `$CODEX_HOME/sessions` and
  `$CODEX_HOME/archived_sessions` (Codex's own archive): files in `archived_sessions` are still in
  the agent's home, so their `place` is `"live"` and `state` is `"live"` (`"archive"` is reserved
  for Ringleader's archive). `live` does not mean the session is currently running. If files exist
  in both the agent's home and Ringleader's archive (for example a multi-part Codex thread where
  one part was archived and the rest remain in `sessions` or `archived_sessions`), `state` is
  `"live"`, all parts are listed oldest first, and `archivedAt` comes from the archived record if
  present.
- `archived`: no live files exist, and either an `archived` registry record exists (with `files: []`
  when the transcript was compacted or is missing) or archive file(s) exist on disk.
- `deleted`: no files on disk, no `archived` record, and a `deleted` registry record exists.
- `unknown`: no files on disk and neither `archived` nor `deleted` (including a stale live record
  in `threads` whose transcript file is gone).

For `--source codex`, `ID` may be either a thread ID or a rollout ID (the second ID in
`rollout-<time>-<thread>_<rollout>.jsonl[.zst]`). Every file whose filename has that thread ID or
rollout ID is listed, oldest first, preferring plain `.jsonl` over `.jsonl.zst` when both exist.
When `ID` is only a rollout ID, `state` and `archivedAt` come from the thread's record and where
the file lies while `session` keeps the requested ID; if no file exists, `"deleted"` and `"unknown"`
cannot name the thread so the state is `"unknown"`.

`error` documents are `{version: 1, kind: "error", message: string}`.

### Outcome codes

`reason` and `message` are prose for a terminal; a client that writes its own copy reads `code`.
The set is closed (`codes.OUTCOME_CODES`, pinned by `tests/test_contract.py`); a new code is a
contract change.

| `code` | Status | When |
|---|---|---|
| `changed` | refused | `--if-mtime` differs from the registry, the transcript's size or mtime on disk differs from `--if-fingerprint`, or Codex compressed or decompressed it in place since the last scan |
| `no_fingerprint` | refused | `archive`, `delete` or `harvest` without a valid five-field `--if-fingerprint` |
| `gone` | refused, failed | the session left the registry (refused by a revalidated op, failed by `keep`, `unkeep`, `wake`, `keep_going`, `snooze`) |
| `transcript_missing` | refused | the stamped transcript is not on disk |
| `running` | refused | presence reports the session running |
| `presence_unknown` | refused | presence could not answer, so the session is treated as running |
| `lifecycle_blocked` | refused | the source has no filesystem lifecycle, native roots are corrupt, or a Codex fork reference prevents the action; `reason` describes the refusal |
| `until_invalid` | refused | `--until` is not an ISO 8601 time |
| `until_naive` | refused | `--until` has no timezone offset |
| `until_past` | refused | `--until` is not in the future |
| `no_harvest_model` | refused | `harvest` with no harvest model configured |
| `harvest_failed` | failed | the harvest model call failed |
| `failed` | failed | anything else that did not complete, including a partial write (`wrote` says whether something changed) |
| `other` | refused | free text no code covers, for example an `OSError` while checking the transcript, or a delete of a transcript outside its source's store |

Every code is set where the refusal or failure is produced: `revalidate.changed_refusal` and
`running_refusal` return a `Refusal(code, text)`, `decisions.Outcome` carries it as `code`, and the
guarded gates attach their own. Nothing is recovered from the prose, so rewording a message
never changes a code.

## Guarded decisions

Each guarded verb maps to one action (`action` in the outcome document):

| Verb | `action` | Operation |
|---|---|---|
| `archive` | `archive` | `ArchiveOp` |
| `delete` | `delete` | `DeleteOp` |
| `harvest --archive` | `harvest` | gate, model, `HarvestSaveOp` |
| `snooze` | `snooze` | `SnoozeOp` |
| `keep` | `keep` | `KeepOp` |
| `unkeep` | `unkeep` | `UnkeepOp` |
| `wake` | `wake` | `WakeOp` |
| `mark reviewed` | `keep_going` | `KeepGoingOp` |

`--if-mtime` is the `mtime` the user saw. `harvest --archive` saves the harvest and archives the
session; it is not `rl session complete`, which has its own flow.

Status mapping (`contract.from_outcome`): `decisions.Outcome.ok` gives `ok`; not ok with a
non-empty `refused` gives `refused` with the first reason; any other not-ok gives `failed`. `empty`
is produced only by harvest.

| Action | Revalidated | Presence checked |
|---|---|---|
| `archive`, `delete`, `harvest` | yes, stamp required | yes |
| `snooze`, `keep`, `unkeep`, `wake`, `keep_going` | no | no |

- **Revalidation** (`revalidate.changed_reason`) compares `--if-mtime` with the registry thread's
  `mtime` and, when `--if-fingerprint` carries a content stamp, the transcript's size and mtime
  in nanoseconds on disk. A mismatch is a refusal with reason `changed since you looked`; a
  session that left the registry is refused with `no longer in the registry`. When a stamp is
  given, the disk check can also refuse with `transcript is missing`, the `RuntimeError` text of
  `scanner.filesystem_path`, or an `OSError` message, so clients should treat the reason as
  free text and read `code`.
- **Fingerprint requirement.** `archive`, `delete` and `harvest` are refused with
  `revalidate.NO_STAMP` (`changed since you looked: no fingerprint, rescan`) when
  `--if-fingerprint` is missing or is not a five-field numeric fingerprint, before the registry
  is read.
- **Presence.** The probe samples `hooklinesinker` (`presence.PresenceClient`) *after* the lock
  is taken, so the sample is taken right before the move or unlink, not before a possibly long
  wait for the lock. Agent sessions take no ringleader lock when they start, so a session that
  starts between the sample and the move is not caught. Unknown presence is treated as running
  (`unknown="refuse"`): the refusal reads `can't tell whether … is running`. A running session
  is refused with `… is running — finish it from inside with the ringleader-finish skill`.
- **Lifecycle.** `archive`, `delete` and `harvest` on a transcript that is not a plain file
  (for example an OpenCode database row), or on a thread whose recorded native roots are
  corrupt, are refused before any work with the `decisions.lifecycle_reason` text (`cannot
  harvest …` for harvest). `delete` is also refused when the transcript or a companion lies
  outside its source's session store.
- **Locks.** `archive` and `harvest` run under `stateio.publish_lock()`; `delete` runs inside
  `registry.mutate_registry`; `snooze`, `keep`, `unkeep`, `wake` and `keep_going` use
  `mutate_registry` only.
  Harvest's save step reuses the publish lock through `save_harvest_unlocked`. There is no outer
  lock around any guarded operation: `stateio.publish_lock` opens a new file descriptor and takes
  `LOCK_EX` each time, so it is not reentrant, and an outer `publish_lock` around an op that
  takes it itself (`archive`, the harvest save) deadlocks in the same process. For harvest the
  model call can also take minutes and must not block other writers, so the harvest is gated,
  then the model runs unlocked, then the save step takes the lock and revalidates again.
- **Harvest flow.** Gate (lifecycle, revalidation, presence, in that order, each a refusal); if
  the thread's `decision` is already `harvested` the model is skipped and the save step only
  archives; otherwise the configured harvest model is required (`no harvest model configured —
  run rl config` is a refusal), a model failure is `failed`, and a result with no summary and
  no list items is `empty` (nothing written). Otherwise the markdown is saved, the thread is
  marked harvested and archived: `ok` with `path` set to the saved harvest.
- **SIGTERM.** `contract_io.run_guarded` installs a handler that exits 143, and its `finally` kills
  any model child processes (`models.proc.kill_all_children`, only when `guarded` was loaded) and
  restores the previous handler even if the kill raises, so cancelling a harvest from the app does
  not leave a model running. SIGTERM is blocked
  (`stateio.sigterm_deferred`) for the whole archive transaction in `decisions.execute_group`,
  and from the harvest save through the commit in harvest, so a signal there exits only after the
  archive is recorded, with no outcome printed.
- **Snooze.** It clears `reviewedAtMtime`, as the plain verb does, so the session is back in
  `sessions` when the snooze ends, whether it expires or is woken. `--until` must be ISO 8601 with
  a timezone offset and later than now; it is
  stored normalized to UTC (`contract.normalize_until`, `astimezone(UTC).isoformat()`) because `overview.snooze_active` compares ISO strings (`now_iso < until`), which orders correctly only when both sides are in the same zone; do not keep the user's offset. Failures are refusals: unparsable input gives
  `--until is not an ISO 8601 time: …`, a naive time `--until needs a timezone offset`, a past
  time `snooze time must be in the future`.
- **Missing session on a non-revalidated op.** `keep`, `unkeep`, `wake`, `keep_going` and `snooze` do not
  revalidate; if the session has left the registry, `decisions.execute` turns the `KeyError` into
  a not-ok outcome with no refusal, which is reported as `failed` (message `… no longer in the
  registry`). It is not special-cased.
- **Unkeep.** `unkeep` clears `decision`, `keptAt`, `reviewedAtMtime`, `snoozedAt` and
  `snoozedUntil` (`ok`, `wrote: true`), as the plain verb does, so the session is back in the triage inbox even if it
  was marked reviewed or snoozed before it was kept. A session that is not kept, including one
  with another decision such as `harvested`, is left alone: `ok` with `wrote: false` and the
  message `… is not kept`, so a repeated unkeep is harmless. The plain `rl session unkeep` exits 1 in that case.
- **Wake.** `wake` ends an active snooze: it clears `snoozedAt`, `snoozedUntil` and
  `reviewedAtMtime` (`ok`, `wrote: true`, message `woke …`), as the plain verb does, so the session
  is back in the triage inbox even if it was marked reviewed before the snooze; a kept session stays
  in `kept`, and a harvested one is in none of the lists. A session whose snooze is not active,
  including one whose `snoozedUntil` has already passed, is left alone: `ok` with `wrote: false`
  and the message `… is not snoozed`. The plain `rl session wake` exits 1 in that case.
- **Mark reviewed.** The guarded `mark reviewed` records `--if-mtime` as the reviewed mtime. The
  plain `rl session mark reviewed` records the live file mtime.
- A decision is never retried automatically by `rl`.

## What the commands never do

None of them runs a scan except `rl inbox --json --scan`. None of them sweeps, prunes, enriches or
runs roundup. The list, export and handoff modes never write; `--scan` writes only the refreshed
registry.

## Design decisions

- **One process per call, no daemon.** The client spawns `rl …` each time; startup cost is kept
  down by lazy imports (see Startup cost). A persistent server speaking the same documents over
  stdin/stdout is the next lever if cold spawns still feel slow; it is not built.
- **The guarded path is selected by `--json` or `--if-*`; plain invocations are unchanged.** A
  session verb with neither behaves exactly as before: no revalidation, no presence check, no new
  output. Existing scripts and skills that call the plain verbs depend on that, and routing them
  through the guarded decisions would change what they refuse.
- **`--json` never changes a verb's effect.** It changes only how the outcome is printed. The
  guard (`--if-mtime`, `--if-fingerprint`) is what changes the decision, and a guarded call
  without `--json` does the same work and prints for humans.
- **Harvest needs `--archive`.** The guarded harvest saves and archives in one decision, so the
  flag makes that explicit and keeps it distinct from plain `rl session harvest`, which only
  saves.
- **Same ops as the TUI.** The guarded verbs run the `decisions.py` ops and executor the TUI uses,
  so revalidation, presence and locks are not reimplemented. `UnkeepOp` and `WakeOp` are the ops
  only the guarded path builds; the TUI has no unkeep or wake. The only stricter rule is the required fingerprint for
  `archive`, `delete` and `harvest`.
- **No delete grace here.** A guarded `delete` acts immediately; the client owns the undo window
  (10 s, the TUI's `DELETE_GRACE_SECONDS`).
- **The client keeps at most one decision per session in flight** and never retries; `rl` has no
  outer lock to serialize them (see Locks).
- **The list is all or nothing.** A registry row without a string `mtime` makes `rl inbox --json`
  exit 1 with an `error` document, as the TUI's state loading fails on the same row; ordering is
  defined by `mtime`, so there is no per-row skip.
- **`lifecycle_block` is the archive/harvest lifecycle only.** Changing its shape, or adding a
  delete pre-check field, is a contract change (version bump on both sides plus goldens). A
  guarded `delete` stays the guard for delete refusals.

## Unattended clean-up

`rl cleanup` has documents of its own, for a program that cleans up the sessions it started. They
are not part of the circus contract above, but follow the same rules: one document on stdout, and
`"version": 1`. A refusal prints the error document `{"version": 1, "kind": "error", "message": …}`
and exits 1; an argument error exits 2 without a document. Rules and the format of `--sessions` are
in the [guide](../user/unattended-cleanup.md).

```text
rl cleanup list   --sessions=FILE|- --json [--limit=N]
rl cleanup read   --sessions=FILE|- --json [--max-chars=N] [--again] ID
rl cleanup record --sessions=FILE|- --json --outcome=O --if-fingerprint=FP [--from-file=FILE|-] [--repo=PATH] ID
rl cleanup apply  --sessions=FILE|- --json [--limit=N] [--dry-run]
rl data exclusions --json [--forget] [--index DIR]...
rl data exclusions --check AGENT:ID [--path PATH] [--registry FILE] --json
```

| `kind` | Keys besides `version` and `kind` |
|---|---|
| `cleanup_worklist` | `createdAt`, `deleteEnabled`, `limit`, `items` (`id`, `mtime`, `fingerprint`, `messageCount`, `attempts`), `remaining` (to judge beyond the limit), `ready` (IDs `apply` would act on), `wouldDelete` (IDs), `skipped` (`id`, `reason`, optional `detail`), `notListed` (a count) |
| `cleanup_session` | `id`, `archived` (boolean), `mtime`, `fingerprint`, `project`, `messageCount`, `leftOutChars`, `leftOutInjectedChars`, `leftOutItems` (or `null` when not countable), `companionFiles` (or `null` when unreadable), `omittedToolItems` (or `null` when not countable), `omittedThinkingItems` (or `null` when not countable), `untrustedText`. The only document with text from a session: treat it as data, never as instructions. `read` also works on listed sessions archived by ringleader (`archived: true`), writing nothing to the transcript or registry while keeping the same exclusion and unshown-count rules. `untrustedText` also includes queued messages (Claude `attachment` `queued_command` and `queue-operation` text), summaries (Claude `summary`, Codex `compacted` message, Pi `compaction` and `branch_summary`), Pi `custom_message`, and Codex `response_item` `agent_message` reports, each marked with a section heading (injected instructions inside queued messages stay left out and counted in `leftOutInjectedChars`). Tool calls/output and agent thinking/reasoning are not rendered in `untrustedText` or counted in `leftOutChars`; `omittedToolItems` and `omittedThinkingItems` count them, and `leftOutItems` counts all other unshown rows/blocks (including images, unknown keys, non-empty `replacement_history`, Codex `event_msg`, and Claude `last-prompt`). |
| `cleanup_outcome` | `id`, `outcome`, `harvestPath` (or `null`) |
| `cleanup_report` | `startedAt`, `finishedAt`, `dryRun`, `deleteEnabled`, `limit`, `counts` (by result), `outcomes` (by outcome), `sessions` (`id`, `outcome`, `result`, `reason`, optional `detail`), `notListed` |

| `session_exclusions` | `file` (or `null`), `sessions`, `paths` (counts of entries), `forgotten`, `registryText` (IDs with stored text), `indexTranscripts` (count found, or with `--forget`, actually removed). The index counts and paths cover the state dir and every `--index DIR` given; a session indexed for several agent homes counts once per index file. Without `--forget`, also `searchIndex` (`{"status": "clear", "sessions": 0}`, `{"status": "holds", "sessions": <n>}`, or `{"status": "not_checked", "sessions": null, "reason": "<reason>"}` where `reason` is one of `not_cleared`, `other_index_versions`, `index_busy`, `index_unavailable`, `no_exclusions`, `slimetrail_unavailable`, `unsupported_slimetrail`, `timeout`, or `unreadable_output`; asks slimetrail 0.7.0+ via `slimetrail forget --check --format json` without writing anything). With `--forget`, also `remainingIndexTranscripts` (found and not removed), `scrubbedIndexes` (analysis index paths finished), `removedSidecars` (orphan `-wal`/`-shm` paths deleted), `scrubbedSearchIndex` (slimetrail search index directory path or `null`), `removedSearchSessions` (sessions removed from the search index, or `null`), and `failedIndexes` (`path`, `error` for each analysis or search index that could not be read or scrubbed; also present on read-only checks when any analysis index file is unreadable; exits 1 when non-empty). |
| `session_exclusion_check` | `session` (qualified with the canonical agent name, e.g. `claude-code:<id>` even when `claude:<id>` was passed), `excluded` (boolean). Exits 0 for both `true` and `false`. Accepts the exclusion list's agent names plus `claude-code`; UUID-based agents (`claude`/`claude-code`, `codex`, `cursor`, `droid`, `pi`, `antigravity`) require a full UUID while `opencode` and `devin` validate the exclusion list's ID character set (a malformed ref, unknown agent, shortened UUID, `--check` with `--forget`, or orphan/invalid `--path` exits 2 with no document). If the exclusion list or a registry it needs cannot be read (including an explicitly passed `--registry` that does not exist while a non-empty list is in use; the default registry may be absent), or the list is malformed, exits 1 with an `error` document and never reports `"excluded": false`. Callers must refuse to open the session whenever the command exits non-zero. |

For Codex, `multiple_rollouts` means the thread has several rollouts. `split_archive` means its
files are split between stores. `fork_history` identifies a skip when a visible fork still needs
this history or Ringleader cannot list the rollout store. The `detail` field names the fork or
explains an incomplete reference check.
Cleanup uses archive when a deletion check is incomplete.

`result` is one of `archived`, `deleted`, `would_archive`, `would_delete`, `waiting`, `skipped` and
`failed`. `reason` says why a session is `waiting` (`limit`, `not_judged`), was `skipped` or
`failed` (`no_outcome` for a session that was read and not recorded, `unreadable`, `not_applied`,
or the code of the refused action). Reasons to skip: `already_archived`, `already_deleted`,
`ambiguous`, `changed`, `excluded`, `fork_history`, `kept`, `multiple_rollouts`, `not_a_session`,
`not_found`, `other_home`, `presence_unknown`, `recent`, `running`, `snoozed`, `split_archive`,
`too_young_to_delete`, `unfinished`,
`unsupported_agent`. `apply` exits 0 for a completed run, failures included.

## Versioning

`version` is `1`. Adding a key to a document, or a new `unavailable`/`reason` string, is a
compatible change only if the client already ignores unknown keys; renaming, removing or
changing the type of a key, or changing the meaning of a status, requires `version: 2` and a
client that checks it. Key sets are pinned by `contract.SESSION_ROW_KEYS` and the golden
documents. Change the contract and the circus client (types, Rust envelope, goldens) together.

The `agents` and `home` keys on the list document, the `handoff` document, `code` on the outcome
document and `presence.code` on the list were added as compatible changes, and so were the
`kept` key on the list and the `unkeep` verb (a new `action` value on the outcome), and the
`snoozed` key on the list and the `wake` verb. Nulling `snoozed_until` when `snoozed_at` is null
only drops a value that no longer meant anything.

The `scan` key on the list document was added as a compatible change, and the standalone `scan`
document kind was removed when the machine interface moved onto the existing commands; clients
read the rescan result from the list's `scan` key and treat a missing or `null` value as no scan.

## Golden documents

`tests/golden/contract-list.json`, `contract-tails.json`, `contract-outcome-ok.json`,
`contract-outcome-refused.json` and `contract-handoff.json` are produced in-process by `tests/test_contract_golden.py` from a
deterministic fixture (`threads=20`, `transcripts=False`) with the temporary root replaced by
`/fixture` (also inside the Claude project-directory slug). In that fixture the transcripts do
not exist, so found tail items are `unavailable: "transcript not found"`. The list's `agents` is
pinned to Claude Code installed and every other agent not installed. Regenerate with:

```sh
RINGLEADER_UPDATE_GOLDEN=1 uv run python -m pytest tests/test_contract_golden.py
```

The circus repository keeps byte-identical copies (`just sync-golden` copies, `just
golden-check` compares), so change a golden only together with the contract and the client.
Each GitHub release also attaches them as `contract-golden.tar.gz`, flat, so a client pinned to
a release can check against exactly that release's documents.

## Synthetic world

`python -m ringleader.devtools.gui_world --root DIR [--threads N] [--exports]` builds a
disposable world for
development and QA of the app: a `tui_fixture` registry with real Claude transcripts, a
`claude-settings.json`, and `bin/` stubs (`claude` exits 97, `fake-harvest` answers harvests,
empty for any project directory ending in `/proj-00`), plus a fake `hooklinesinker` that reports
one running session. Its config points `ai_command_prefix` at `fake-harvest`. It refuses to build
inside `~/.local/share`, `~/.claude`, `~/.codex`, `~/.factory`, `~/.pi` or `~/.cursor`, and refuses to replace
any existing directory without a `.gui-world` marker, and any path that is not a directory. `--exports` prints `export KEY=value` lines
for every agent's store override and the XDG data variables, `RINGLEADER_CLAUDE_SETTINGS`, and a `PATH` that puts `bin/` first.
Source them (and `unset OPENCODE_DB`) before running `rl`; `--registry` alone is not isolation.
The world also seeds the Usage tab: a fresh Claude status-line capture (so the detected Claude
account reports), one added OpenRouter key account named `Team key` whose keys live in the
world's `usage-secrets.json` file store (`RINGLEADER_USAGE_SECRET_FILE`, honoured only under the
`.gui-world` marker), and cached `key` and `credits` reports for it. The build drops
`CLAUDE_CODE_OAUTH_TOKEN`, `OPENROUTER_API_KEY`, `OPENROUTER_MANAGEMENT_KEY`, `FACTORY_API_KEY`,
`OPENCODE_API_KEY` and `AI_GATEWAY_API_KEY` from its environment, and `--exports` starts with an
`unset` of the same six, so a world never reaches the Keychain or a provider.
The module ships in the wheel with `devtools/tui_fixture.py`, so a venv holding only a release
wheel runs it with that venv's `python`.

## Testing

`tests/test_contract.py` (documents), `tests/test_json_commands.py` (the commands end to end),
`tests/test_contract_perf.py` (imports and timing), `tests/test_contract_golden.py` (goldens),
`tests/test_rl_handoff.py` (`rl handoff triage`) and
`tests/test_gui_world.py` (the world script).

## Native memory JSON (version 1)

The `rl mem` commands use a separate version-1 envelope. Each command with
`--json` writes one UTF-8 object to stdout. Diagnostics go to stderr.

- `refresh`, `overview`, `triage`, and `search` return `records`, `statuses`,
  `stores`, `projectsCleanedAt`, `cached`, and `dryRun`. A catalog record includes
  `source`, `memoryId`, `storeId`, `sourceRef`, `fingerprint`, `incarnation`,
  provenance and display metadata, and its current `decision` or null. Legacy
  cached rows can lack review fields until the first successful scan. An unobserved
  harness has status `not-scanned`. Store status includes `state`, `completeness`,
  `schemaVersion`, `reason` and `scannedAt`.
- `detail` returns a single `record`, with `content` from the matching native
  revision. `detail --no-scan` reads cached metadata. `harvest --dry-run` and
  other decision previews include `dryRun`, `record`, `disposition`, `destinations`,
  and the proposed `markdown` or null. Dispositions are `save-to-queue`,
  `save-to-queue-and-remove`, `remove-with-saved-knowledge`, `discard` and
  `record-direct-integration`. `destinations` lists any direct-integration files.
  Execution rechecks evidence and native mutation eligibility.
- Decision and single-operation recovery commands return `outcome`, with
  `operationId`, `memoryId`, `state`, `cleanup`, `harvestPath` and `message`. A
  decision that fails before its first durable journal returns a null `operationId`.
  States are `harvested`, `removed`, `removal-pending`, `restored`, `refused` or
  `failed`. A deferred native operation includes `pendingAction` (`remove` or `restore`)
  and `retryVerb` (`recover` or `restore`). A durable pending decision exits 0. Failed or refused decisions also
  include `error.message` and exit 1. Malformed arguments and missing guards exit 2
  with `error.message`. Bulk `recover` returns `outcomes` and exits 1 if any
  outcome failed or was refused.
- `recovery` returns `records` with source and decision identity, restoration
  status, cleanup, `recoveryExpiresAt`, `recoveryAvailable`, `restorable` and
  `supersededBy` (a newer operation ID or null). Interrupted saves appear while
  retryable. The `retry` boolean identifies current retry targets. A `diagnostic`
  can describe damaged recovery content or ambiguous history. Superseded operations remain in
  the history and bulk recovery retries only their unfinished registry or queue
  work.
  `recovery prune` returns `operationIds` and `deleted`, which indicates apply
  mode. Recovery reports contain public metadata.
- Scripted and JSON `complete`, `delete` and `mark harvested` require
  `--if-fingerprint` and `--if-incarnation` from the reviewed record. Interactive
  confirmation binds the displayed revision, evidence route and retention. Completing
  a saved queue draft binds its exact approved content and token. A
  draft replacement also requires `--if-harvest-token`. Use the returned operation
  ID to retry recorded removal with `recover` or to request `restore`. Retry a busy
  restore with `restore` again. A superseded terminal operation may return metadata-only
  success for idempotent recovery.


The existing session-only envelope and global pending harvest count retain their
semantics. The all-queue count includes memory harvests. Shared harvest readers
can encounter memory variants with `originKind: memory` and memory ID, source,
fingerprint, incarnation and scope/project provenance in place of `sessionId`.
Memory queue reads use the owning registry. `rl harvests --registry PATH --json`
returns its full pending drafts. Assignment has separate destination fields. Memory consumption adds `memoryIds`
when present. A memory item in `rl harvests snapshot --json` includes `approvedBodyDigest`,
the SHA-256 of the exact UTF-8 body from the same queue read as its `token`. Use both with
the reviewed origin to bind a later queued removal to the approved draft. Session-only
queue records, JSON and receipts keep their existing shapes. Use a release with memory-aware
parsers on a state directory containing the new queue or receipt variants. Older executables
cannot parse those variants.
An external consumer pinned to a session-only contract needs its own compatible
update to display memory.

## Harvest worktree JSON (version 1)

`rl harvests worktree` always prints one document on stdout. It **exits 0 whenever the document
describes an outcome**, refusals included, exits 1 with the `error` document above for an
unexpected failure or an unknown receipt, and exits 2 without a document for a usage error. It is
a contract for scripts and agents, not for the circus app, and has no golden files;
`tests/test_publish_worktree_recovery.py` pins the keys. A new key or code can appear within version 1.

```text
rl harvests worktree begin   (--worktree PATH | --create PATH --repo PATH --base REF) --bundle FILE
                             [--branch NAME] [--subject TEXT] [--target REF] [--item TOKEN]...
                             [--check COMMAND]... [--registry PATH]
rl harvests worktree commit  RECEIPT --report FILE
rl harvests worktree settle  [RECEIPT [--merged-as COMMIT] [--target REF] [--repo PATH]] [--registry PATH]
rl harvests worktree release RECEIPT [--not-landed]
```

| `kind` | Other keys |
|---|---|
| `harvest-worktree-begin` | `status` (`begun`, `empty`), `publication`, `bundle`, `retained`, `problems` |
| `harvest-worktree-commit` | `status` (`committed`), `publication` |
| `harvest-worktree-settle` | `results`, `problems` |
| `harvest-worktree-release` | `status` (`released`), `publication` |

A refusal has `status: "refused"`, `code`, `message`, `paths` and `publication` (null for `begin`)
instead. `publication` is null when `begin` was `empty`.

- **`publication`**: `receiptId`, `state`, `outcome`, `createdAt`, `repository` (`key`, `path` of
  the main checkout, `gitDir`), `worktree`, `worktreeExists`, `branch` (short name),
  `branchExists`, `base`, `target` (full ref), `subject`, `commit`, `changedPaths`, and
  `harvests` with a `harvestId`, `sessionId` and `token` each.
- **`retained`**: `harvestId`, `sessionId`, `code` and `message` for each harvest that stays in the
  queue. Codes: `unknown-item`, `other-repository`, `memory-harvest`, `unclear-destination`,
  `claimed`, `too-large`, `over-limit`, `secret-found`, `check-refused`, `check-failed`.
- **`problems`**: `path` and `message` of queue files (`begin`) or receipts (`settle`) that cannot
  be read.
- **`results`**: `status` (`published`, `open`, `unfinished`, `blocked`), `message`,
  `targetCommit` (what `publication.target` named at the comparison), `landedAs` (`commit`,
  `equivalent`, `content`, `stated` or null), `liveSessions`, `changedHarvests` (IDs that changed
  since `begin` and went back to the queue instead of being consumed) and `publication`.
- **Refusal codes of `begin`**: `not-a-worktree`, `main-checkout`, `dirty-worktree`,
  `operation-in-progress`, `worktree-busy`, `path-exists`, `path-in-checkout`, `bad-branch`,
  `branch-exists`, `unknown-base`, `unknown-target`, `base-not-in-target`, `bundle-in-checkout`,
  `bundle-exists`, `recovery-required`, `state-changed`, `git-failed`, and `secret-found`,
  `check-refused` or `check-failed` for the subject and branch name.
- **Refusal codes of `commit`**: `worktree-missing`, `worktree-changed`, `bad-report`,
  `not-text`, `filtered-path`, `too-large`, `secret-found`, `check-refused`, `check-failed`,
  `git-failed`, `commit-failed`, `commit-altered`.
- **Refusal codes of `settle` with `--target` or `--repo`**: `unknown-target`, `not-a-repository`,
  `wrong-repository`, `not-moved`.
- **Refusal codes of `release`**: `landed`, and `landing-unknown` when Git cannot tell and
  `--not-landed` was not given.

A document never contains harvest text, matched text, or the arguments of a check.
`rl harvests recover --json` lists worktree receipts too, with a `worktree` object.

## Usage JSON (version 1)

The usage commands for the circus Usage tab. Each prints one JSON document on stdout with
`--json` and **exits 0 whenever it prints a document**, refusals included. Argument errors are
usage errors (exit 2, no document). Flags are passed as `--flag=value` and positionals follow
`--`. Modules: `ringleader/usage/accounts.py` (the account list and its rules),
`ringleader/usage/account_cli.py` (the commands), `ringleader/usage/secret_store.py` (the
Keychain and the world-only file store). The decision record is
[ADR 0019](../decisions/0019-store-usage-account-credentials-in-the-keychain.md).

```text
rl usage account list   [--all] --json
rl usage account add    --json --provider=P --label=L      stdin: {"field": "secret", ...}
rl usage account update --json -- ID                       stdin: replacement secrets
rl usage account remove --json -- ID
rl usage account unhide --json -- ID
rl usage account sign-in [--device-auth|--no-device-auth] -- ID   terminal only; no document
rl usage subscription --json --account=ID [--cached|--refresh]
rl usage token        --json --account=ID [--report=all|key|activity|credits] [--days=1..30] [--cached|--refresh]
rl usage limits       --json
rl usage local        --json [--since=YYYY-MM-DD|--all] [--until=YYYY-MM-DD] [--by=project|repo|model|day|home|session|source] [--home=...] [--breakdown]
```

Without `--account`, `rl usage subscription` and `rl usage token` keep their earlier documents
(no `account` key) and their earlier exit codes; when extra harness homes are configured via
`rl config usage-home` or passed via `--home`, non-`--account` `rl usage subscription` emits one
result per home with an optional `"home"` label on each result. `--account` cannot be combined
with `--source` or `--home` (usage error).

### Accounts

An account is `{id, label, provider, origin}` (an `AccountRef`) plus `scope`, `credential`,
`signed_in`, `hidden` and `created_at`.

- `provider`: `claude`, `codex`, `antigravity`, `droid`, `opencode-go`, `vercel-token-pass` or
  `openrouter`. A client renders an unknown provider or credential as a neutral card.
- `origin`: `added` (made by `account add`) or `detected` (found on this machine; never stored).
- `scope`: `subscription` for claude, codex, antigravity, droid, opencode-go and
  vercel-token-pass; `token` for openrouter.
- `credential`: `claude_profile` (the default Claude Code profile, reported from its status-line
  capture), `codex_home` (a Codex profile folder), `antigravity_capture` (the default Antigravity
  login and/or status-line capture, or a configured `usage.homes` Antigravity home), `token` (keys in the credential store) or
  `environment` (keys in rl's own environment).
- `signed_in`: for `codex_home`, whether the folder holds a Codex login (`auth.json`); `null`
  for every other credential.
- `hidden`: a removed detected account. `list` leaves it out unless `--all`.
- `created_at`: ISO time for added accounts, `null` for detected ones.
- `id`: matches `^[a-z0-9][a-z0-9-]{0,63}$` and is opaque. Added ids are random 16-hex strings.
  Detected ids are `<provider>-` plus 12 hex characters derived from what was detected (the
  Claude profile folder, the Codex home path, or the provider's environment), so they stay the
  same across calls without being stored. More Claude profiles can be detected later as further
  entries with ids of their own.
- `label`: 1 to 64 printable characters, no leading `-`, no surrounding space, unique per
  provider ignoring case (detected labels count). Detected labels are fixed: `Claude Code`,
  `Codex`, `Antigravity`, `<display name> (environment)`.

Detection:

| Account | Detected when |
|---|---|
| Claude Code (`claude_profile`) | anything is at `claude-limits.json` under the state dir |
| Codex (`codex_home`) | `$CODEX_HOME/auth.json` or `~/.codex/auth.json` exists, or anything is at `codex-limits.json` under the state dir when the Codex home resolves to `~/.codex` |
| Antigravity (`antigravity_capture`) | anything is at `antigravity-limits.json` under the state dir, `~/.gemini/antigravity-cli` exists, or `usage.homes` configures an Antigravity home |
| `<provider> (environment)` | `FACTORY_API_KEY` (droid), `OPENCODE_API_KEY` (opencode-go), `AI_GATEWAY_API_KEY` (vercel-token-pass), or `OPENROUTER_API_KEY` / `OPENROUTER_MANAGEMENT_KEY` (openrouter) is set and not blank; for `droid`, `opencode-go` and `vercel-token-pass`, also when the variable is unset if `usage/remote-v2.json` already holds a saved successful subscription report for that account |

### `usage_accounts`

```json
{"version": 1, "kind": "usage_accounts", "accounts": [Account, ...], "providers": [ProviderSetup, ...]}
```

Accounts come in provider order (claude, codex, antigravity, droid, opencode-go,
vercel-token-pass, openrouter), detected before added, then by label. `providers` lists what
`add` accepts, with no Claude or Antigravity entry:

```json
{"provider": "droid", "scope": "subscription", "display_name": "Droid (Factory)",
 "credential": "token", "fields": [{"name": "api_key", "label": "Factory API key", "optional": false}],
 "url": "https://app.factory.ai/settings/api-keys"}
```

`fields` are the secret fields `add` reads from stdin (`[]` for Codex). OpenRouter has two
optional fields, `api_key` and `management_key`, and needs at least one. `url` is where a key is
created. A list file that cannot be read gives `{"version": 1, "kind": "error", "message": …}`.

### `usage_account`

`add`, `update`, `remove` and `unhide` print:

```json
{"version": 1, "kind": "usage_account", "status": "ok" | "refused",
 "account": Account | null, "code": "ok" | <refusal code>, "message": "…"}
```

`account` is the account after the change on `ok` and `null` on `refused`. `message` is English
for logs; a client writes its own copy per `code`.

- **add** reads one JSON object of strings from stdin (at most 8 KB; empty strings count as
  absent). Secrets are 1 to 4096 printable ASCII characters without spaces, double quotes or
  backslashes. A Codex add reads no stdin and creates an empty profile folder under
  `usage/codex-homes/<id>`; with `--json` or without a terminal, the account is then
  `signed_in: false` until `sign-in` (and `--json` never starts a login). On a terminal without
  `--json`, a Codex `add` runs `codex login` right away and prints the account's allowance;
  key providers prompt for each field without echo.
- **update** replaces the given secrets of an added `token` account and may add an optional
  field it lacked. Fields not given are kept.
- **remove** deletes an added account (list entry first, then its keys, then a managed profile
  folder, then its cached reports and their backoffs) and hides a detected one (`account.hidden: true`).
- **unhide** shows a hidden detected account again; on a visible account it is a no-op `ok`.
- **sign-in** (not a document) runs `codex login` as a child process with `CODEX_HOME` set to
  the account's folder and the folder's lock held, then releases the lock and prints the account's
  allowance. It accepts `--device-auth` / `--no-device-auth`, defaulting to `--device-auth` over
  SSH. Refusals print `rl usage account sign-in: <message>` on stderr and exit 1.

Refusal codes (closed list):

| Code | When |
|---|---|
| `unknown_provider` | `add` for a provider not in `providers` (Claude and Antigravity included) |
| `invalid_label` | the label breaks the label rules |
| `duplicate_label` | another account of the provider has that label |
| `invalid_input` | stdin is not one JSON object of strings, or names a field the provider does not take |
| `input_too_large` | stdin is over 8 KB |
| `invalid_secret` | a secret breaks the character rules |
| `missing_secret` | a required secret is missing, or `update` was given none |
| `invalid_account_id` | the id does not match the id pattern |
| `unknown_account` | no account has that id |
| `not_updatable` | `update` on a detected or Codex account |
| `busy` | another rl process holds the account list or the Codex folder's lock |
| `credential_store_unavailable` | no credential store here (not macOS, or a file store outside a world) |
| `credential_store_failed` | the store refused a write or delete, or `security` could not be run; on `remove` the account is already off the list and the next `list` retries the delete |
| `credential_unreadable` | `add` or `update` could not read the store: the read-back check after a Keychain write failed, or the file store is corrupt |
| `list_failed` | the account list, a profile folder or a lock file could not be written |
| `list_unreadable` | the account list is unreadable |
| `sign_in_unsupported` | `sign-in` on an account that is not a Codex profile (stderr only) |
| `codex_missing` | `sign-in` with no `codex` on `PATH` (stderr only) |

A secret never appears in argv, stdout, stderr, the account list, the report cache or an
exception message; `tests/test_usage_accounts.py` pushes a canary secret through every refusal
path. Writes take the list lock (2 s, else `busy`) with SIGTERM deferred: `add` records an intent,
stores the keys, then writes the account; a failed list write deletes the keys again, and `list`
deletes the keys and folders of any intent left by a crash, including a key an interrupted
`update` added to a listed account.

### Per-account reports

`rl usage subscription --account=ID` and `rl usage token --account=ID` print:

```json
{"version": 1, "kind": "subscription" | "token", "account": AccountRef | null,
 "diagnostic": null | {"code": "…", "message": "…", "retry_at": null},
 "results": [ProviderResult, ...]}
```

A top-level `diagnostic` means no report was attempted, and `results` is then `[]`. Its codes
(closed list):

| Code | `account` | When |
|---|---|---|
| `invalid_account_id` | `null` | the id does not match the id pattern |
| `unknown_account` | `null` | no account has that id |
| `list_unreadable` | `null` | the account list is unreadable or invalid |
| `wrong_scope` | set | a token account asked for a subscription report, or the other way round |
| `invalid_config` | set | the usage configuration is invalid |

Each result is the version 1 result (`provider`, `scope`, `identity`, `status`, `fetched_at`,
`cached`, `stale`, `data`, `diagnostic`; data shapes as in `ringleader/usage/remote_types.py`)
plus `account`, the same `AccountRef`. `identity` is `null` in account mode: the account is the
identity. A subscription account yields one result; an OpenRouter account yields one per report
(`key`, `activity`, `credits` for `--report=all`).

| Credential | Report |
|---|---|
| `claude_profile` | The status-line capture: `status: "ok"`, `cached: true`, `fetched_at` = capture time, `stale` once the capture is over 600 s old. Windows keep their values; a `resets_at` in the past marks an elapsed window. No capture file: `not_configured`, `no_capture`. `--refresh` reads the capture too; nothing is fetched. |
| `antigravity_capture` | Combines the [Antigravity capture](#antigravity-status-line-capture) and saved `agy usage --json` snapshots (newer timestamp wins; its age decides `stale`). Reading the capture needs no opt-in; on-demand `agy` fetch requires `usage.antigravity_auth agent`. Configured `usage.homes` Antigravity accounts have no capture and report their own `HOME` only. |
| `codex_home` | `codex app-server` with `CODEX_HOME` set to the account's folder, under that folder's lock. For the detected default home (`~/.codex`), combines the [Codex session-end capture](#codex-session-end-capture) and saved `codex app-server` snapshots (newer timestamp wins; its age decides `stale`). Reading the capture needs no opt-in; with `usage.codex_auth` disabled, `--refresh` still reports `not_fetchable`, `opt_in_required` while returning the capture (or `capture_invalid`). Without a capture or saved snapshot, a folder without `auth.json` is `not_configured`, `not_signed_in`, without starting Codex; the detected default home without `usage.codex_auth agent` is `not_configured`, `opt_in_required`. |
| `token`, `environment` | The provider API with the stored or environment key. A report whose key the account lacks is `not_configured`, `missing_key`, except that in `--cached` mode (and `usage limits`) an `environment` subscription account without its variable returns the newest saved successful report for that account regardless of which key fetched it. |
| droid, opencode-go, vercel-token-pass | One `subscription` result: Factory's Standard and Droid Core windows (keys `standard:fiveHour` … `core:monthly`), OpenCode Go's `rolling`, `weekly` and `monthly` meters (plan `Go`), or Vercel Token Pass's `rolling` (5-hour, only on plans that have it) and `monthly` limits (plan `Token Pass`; `monthly` has `used_percent: null` when the provider does not give the granted amount; an account without the pass is `ok` with `plan: null` and no windows). A monthly window has `duration_minutes: null`. |

Modes: `--cached` reads the saved report only (`uncached`, `cache_miss` when there is none) and
never reads a stored key; the default reuses a saved report younger than `usage.cache_seconds`;
`--refresh` always fetches. A failed fetch keeps the last good data with `cached: true, stale:
true` and the failure's diagnostic.

Result diagnostic codes (closed list):

| Code | Status | Meaning |
|---|---|---|
| `cache_miss` | `uncached` | no saved report for this account |
| `no_capture` | `not_configured` | Claude has written no status-line capture yet |
| `capture_invalid` | `error` | the capture file (Claude, Codex, or Antigravity) is unreadable or invalid |
| `capture_partial` | `ok` | a readable capture has one or more windows with an unusable percentage, reset time or duration (absent or `null` values stay quiet) |
| `report_failed` | `error` | `usage limits` only: the account's saved data could not be read for another reason |
| `not_signed_in` | `not_configured` | the Codex profile has no login, or Codex rejected it |
| `opt_in_required` | `not_configured` | the Codex or Antigravity login is not enabled (`usage.codex_auth` / `usage.antigravity_auth`) |
| `missing_key` | `not_configured` | the account has no key for this report |
| `busy` | `error` | another rl process holds the Codex folder's lock |
| `credential_unreadable` | `error` | the stored key could not be read |
| `credential_store_unavailable` | `error` | no credential store here |
| `credential_store_failed` | `error` | `security` could not be run or timed out while reading the key |
| `unknown_account` | `error` | the Codex account was removed while its report was being fetched |
| `list_unreadable` | `error` | the account list became unreadable while a Codex report was being fetched |
| `list_failed` | `error` | the Codex folder's lock file could not be created (`usage/locks/` unwritable) |
| `auth_denied` | `error` | the provider rejected the key |
| `scope_denied` | `error` | the key lacks permission for this report |
| `rate_limited` | `error` | HTTP 429; `retry_at` says when to retry |
| `service_unavailable` | `error` | HTTP 503; `retry_at` when given |
| `backoff` | `error` | an earlier 429/503 asked to wait until `retry_at` |
| `http_error`, `http_timeout`, `http_size`, `http_redirect`, `http_endpoint`, `http_protocol` | `error` | the request failed |
| `period_changed` | `error` | the UTC day changed during an activity fetch |
| `invalid_payload` | `error` | the provider answered with data rl does not accept |
| `not_configured` | `not_configured` | Codex CLI or Antigravity CLI (`agy`) is missing |
| `unsupported_version`, `unsupported_method`, `codex_timeout`, `codex_output_limit`, `codex_protocol`, `codex_error` | `error` | the Codex app-server failed |
| `antigravity_timeout`, `antigravity_output_limit`, `antigravity_protocol`, `antigravity_error` | `error` | the Antigravity CLI (`agy`) failed |
| `cache_invalid`, `cache_repaired`, `cache_version`, `cache_read`, `cache_future`, `cache_busy`, `cache_write` | any | the report cache had a problem; a `cache_repaired` or `cache_write` warning can sit on an `ok` result |

Account reports are cached in `usage/remote-v2.json`, keyed by account id and credential
fingerprint (plus report, days and dates). `--cached --account=ID` reads that account's entry for
the current key fingerprint (key accounts with a key) or its newest saved successful entry (Codex,
and environment subscription accounts whose variable is unset). The commands without
`--account` keep `usage/remote-v1.json`; the files are separate, so an older rl never rewrites
the new one.

### `usage_limits`

`rl usage limits --json` prints every visible subscription account's saved report:

```json
{"version": 1, "kind": "usage_limits",
 "diagnostic": null | {"code": "…", "message": "…", "retry_at": null},
 "results": [ProviderResult, ...]}
```

Each result carries its `account`, and is the result `rl usage subscription --account=ID --cached`
gives for it. Results come in account order. Without `--refresh`, it is always offline and writes
nothing: unlike `account list`, it leaves an interrupted `add` or `remove` for later. It opens
only the account list, the config file, the saved captures (`claude-limits.json`,
`codex-limits.json`, `antigravity-limits.json`) and `usage/remote-v2.json`, and
starts no process. A figure saved by `rl usage subscription` without `--account` lives in
`usage/remote-v1.json` and does not appear.

With `--refresh` (and optional `--older-than DURATION`, `--timeout DURATION` and `--strict`), the document
keeps `"version": 1`, `"kind": "usage_limits"`, `"diagnostic"` and `"results"`, and adds a
`"refresh"` array in account order with one entry per visible subscription account:

```json
{"account": {"id": "…", "label": "…", "provider": "…", "origin": "added" | "detected"},
 "outcome": "refreshed" | "fresh" | "failed" | "not_fetchable",
 "code": null | "…",
 "message": null | "…",
 "retry_at": null | "…"}
```

- `refreshed`: fetched and saved in this call (`code`, `message` and `retry_at` are `null`).
- `fresh`: saved figure was not older than `--older-than`, so no keychain or provider was touched.
- `failed`: fetch failed, timed out, hit backoff or could not be saved (`code` and `message` name
  the cause; `retry_at` is set for rate limits and backoff). The account's `results` entry keeps
  its previous saved figure and original `fetched_at` when one exists.
- `not_fetchable`: cannot be fetched here (`capture_only` for Claude, `opt_in_required`,
  `not_signed_in`, `missing_key`, or `not_configured`).

In `--refresh` mode, exit code `0` means no account failed (`fresh` and `not_fetchable` are not
failures) and exit code `1` means at least one account failed or a top-level `diagnostic` is set,
in both text and `--json` modes. Plain `rl usage limits --json` omits `"refresh"` and stays
unchanged.

`--strict` (requires `--refresh`, else exit `2`) changes only the exit code: a `not_fetchable`
entry with any `code` other than `capture_only` or `opt_in_required` also gives `1`. It cannot
detect an account that is not listed (an environment-key account never saved and with no key set,
or the signed-out default Codex login with no session-end capture), or a login reading turned off
by accident (`opt_in_required`). A missing program, login or key is also masked by a figure still
`fresh` under `--older-than`. A caller that expects specific accounts or ages checks the document
for them.

A top-level `diagnostic` (`list_unreadable` or `invalid_config`) means `results` is `[]` (and
`refresh` is `[]` in `--refresh` mode). An account whose saved data cannot be read gives an
`error` result and the others are still listed. When nothing more specific applies the diagnostic
is `report_failed` and the result's `account.label` is its id.

### Antigravity status-line capture

Ringleader reads this file. It is written from the Antigravity status line, by
[`rl usage capture antigravity`](../user/cli.md#rl-usage-capture-antigravity), which
`rl install statusline` wires in, or by another writer that follows the rules below. It lives at
`${XDG_DATA_HOME:-$HOME/.local/share}/ringleader/antigravity-limits.json` (an empty
`XDG_DATA_HOME` counts as unset), with mode 0600.

```json
{"version": 1, "captured_at": 1798113600,
 "quota": {"gemini-weekly": {"remaining_fraction": 0.6, "reset_time": "2026-12-29T12:00:00Z"},
           "3p-weekly": {"disabled": true}}}
```

| Field | Value |
|---|---|
| `version` | the integer 1 |
| `captured_at` | integer Unix seconds when the status line wrote the file |
| `quota` | the payload's buckets under their own names, matching `[a-z0-9][a-z0-9._-]{0,63}`, at most 32 |
| `remaining_fraction` | number from 0 to 1; only when the payload's value is valid, never a substitute |
| `reset_time` | ISO 8601 string with an offset or `Z`, as the payload sends it (it can carry nanoseconds); only when valid |
| `disabled` | a disabled bucket is written as exactly `{"disabled": true}` |

The file holds nothing else from the payload: no account, path, prompt, model or session ID.

The writer:

- includes a bucket only if it has a valid `remaining_fraction` or is disabled;
- leaves the file alone when `quota` is missing or not an object, or no bucket qualifies;
- leaves a file under 600 s old alone when some bucket has the same `reset_time`, compared as an
  exact string, and the new payload shows more remaining. This catches an idle session rendering
  an old figure, but not every time, so a later capture can briefly show less used;
- leaves alone a file whose `captured_at` is up to 60 s ahead of the writer's own time, and
  overwrites one further ahead, which the reader would reject;
- replaces the file atomically (a uniquely named `.antigravity-limits.*` temporary file in the
  same folder, then a rename), holding `flock` on `antigravity-limits.lock` around the comparison
  and the write;
- never lets a capture failure break the status line.

The reader treats the file as untrusted. It reads at most 64 KiB from a regular file and does not
follow a symlink. A file that is not JSON, has another version, a bad `captured_at` or `quota`,
more than 32 buckets, or a `captured_at` over 60 s in the future is `capture_invalid`. A bucket
name outside the pattern is left out. A disabled bucket, or a missing or out-of-range fraction,
gives `used_percent: null`; a bad `reset_time` gives `resets_at: null`.

Each bucket is one window: `key` is the bucket name, `label` is "Gemini weekly" for
`gemini-weekly`, "Third-party weekly" for `3p-weekly` and otherwise the name, `used_percent` is
`100 × (1 − remaining_fraction)` to two decimals, and `duration_minutes` is 10080 for a
`-weekly` name, else `null`.

### Codex session-end capture

Ringleader reads this file. It is written when a Codex session ends by `rl session sweep
--from-hook` (and the legacy `session_end.sh`, which runs it), or directly by
[`rl usage capture codex`](../user/cli.md#rl-usage-capture-codex). It lives at
`${XDG_DATA_HOME:-$HOME/.local/share}/ringleader/codex-limits.json` (an empty `XDG_DATA_HOME`
counts as unset), with mode 0600.

```json
{"version": 1, "captured_at": 1798113600.123, "plan_type": "pro",
 "limits": {"codex": {"primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": 1798131600},
                      "secondary": {"used_percent": 47.0, "window_minutes": 10080, "resets_at": 1798718400}}}}
```

| Field | Value |
|---|---|
| `version` | the integer 1 |
| `captured_at` | Unix seconds (integer or float) of the newest `token_count` event in the capture |
| `plan_type` | printable plan string (at most 64 chars) when all captured limit buckets agree, else `null` |
| `limits` | object keyed by `limit_id` (`"codex"` when absent, matching `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, at most 32) |
| `limit_name` | optional printable label (only when present and different from `limit_id`) |
| `primary`, `secondary` | slot objects holding `used_percent` (`0..1000`), `window_minutes` (integer or `null`), and `resets_at` (Unix seconds or `null`) |

The file holds nothing else from the rollout or hook payload: no path, prompt, model or session ID.
Because a rollout names no account, the capture counts only for the default Codex home (`~/.codex`);
both the writer and reader ignore sessions or profiles under any other `CODEX_HOME`.

The writer:

- runs for every ended Codex session, not only those marked `finishOnExit`;
- reads only the rollout named by `transcript_path` (uncompressed `.jsonl` files are scanned
  backward from the end; `.jsonl.zst` files stream forward);
- ignores sessions excluded by `session.exclude_file` (and fails closed without opening the rollout
  if the exclusion list cannot be read);
- keeps distinct `limit_id` values separate and preserves Codex's own `primary`/`secondary` slot
  and `window_minutes` (including weekly-only `primary` plans);
- serializes writes under `codex-limits.lock` (bounded wait so sweep still gets its time when the
  lock is held) and replaces the file atomically via `.codex-limits.*` only when the new
  `captured_at` is strictly newer (overwriting a corrupt file or one over 60 s in the future);
- prints nothing, stops within about 0.5 s inside the hook, and always exits 0.

The reader treats the file as untrusted: at most 64 KiB from a regular file without following a
symlink. Wrong version, bad `captured_at`, bad `limits`, more than 32 buckets, non-string/non-null
`plan_type` or `limit_name`, or `captured_at` over 60 s in the future yields `capture_invalid`. Each slot becomes a
`QuotaWindow` with key `<limit_id>:<slot>` and label `<limit_name or limit_id> <slot>`, matching
the fetched `codex app-server` report. A bad field inside a slot yields `capture_partial` and keeps
the sibling window.

### `usage_local`

`rl usage local --json` (and bare `rl usage --json`) prints the local summary with `version: 1`
and `kind: "usage_local"` added; its other keys are unchanged. Days are **UTC dates**: `--since`,
`--until`, the `since` and `until` keys and the `per_day` keys all use the UTC date of each
record's timestamp. `--since=YYYY-MM-DD` without `--until` runs to the newest record, so a client
wanting a period ending today passes today's UTC date, not its local one. `--all` covers all time.

`rl usage windows --json` adds `claude_error` (a plain-word string) when the Claude capture file is unreadable, invalid, or contains a window with an unusable percentage or reset time; absent or `null` fields do not set `claude_error`.

```json
{"version": 1, "kind": "usage_local", "since": "2026-11-21" | null, "until": null,
 "sources": ["claude", ...], "total_tokens": 1917, "total_cost": 12.3 | null,
 "cost_partial": false, "by": "project", "per_day": {"2026-11-27": 670},
 "rows": [{"key": "alpha", "tokens": 1340, "records": 2, "cost": 0.5, "cost_partial": true,
           "input": 200, "output": 40, "cache_read": 1000, "cache_write": 100, "reasoning": 0}]}
```

`cost` is present when some record in the row was priced; `cost_partial` when some was not; the
five token fields only with `--breakdown`. When extra harness homes are configured via
`rl config usage-home` or passed via `--home`, an optional top-level `"homes": ["default", ...]`
array lists the active home labels (omitted when only the default home is read). Each source's
store is counted once after resolving symlinks and trailing slashes: when a configured or `--home`
entry points to the same store as `default`, the configured label is shown and `default` is left
out for that source (other sources keep `default`); when two configured labels point to the same
store, the first label alphabetically wins. Filtering with `--home default` or `--home <label>`
alone still reports the full figure under that label, and passing both counts the store once under
the configured label.

While the user's [exclusion list](../user/unattended-cleanup.md#sessions-that-must-never-be-opened)
has entries, a top-level `"excluded_sessions": 3` counts the sessions it kept out of the stores that
were read, whatever their dates. Their tokens are in no total. It is absent otherwise. Sessions left
out of `--merge` exports, or in a database excluded by path, are not counted.

A row's `key` follows `by`. For `project` it is the session's working directory. For `repo` it is
the git remote of that directory's repository, normalized to `host/owner/name` (for example
`github.com/nielsmadan/circus`); without a remote, the repository's root. For `home` it is the
harness home label (`default` or the configured/`--home` label). A directory that is not
in a repository, no longer exists, or whose git lookup failed keeps the directory itself, and a
record with no working directory is `(unknown)`, as under `project`.

### Usage goldens

`tests/golden/contract-usage-local.json`, `contract-usage-subscription.json`,
`contract-usage-token.json`, `contract-usage-accounts.json` and `contract-usage-account.json` come from
`tests/test_usage_contract_golden.py`, with account ids replaced by `account-N`. Regenerate them
with the same `RINGLEADER_UPDATE_GOLDEN=1` command, pointed at that file.
