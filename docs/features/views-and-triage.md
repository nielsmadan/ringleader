# See what's in flight and decide what's next

> **Problem:** dozens of dormant sessions across many repos, with no way to see which projects
> are sprawling, which threads are blocked on you, and which have never been looked at.

## Overview

Three read surfaces over the same registry, at different altitudes:

| Command | Answers |
|---|---|
| `rl overview` | where is my work spread — a project rollup |
| `rl triage` | what awaits a decision — a flat inbox |
| `rl inbox` | the daily home: the same queue, interactively, plus resume, roundup, prune, harvests and usage |

All three auto-scan the disk first; `--no-scan` reports the registry as-is.

## `rl overview`

Project rollup by default, grouped by **git project** — worktrees, clones and monorepo subdirs of
one repo collapse into a single row, keyed by normalized remote (or repo root when there is no
remote). Sessions with no resolvable git project group by cwd.

The default rollup's `total` is the number of sessions still awaiting a triage decision, using
the same rules as `rl triage`. Projects with reviewed open work remain visible with `total` zero.
Explicit status views such as `--status all` count all matching sessions instead.

```sh
rl overview                    # rollup across every project
rl overview ringleader         # deep-dive one repo (a git label or a cwd path)
rl overview --sessions         # flat per-session list
rl overview --cwd              # scope to the current directory and below
rl overview --status blocked   # filter by effective status (repeatable, OR)
rl overview --archived         # archived instead of live
rl overview --snoozed          # currently snoozed
rl overview --kept             # kept long-term
rl overview --checkouts        # rollup plus each repo's checkout paths
rl overview --recent 7         # only sessions active in the last N days
```

`--status` accepts the stored classifications plus the derived `abandoned`, `harvested` and
`unclassified`, or `all`. `-a` / `--all` is a legacy alias for `--status all`.

## `rl triage`

The decision inbox: sessions that are not reviewed, harvested or parked. `-u` narrows it to
sessions that were **never** classified. Both take `--project`, `--source`, `--recent` and
`--json`.

## `rl inbox`

A full-screen Textual home, also opened by bare `rl` in an interactive terminal. It renders from
disk at once and scans in the background.

**Home** shows the counts, one recommended next step and the ordered list, the sessions in flight
(last 7 days, not snoozed), what wakes within 7 days, and the subtitle's scan age. The order:
run the roundup when stale, review snoozed sessions that woke, triage undecided sessions from the
last 7 days, publish pending harvests, triage the oldest project with a backlog, else resume the
most recent in-flight session. `enter` runs the highlighted step.

From Home, `1`–`8` open Home, Projects, Resume, Roundup, Prune, Harvests, Usage and Memories.
`escape` goes back,
`q` leaves, `ctrl+r` rescans, `ctrl+p` opens a palette of screens, next steps and a few read-only
`rl` verbs (usage, harvests, doctor, `config show`, ...) whose output shows in a scrollable screen.

**Projects** shows the waiting sessions four ways, and `tab`/`shift+tab` cycle them for the rest
of the session: **Repos** (by git project, oldest activity first), **Folders** (by cwd),
**Tree** (the folders as a tree, with home under `~` and everything else under `/`; `l`/right
expands, `h`/left collapses or moves to the parent) and **Dates** (today and the six days before
it, then weeks, then months, each labelled by its first day, like `2026-11-09`, `2026-11-02` or
`2026-09`). `enter` triages the highlighted entry; on a tree folder that is every session under
it. When all the entry's sessions belong to one project, `t` hands that whole project to an agent.

**Triage** (a project, a folder, a period, the last 7 days, or woke sessions) takes the five decisions on the
highlighted row or the marked rows: `a` archive, `g` keep going, `s` snooze, `K` keep long-term,
`d` delete, plus `h` harvest and archive through the configured model. `space` marks, `*`/`A`
marks all, `enter` opens the detail, `r` resumes, `t` triages the project with an agent.
When the list is empty, `enter` moves on to the next entry of the view it came from; a tree
folder has no next. Keep going marks the session reviewed until it sees new activity. Delete has no prompt: it
waits 10 s and `u` undoes it. Those are the default `vim` keys; `rl config set inbox.keys
circus` switches to the circus app's (`e` harvest, `E` archive, `r` keep going, `h` snooze, `s`
keep, `#` delete, `x` mark, `enter`/`o` resume, `v` detail, `z` undo). Bulk archive and delete confirm with the count; bulk harvest is
refused.

Session changes go through one queue that rechecks the session right before it is touched. The
queue refuses a session that is running or that presence cannot vouch for. `q` waits for queued work
to finish; a second `q` offers to discard what has not started. Triage with an agent and publish
with an agent quit the app and start the agent in the right directory.

