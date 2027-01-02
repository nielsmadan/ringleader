# Agent integration

`commands/skills.py`, `commands/hooks.py`, `commands/statusline.py`, `session_env.py`,
`safe_write.py`: everything that writes into an agent's own configuration.

## Purpose

Ringleader wires itself into six agents — installing skills, a session-end hook, and a Claude
Code status-line capture. Every one of those edits a file the agent owns, so this layer's whole
concern is **editing someone else's config without breaking it and without becoming
un-removable**.

## How it works

### Detection

Each installer probes for an agent's home directory and skips what is absent, so a machine with
only Claude Code installs only Claude Code's wiring.

| Agent | Skills dir | Hook config |
|---|---|---|
| Claude Code | `~/.claude/skills` | `~/.claude/settings.json` |
| Codex | `~/.agents/skills` | `~/.codex/hooks.json` |
| Droid | `~/.factory/skills` | `~/.factory/hooks.json`, or the legacy `~/.factory/hooks/hooks.json` |
| OpenCode | `~/.agents/skills` | detected via `~/.config/opencode` |
| Pi | `~/.agents/skills` | `~/.pi/agent/extensions` (a TypeScript extension) |
| Cursor CLI | `~/.agents/skills` | `~/.cursor/hooks.json`, detected via its `cli-config.json` |

`paths.exists_or_report()` is used for every probe: it reports a stat failure instead of
silently treating it as absent, so a permissions problem does not look like "agent not
installed".

Droid's home is `paths.factory_dir()`, not `home / ".factory"`, because `FACTORY_HOME_OVERRIDE`
replaces **HOME** rather than the `.factory` name; `paths.factory_label()` is what messages print,
so an overridden root is named in full instead of as a misleading `~/.factory`. Droid also gets
its own skills directory rather than the shared `~/.agents/skills`, because `.factory/skills` is
its documented native personal skills location — the same reason Claude Code gets `~/.claude/skills`.

Cursor CLI is detected by `paths.cursor_cli_installed()`: `cli-config.json` in its config dir
(`CURSOR_CONFIG_DIR`, else `$XDG_CONFIG_HOME/cursor`, else `~/.cursor`). The Cursor IDE creates
`~/.cursor` as well, so the directory alone would wire up an IDE-only machine. Cursor reads
`~/.agents/skills` as one of its own skills dirs, so it shares that target rather than getting
`~/.cursor/skills`.

### Skills

`rl install skills` **symlinks** each bundled `ringleader-*` directory into every detected skills
dir. `_unique_dirs()` collapses targets that resolve to the same real path (common when
`~/.claude/skills` is itself a symlink), and `_resolved()` displays the real path so installing
through a symlink is never a surprise.

`_owned()` defines what this tool may remove: a symlink whose name starts with `ringleader-`
**and** whose target lies inside the bundled skills dir. Install refuses to replace a
non-symlink; uninstall touches nothing it does not own.

`paths.bundled_skills_dir()` resolves to the wheel-bundled copy when installed, and to the
repo's `skills/` for a source run — so an editable install edits live skills.

### Hooks

`rl install hooks` registers a session-end hook that runs `rl session sweep --from-hook`, giving
the seconds-after-exit archive path ([0008](../decisions/0008-sweep-archives-only-quiet-transcripts.md)).
JSON-configured agents get an entry whose command is that line itself, resolved through `PATH`,
so a reinstall at another path (another Python, uv or pipx, a deploy tree) leaves it working.
Once `rl` starts, `--from-hook` prints nothing and exits 0 whatever the sweep does; `rl` must be
on the agent's `PATH`, or the agent reports a command-not-found hook error at session end.
Pi gets a **copy** of the bundled
`pi-ringleader-finish.ts` in its extensions dir, refreshed by `rl update hooks`.

