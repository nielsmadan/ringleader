# CLI reference

Every `rl` command at a glance. `rl <command> --help` is authoritative for flags.

From a source checkout without installing, prefix each call with `uv run`.

Bare `rl` in an interactive terminal opens `rl inbox`. In a pipe, with `TERM=dumb`, or inside an
agent session it prints usage.

```
rl
├── start <agent>               fresh conversation here, optionally in a worktree
├── resume [<query>]            find and continue a session in its agent or another
├── inbox                       TUI home: triage, resume, roundup, prune, harvests, usage, memories
├── roundup                     refresh + sweep + prune + enrich, plan first
├── overview [<selector>]       the view: project rollup, or a deep-dive
├── triage                      sessions awaiting a decision
├── prune                       delete tiny + stale sessions (preview by default)
├── retention                   delete and compact old archived sessions (preview unless --apply)
├── cleanup <sub>               unattended clean-up of the sessions you name: list | read | record | apply
├── usage                       token usage across claude/codex/devin/droid/opencode/pi
│   ├── local [session|windows|export] explicit local accounting and nested aliases
│   ├── subscription            Claude and Codex quota windows
│   ├── limits                  every subscription account's saved usage, offline
│   ├── token                   OpenRouter key spend, activity, and credits
│   ├── account <list|add|update|remove|unhide|sign-in>  usage accounts and their keys
│   ├── session <id>            where one session's tokens went
│   ├── windows                 local 5h/weekly subscription captures
│   └── export                  dump usage for merging across machines
├── analyze [<selector>]        where sessions went wrong and where tokens went
│   ├── session <id>            one session in detail
│   ├── issues                  recurring error signatures across sessions
│   └── reports [save]          saved findings and recommendations
├── harvests                    inbox of knowledge harvested out of sessions
│   └── worktree <begin|commit|settle|release>  publish on a branch, unattended
├── doctor                      what's linked, registered, how retention is set
├── install | update | uninstall  <skills|statusline|hooks|all>
├── config                      show | set <key> <value> | connect
├── session <sub>               session plumbing (see below)
├── mem <sub>                   native memory review and recovery (see below)
├── data <sub>                  export | tokens | migrate | presence | exclusions
└── workspace <sub>             move | retarget
```

`rl <group>` with no subcommand lists that group's verbs.

## Everyday