`rl inbox --read-only` scans without persisting registry updates, disables session and memory
decisions and prints launches as dry runs. Local Usage can update the accounting checkpoints
shared with the CLI. An explicit Usage refresh can update the provider cache. When Codex usage
access is enabled, its app-server can also save a normal auth refresh.
[Local usage checkpoints](../tech/usage.md#local-checkpoints)

## `rl roundup`

Refresh, then archive finished sessions (sweep), prune (**this deletes**), purge expired
archives, and enrich, in one pass. It is the "make everything current" verb, and the first step
`rl inbox` recommends when state is stale.

It scans first, then prints the plan — how many sessions each phase will touch, the enrich
model, and an estimated duration — and acts only on the sessions that plan named. Each one is
rechecked right before it is touched: a sweep skips a transcript written in the last two
minutes, a prune skips a session whose registry entry or transcript changed since the plan, and
both skip a session presence reports as running (when presence is not installed, roundup
proceeds as before). Skips print with their reason.

```sh
rl roundup                     # scan, print the plan, run it
rl roundup --preview           # scan and print the plan only
rl roundup --enrich recent     # all | recent | none — which pending sessions to classify
rl roundup --yes               # never prompt
```

Enrichment over 25 pending sessions asks for a scope on a terminal (`[a]ll / [r]ecent / [s]kip`,
recent = active in the last 7 days); without a terminal, or with `--yes`, it enriches the recent
ones and prints the command for the rest. The roundup is stamped (`lastRoundupAt`) whatever the
enrich scope, so skipping enrich does not leave it stale.

Ctrl-C stops at the next session or batch boundary (a second Ctrl-C aborts outright), exits
130 and leaves the roundup unstamped. Two roundups never overlap: the second exits 1 with
`another roundup is running`.

## Filtering noisy sessions

Some tools spawn agent sessions by the dozen — a fan-out orchestrator, a scheduled job — and
each one lands in the registry as another thread to triage. `rl config filter` hides them by
name ([syntax](../user/cli.md#rl-config-filter)).

A match is stamped as `filteredBy` at scan time and drops the session out of `rl overview`,
`rl triage`, `rl inbox` and the rollup counts, and out of `rl session enrich`, which would
otherwise spend a model call classifying noise. Nothing is deleted: `rl overview --filtered`
lists what is hidden and why, and `--include-filtered` puts the sessions back into any
browsing view. Edits take effect on the next scan, which every default view runs for you.

`rl session search` deliberately does not honour the filter: a query you typed is a request
for a specific session, so filtered hits are returned with a `[filtered]` label rather than
withheld.

## Searching what was said

`rl session search --content <query>` finds sessions by what was said in them, not by name.
It covers every agent and both the live and archived stores, and labels each hit from the
registry: live or archived, `[filtered]`, or `[not in registry]` for a session ringleader does
not track, such as a `codex exec` run. A subagent's matches count toward the session that
spawned it. A partial search still prints its hits and exits 1.

The search runs on slimetrail, a bundled binary with an index of its own. The first search
starts that index building, which takes a while and disk space on a long history. The index
holds transcript text, including sessions that `rl retention` or `rl prune` later delete.
When an exclusion list is configured, ringleader passes the expanded list (including forks and
archived copies it tracks) to slimetrail 0.5.0+, so excluded sessions are never opened, indexed
or shown; `rl data exclusions --forget` also runs `slimetrail forget` to scrub any pre-indexed
entries. The resume picker searches the same way from `ctrl+f` or `rl resume --content`, listing
only the sessions it can resume
([Searching what was said](resuming-sessions.md#searching-what-was-said)), and `rl resume`
points at it when a name query finds nothing.
[Flags and output](../user/cli.md#transcript-search).

## Selectors

A `<selector>` is a git-project label (`ringleader`) or a cwd path — **never a session id**.
`--project` is the repeatable alias, accepted across the views.

## Key entry points

- `overview.py` + `commands/overview.py` — the rollup and its filters.
- `commands/triage.py` — the inbox query.
- `projects.py` — `matches()`, `filter_by_projects()`, `project_summary()`.

## Gotchas

- **Scanning dominates runtime** on a large `~/.claude/projects`; both views scan by default.
- **`rl roundup` deletes.** It runs prune with deletion enabled, unlike bare `rl prune`.
  `--preview` shows the plan without running it, but its scan still persists.
- **Filtering hides, it does not protect.** `rl prune` still deletes a filtered session from
  disk when it is tiny and stale, even though another tool wrote it.

## Related

- [tech/scanning-and-refresh.md](../tech/scanning-and-refresh.md) · [tech/inbox.md](../tech/inbox.md)
- [user/triage-workflow.md](../user/triage-workflow.md)