`_is_ours()` is the removal predicate: the command `rl session sweep --from-hook` (bare or with
an absolute `rl`), or the older form, any path ending in `/ringleader/hooks/session_end.sh`. A
Pi file is ours when it is a symlink into a `ringleader/hooks/` dir (the older form) or starts
with the extension's `// ringleader:` header. Any other `SessionEnd` hook is never touched; a
hand-written entry with ringleader's exact command counts as ringleader's.
Install and update rewrite an older-form entry in place, keep an absolute `rl`, and collapse
duplicates into one; uninstall removes every form. All three verbs take `--dry-run`.

`generated.py` reads which files loadout renders from the names in its
`$XDG_CONFIG_HOME/loadout/written/*.json` records. A JSON hooks file or Pi extension file loadout
wrote is never edited: install prints the entry to add to loadout's source (or the legacy entry
to replace), uninstall the entry to remove, and `rl doctor` says to update the source. An
already-current entry needs no write, so it is reported as installed. `rl install statusline`
applies the same rule to the settings file or script it would patch, printing the diff to make
in the source instead.

#### Droid's hooks file

`JsonAgent.flat` exists for droid. A standalone `hooks.json` is keyed by event name
**directly** — `{"SessionEnd": [...]}` — while the `{"hooks": {"SessionEnd": [...]}}` nesting
Claude Code and Codex use is only valid inside `settings.json`. `_event_container()` is the one
place that branch lives; everything downstream patches the same shape. Droid's event vocabulary
is otherwise exactly Claude Code's, and `timeout` is per command, in seconds, defaulting to 60 —
droid's `JsonAgent` writes 5.

`_droid_agent()` handles the loader being **either/or**: once `hooks.json` exists, droid never
reads the legacy `.factory/hooks/hooks.json`. Creating the former would therefore silently
disable everything in the latter, so ringleader writes into the legacy file when that is the one
present. The same fact drives `prune_when_empty`: uninstall **deletes** a `hooks.json` it
emptied, because an empty one shadows the legacy file just as effectively as a full one — but
only where there is no legacy file beneath it. Where there is, the emptied file stays, whoever
created it: deleting it would hand `hooks/hooks.json` back to droid and re-arm hooks the user
shadowed on purpose.

`_warn_if_droid_settings_shadowed()` covers the last edge. Droid merges its hooks file over
`settings.json` per event with the hooks file winning, so installing ours replaces a `SessionEnd`
declared in `settings.json` rather than joining it. The installer says so before writing rather
than letting the user's hook quietly stop firing.

#### Cursor's hooks file

Cursor reads user hooks from `$HOME/.cursor/hooks.json` whatever `CURSOR_CONFIG_DIR` says. Its
shape is a third one: `{"version": 1, "hooks": {"sessionEnd": [entry, ...]}}`, with camelCase
event names and **bare** entries rather than `{"hooks": [...]}` matcher groups. `JsonAgent` says so
with `event="sessionEnd"`, `grouped=False` and `version=1`, which install writes only into a file
that has no `version` yet. `_hook_entries()` is where the grouped and bare shapes meet. Cursor
also loads Claude Code's `~/.claude/settings.json` hooks, so on a machine with both the sweep may
run twice at session end; it is idempotent.

### Status line

`rl install statusline` is the most invasive edit, because Claude Code's `statusLine.command` is
a shell command the user may already have customized. The installer **appends** a capture block
rather than replacing the command, updates an older `# ringleader-capture` block in place when
re-run (both inline commands and scripts), and refuses rather than guessing when the file is
ambiguous:

- more than one top-level `statusLine` key → refuse, "refusing to guess which is live";
- a non-string `statusLine.command` → refuse;
- a lone `# ringleader-capture` marker without its closing marker → refuse.

