# Unattended clean-up

`rl cleanup` works through old sessions with nobody watching: it harvests what is worth keeping,
archives what is done and names the dead ends. It handles **only the sessions the caller names**,
because your own sessions can sit in the same store. The `ringleader-cleanup` skill has an
unattended mode that drives it.

## Name the sessions

Every `rl cleanup` command takes `--sessions FILE`, or `--sessions -` to read the list from stdin:

```json
{"version": 1, "kind": "cleanup_sessions",
 "sessions": [
   {"agent": "claude-code", "id": "3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b11"},
   {"agent": "codex", "id": "019c2b7e-1f7a-7b40-8a35-2f3f9f0f7c22", "home": "/Users/me/.codex"}
 ]}
```

- The ID is the full native session ID, spelled exactly as the agent spells it. There is no
  matching by folder or project.
- `home` is optional. With it, a session is skipped unless ringleader reads that agent home.
- A missing, empty or malformed list is an error and nothing is done. It never means "all".
- A fork or a subagent with an ID of its own is handled only if it is listed too. Files stored as
  companions of a listed session, such as Claude Code's subagent folder, go with it.
- Claude Code, Codex, Cursor, Droid and Pi sessions are supported. OpenCode and Devin sessions
  are reported as `unsupported_agent`, since ringleader never changes those databases.

Ringleader locates listed sessions by file name. It reads conversation text and makes changes
only for listed sessions. To check for fork dependencies, it also reads the first row of visible
Codex rollouts outside the list when needed. The output counts unlisted sessions.

## The four steps

```sh
rl cleanup list   --sessions mine.json --json                 # which ones to judge now
rl cleanup read   --sessions mine.json <id> --json            # the text, and its fingerprint
rl cleanup record --sessions mine.json <id> --outcome nothing --if-fingerprint FP
rl cleanup apply  --sessions mine.json --json                 # archive, and report on every one
```

