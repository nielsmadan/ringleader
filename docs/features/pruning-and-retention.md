# Delete what isn't worth keeping

> **Problem:** most dormant sessions are three-message dead ends. They bury the ones that matter,
> and reviewing each by hand costs more than they are worth.

## Overview

Independent deletion paths:

- **`rl prune`** — remove live sessions that are both **tiny** and **stale**.
- **Archive purge** — permanently delete archived sessions and handoff exports once `archive.delete_after` elapses (default `12mo`).
- **Archive compaction** — replace archived sessions past `archive.compact_after` (default `4mo`) with an LLM-written digest (`rl retention`).
- **`rl cleanup apply`** — unattended, only for sessions the caller names, and only with
  `cleanup.delete on`. It never purges archives. See
  [the guide](../user/unattended-cleanup.md) and [ADR 0021](../decisions/0021-unattended-cleanup-by-named-session.md).

```sh
rl prune                       # preview only
rl prune --delete              # actually delete
rl prune --older-than 14 --max-turns 5
rl prune --project ringleader
```

## Preview by default

`rl prune` prints what it *would* remove and exits. Only `--delete` removes anything. The
defaults are `--older-than 7` days and `--max-turns 12` messages; a session must exceed the age
**and** fall under the turn ceiling to qualify.

`rl roundup` runs prune **with deletion enabled** — it is the one everyday verb that deletes
without a separate flag.

Deletion rechecks each session against disk first: when the transcript's size or modification
time differs from what the last scan recorded, the session is skipped with `session changed
since selection` rather than deleted. Activity after the scan means the session is no longer
the dead end it looked like. `rl roundup` additionally skips a session presence reports as
running.

OpenCode's and Devin's SQLite-backed sessions can appear in the preview but are skipped during
deletion; ringleader never mutates `opencode.db` or Devin's `sessions.db`.

Deleting a session removes its **companion files** with the transcript — Claude Code's
`<sessionId>/` directory of subagent and tool-result payloads, droid's `<sessionId>.settings.json`
and `.settings.json.bak`, Cursor's chat directory — so a prune leaves no orphaned sidecars behind.
Cursor's emptied `agent-transcripts/<id>/` folder is the one thing left.

## Archive retention

Archiving moves files rather than deleting them, so archived sessions accumulate. Two durations
bound that, both counted from the row's `archivedAt`:

```sh
rl config set archive.compact_after 4mo    # default; 0 = never compact
rl config set archive.delete_after 12mo    # default; 0 = keep forever
```

A duration is `0` or `<n>d|w|mo|y` with n of at least 1; months and years are calendar months and
years. Compaction must come first: `compact_after` shorter than `delete_after` unless either is `0`.
A missing or unparseable `archivedAt` never expires.

`rl prune --delete` and `rl roundup` purge archived sessions past `delete_after`. That purge is
**permanent** — after it, `rl session unarchive` cannot bring the session back, and neither can a
human moving files by hand. They never compact. `rl retention` does both, and previews unless given
`--apply`:

1. Delete archived sessions and handoff exports past `delete_after` (skipped with `--no-delete`).
2. Remove the transcript and companion files of sessions compacted more than 7 days ago (also skipped with `--no-delete`).
3. Compact sessions past `compact_after`, oldest first, bounded by `--limit` and `--max-cost`. A
   session past both cutoffs is only deleted.

A compaction renders the transcript to readable text, redacts secret-shaped strings, and has a
model write a Markdown digest (`<sessionId>.compact.md`, beside the archived transcript) at about
10% of the readable input. The registry row records `compactedAt`, the model, sizes, cost and the
digest's sha256. The originals stay for the 7-day grace period; `rl session unarchive` within it
restores the original and discards the digest; once the originals are removed it refuses. Originals are removed
only while the digest on disk still matches the recorded sha256. Compacted sessions drop out of `rl usage --archived`
and `rl analyze`.

The first deleting run after the 12-month default newly applies (CLI or inbox roundup) prints a
notice and skips the archive and handoff purge; a CLI preview acknowledges it, as does setting
`archive.delete_after`. The inbox roundup keeps showing the notice and skipping the purge until then. An
older `archive.retention_days` migrates to `archive.delete_after` in days, and turns compaction off
when it is about four months or shorter.

The same `delete_after` covers handoff exports (`handoffs/*.md`, written by `rl resume --to`): an
unscoped `rl prune --delete`, `rl roundup` and `rl retention --apply` delete those older than the
cutoff. Each is rechecked at delete time: a regular file, not a symlink, directly inside
`handoffs/`, and still aged.

`rl retention` takes a lock shared with `rl roundup`, stops on repeated failures of the same kind,
and on Ctrl-C finishes the current session and exits 130. A model that rejects `compact.effort` stops
the run with a message naming the setting. See [tech/compaction.md](../tech/compaction.md) and
[ADR 0017](../decisions/0017-digest-compaction-of-archived-sessions.md).

## Tombstones

Deleting records a `deleted` entry with the session id, a reason (`prune`, `deleted`, `gc`,
`purged`), a timestamp, and any `harvestPath`. So a pruned session's *knowledge* survives its
transcript, and a later scan does not re-register it as new.

## Key entry points

- `prune.py` — `prune_candidates()`, `delete_sessions()`, `archive_purge_candidates()`,
  `purge_archived()`; `DEFAULT_OLDER_THAN_DAYS = 7`, `DEFAULT_MAX_TURNS = 12`.
- `registry.prune_session()` / `purge_archived_session()`.

## Gotchas

- **`rl roundup` deletes** — the one place `--delete` is implied.
- **Purge is unrecoverable**, unlike archiving.
- **`--delete` is not a preview flag.** Do not add it to see what a command would do.

## Related

- [tech/registry.md](../tech/registry.md) · [session-lifecycle.md](session-lifecycle.md)
- [user/archives-and-retention.md](../user/archives-and-retention.md)