The Claude snippet computes `captured_at` from `prompt_cache.expires_at` minus its TTL (`5m` = 300s,
`1h` = 3600s), capped at `now`, skips payloads without a valid `prompt_cache` (including Claude Code
before v2.1.251) or without a numeric `rate_limits` window, and only writes when the existing capture
is absent, corrupt (> 60s in the future), or has `captured_at <= request_time` (allowing an equal
timestamp so subagent rate-limit updates within the same session are kept, even though subagent
requests do not move `prompt_cache`). It captures `jq`'s output before opening a PID-scoped temp file
and removes any leftover temp files whose PID is no longer running. `rl doctor` reports an outdated
snippet as `installed, older form`.

A Claude status line the installer will not touch gets the snippet printed for manual placement.

`commands/statusline.py` picks the agents and handles Claude; `commands/statusline_antigravity.py`
handles Antigravity, which runs `statusLine.command` with `sh -c`
([Antigravity's docs](https://antigravity.google/docs/cli/statusline)). The installed command:

- `exec`s the previous command with `sh -c`, so it is the process Antigravity started and can
  stop, with the same shell, environment, output and exit code. Antigravity kills that process
  alone ([observed](../reference/provider-usage.md)); anything left in a subshell or pipeline
  would run on, holding its stdout;
- gives it the payload on a temporary file, because feeding a pipe needs a second process (a
  heredoc would add a newline). The file is opened and unlinked before the payload is written:
  `SIGKILL` cannot be trapped, so a stopped redraw may leave an empty `rl-status.*`, never a
  full one;
- starts the capture in the background and does not wait, so it survives that kill;
- names `rl` and the state folder absolutely, because `HOME` may differ, and starts with a JSON
  comment recording them and the text it replaced. Uninstall rebuilds the command from that record
  and refuses if the two differ. So a change to the wrapper must keep recognising the earlier
  form, or existing installs read as edited by hand.

A command, or a script it names, that contains `usage capture antigravity` is not wrapped. The
settings file is read again after the confirmation, and left alone if it has changed.

### Safe writes

`safe_write.backup_and_write()` backs the original bytes up to `<name>.bak` before replacing a
file, preserves the existing mode (the status-line script must stay executable), and writes
atomically. `diff()` renders the change for the confirmation prompt — every installer previews
before it writes.

### Shared presence

`presence.PresenceClient` invokes Hooklinesinker's protocol-1 CLI with a two-second timeout.
It never reads the helper's state files. Running IDs are qualified by agent; unavailable or
malformed responses stay distinguishable from an empty set of running sessions.

`resolve_binary()` picks the binary for every call: the absolute path in
`RINGLEADER_HOOKLINESINKER`, else a `hooklinesinker` found at an absolute `PATH` entry (an empty
or `.` entry never selects one from the cwd), else the shared installation at
`$XDG_DATA_HOME/hooklinesinker/bin/hooklinesinker`. Anything but the shared one is **external**:
someone else installed it, so ringleader registers through it and never repoints its hooks.
Registering runs its `install --consumer`. Without a declaration it copies the binary in as the
shared one when none is active or it is newer, and the plan says so when that will happen.
Hooklinesinker may instead declare an active executable (`install --executable`, reported by
`doctor --json` in its `active_executable` check); registering then copies nothing. This matters
because `hooklinesinker hooks install` always writes commands that run that active executable —
the declared path, else the shared path — and rewrites every hook naming another
`hooklinesinker`, whichever binary runs it. The plan reads the doctor report of an external
binary and names the declared path instead of a copy when one is declared.

`commands/presence.py` exposes install, status, and uninstall under `rl data presence`.
Installation plans first and prints the plan before confirming (`--dry-run` stops there): the
binary and why it was chosen, then each agent's `hooks status` and the action. With the shared
binary it verifies the bundled binary's checksum and compares it with the active version;
with an external one it refuses a protocol mismatch and uses it as is. Either way it
registers the `ringleader` consumer and delegates hook edits to the helper, but runs
`hooks install` only where it will not rewrite someone else's hooks: never for an agent already
`installed`, never for a config file loadout generates (reported instead), and, with an external
binary, only for an agent whose hooks are `missing`. An agent left alone on purpose (already
installed, generated by loadout, or a `drifted` hook of an external binary) counts as ok; an
external binary's `unsupported` or `unknown` agent fails. The Codex trust reminder prints only
when a Codex hook was actually written. `--dry-run --json` prints the plan as one JSON document. Each hook install that runs is verified with `hooks status --json`; unsupported
configurations are reported as failures. OpenCode, Pi, Qwen, and Kimi detection follows the helper's config
directory overrides. Uninstall removes the shared binary and hooks only for the last consumer;
it is a no-op when ringleader is not registered, and keeps any warning hooklinesinker prints
about hooks it left in place. Before confirming, uninstall warns when ringleader is the last
consumer and names each hook file loadout generates, since hooklinesinker's own cleanup then
edits them. Status names the chosen binary and why. With the shared binary it
prints the setup command when a hook is `drifted` (written by an older hooklinesinker); with an
external one it says ringleader leaves drifted hooks alone. Install reminds you to approve Codex
hooks in Codex's `/hooks`.

### Bundled binaries

Ringleader bundles two helper binaries the same way: hooklinesinker (presence) and slimetrail
(session search). `scripts/vendored.py` knows both, including the protocol ringleader speaks
with each. Their pins live in `scripts/pins.json`, managed by `curtains pins`: the release version,
its tag commit and the sha256 of each of the three binaries (macOS universal, Linux aarch64,
Linux x86_64).

- **vendor:** downloads each pinned release into `build/<tool>/downloads/<version>/` and
  `scripts/vendor-binary.sh <tool>` stages it under `ringleader/_vendor/<platform>/<tool>`. A
  cached download is reused while its checksums, the pinned hashes and the binary's own version
  report still match the pin. Hooklinesinker reports `version --json`; slimetrail reports
  `--version`.
- **One shared manifest:** `_vendor/checksums.txt` holds both tools' lines. Staging one tool
  replaces only its own binaries and lines, so the other tool's stay staged.
- **One failure does not block the other:** `vendor` attempts every tool and exits non-zero if
  any failed. `just vendor` tolerates that; the release workflow does not, and
  `scripts/release.py` refuses a wheel missing either tool's binaries.
- **Pinned hashes:** they are what make a replaced release asset fail, because the release's
  own `SHA256SUMS` would be replaced with it.
- **update:** `curtains pins update TOOL` moves a pin and then runs `vendored.py vendor TOOL`, so a
  release whose binaries fail the checksum, hash or version check is not pinned silently.
  `just release` does this for both tools before releasing (the policy's `pins`).

Hatchling includes those ignored artifacts in the wheel. Source installs without artifacts
still work; presence installation reports the missing bundle.

At run time `bundled.py` finds a tool's binary under `_vendor/<platform>/` (or
`RINGLEADER_VENDOR_DIR`) and checks it against `checksums.txt` before anything executes it.
It raises `ArtifactNotStaged` when nothing is staged for this platform and `ArtifactUnavailable`
when a staged binary is unreadable, unlisted or altered. `presence.py` turns both into
`PresenceUnavailable`. `slimetrail.py` turns them into `SlimetrailNotStaged` (a doctor warning)
or `SlimetrailUnavailable` (a doctor error); `resolve_binary()` falls back to an absolute
`slimetrail` on `PATH` only on `SlimetrailNotStaged`, never when a staged copy fails its checks.

### Transcript search (slimetrail)

`rl session search --content` and the resume picker resolve `slimetrail` once per command to an
absolute path (bundled first, else `PATH`) so search and background index builds use the same
copy; `rl doctor` reports the source (`bundled` or `PATH`), path, and version. `slimetrail.py`
builds its argv from the request, parses only its CLI JSON protocol 1 (envelope `version`, `incomplete`,
`diagnostics`, `data.results`) and maps its agent names to ringleader's at that boundary.
`contentsearch.py` then joins the hits to the registry.

- **Exit codes:** slimetrail's exit 1 or `incomplete: true` is a partial result. An unknown
  protocol version, an exit of 2 or above, or output with no results is an error. A hit missing
  a field ringleader needs, or naming an agent it does not know, is skipped and makes the
  result partial.
- **Agents:** every source whose store root exists is selected, as is one whose root cannot be
  stat'ed, so slimetrail reports it (`source_unavailable`) instead of the search dropping it
  silently. slimetrail treats a selected store that is missing as incomplete, so an agent with
  no store is never selected.
- **Joining hits:** a hit joins on `(agent, id)`, and the live thread wins over an archived
  record of the same session. An untracked hit whose `parent_ref` leads, through other hits,
  to a tracked session or to the topmost session that matched folds into that row. The row is
  described by the session's own hit, keeps the earliest `first_match_ts`, and lists the own
  hit's snippets first.
- **Rescan:** when an untracked hit is newer than `lastScan`, the command runs one full
  `auto_refresh` with a fresh clock. That moves `lastScan`, so a hit that can never be
  registered (`codex exec`, droid exec) does not rescan on every search.
- **Scope:** `SearchRequest.within` is a `Within(cwd, scope)` — `subtree` (the CLI's `--cwd`)
  or `current` (the resume picker's default scope) — or `None` for `--scope all`. slimetrail
  matches it against the cwd recorded in the transcript, not the registry's project.
- **Index:** slimetrail schedules its own background index update only after a search
  finishes. `after_timeout(error, agents, start)` turns a search killed by the 300 s timeout
  into a message and starts `slimetrail index` detached (its own session, stdio to
  `/dev/null`), waiting 0.5 s to report a build that fails at once. The resume picker starts it
  without waiting (`settle=0`) when someone gives up a search that began while
  `index_absent()` held. slimetrail serialises
  concurrent index runs. ringleader only stats the index files (`rl doctor` sizes them) and
  never opens them.
- **Exclusions:** every store- or index-opening slimetrail command (`search`, detached `index`,
  and `forget`) builds its argv through one helper (`_argv`) and prepares the call through
  `_prepare_call`. When `exclusions.current()` has entries, ringleader requires slimetrail 0.5.0
  or newer (failing closed on older or unreadable versions, including a `PATH` fallback), writes
  the expanded list (`exclusions.expand_for_tool(exclusions.full_list(excluded=...))`, widening
  `.jsonl` basenames case-insensitively to companion folders and UUID session refs) atomically with
  mode `0600` to `state_dir()/slimetrail-exclusions.json` (or a per-call `0600` file when
  `--registry` is consulted), verifies with `follow_symlinks=False` that the file is a regular
  `0600` file before spawning, and passes `--exclude-file`. Because detached `slimetrail index`
  outlives `rl` and reads `--exclude-file` at startup (while slimetrail's own queued refresh
  serializes parsed exclusions into `search-refresh-queue.json`), pending detached builds are
  tracked in `state_dir()/slimetrail-exclusions.pending`, and the persistent state file stays in
  place until a search or `rl data exclusions --forget` runs with no list configured and no pending
  detached index build. `sessions_excluded` is treated as informational (not partial), its message
  is replaced with a fixed note so no listed ID or path is printed, other diagnostics and
  slimetrail error text are redacted against `exclusions.current()` (and `"invalid exclude file"`
  rejections become a fixed error), exit 2 with `ExclusionsBusy` becomes a "try again" error, and
  both `slimetrail.parse_search()` and `contentsearch.join()` drop any hit whose ancestor chain or
  registry record is covered by `exclusions.current()` as a second line of defence.
  `index_clearing` on a search is informational too: slimetrail answered while it still clears the
  text of a deleted session from its index files. A successful search is therefore no proof that
  those files are clean; `slimetrail forget --check` is.
  `rl data exclusions --forget` runs `slimetrail forget` when the search index directory exists.
  Its time limit grows with the index (`forget_timeout()`), since scrubbing a large index takes
  time (and slimetrail versions before 0.8.0 start over if killed); the timeout error names the
  direct command, which reads the list file left in the state directory.
- **Killing a search:** `KillableRunner` is the runner a caller can stop from another thread.
  `kill()` SIGKILLs the command it is running and every later command returns at once with
  `-SIGKILL`, so a kill that lands before the spawn still stops it. `killed` lets the caller
  tell a kill from a real timeout.

### Which session am I in?

`session_env.py` answers that from the **live process**, not from disk: `PROBES` maps a source
name to the environment variable that agent exports (`codex` → `CODEX_THREAD_ID`,
`pi` → `PI_SESSION_ID`, `opencode` → `OPENCODE_SESSION_ID`, `claude-code` →
`CLAUDE_CODE_SESSION_ID`). `current_session()` returns `(source, session_id)` or `None`, and
backs every `--current` flag plus `rl session whoami`. Codex also checks
`CODEX_SESSION_ID` as a fallback (THREAD_ID names the child subagent, SESSION_ID
the parent). `PROBES` is ordered so an inner agent's var wins if a shell
inherits an outer agent's env (Codex/Pi/OpenCode before Claude Code). Every probed
agent has a `Source`. Pi exports its id, so `--current` works end to end;
OpenCode does not yet export the probed variable, and its database-backed Source
deliberately declines filesystem lifecycle operations. **Droid has no `PROBES` entry** because it
exports no session-id variable to probe — only `DROID_PARENT_SESSION_ID` — so `--current` and
`rl session whoami` do not resolve inside a droid session.

## Key entry points

- `commands/skills.py` — `_install_dirs()`, `_owned()`, `_unique_dirs()`.
- `commands/hooks.py` — `_json_agents()`, `_is_ours()`.
- `commands/statusline.py` — `_targets()`, `_validated_command()`, `_installed_block()`.
- `commands/statusline_antigravity.py` — `installed_command()`, `install_edit()`,
  `uninstall_edit()`.
- `commands/doctor.py` — reports what is wired.
- `session_env.PROBES` / `current_session()`.
- `safe_write.backup_and_write()`.

## Gotchas

- **OpenCode's `--current` probe is forward-looking.** Its Source supplies registry entries,
  but OpenCode does not yet export `OPENCODE_SESSION_ID`, and lifecycle operations deliberately
  decline its database-backed sessions.
- **Droid is not probeable and has no status line to capture.** `rl install statusline` covers
  Claude Code and Antigravity, and droid's status-line payload carries no rate-limit data, so there is
  nothing for it to capture — that is a deliberate omission, not a missing case.
- **Symlinked skills mean repo edits are live** in every wired agent immediately. Convenient
  while iterating, surprising if you forget.
- **Uninstall is ownership-scoped**, by symlink target, by command and by the Pi extension's
  header. A hand-written hook
  or an unrelated `ringleader-`-prefixed directory that is not a symlink is left alone.
- **The status-line installer can refuse** on a settings file it considers ambiguous, and that is
  the designed outcome — the snippet is printed for manual placement instead.
- **`rl doctor` is the source of truth** for what is actually wired, rather than assuming an
  install succeeded everywhere.

## Why

Every installer here follows the same three rules: detect rather than assume, preview and
confirm before writing, and define ownership narrowly enough that uninstall always leaves the
user's own entries behind. The one file uninstall removes outright is a droid `hooks.json` with
nothing left in it, and only where no legacy `hooks/hooks.json` sits beneath it to be un-shadowed.
The tool edits five other programs' configuration files; being removable without residue is a
correctness property, not a nicety.

## Related

- [0007: agent-neutral skill packaging](../decisions/0007-agent-neutral-skill-packaging.md)
- [features/agent-integration.md](../features/agent-integration.md)