`list` gives the oldest sessions first, 20 at a time (`--limit`). `read` leaves out injected
instructions (such as Codex's `AGENTS.md` block, environment context, and skills, and Claude
Code's `isMeta` rows without `origin`, including inside queued messages) so the `--max-chars` space goes to the conversation, and says how much it
left out and how many companion files it did not show. It renders conversation text along with queued messages (Claude Code `queued_command` attachments and `queue-operation` text), summaries (Claude Code `summary`, Codex `compacted` message, Pi `compaction` and `branch_summary`), Pi `custom_message`, and Codex `response_item` `agent_message` subagent reports, each marked with a heading. Tool calls, their output, and the agent's thinking/reasoning are not shown (and are not counted in `leftOutChars`), and `read` reports their counts separately (`omittedToolItems` and `omittedThinkingItems`). Any other unshown row or block (including unknown kinds, unreadable lines, images, rows with unknown keys or non-empty `replacement_history`, Codex `event_msg`, and Claude Code `last-prompt`) is counted in `leftOutItems` (or `null` for agents without a fixed empty-row list, such as Droid and Cursor). It keeps the start and the end of a longer conversation. Pass `--again` to re-read and
re-judge a session whose current content already has the outcome `nothing`, `worthless` or `unfinished`;
`harvested` stays final. `read` also works when a listed session has been archived by ringleader: it marks the output as archived (`"archived": true` with `--json`, `[archived]` in text), enforces the same list and exclusion rules (including exclusions by pre-archive path), reports the same unshown counts, and writes nothing to the transcript or registry. `list`, `record` and `apply` still skip or refuse archived sessions (`already_archived`). `record` takes one of four outcomes:

| Outcome | Means | Then |
|---|---|---|
| `harvested` | the notes given with `--from-file` are worth keeping, and are saved as a harvest; `--repo <checkout>` names the repository when the session was started outside one | archived |
| `nothing` | looked at, and nothing is worth keeping | archived |
| `worthless` | conversation text read without truncation (tool calls and output are not shown), and it may be deleted for good | deleted if every condition below holds, otherwise archived |
| `unfinished` | the work is not done | left alone until the session changes |

If a session harvest is already in the queue without a clear destination, `rl harvests assign TOKEN --project <checkout>` gives it one. A destination that is already clear is not silently replaced.

An outcome counts for exactly the content that was read. If the session changes afterwards it
comes back to be judged again.

A run can stop at any point. Outcomes are stored as they are recorded, so the next run continues
with the sessions that have none. A session that was read without an outcome, or could not be
archived, moves behind the others instead of blocking them. Two runs of `apply` cannot overlap:
the second one stops with an error.

## What is left alone

`rl cleanup` leaves a listed session untouched, and gives the reason, when it is:

- on the [exclusion list](#sessions-that-must-never-be-opened), which wins over the caller's list
- running, or possibly running: `presence_unknown` means Hooklinesinker could not say. Cursor
  does not report all its open sessions, so **Cursor sessions are always left alone**
- a Codex thread with several rollouts (`multiple_rollouts`), since a cleanup judgment reads one rollout
- a Codex thread with files in both the live store and the archive (`split_archive`)
- a Codex thread whose history is still used by a visible fork (`fork_history`), with the fork's ID
- written to within `cleanup.quiet_for` (default `1d`), companion files included
- kept with `rl session keep`, or snoozed
- found under two files, or behind a symbolic link (`ambiguous`)

## Deleting

Deleting is off. `apply` then lists what it would delete as `would_delete` and leaves it in place.
With `rl config set cleanup.delete on`, a session is deleted only when all of this holds:

- its recorded outcome is `worthless`, for the content now on disk
- the last `read` of that content showed all conversation text (`leftOutChars` is `0` and `leftOutItems` is `0`; tool calls/output and agent thinking/reasoning are not shown by `read`)
- it has no companion files with content (or unreadable companion folders)
- it is within the default limits of `rl prune`: older than 7 days, under 12 messages, and has a known integer `messageCount`
- it is outside every folder in `cleanup.never_delete`
- none of the reasons above to leave it alone applies

`record --outcome worthless` refuses if there was no `read` for that content, if `leftOutChars` was
above `0`, if `leftOutItems` was above `0` or `null`, if the session has 12 messages or more (or an unknown `messageCount`), or if it has companion files with content.
Because Codex writes `event_msg` rows (`user_message`, `agent_message`) in nearly every session, Codex sessions are not marked `worthless` and are archived instead; a Codex message that begins with injected instructions is treated as injected as a whole. Likewise, a Claude Code session with a `last-prompt` row (or a queued message or summary with an image or unknown key) is archived, never deleted.
Every condition is checked again at the moment of the action. A session in a `never_delete` folder,
or one where companion files have appeared since, is archived instead; when `cleanup.delete` is off,
it stays `would_delete`.

```sh
rl config set cleanup.delete on
rl config set cleanup.never_delete ~/work/important:~/archive    # `none` clears it
```

If an excluded or unreadable Codex rollout leaves the fork check incomplete, cleanup archives
an otherwise deletable session and explains why in the report. An unreadable rollout is named.
If you exclude a fork, exclude its original too.

`rl cleanup` never purges old archives, removes the originals of a compacted session or deletes
handoff exports, whatever the switch says. Those stay with `rl retention`, `rl prune --delete` and
`rl roundup`, which do not know the caller's list, so do not add them to an unattended run.

## The report

`apply` prints one line for each listed session, or one JSON document with `--json`. It carries
IDs, outcomes, results and reasons, and no text from a session. One failing session does not stop
the run. The command exits 0 when the run completed, so check the report for `failed`: that covers
sessions that were read but got no outcome. `--dry-run` reports without archiving or deleting.
**Archived sessions no longer count in `rl usage`** unless `--archived` is given. If you report on
usage, set `cleanup.quiet_for` longer than the period you report on, for example
`rl config set cleanup.quiet_for 8d` for weekly figures.

The fields are in the [JSON contract](../tech/json-contract.md#unattended-clean-up).

## Sessions that must never be opened

An exclusion list keeps sessions away from **every** `rl` command, not only `rl cleanup`:

```json
{"version": 1,
 "sessions": ["claude:3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b11"],
 "paths": ["/Users/me/.codex/sessions/2026/03/14"]}
```

```sh
rl config set session.exclude_file ~/excluded-sessions.json      # `none` turns it off
```

- All three keys are required. The agents are `claude`, `codex`, `cursor`, `devin`, `droid`,
  `opencode`, `pi` and `antigravity`. Paths are absolute.
- An ID holds only ASCII letters, digits, `-` and `_`, and a Devin ID may hold one `/`. A file name
  such as `<id>.jsonl` is refused: name the file under `paths`.
- An ID excludes every file or folder whose path contains it, so copies in an archive and a Claude
  Code subagent folder are covered. A path covers itself, everything below it, and the sessions
  that ringleader archived from there.
- OpenCode and Devin keep all sessions in one database. List their sessions by ID. A path that
  covers the database excludes all of them.
- A fork or conversion that ringleader made of an excluded session is excluded too, and so is a
  fork of that fork, across any number of homes. Checkpoint forks record their lineage in the
  default registry's `conversionLineage` (without adding rows to `threads`, `archived` or `deleted`)
  before publishing anything; lineage of an unfinished publication stays there harmlessly.
- When ringleader forks or converts a session whose transcript names an in-agent parent, that
  parent is recorded in the lineage entry too (`sourceParents` / `sourceParentPaths`), so listing
  that parent later excludes both the source session and every fork or conversion ringleader made
  from it. Exclusion propagates downwards only: listing a child never excludes its parent. If a
  parent field could not be read while no list was in use, the entry marks
  `sourceParentsIncomplete: true` and a later list does not exclude the fork on that unknown field
  alone.
- **Forks made before this change** in `<home>/.ringleader-checkpoints/registry.json` are read
  automatically for default agent homes and configured `usage_homes` (a missing configured home is
  ignored; a damaged checkpoint registry file stops commands with an error naming that file while
  a list is in use). Pre-existing checkpoint forks in unconfigured homes are only seen with
  `--registry` or after adding that home via `rl config usage-home add`.
- **List other forks and children yourself** when they have an ID of their own: forks made in the
  agent that ringleader has never read, forks into a new worktree, and Codex child threads.
  Ringleader would have to open the file to see where it came from. Conversion
  (`rl session convert`, `rl session fork`, `rl session handoff`, `rl resume --to`) and
  `rl session fork-checkpoint` (which refuses with `excluded_session` without naming a listed
  ancestor) still refuse a session whose own transcript names an excluded session as its parent,
  before writing anything. Only parents named in that copy are seen: if a grandparent is excluded
  and the copy names only the parent, ringleader cannot know it, so list the parent too.
- The memory that Codex derived from an excluded session is not shown, harvested, changed or
  restored either, whether the session is listed by ID or by path. `rl mem refresh` drops what the registry held about it.
- A harvest of an excluded session, or of such a memory, leaves the queue: `rl harvests` does not
  show it and no publication takes it. One that was begun earlier can no longer be committed. A
  commit that already exists is yours to remove. The file stays in place.
- Excluded sessions are not scanned, exported, harvested, analyzed, searched, counted in usage, resumed,
  renamed, moved or deleted. While a list is in use, the JSON of `rl usage`, `rl usage local` and
  `rl usage daily` says how many sessions of the stores they read were left out, as
  `excluded_sessions` (for `rl usage daily`, `null` when a listed folder cannot be listed to count
  its sessions). Moving a workspace that holds one is refused.
- Lists such as `rl overview`, `rl triage`, `rl inbox` and `rl session search` (including
  `--content`, `rl resume --content`, and the picker's transcript search) leave excluded
  sessions out, archived ones too. Transcript search passes the expanded exclusion list
  (including forks, archived copies, and `.jsonl` companion/UUID expansions) to slimetrail 0.5.0
  or newer, and refuses to run with an older slimetrail while a list is active.
- With `--registry FILE`, the forks and archives recorded in that registry count as well as those
  in ringleader's own.
- If the configured file is missing or malformed, or a key appears twice in it, or
  `exclude_file` appears twice in ringleader's configuration, commands stop with an error and read
  nothing.
  Only `rl config`, `rl doctor`, `rl data exclusions`, `rl install`, `rl update` and
  `rl uninstall` still run, so that you can repair it. With no file configured nothing is excluded.

### Checking one session before opening it

Another tool can ask ringleader whether a session is excluded before opening or copying its transcript:

```sh
rl data exclusions --check claude:3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b11 [--path /path/to/transcript.jsonl] [--registry FILE] [--json]
```

- Pass `<agent>:<full session ID>` using any agent accepted in the exclusion list (`claude`, `codex`, `cursor`, `devin`, `droid`, `opencode`, `pi`, `antigravity`) or `claude-code`. UUID-based agents require a full UUID; `opencode` and `devin` validate the exclusion list's ID character set. The output uses the canonical agent name (for example `claude-code:<id>` even when `claude:<id>` was passed).
- `--path` is optional, need not exist, and is never opened. With it, the session is excluded if either the ID or the path is covered (including relative paths, symlinks, moved archives, forks and conversions recorded in the registry across homes, pre-existing checkpoint registries in default homes and `usage_homes`, and in-agent parents recorded when ringleader forked or converted a session). Because `--check` never opens a transcript, it cannot see a parent that is named only inside a session's own transcript that ringleader has never forked or converted; conversion and `rl session fork-checkpoint` still refuse those after reading the source.
- Exits 0 for both answers (`excluded` is `true` or `false` in `--json`, or one plain line without it). Writes nothing and does not touch the analysis index.
- A malformed ref, unknown agent, shortened UUID, combining `--check` with `--forget`, or passing an orphan/invalid `--path` exits 2. If the list is missing or malformed, or a registry it needs cannot be read (including an explicitly passed `--registry` that does not exist while a non-empty list is in use; the default registry may be absent), the command exits 1 (with an `error` document under `--json`) and never reports `excluded: false`. With no list in use, the answer is `false`. **A caller must refuse to open the session whenever the command fails (exits non-zero).**

### Text stored before the exclusion

Earlier scans copied titles, last prompts and summaries into ringleader's registry and analysis
index, and earlier transcript searches may have indexed them in slimetrail's search index.
Excluding a session keeps its registry record, so its lifecycle is not lost, and leaves
that text in place until you remove it. `rl analyze` removes it from the analysis index by itself,
before it reads anything, with `--no-refresh` too, and slimetrail 0.5.0 clears newly listed
sessions from its search index on the next search.

```sh
rl data exclusions             # what is stored in registry, analysis index, and search index; opens no session
rl data exclusions --forget    # remove it from registry, analysis index, and search index
```

An analysis index you keep elsewhere with `rl analyze --index DIR` is reached only when you name it:
add `--index DIR` to either command. The next `rl analyze --index DIR` also cleans it. The indexes of
all your agent homes in one directory are cleaned together.

The read-only check asks slimetrail 0.7.0 or newer (`slimetrail forget --check`) whether its search index still holds text of listed sessions without writing anything, and reports `clear`, how many listed sessions it holds, or `not checked` with the reason (for example with an older or missing slimetrail). Run `rl data exclusions --forget` to scrub it; if it still reports `not checked` (not cleared) afterwards — which can happen when Antigravity sessions were indexed directly by slimetrail without an exclusion list — run the `slimetrail index --agent antigravity` command that `rl data exclusions` prints so slimetrail reads their parent links and clears any excluded descendants.

A later scan does not bring the text back while the exclusion stands. Run `rl data exclusions --forget`
once after adding an exclusion so any text already copied into the registry, analysis index
(including a transcript whose rows were dropped before it was excluded), or slimetrail's search
index (and any queued background refresh jobs) is scrubbed from disk.
If removing excluded rows from the analysis index is interrupted or another process holds the
index before `VACUUM` and WAL truncation finish, the command says so and the next command that
opens the index (`rl analyze`, `rl analyze --no-refresh`, or `rl data exclusions --forget`)
finishes it, even if the exclusion list has been emptied in the meantime. If you used an older
version of `rl` that already removed excluded rows without recording an unfinished scrub, run
`rl data exclusions --forget` once to vacuum and truncate the WAL of every analysis index file.
When a slimetrail search index exists, `--forget` runs `slimetrail forget` with the expanded
exclusion list (requiring slimetrail 0.5.0 or newer).
This can take several minutes on an index of a few gigabytes. Slimetrail 0.8.0 and newer keep progress if a run is stopped; older versions from `PATH` start over.
This does not delete a saved harvest or a handoff export (remove its file), and does not reach the
summaries `rl analyze` generated for issues that span sessions.