| Command | Does | Key flags |
|---|---|---|
| `rl start <agent>` | Start a fresh conversation in the current directory. Choose `claude` (or `claude-code`), `codex`, `cursor`, `droid`, `opencode`, or `pi`, or a [launcher](#rl-config-launcher). Bare `rl start` prints help. See [Starting a fresh session](#starting-a-fresh-session) for worktree behavior. | `--worktree`, `--dry-run` |
| `rl resume [<query>]` | Textual picker over every agent's sessions, most recent first, filtered as you type: an exact name first, then a name prefix, a name substring, a fuzzy name/project-label/session-id-prefix match, and last a session whose summary or prompt contains every typed word. `ctrl+j`/`ctrl+k` move, `ctrl+t` widens to this tree, `ctrl+r`/`F5` refresh, `ctrl+a` to everywhere, `enter` picks, `escape` or `ctrl+c` quits. `ctrl+f` (or `--content <query>`) searches what was said instead, through the bundled slimetrail: `enter` runs the search, a pane shows the highlighted session's snippets, and the status line counts the matches it cannot list — see [Searching what was said](../features/resuming-sessions.md#searching-what-was-said). A `<query>` that is an unambiguous session-id prefix, or a qualified `<source>:<sessionId>`, skips the picker; any other text pre-fills the filter. Then resume the existing session (default), fork a new session in its own agent (`--fork` picks that without asking; `--worktree` forks into a worktree; Claude Code and Pi forks are named `<name>-fork-N`, which the picker lets you edit), or hand it to another — `--to` tries a native conversion first and asks before falling back to a Markdown handoff; `--markdown` skips straight to the handoff. `--to` also takes a [launcher](#rl-config-launcher), and the "resume with which agent?" menu lists launchers after the plain agents; a launcher's arguments are appended after the agent's own (so they override defaults rl adds, such as Claude's `--model default` on a converted session) and, for a launch that carries a prompt, go before the prompt. If self-verifying a Claude Code, Pi or Droid target fails, an interactive `--to` asks whether to convert anyway — see [Session portability](#session-portability). A session from another directory first asks where: open it there, cd there (needs `rl shell init`), move it here, or fork it here — see [Sessions from another directory](../features/resuming-sessions.md#sessions-from-another-directory). | `--last`, `--content`, `--fork`, `--worktree`, `--to claude\|codex\|cursor\|droid\|opencode\|pi\|<launcher>`, `--markdown`, `--strict`, `--dry-run`, `--all`, `--recursive`, `--registry`, `--operations`, `--verified` |
| `rl inbox` | The daily home TUI; bare `rl` in a terminal opens it. Home shows what's waiting and the next step. `1`-`8` jump to Home, Projects, Resume, Roundup, Prune, Harvests, Usage, Memories; `escape`/`ctrl+c` back, `q` quit (also `ctrl+c` on Home), `u` undo, `ctrl+r` rescan, `ctrl+p` palette. In triage: `a` archive, `h` harvest, `g` keep going, `s` snooze, `K` keep, `d` delete (undo within 10 s), `space`/`*` mark, `enter` detail, `r` resume, `t` triage with an agent. These are the default `vim` keys; `rl config set inbox.keys circus` switches to the circus app's (see [the triage workflow](triage-workflow.md#triage-in-the-inbox)). | `--read-only`, `--registry`, `--json` (print the inbox as one JSON document and exit), `--scan` (with `--json`, rescan first) |
| `rl roundup` | Scan, print the plan, then archive finished sessions, prune (**deletes**), purge archives past `archive.delete_after` (never compacts) and enrich. Each session is rechecked before it is touched; Ctrl-C stops at the next boundary and exits 130. Over 25 pending sessions it asks which to enrich on a terminal, else enriches the last 7 days'. | `--enrich all\|recent\|none`, `--preview`, `--yes`, `--registry` |
| `rl overview [<selector>]` | Project rollup by default; `<selector>` deep-dives one repo. | `-s/--sessions`, `--status`, `--archived`, `--snoozed`, `--kept`, `--checkouts`, `--cwd`, `--source`, `--recent`, `--no-scan`, `--json` |
| `rl triage` | Sessions not yet reviewed/harvested/parked. | `-u/--unclassified`, `--project`, `--source`, `--recent`, `--no-scan`, `--json` |
| `rl prune` | Delete tiny + stale sessions. **Previews unless `--delete`.** | `--delete`, `--older-than` (7), `--max-turns` (12), `--project` |
| `rl retention` | Delete archived sessions past `archive.delete_after` and compact those past `archive.compact_after` into digests. **Previews unless `--apply`.** See [`rl retention`](#rl-retention). | `--apply`, `--yes`, `--project`, `--limit`, `--max-cost`, `--no-delete`, `--registry` |
| `rl usage` | Token usage from local transcript files and agent databases. | `--by day\|home\|model\|project\|repo\|session\|source`, `--breakdown`, `--source`, `--home <source[:label]=path\|label>`, `--days`/`--since`/`--until` (`YYYY-MM-DD`), `--all`, `--archived` (compacted sessions are not counted), `--limit`, `--merge`, `--json` |
| `rl usage local` | Explicit local accounting; same output and flags as bare `rl usage`. Nested `local session`, `local windows` and `local export` accept their root aliases' arguments. | Same flags as `rl usage` |
| `rl usage subscription` | Fetch or read saved Claude, Codex and Antigravity quota windows. Claude and Codex are shown by default. | `--source claude\|codex\|antigravity` (repeatable), `--home <source[:label]=path\|label>`, `--account ID` (one usage account), `--cached\|--refresh`, `--json` |
| `rl usage limits` | Every subscription account's saved usage and reset times. Offline by default (reads status-line captures and saved reports, contacts no provider). With `--refresh`, fetches due visible subscription accounts side by side under one deadline, saves updated figures, and prints all accounts (exits 0 when nothing failed, 1 when any account failed; `--strict` also exits 1 when a program, login or key is missing). | `--refresh`, `--strict`, `--older-than <n>s\|m\|h\|d\|w`, `--timeout <n>s\|m\|h\|d\|w` (default `60s`), `--json` |
| [`rl usage capture antigravity`](#rl-usage-capture-antigravity) | Save the quota from an Antigravity status-line payload on stdin. | `--state-dir DIR` |
| `rl usage token` | Fetch or read saved OpenRouter key spend, endpoint activity, and credits. All three scopes are shown by default. | `--source openrouter`, `--account ID` (one usage account), `--report all\|key\|activity\|credits`, `--days 1..30` (activity only), `--cached\|--refresh`, `--json` |
| `rl usage account list` | Usage accounts: added keys and Codex profiles, plus detected ones (the Claude Code and Antigravity captures, a signed-in default Codex home, provider keys in the environment). | `--all` (include hidden), `--json` |
| `rl usage account add` | Add a Codex profile or a key account. Keys are read as one JSON object on stdin, or prompted for on a terminal, and kept in the Keychain. On a terminal without `--json`, Codex profiles run `codex login` and print the account's allowance; otherwise they print `rl usage account sign-in <id>`. | `--provider codex\|droid\|opencode-go\|vercel-token-pass\|openrouter`, `--label`, `--device-auth\|--no-device-auth` (Codex only), `--json` |
| `rl usage account update <id>` | Replace an added key account's secrets (stdin, as for `add`). | `--json` |
| `rl usage account remove <id>` | Delete an added account with its keys and profile folder; hide a detected one. | `--json` |
| `rl usage account unhide <id>` | Show a hidden detected account again. | `--json` |
| `rl usage account sign-in <id>` | Run `codex login` for a Codex profile account with its `CODEX_HOME`, then print its allowance. Defaults to `--device-auth` over SSH. | `--device-auth\|--no-device-auth` |
| `rl usage session <id>` | One session's spend: turns (main and subagent), split, cache rate, top main-thread turns. | `--json` |
| `rl usage windows` | Local 5h/weekly snapshots. Codex from disk; Claude needs `rl install statusline`. | `--json` |
| `rl usage export` | Write usage records out, to `--merge` elsewhere. | `--out` |
| `rl analyze [<selector>]` | Index Claude and Codex transcripts and report failure signals, health, cache rebuilds and token rollups. Refreshes a SQLite index first; the first run reads every transcript. Default window is the last 7 days of data. On a terminal labels default to `--label recent` with a cost estimate and a confirmation; an agent session, a pipe, a redirected stderr or `--json` labels nothing unless `--label` is passed. `--until` alone reads all history up to that day. `--source` takes `claude` or `claude-code`. | `--project`, `--source`, `--days`/`--since`/`--until`, `--all`, `--archived`, `--by project\|folder\|skill\|plugin\|mcp_server\|tool\|model\|agent`, `--worst`, `--issues`, `--label recent\|all\|none`, `--yes`, `--no-refresh`, `--rebuild`, `--index`, `--registry`, `--json` |
| `rl analyze session <id>` | One session: outcome, health, signals, episodes with evidence, messages, compactions, context growth, skills, tools, subagents. | `--label`, `--yes`, `--no-refresh`, `--rebuild`, `--index`, `--registry`, `--json` |
| `rl analyze issues` | Error signatures that recur across sessions. Merges near-duplicates when the `embed` extra and its model are present. | scope flags as above, `--min-sessions` (2), `--limit` (20), `--download-embed-model`, `--no-refresh`, `--rebuild`, `--index`, `--registry`, `--json` |
| `rl analyze reports` | List saved reports, newest first. `--json` prints `{"schema", "reports": [...]}`. | `--kind findings\|recommendations`, `--limit`, `--json` |
| `rl analyze reports save <kind> <file\|->` | Store a report under the state dir. Exits 2 on an unreadable file, an empty body or an unknown `--based-on` id. `--json` prints `{"schema", "report_id", "path"}`. | `--title`, `--window`, `--based-on` (repeatable), `--json` |
| `rl harvests` | The pending harvest queue. | `--json` |
| `rl harvests worktree <sub>` | Publish session harvests on a branch in a Git worktree, without questions. See [below](#publishing-without-anyone-watching). | see below |
| `rl doctor` | Per-agent report: skills, hooks, statusline, retention, and a `search` section with the bundled slimetrail's version and its index size. `--verify-conversion [AGENT]` runs the offline self-verification harness for installed conversion targets (or one named agent) and records a pass. | `--settings`, `--verify-conversion [AGENT]`, `--verified` |

Session views exclude Codex exec runs and Droid runs explicitly tagged `exec` in their
settings sidecars. Codex sessions recorded as `vscode` (a TUI attached to Codex's background
daemon) are interactive and included, as `codex resume` lists them. Refresh removes previously cached Droid exec entries from the list;
the transcripts stay on disk and remain included in usage accounting.

`--status` accepts `active`, `unfinished`, `blocked`, `finished`, `abandoned`, `harvested`,
`unclassified`, or `all`; it is repeatable (OR). `-a`/`--all` is a legacy alias for
`--status all`.

In the default project rollup, `total` matches the `rl triage` count for each project. An
explicit status view counts every matching session instead.

`rl analyze` exits 0 on success. It exits 1 when more than 20% of changed transcripts failed to
parse, the index is unreadable, the index dir cannot be written and holds no current index, a
session is missing or ambiguous, `--download-embed-model` could not load the model, or an explicit
`--label recent|all` did not complete: no model, a labels store it cannot write or that a newer rl
wrote, every call failed, or the breaker tripped. A missing or ambiguous session is reported on
stderr; a missing one points to `rl usage session <id>`, since Devin, Droid, OpenCode and Pi
sessions have no analysis data.
It exits 2 on a usage error before any refresh: `--rebuild` with `--no-refresh`, `--days` with
`--all`, `--since` or `--until`, `--since` later than `--until`, or a bare-word selector that
matches no registered project (a word close to a subcommand, such as `issue`, gets a "did you
mean"). It exits 3 when `--no-refresh` finds no complete index, or one a different rl version
built. With `--json`, an index that cannot be used prints an error document whose `index.reason`
is `missing`, `mismatch`, `unreadable` or `unwritable`.
`--index DIR` points the index, its lock and the labels at another directory; saved reports and
the Codex start cache stay under the state dir. For a trial run on real data, pair `--index` with a
temporary `XDG_DATA_HOME`.
Each pair of agent homes (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) has its own index in that directory, and
an answer covers only the homes of the run: the `folders:` line, or `index.folders` in the JSON, names
their transcript folders. Under a home that has no index yet, `--no-refresh` exits 3; run it once without the flag.
A symlink to a home counts as another home.
Each index also holds all archived sessions. When you stop using a home, delete its
`index-v*-<hash>.*` files while no rl is running; nothing removes them before the next index
version.

## `rl usage capture antigravity`

```sh
rl usage capture antigravity [--state-dir DIR]    # the status-line payload on stdin
```

For an Antigravity status line: it saves each quota bucket's remaining share and reset time to
`antigravity-limits.json`, which `rl usage limits` reads. Nothing else in the payload is stored
([rules](../tech/json-contract.md#antigravity-status-line-capture)). `--state-dir` names the
folder; set it when the status line runs with another `HOME` or `XDG_DATA_HOME` than your shell.

It prints nothing, never waits for another capture's lock and gives up after about a second. It
exits 0 whether or not it saved anything, so it can't break a status line; 2 means bad arguments,
which is also what an `rl` without this command returns. A capture can therefore be skipped
silently: `rl doctor` shows the capture file's age.

Antigravity stops a status line by killing only the process it started, so a capture left in the
background finishes on its own. Don't wait for it, and send its output elsewhere so it does not
hold the status line open:

```sh
printf '%s' "$payload" | rl usage capture antigravity >/dev/null 2>&1 &
```

## `rl usage capture codex`

```sh
rl usage capture codex [--state-dir DIR]    # a Codex SessionEnd payload on stdin
```

Saves the newest rate-limit snapshot from the rollout named by `transcript_path` into
`codex-limits.json`, which `rl usage limits` reads without enabling `usage.codex_auth`. Nothing else
is stored ([rules](../tech/json-contract.md#codex-session-end-capture)). `rl session sweep
--from-hook` (and the legacy `session_end.sh`) already runs this for every ended Codex session,
so most users need no separate hook.

Only rollouts under the default Codex home (`~/.codex`) are captured; sessions from another
`CODEX_HOME` are ignored because rollouts name no account. Excluded sessions are never opened.
The command prints nothing, gives up after about half a second and exits 0 whether or not it saved
anything; 2 means bad arguments.

## Starting a fresh session

```sh
rl start claude                   # open Claude Code here
rl start codex --worktree         # start fresh in a native Codex worktree
rl start pi --worktree --dry-run  # preview a persistent Git checkout
rl start pix                      # start through a configured launcher
```

Choose the agent explicitly; the command has no picker, opening-prompt argument, or
pass-through flags. To start with extra agent flags, save them as a
[launcher](#rl-config-launcher) and name it instead of the agent; its arguments go after the
ones rl passes, with or without `--worktree`. It launches the agent without conversation history, without scanning
sessions or writing the registry. A plain start works outside Git. The selected agent must
be installed on `PATH`.

`--worktree` requires a Git checkout with at least one commit. Claude Code, Codex, and Droid
use their native `--worktree` flag; OpenCode v2 creates a native worktree through its API and
opens a fresh session there. Naming, base revision, setup, and cleanup follow each agent's
settings. Pi gets a persistent checkout at committed `HEAD`, on a generated `rl-…` branch
under a sibling `<main-checkout-name>.worktrees/` directory. Pi's checkout starts at its root,
copies no uncommitted or ignored files, runs no setup script, and needs manual cleanup.

`--dry-run` prints the intended launch and worktree owner without creating a checkout,
calling the OpenCode API, or launching a session. It also notes a missing agent binary.
A real worktree launch rejects unsupported native versions before creating anything;
if preparation or launch fails after creating a checkout, that checkout is retained.

New sessions become visible through later scans where the source supports discovery.
OpenCode v2 discovery remains unsupported, and starting one does not register it immediately.
To continue an existing conversation in a new checkout, use `rl resume --worktree`.

## Setup

`rl install <noun>`, `rl update <noun>`, `rl uninstall <noun>`. Bare `rl install` does `all`.
Each noun takes `--yes`.

| Noun | Wires up | install | update | uninstall |
|---|---|---|---|---|
| `skills` | the bundled `ringleader-*` skills, symlinked into each agent's skills dir | ✓ | ✓ | ✓ |
| `statusline` | the status line capture of Claude Code's and Antigravity's usage limits | ✓ | — | ✓ |
| `hooks` | the session-end hook that archives finished sessions | ✓ | ✓ | ✓ |
| `all` | every noun above | ✓ | ✓ | ✓ |

`rl install statusline` and `rl uninstall statusline` also take `--agent claude|antigravity`
(default: every agent found) and `--settings PATH`, which means Claude's file unless `--agent`
says otherwise ([agent setup](agent-setup.md#the-status-line-capture)). The `hooks` verbs also take `--dry-run`,
which prints the diff and writes nothing; `--dry-run` with any other noun (or none) is refused.
The hooks and statusline verbs never edit a file loadout generates: they print the entry to add
to (or remove from) loadout's source instead.

## `rl session`

Mostly called by the skills, not by hand.

OpenCode supports the read-only session verbs (`refresh`, classification, harvest and data
export) plus registry-only parking decisions. File lifecycle verbs (`finish`, `complete`,
`sweep`, `archive`, `unarchive`, `delete`, and prune deletion) decline OpenCode sessions.

**Find**

| Command | Does |
|---|---|
| `rl session search <query>` | Find sessions by name. Case-insensitive substring, or an **anchored** glob when the query holds `*`/`?` — quote it, or the shell eats it. Hits are ranked: names first, then a session-id prefix, then the cached blurbs. Archived and name-filtered sessions are included and labelled. `--live`, `--archived`, `--limit` (default 50), `--json`, `--color auto\|always\|never` |
| `rl session search --content <query>` | Search what was said in each session instead: the bundled slimetrail reads every agent's transcripts and the live and archived stores. One row per session, newest first, with up to three snippets. A subagent's hit folds into the session that spawned it (`also matched in N subagents`); a session the registry does not hold shows `[not in registry]`. See [Transcript search](#transcript-search). | `--regex`, `--source AGENT` (repeatable), `--days N`, `--cwd`, `--no-scan`, `--live`, `--archived`, `--limit`, `--json` |

#### Transcript search

When the [exclusion list](unattended-cleanup.md#sessions-that-must-never-be-opened) has entries,
transcript search passes the expanded list to slimetrail (requiring slimetrail 0.5.0 or newer; an
older copy on `PATH` is refused). Listed sessions — along with forks and archived copies ringleader
knows — are never opened, indexed or returned; the output notes that listed sessions were left out
without naming any entry, and leaving them out does not mark the search incomplete. After the list
grows, slimetrail clears newly excluded sessions from its index before answering; if another
slimetrail process holds the index past its 5 s wait, the command exits 2 and tells you to try
again.

- **The query** is a case-insensitive literal, or a Rust regex with `--regex`. A query starting
  with `-` goes after `--`.
- **Which agents:** every agent whose session store exists, or only those named by `--source`
  (repeatable). A store ringleader cannot read is still searched, so the result says it was
  partial rather than leaving it out silently. `--days N` keeps sessions changed in the last
  N days, `--cwd` those started in the current directory or below, and `--live`/`--archived`
  limit the buckets as for a name search.
- **`--limit`** is the number of newest transcript hits slimetrail returns (default 50).
  Subagent hits fold, so fewer rows can show. When slimetrail stopped at the limit the output
  ends with `(newest matches only — raise --limit to see more)`.
- **New sessions:** when a hit is a session newer than the registry's last scan, the command
  scans once and labels it from the registry. The scan moves the last-scan time, so a hit that
  stays unregistered (a `codex exec` run, say) never triggers another one. `--no-scan` skips it.
- **The index:** slimetrail keeps a search index under `$XDG_DATA_HOME/slimetrail`. The first
  search reads the transcripts directly, says so, and leaves slimetrail building the index in
  the background. On a long history that build takes a while and several GB, and it holds
  transcript text, including sessions `rl retention` or `rl prune` later delete. `rl doctor`
  shows its size. By default slimetrail indexes compactly: reasoning, and tool output before
  its last 2 KB, are not searched, and the output says so.
- **Timeouts:** a search gets 300 s. One that runs out starts `slimetrail index` in the
  background, so the next search can use the index, and exits 2.
- **Exit codes:** 0 complete; 1 partial, with the hits printed and each problem on stderr
  (`code: [agent] message`); 2 when slimetrail is missing, fails its checksum, times out or
  cannot answer.
- **`--json`** prints `{incomplete, limited, diagnostics: [{agent, code}], count, matches}`.
  Each match carries the name-search session fields plus `source`, `registered`, `archived`,
  `filtered`, `match_count`, `subagent_hits`, `snippets`, `snippet_locations` (the transcript
  entry each snippet came from, `null` for a subagent's) and `first_match_ts`. Diagnostic
  messages are left out because they name private paths.

**Scan and classify**

| Command | Does |
|---|---|
| `rl session refresh` | Reconcile the registry against disk; emit sessions to classify. `--tail`, `--project` |
| `rl session set` | Classify one session by hand. `--session`, `--status`, `--what`, `--name`, `--confidence` |
| `rl session enrich` | Classify pending sessions via the configured model. No-op with no model. `--project`, `--limit` |
| `rl session name` | Apply/refresh session names. `--project`, `--limit`, `--active-window`, `--dry-run` |

**Finish and file away**

| Command | Does |
|---|---|
| `rl session harvest [<id>\|--current]` | Distill a session into markdown and mark it harvested. `--from-file <path\|->` stores agent-authored markdown as-is; `--dry-run` prints instead of writing. `--archive` (guarded only) also archives once saved. Guard flags. |
| `rl session finish [<id>\|--current]` | Mark `finishOnExit` — leaves triage now, archives when `sweep` finds the transcript quiet. Refuses an unharvested session unless `--force`. **Archives nothing itself.** |
| `rl session sweep` | Archive every `finishOnExit` thread whose transcript stopped changing. `--session <id>`, `--from-hook`, `--current`, `--grace` |
| `rl session complete <id>` | Harvest, then archive. No archive if the harvest was a no-op. |
| `rl session archive <id> [<id> ...]` | Move transcripts to `archive/`, out of the resume picker. Selected Codex forks move before their originals. `--archive-root`. For one ID, `--summary-file` and guard flags are available. |
| `rl session unarchive <id>` | Undo an archive; the session is resumable again. |
| `rl session delete <id>` | Delete one session's files, leaving a `deleted` record. Guard flags. |

**Guard flags.** `archive`, `delete`, `harvest`, `snooze`, `keep`, `unkeep`, `wake` and `mark reviewed` take a guard
that makes the call a guarded decision for programs such as the circus desktop app:
`--if-mtime <mtime>` (the mtime the caller saw, compared as an exact string; required for the
guard; `archive`, `delete` and `harvest` revalidate it and check presence, while `snooze`, `keep`,
`unkeep`, `wake` and `mark reviewed` take it as the stamp only, and `mark reviewed` records it),
`--if-fingerprint <fp>` (needed by `archive`, `delete` and `harvest`, which refuse without it;
ignored by the others) and `--json` (print the outcome as one JSON document: exit 0 whatever its
status, exit 1 with an `error` document when the call itself fails, exit 2 on a usage error). Any of the three
selects the guarded path; `--json` or `--if-fingerprint` alone needs `--if-mtime`. The guarded
`harvest` needs `--archive` and saves then archives; `snooze` needs `--until`; a guarded `unkeep` of a
session that is not kept, or `wake` of one that is not snoozed, succeeds and changes nothing. Without the guard
the verbs are unchanged. A guarded call without `--json` prints the message, and on refusal or
failure prints `rl-<verb>: <message>` to stderr and exits 1. See
[tech/json-contract.md](../tech/json-contract.md).

**Park and pin**

| Command | Does |
|---|---|
| `rl session snooze <id>` | Hide from the default view but keep it live. `--until <iso>` (stored in UTC when it has an offset), `--for <days>` (not with the guard). Guard flags. |
| `rl session wake <id>` | Un-snooze; back to the triage inbox unless kept or harvested. Exits 1 if it is not snoozed. Guard flags. |
| `rl session keep <id>` | Keep long-term: stays live, leaves triage for good. `--yes`. Guard flags. |
| `rl session unkeep <id>` | Undo a keep; back to the triage inbox. Guard flags. |

**Bookkeeping**

| Command | Does |
|---|---|
| `rl session mark harvested <id>` | Record a session as harvested. `--paths a,b` records the docs. |
| `rl session mark reviewed <id>` | Skip an open session until it changes. Guard flags. |
| `rl session mark cleaned <selector>` | Record a project as just-triaged. `--at <iso>` |
| `rl session relocate <id> <path>` | Re-point one session at a directory it moved to: its record and the agent's session storage, so it stays resumable. `--registry-only` |
| `rl session locate --source {claude-code,codex,pi} <id>` | Report where a session's transcript files live now (live home, archive, deleted, excluded, or unknown) without opening any transcript or agent database and without writing or scanning. `--json`, `--registry PATH`. `live` means the file is in the agent's home (not that the session is running; for `codex`, includes both `sessions` and `archived_sessions`, while `archive` is Ringleader's archive); a stale live registry record with no file on disk reports `unknown`; files in both places report `live` with all files listed and `archivedAt` from the archive record if present. For `codex`, `<id>` may be a thread ID or rollout ID, all matching parts are listed oldest first with `threadId` and `rolloutId`, and exclusions are checked against the thread ID as well. |
| `rl session whoami` | Print the source and session id `rl` resolves for the session it's running inside. Backs `--current`. |

## `rl mem`

Review Claude Code and Codex native auto-memory. Each entry is a complete Claude
topic or Codex stage-1 record. The catalog distinguishes a complete empty store
from an absent or partially read store. It also reports why the other CLI harnesses
have no supported native entries. Incomplete scans can retain previously seen rows.

| Command | Does |
|---|---|
| `rl mem refresh` | Scan native stores and refresh the catalog. |
| `rl mem overview [SELECTOR]` | Show source availability and active entries, including saved decisions. |
| `rl mem triage` | List entries waiting for an explicit harvest or discard decision. |
| `rl mem detail ID` | Read the current entry and its review fingerprint and incarnation. `--no-scan` reads metadata only. |
| `rl mem search QUERY` | Search cached IDs, names, descriptions and paths. |
| `rl mem harvest ID` | Save a harvest to the shared queue. `--from-file PATH` supplies exact approved Markdown. `--dry-run` prints a draft. |
| `rl mem complete ID` | Remove the source after checking its saved harvest, publication or recorded direct integration. `--from-file PATH` saves approved Markdown and requests removal together. |
| `rl mem mark harvested ID --from-file PATH --paths DEST ...` | Record the user's direct integration and its existing destination files. |
| `rl mem delete ID` | Discard one reviewed entry with configurable recovery. |
| `rl mem recovery` | List interrupted saves, native removals, recovery deadlines and consolidation status. |
| `rl mem restore OP_ID` | Restore the selected native entry while its backup is available. |
| `rl mem recover [OP_ID]` | Retry recorded operations and check pending native consolidation. |
| `rl mem recovery prune [--delete]` | Preview or purge expired recovery payloads. |
| `rl mem mark reviewed PATH` | Record a legacy acknowledgement for a Claude memory file. |
| `rl mem mark cleaned SELECTOR` | Record a legacy project acknowledgement. |

Use `--project` and `--source` to filter the catalog. `--no-scan` reads cached metadata
without accessing native settings or stores. `--dry-run` on refresh, overview and triage
projects a scan in memory. `--json` emits one versioned document. Memory selectors accept a
unique ID prefix or the original Claude file path.

In a terminal, confirm the displayed source revision before removal or recording direct
integration. Scripted and JSON `complete`, `delete` and `mark harvested` require both
`--if-fingerprint DIGEST` and `--if-incarnation CYCLE` from `mem detail`. Pass
`--if-harvest-token TOKEN` from the reviewed queue item for separate queued removal or
replacement. Use a literal `-` for approved Markdown on stdin. After a restore, refresh
the catalog to obtain the new review incarnation.

Decision previews show the proposed disposition and any direct-integration destinations.
A completion preview without a new draft checks the saved knowledge, and a direct-integration
preview checks the destination files. Interactive completion binds the specific saved
draft, direct integration or publication it displays, together with the recovery policy.
If the approval changes before confirmation, review it again.
When a newer decision supersedes an older one, recovery lists the older operation as history.

The legacy `rl mem prune` command exits with migration guidance. Review live entries with
`rl mem triage` and discard individual entries with `rl mem delete`. Preview expired recovery
payloads with `rl mem recovery prune`. The reviewed and cleaned acknowledgements remain
available alongside per-entry decisions.


### Review, save and remove one entry

In `rl inbox`, press **8**, select an entry and press **Enter** to read it in full.
Use **e** to start from its native text, **h** to draft or reopen a saved harvest,
or **d** to confirm discard. **Ctrl+S** in the draft editor opens the removal
confirmation. If **h** offers an agent handoff, first make
[`ringleader-memory-triage`](agent-setup.md#skills) available in that agent.
Use **s** in Memories for the source diagnostics and **r** for recovery. The
read-only inbox can refresh and read full entries without persisting the catalog.

For review with CLI tools, keep the ID, fingerprint and incarnation from the same
detail response. Substitute those values for the shell variables below. Read the
whole entry, then choose harvest, discard, or defer. A deferred entry stays in triage.

```sh
rl mem triage --json
rl mem detail "$memory_id" --json
rl mem harvest "$memory_id" --from-file "$approved_markdown" \
  --if-fingerprint "$fingerprint" --if-incarnation "$incarnation" --json
rl harvests snapshot --json
```

Saving puts the exact edited Markdown in the shared Harvests queue. In the snapshot,
find the memory row with the matching ID, source, fingerprint, incarnation and source
scope/project. Check that `approvedBodyDigest` matches the SHA-256 of the approved file's
exact bytes. Set `queue_token` to the token from that row. Use the same registry for the
snapshot and memory commands. Run the guarded command after approving removal with that
exact draft saved.

```sh
rl mem complete "$memory_id" \
  --if-fingerprint "$fingerprint" --if-incarnation "$incarnation" \
  --if-harvest-token "$queue_token" --json
```

If the token changes, check the new row against the original approval before using its
token. A different draft needs fresh approval. For replacement, use the token paired
with the saved draft you reviewed before editing. If a save was interrupted, recover
its operation before reviewing the current draft. If you choose discard, use
`rl mem delete` with the same ID and review guards. `rl mem harvest ID --dry-run`
drafts with a tool-free harvest model. With Codex CLI, an unavailable model or an
adapter without verified tool-free completion, use `--from-file` or open Memories
to edit the native text or choose the exact-entry handoff.

The queue accepts up to 128 KiB per memory draft and can hold it without a
publishing destination. Use the same registry throughout review and publishing.
`rl harvests --registry PATH --json` reads its full queued Markdown. Choose an
existing checkout and assign its current token with
`rl harvests assign TOKEN --project /absolute/checkout`, or assign it in Harvests
with **a**. The chosen checkout is separate from the memory's original scope and
project. Publish via `ringleader-publish` when ready. After publication, complete with the
same review guards and no queue token only after checking the same registry's durable
`memoryPublications[harvestId]` record against the approved draft's saved harvest ID, full
memory origin and `approvedBodyDigest`. Pause if the evidence is missing or differs.

For direct integration into living documentation, leave the edits uncommitted and
run `rl mem mark harvested` with the exact approved text, the existing destination
files and both review guards. Then run `rl mem complete`. Completion rechecks the
destination evidence before removal.

### Publishing without anyone watching

`rl harvests worktree` turns a repository's pending session harvests into one commit on a new
branch in a linked worktree. The `ringleader-publish` skill drives it; an agent writes the docs
between `begin` and `commit`. Your main checkout is not touched, and nothing is pushed.

```sh
git fetch
rl harvests worktree settle
rl harvests worktree begin --create ../docs-run --repo . --base origin/main \
  --branch docs/session-notes --subject "docs: add session notes" --bundle "$private/bundle.md"
# edit the docs in ../docs-run and list the changed paths in the report
rl harvests worktree commit "$receipt" --report "$private/report.txt"
```

| Command | Does |
|---|---|
| `begin` | Claims the harvests that belong to the repository, oldest first, up to 100 items or 128 KiB, and writes them to `--bundle`. Opens the branch in a new worktree (`--create PATH --repo PATH --base REF`) or in a clean one you name (`--worktree PATH`). |
| `commit RECEIPT --report FILE` | Checks that exactly the reported files changed and that they are documentation, checks the added text, and commits with the repository's hooks on. |
| `settle [RECEIPT]` | Resumes interrupted publications and consumes the harvests of those that have landed. |
| `release RECEIPT` | Gives the harvests of a rejected or abandoned branch back to the queue. Leaves the branch and worktree alone. Refuses when the text has landed. Refuses too when Git cannot tell, for example because the target changed one of the files since; state `--not-landed` if you know that the text is not there. |

- **Branch and subject** are yours: `--branch NAME` (default `harvest-docs-<id>`) and
  `--subject TEXT` (default `chore: update docs`). With `--worktree`, `--branch` can also name the
  fresh branch that is checked out there.
- **Published means landed.** A harvest stays in the queue, and out of other publications, until
  its commit reaches `--target`. The default target is `--base` when that is a branch, else
  origin's default branch. Use `origin/main` as the base when your local `main` can be old.
- **Fetch before `settle` and before `release`.** They compare against local refs, and with an old
  one a merged branch looks open. `settle` names the ref and commit in `target` and
  `targetCommit`. It recognises a merge, and a rebase or squash with the same patch or the same
  files. It misses a squash or rebase when review changed the text or when the target changed a
  nearby line. Then name the merged commit: `settle RECEIPT --merged-as COMMIT`, with the full ID. `rl` cannot see
  whether that commit carries the knowledge, so you vouch for it. After the target branch was
  renamed, name the new one: `settle RECEIPT --target BRANCH`.
- **Documentation only:** Markdown, reStructuredText and AsciiDoc files under `docs`, `doc` or
  `documentation`, and `README`, `CHANGELOG`, `CONTRIBUTING`, `SECURITY` and `SUPPORT` files in the
  root. Not `AGENTS.md` and its kind, dot files, symlinks, files that are not UTF-8, or files
  behind a Git filter such as LFS. A commit adds at most 256 KiB.
- **Extra checks.** `--check COMMAND` (repeatable) gets each text on stdin and accepts it with
  exit 0; use absolute paths in its arguments. It inherits your whole environment, tokens
  included. It runs at `begin` on the subject, the branch name and every harvest, and at `commit`
  on the added text, next to the built-in secret patterns. A command that is missing, crashes or
  takes more than two minutes blocks too. Only added lines are checked, so a secret split over a
  new and an existing line can be missed.
- **Moving a repository.** `rl workspace move` (and `rl workspace retarget`) updates matching
  worktree publish receipts along with the directory. After a plain `mv`, pass the new path with
  `settle RECEIPT --repo PATH` (combine with `--merged-as` or `--target` if needed); `rl` accepts
  it only after the recorded repository is no longer at its old path and only when `PATH` contains
  the publication's commit or landing evidence.
- **Do not build an unreviewed branch with secrets in the environment.** Some documentation
  builders run code from Markdown.
- **Archive the sessions yourself.** `settle` reports a publication as `blocked` while a session
  behind it is still live, and does not archive it.

The output is always [JSON](../tech/json-contract.md#harvest-worktree-json-version-1). A refusal
is a document with a `code` and exit 0.

### Pending operations and recovery

If an agent is still using the store, or quietness cannot be verified, a durable
approval can return `removal-pending`. For hook coverage problems, compare the expected
and reported paths in the outcome message. `rl data presence status` reports general
hook installation. The current triaging agent can keep its own store busy. When quiet,
retry the removal with `rl mem recover OP_ID`.
If a restore reports busy, retry that action with `rl mem restore OP_ID`. The recovery
listing and deferred restore message print a runnable command with the operation ID and
the selected `--registry` path.

Codex can finish deleting the selected row and its input artifacts while waiting
for Codex itself to consolidate mixed summaries. Recovery shows that cleanup as
pending, completed, failed or unknown. No new agent run is started for cleanup.
Later native activity can generate new memory.

Recovery payloads expire 30 days after source removal by default. Set
`memory.recovery_retention_days` to `0` for immediate expiry on completion.
An already approved removal keeps its journaled policy on retry, even if the
setting changed. It also keeps the approved Markdown. The inbox and interactive
CLI display the effective policy before removal. For a saved queue entry, interactive
completion binds the approval to the exact Markdown and token shown. Preview expired payloads with
`rl mem recovery prune` and apply with `--delete`. Queue and publication evidence
survive recovery expiry. A successful restore does not change published docs.

## `rl retention`

Applies the archive clocks: deletes archived sessions past `archive.delete_after` and replaces
those past `archive.compact_after` with an LLM-written digest. **Previews unless `--apply`.**
`--apply` sends session text to OpenRouter and the provider serving the model, and removes the
original transcripts 7 days after compaction; do not add it to see what a command does.

| Flag | Does |
|---|---|
| `--apply` | act on the plan; asks to confirm on a terminal |
| `--yes` | do not ask (required with `--apply` when stdin is not a terminal) |
| `--project X` | limit to a repo or directory selector; repeatable. Handoff exports are skipped when set |
| `--limit N` | compact at most N sessions, oldest first; `--limit 0` compacts none |
| `--max-cost USD` | stop compacting before spending over this (a finite amount, 0 or more); exits 2 when the model's price is unknown |
| `--no-delete` | compact only; deletes nothing (no archive purge, originals past grace stay) |
| `--registry PATH` | registry file |

The preview lists each deletion, each removal of originals past grace, and each compaction with
its size, then a token and cost estimate for the configured model and effort. `--apply` runs
deletion, removal of originals past grace, then compaction. It needs a connection from
`rl config connect` only when something is to be compacted; otherwise it prints how to connect or
to delete only (`--limit 0`, or `rl config set archive.compact_after 0`) and exits 2. Sessions it
cannot compact (an unsupported agent, a missing archive file, a render that is empty, mostly
unreadable or too large) are skipped with the reason. A render refusal is recorded on the row, so
later runs list it as skipped without rendering it again or counting it against `--limit`, until a
renderer change makes it eligible again. It exits 1 if another retention or roundup run holds the lock. Repeated failures of the same kind stop the run (exit 1);
Ctrl-C finishes the current session and exits 130. Rerunning continues where it stopped.

`rl roundup` and `rl prune` purge past `archive.delete_after` and never compact.
`rl resume <id>` on a compacted session starts a fresh session from its digest;
`rl session unarchive <id>` restores it only within the 7-day grace.

The default compaction model is `anthropic/claude-haiku-5.5` at `low` effort, picked by the
[compaction benchmark](../tests/compaction/README.md): it kept the most facts at about 10% of the
readable transcript for roughly a cent per session.

## `rl cleanup`

Works only on the sessions named in `--sessions FILE` (`-` for stdin). See
[Unattended clean-up](unattended-cleanup.md) for the list format and the rules.

| Command | Does |
|---|---|
| `rl cleanup list` | The listed sessions to judge now, oldest first, and why the others are skipped. `--limit` (default 20), `--json` |
| `rl cleanup read <id>` | One session's conversation and fingerprint, leaving out injected instructions; also reads listed sessions archived by ringleader without writing anything. `--max-chars` (default 40000), `--again` to re-read `nothing`, `worthless` or `unfinished`, `--json` |
| `rl cleanup record <id>` | Save the outcome for exactly the content that was read. `--outcome harvested\|nothing\|worthless\|unfinished`, `--if-fingerprint`, `--from-file` for the notes of `harvested`, `--repo` for its Git checkout, `--json` |
| `rl cleanup apply` | Archive what has an outcome and report on every listed session. Deletes only with `cleanup.delete on`. `--limit`, `--dry-run`, `--json` |

## `rl data`

| Command | Does |
|---|---|
| `rl data export <id>…` | Render a session to markdown. `--out`. With `--json`, print the end of up to 16 transcripts as one JSON document; `--max-chars` sets the cap per transcript. |
| `rl data tokens` | Run the local usage summary with `--source claude` preselected. Accepts the local summary flags, including additional `--source` values. |
| `rl data migrate [<old_dir>]` | One-time move of legacy repo-root state into `~/.local/share/ringleader/`. Safe to re-run. |
| `rl data exclusions` | Show the [exclusion list](unattended-cleanup.md#sessions-that-must-never-be-opened) in use and the text still stored about its sessions in the registry, analysis index, and (with slimetrail 0.7.0+) search index, without opening them or writing anything. `--forget` removes that text from the registry, analysis index, and (when present) slimetrail's search index. `--index DIR` (repeatable) also covers an analysis index kept with `rl analyze --index DIR`; without it only the one in the state dir is looked at. `--check <agent>:<full id>` (optional `--path <transcript>`, `--registry`) asks whether one session is excluded (exits 0 for both answers; callers must refuse if it fails). `--json` |
| `rl data presence install` | Register Ringleader with Hooklinesinker and install status hooks. Shows the binary it will use, why, and each agent's action, then confirms; `--dry-run` stops after that, and with `--json` prints the plan as one document. `--agent` is repeatable and defaults to detected agents. Hooks another Hooklinesinker installed, and config files loadout generates, are left alone. `--yes`, `--dry-run`, `--json` |
| `rl data presence status` | Report the binary in use and why, the bundled binary, consumer registration, hooks, running-session count, and problems. `--json` |
| `rl data presence uninstall` | Remove Ringleader's consumer registration. Hooks and the shared binary remain while other consumers are registered; when Ringleader is the last, it says so and names hook files loadout generates. Confirms first. `--yes`, `--json` |

Presence installation (except `--dry-run`) and uninstallation require `--yes` when combined with
`--json`. Every presence command uses the Hooklinesinker at the absolute path in
`RINGLEADER_HOOKLINESINKER`, else one on `PATH`, else the shared installation under
`$XDG_DATA_HOME/hooklinesinker`.
`just install` and `just install-editable` also run presence
installation after installing Ringleader. A direct `uv tool install .` leaves activation
to the explicit presence command or onboarding skill.

## `rl workspace`

| Command | Does |
|---|---|
| `rl workspace move <old> <new>` | Move the directory, its session storage, the registry, and matching worktree publish receipts. Confirms first; **refuses rather than merges** into a destination that already holds session storage. `--dry-run`, `--yes`, `--allow-empty`, `--no-scan`. Scans first so a session forked since the last scan is not left behind. Build artifacts inside the tree are reported, never rewritten. |
| `rl workspace retarget <old> <new>` | Retarget session storage, the registry, and matching worktree publish receipts for a directory you already moved by hand. Makes `move` re-runnable after a partial failure. `--dry-run`, `--yes`, `--no-scan` |

If `rl workspace move` is interrupted, finish moving the directory if needed and run `rl workspace retarget <old> <new>`. It skips sessions already at `<new>` and completes the rest, while still refusing to merge two different storages.

## `rl shell`

| Command | Does |
|---|---|
| `rl shell init zsh\|bash` | Print the `rl` shell function that lets `rl resume`'s "cd there, then open it" leave your shell in the session's directory once the agent exits. Add `eval "$(rl shell init zsh)"` to `~/.zshrc`, or save the output to a file and source it to skip starting Python in every new shell. It wraps bare `rl`, `rl inbox` and `rl resume` only. |

## `rl handoff`

| Command | Does |
|---|---|
| `rl handoff triage --project <key> --agent <agent>` | Launch an agent in the project's directory to triage it with the `ringleader-triage` skill, the same handoff as `t` in `rl inbox`. `<key>` is a project key from `rl inbox --json`, or a project label that only one waiting project has; it must have sessions waiting for triage. Replaces the `rl` process, like `rl resume`. `--dry-run` prints the directory and argv; `--json` (with `--dry-run`) prints them as one JSON document. `--registry` |

## `rl config`

`rl config show` prints the current values and the resolved enrich, harvest and analyze models,
and a `launchers:` line naming the saved launchers and any invalid entry.
`rl config set <key> <value>` accepts:

| Key | Values |
|---|---|
| `ai` | `claude` \| `codex` \| `llm` \| `camlock` — engine for `enrich`/`harvest` and `rl analyze` labels |
| `model` | model name for the chosen engine |
| `ai.command_prefix` | command the `claude`/`codex` engines launch through, shell-split (`sops-exec`); `none` clears it |
| `enrich.model` | model for `enrich`; `default` clears it (claude engine then uses `haiku`) |
| `analyze.model` | model for `rl analyze` labels; `default` clears it (claude engine then uses `haiku`) |
| `llm.provider` | provider for the `llm` engine |
| `archive.compact_after` | duration, default `4mo`: `0` (never) or `<n>d\|w\|mo\|y`. Archived sessions older than this (from `archivedAt`) are replaced by a digest by `rl retention --apply`. Must be shorter than `archive.delete_after` unless either is `0`. |
| `archive.delete_after` | duration, default `12mo`; `0` keeps archives and handoff exports forever. Past it, `prune --delete`, `roundup` and `retention --apply` purge archived sessions, and an unscoped run also removes `handoffs/*.md` exports. The first deleting run after the default newly applies only prints a notice. `archive.retention_days` is gone: an existing value migrates to `archive.delete_after` in days, and `rl config set archive.retention_days` errors naming the two replacements. |
| `compact.model` | `small`, `standard` or `large` (camlock levels), or an OpenRouter model id; `default` restores the shipped value. |
| `compact.effort` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max`; `default` restores the shipped value. A model that rejects the effort stops `rl retention` with a message naming this key. |
| `memory.recovery_retention_days` | nonnegative integer, default `30`. `0` expires the payload immediately after completed removal. |
| `memory.codex_sqlite_home` | absolute path to the effective Codex SQLite home. `default` uses native configuration. |
| `memory.claude_trust_file` | absolute path to the native trust document for a custom Claude configuration. `default` uses the native default when applicable. |
| `session.exclude_file` | path of the [exclusion list](unattended-cleanup.md#sessions-that-must-never-be-opened); `none` excludes nothing. The file is checked before it is saved. |
| `cleanup.delete` | `on` \| `off` (default) \| `default`. Lets `rl cleanup apply` delete; when off it lists what it would delete. |
| `cleanup.quiet_for` | duration, default `1d`: how long a session must be unchanged before `rl cleanup` handles it |
| `cleanup.never_delete` | absolute folders separated by `:`, whose sessions `rl cleanup` may archive but not delete; `none` clears it |
| `inbox.keys` | `vim` (default) \| `circus` — the `rl inbox` triage keys; `circus` matches the circus app's Inbox |
| `debug` | `on` \| `off` (default) \| `default`. When on, every error rl catches and carries on from, and every crash, is appended with its full traceback to `<state dir>/errors.log`, which `rl config show` names. The file is owner-only, rotates to `errors.log.1` at 1 MB and keeps the command line of each entry. Secrets are masked best-effort, but entries can include session paths and transcript excerpts, so read a log before sharing it. |
| `usage.claude_auth` | `env` (default) for an environment OAuth token, or `agent` to reuse the selected Claude Code profile. `default` resets to `env`. |
| `usage.codex_auth` | `disabled` (default), or `agent` to reuse the Codex CLI login. `default` resets to `disabled`. |
| `usage.antigravity_auth` | `disabled` (default), or `agent` to reuse the Antigravity CLI (`agy`) login. `default` resets to `disabled`. |
| `usage.cache_seconds` | Integer from `0` to `3600` for online usage cache freshness. The default is `60`. `default` resets to `60`. |

See the [usage guide](usage-analytics.md#on-demand-subscription-quotas) for credential setup.

`roundup_stale_hours` (default 8) is read from the same file but **cannot be set with
`rl config set`** — edit `config.json` under the state dir to change it.

`rl config connect` chooses the OpenRouter connection used by compaction and the Camlock engine, from an interactive
terminal only: the `OPENROUTER_API_KEY` environment variable or an app key kept in the OS keychain
by camlock. Ringleader's config stores which of the two, never the key; `rl config show` prints the
connection and whether a key is available. The `claude`/`codex` engines reuse that CLI's own auth
and `rl usage` credentials are set as before
([ADR 0018](../decisions/0018-inference-credentials-through-camlock.md)).

Select `rl config set ai camlock` to use that connection for session and memory harvests,
session enrichment (including roundup), and requested analysis labels. These calls send the
rendered conversation, memory entry, transcript tail, or analysis excerpts to OpenRouter
after pattern-based redaction. OpenRouter bills the connected account. Harvest defaults to
`standard`, enrichment and analysis to `small`. Set `model` for all three or override
`enrich.model` and `analyze.model` individually. Use a Camlock level or a provider/model ID.

The default compaction model is `anthropic/claude-haiku-5.5` at `low` effort, picked by the
[compaction benchmark](../tests/compaction/README.md): it kept the most facts at about 10% of the
readable transcript for roughly a cent per session.

### `rl config filter`

Hide sessions whose name matches a glob — see
[Filtering noisy sessions](../features/views-and-triage.md#filtering-noisy-sessions).

```sh
rl config filter add '[cadet-city]*'   # everything named "[cadet-city] ..."
rl config filter list
rl config filter remove '[cadet-city]*'
```

Patterns are anchored to the whole name: `*` matches any run of characters, `?` matches one,
and every other character — brackets included — is literal, so the `[cadet-city]` prefix above
means what it looks like rather than a character class. Quote the pattern so the shell leaves
it alone.

### `rl config usage-home`

Register additional harness homes under a label so `rl usage local`, `rl usage subscription`,
`rl usage windows`, `rl usage session` and `rl usage export` include them alongside the default
home:

```sh
rl config usage-home add fleet claude ~/fleet/harness/claude
rl config usage-home add fleet codex ~/fleet/harness/codex
rl config usage-home add fleet pi ~/fleet/harness/pi/agent
rl config usage-home list
rl config usage-home remove fleet [source]
```

Labels are lowercase letters, digits, `-` or `_` (`default` is reserved). Pass `--home
<source>:<label>=<path>` for an ad-hoc home or `--home <label>` to filter a report to one home;
group across homes with `--by home`.

For local session-store commands (`rl usage local`, `session`, `export`, and text output of
`windows`), each source's store is counted or shown once (after resolving symlinks and trailing
slashes): when the default home (for example via `CLAUDE_CONFIG_DIR` or `CODEX_HOME`) and a
configured home of the same source point to the same store, the configured label is shown and
`default` is left out for that source while other sources keep their `default`. When two configured
labels point to the same store, the first label alphabetically wins. `--home default` and
`--home <label>` alone each report the full figure under that label; passing both together counts
the store once under the configured label. `rl usage windows --json`, `rl usage subscription`,
`rl usage account list`, and `rl usage limits` keep `default` and configured homes separate so
top-level JSON fields, account IDs, environment tokens, macOS Keychain credentials, and saved
snapshots are preserved.

### `rl config launcher`

Save an agent plus extra command-line arguments under a name, then use that name wherever an
agent is chosen: `rl start <name>`, `rl resume --to <name>`, and the "resume with which agent?"
menu of `rl resume` and `rl inbox`, where launchers follow the plain agents and show the command
they run.

```sh
rl config launcher add pix pi -- --provider openai --model gpt-6.2-sol:max
rl config launcher add cl-opus claude --model opus
rl config launcher list
rl config launcher remove pix
```

A leading `--` before the arguments is optional and not stored. Names are lowercase letters,
digits, `-` and `_`, and may not be an agent's name. Launchers live under `launchers` in
`config.json`; `list` marks an invalid entry and `remove` deletes it.

The arguments are appended after the ones rl builds (resume, native conversion, `rl start`), so
a flag that rl also sets — Claude's `--model default` on a converted session — is overridden
where the agent takes the last value. A launch that carries a prompt (a Markdown handoff, a
digest start) puts them right after the executable, before the prompt. `--dry-run` prints the
final argv. Launchers do not apply to fork, worktree, move-here or fork-here actions.

`add` refuses NUL bytes and the flags rl sets itself: those that pick the session or its store
(`--resume`, `--session`, `--fork`, `--continue`, `--session-id`, Claude's `--worktree`, Pi's
`--session-dir`, …) and Codex's model-provider choice (`--profile`, `--oss`, `--local-provider`,
and `-c` values that set `model_provider`, `model_providers.*` or `profile`). rl prints the argv,
so keep secrets in environment variables, not launcher arguments. An invalid entry in
`config.json` is skipped with a warning; an unreadable `config.json` makes `rl resume` and
`rl start` warn and carry on without launchers.

## Conventions

- A **`<selector>`** is a git-project label (`ringleader`) or a cwd path — never a session id.
- **`--project` is repeatable** wherever it appears, and aliases the positional selector on
  `overview`.
- **`overview` and `triage` scan the disk first** unless you pass `--no-scan`.
- **`session search` never scans a name search.** It reads the registry as it stands, so run
  `rl session refresh` first if a session created minutes ago is missing. `--content` scans
  once when a transcript hit is a session newer than the last scan.
- **`prune`, `mem recovery prune` and `retention` preview by default.** Use `--delete` to apply
  the first two and `--apply` for `retention`. `rl roundup` runs prune *with* deletion.
- State lives in `~/.local/share/ringleader/` (`$XDG_DATA_HOME/ringleader` if set), not the repo.

## Known rough edges

- `rl config --help` and `rl session mark --help` print `unknown subcommand` instead of help;
  both hand-roll their dispatch. Use `rl config` / `rl session mark` bare to list subcommands.

## Session portability

These commands read the current registry without scanning. Run `rl session refresh`
first when a source is absent. IDs accept exact native IDs, `AGENT:ID`, then unambiguous
prefixes; `claude` aliases `claude-code`. Names are not ID selectors.

```sh
rl session convert <id>... --to <agent> [--compact] [--strict] [--dry-run] [--json]
rl session convert --open --to <agent> [--from <agent>] [--workspace <path>]
rl session convert --running --to <agent> [--from <agent>] [--workspace <path>]
rl session fork <id> [--to <agent>] [--compact] [--strict] [--resume] [--json]
rl session fork-checkpoint --source-home PATH --source-file RELATIVE_JSONL --source-agent claude|pi|codex --source-id UUID --source-sha256 HEX --destination-home PATH --destination-cwd PATH --destination-provider ID --destination-model ID --operation-id HEX32 --operations PATH --verified PATH [--title TEXT]
rl session fork-checkpoint-discard --operations PATH --operation-id HEX32
rl session handoff <id> --to <agent> [--compact] [--strict] [--json]
rl session resume <id> [--json]
rl session lineage <id> [--json]
rl data transaction list [--json]
rl data transaction resume <transaction-id> [--json]
rl data transaction rollback <transaction-id> [--json]
```

Supported agent names are `claude-code`, `codex`, `opencode`, `pi`, and `droid`.
Conversion preserves the source and creates a destination session in its effective
recorded workspace. Repeating a conversion reuses the same result; an archived or
deleted result is reported with its lifecycle and is not recreated. Fork always
creates a fresh identity and defaults to the source agent. Handoff forks and then
resumes. By default, lenient reading warns and skips unfamiliar non-conversational
metadata and records (Claude standalone records, `compactMetadata` keys, `system`
subtypes, and unrendered attachments — carrying unfamiliar rendered attachments as
hidden harness messages; Codex `response_item` metadata keys and `developer` content
kinds; Droid message envelope fields), while known conversation payloads still
require validation. `--strict` on convert/fork/handoff or `rl resume --to` refuses
those unfamiliar records, attachments, and metadata as well. JSON results carry the
warnings in `diagnostics`, including on preview and reuse.

`--compact` deterministically replaces complete tool exchanges with
omission markers and reports approximate sizes/counts; it makes no model call.

Explicit IDs, `--open`, and `--running` are mutually exclusive. `--open` selects
sessions whose effective status is active, unfinished, or blocked. It excludes
currently snoozed and name-filtered sessions, and includes kept sessions with an
open status. `--running` requires a complete authoritative presence response and
selects verified running sessions regardless of lifecycle, snooze, or name filters.
Unavailable or partial presence fails with setup guidance. `--from` filters the
source agent. `--workspace` filters resolved workspaces at or below that directory;
it does not retarget output. Explicit IDs may select hidden or archived histories;
archived bytes are read in place. A batch retains successes and exits nonzero if
any source fails. JSON conversion output has `results` and `errors` arrays.

Resume replaces `rl` with the native CLI, preserving terminal input/output and the
inherited environment. It uses the recorded effective workspace and, for converted
sessions, recorded native roots, setting a root variable only where the recorded root differs
from what the agent resolves from that environment. Fork with `--resume` and handoff validate the
executable and workspace before publication. A later launch failure retains the
target and prints its qualified ID and exact `rl session resume` command. Archived
and deleted sessions cannot be resumed.

`--dry-run`, lineage, transaction listing, and the conversion sections of `rl doctor`
do not write registry, journals, or native stores. Version probes use disposable
roots. Doctor reports writer compatibility for its current cwd/native roots and unfinished
conversion journals; success there does not establish compatibility in another
workspace. Batch preflight resolves each source workspace separately.

Every target version is either pinned from upstream source research or
self-verified on this machine; `rl doctor --verify-conversion [AGENT]` runs the
offline harness and records the result in `--verified` (default
`verified-targets.json` under the ringleader state directory). An unverified,
unpinned target version refuses with the command to run. The one exception: when an
interactive `rl resume --to` (or fork here) self-verifies a Claude Code, Pi or Droid target
and the harness fails, it asks `Convert to it anyway? [y/N]`. Yes converts with a warning
that is stored with the conversion; no offers the Markdown handoff. The answer is never
recorded in `--verified`, so each new conversion asks again. The question is never asked off
a terminal, inside an agent session, for Codex or OpenCode (they register sessions in a
database of their own), when the agent is not installed, or when verification passed but
recording it failed. A transaction that fails mid-publish under this override cannot be
finished by `rl data transaction resume` until the agent verifies; roll it back or rerun
`rl resume`. OpenCode's profile is
additionally schema-backed and requires an initialized compatible database and
supported explicit model configuration; its native runtime request construction
remains unverified even once self-verified (CLI-acceptance tier only).

Transaction resume performs forward recovery. Rollback removes only provably
private staging and refuses after external publication may have occurred. Use the
transaction ID printed by conversion or `rl data transaction list`. Repeat the
original `--registry` override when recovering an operation: journals bind the
resolved registry path, and a mismatch fails with the required path before any
publication or cleanup.

`rl data transaction list` reads every conversion journal without modifying or
removing files. If a journal cannot be read or decoded, the readable transactions
are still listed, the unreadable one is reported with its ID, path, and error,
and the command exits `1` (`0` when all journals are readable). With `--json`,
an unreadable entry has only `id`, `path`, `state: "unreadable"`, and `error`
(omitting the other fields of a readable operation). `resume` and `rollback`
still refuse unreadable journals.

All these commands accept `--json`, `--registry PATH` (default
`$XDG_DATA_HOME/ringleader/registry.json`, or `~/.local/share/ringleader/registry.json`),
`--operations PATH` (default `conversion/` under the ringleader data directory,
independent of a `--registry` override), and `--verified PATH` (default
`verified-targets.json` under the ringleader state directory). JSON controls rl's
output; a successful resume then hands output to the native CLI. `--compact` defaults
off; `--dry-run` exists only on convert and defaults off. Convert requires `--to`;
`fork-checkpoint` is a separate, JSON-only interface for a detached Claude Code, Pi or
Codex checkpoint; see the input and result contracts for
[Claude Code](../tech/session-portability.md#detached-claude-code-checkpoint-handoff),
[Pi](../tech/session-portability.md#detached-pi-checkpoint-handoff) and
[Codex](../tech/session-portability.md#detached-codex-checkpoint-handoff).
It neither looks up sessions nor starts the agent. Run `rl doctor --verify-conversion claude`,
`pi` or `codex` again after every update of that agent.
`fork-checkpoint-discard` blocks an operation ID and deletes the private copy of an unfinished
fork; it never deletes a session.

fork defaults `--to` to the source agent and defaults `--resume` off; handoff requires
`--to` and always launches. Convert's `--from` and `--workspace` filters apply with
any selector, and its `--compact`, `--dry-run`, and `--json` flags apply to all batch
forms. Lineage requires an ID; transaction resume/rollback require an exact operation
ID, while transaction list takes no positional arguments.

Native roots follow `HOME` and `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`,
`XDG_DATA_HOME`, `XDG_STATE_HOME`, and `TMPDIR`, with their native defaults. Agent
stores follow `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, and `PI_CODING_AGENT_DIR`.
Scanner overrides `SESSION_TRACKER_PROJECTS_DIR`, `CODEX_SESSIONS_DIR`, and
`PI_SESSIONS_DIR` can select a native store only when they end in `projects`,
`sessions`, and `sessions`, respectively, and agree with any explicit agent root.
Arbitrary leaf overrides remain readable source locations but cannot be native
publication or launch destinations. OpenCode uses `XDG_DATA_HOME/opencode/opencode.db`;
an explicit `OPENCODE_DB` must agree for publication or launch. Read-only OpenCode
sources may use a copied database at any recorded path or `OPENCODE_DB` path,
including a different filename; schema and snapshot validation still apply. Imported
sessions retain their native roots for later scans, naming and lifecycle actions,
even when the current environment selects another store.
