# Agent setup

Wiring ringleader into the agents you actually use. Everything here detects what's installed,
previews its change, and can be removed cleanly.

```sh
rl install            # skills, statusline, hooks
rl install skills     # or one at a time
rl update all         # re-sync after a repo change
rl uninstall skills   # remove only what this tool created
rl doctor             # what's linked, registered, and how retention is set
```

`install` and `uninstall` confirm before touching anything; `--yes` skips the prompt.

## Skills

`skills/` ships ten agent-neutral skills that drive `rl` instead of raw commands:

| Skill | Does |
|---|---|
| `ringleader-init` | onboard a machine: verify `rl`, check retention (`rl doctor`), run a bounded first pass (`--recent 7`) |
| `ringleader-overview` | the morning read: what's in flight, what's stale, what's snoozed |
| `ringleader-triage` | recurring cleanup of the last few days — decide, harvest, name, review |
| `ringleader-cleanup` | the same flow over the *entire* backlog; resumable across runs |
| `ringleader-finish` | finish the session you're in, harvesting from live context |
| `ringleader-usage` | explain where tokens went and how to spend fewer (read-only) |
| `ringleader-publish` | drain pending harvests into the living docs of matching repos |
| `ringleader-analyze` | find where recent sessions went wrong and save the findings as a report |
| `ringleader-recommend` | turn saved findings into proposed edits to instruction files, skills and config; proposes only |
| `ringleader-memory-triage` | review native Claude Code and Codex auto-memory one entry at a time |

Nine skills include a bundled
`references/playbook.md`, synced from the canonical `skills/PLAYBOOK.md`
(`just sync-playbook`). `ringleader-publish` owns its focused publishing protocol.

All ten read natively in **Claude Code, Codex, Droid, OpenCode, Pi and Cursor CLI** — no
per-agent plugin format. `rl install skills` symlinks them into `~/.agents/skills` (Codex,
OpenCode, Pi, Cursor CLI),
`~/.claude/skills` (Claude Code) and `~/.factory/skills` (Droid).

Run `rl install skills` for first-time setup or `rl update skills` to add the new skill to
a wired setup. Check the link with `rl doctor` before choosing an agent in the Memories
inbox's no-model handoff. Invoke `ringleader-memory-triage` by its bundled name. The
repo-local Claude `memory-triage` is a compatibility redirect. An independently
managed Loadout copy requires its own update.

> Skills are **symlinked**, so editing the repo changes what every wired agent runs, immediately.

## The session-end hook

```sh
rl install hooks
```

Registers a session-end hook running `rl session sweep --from-hook`, so a finished session is
archived within seconds of quitting instead of at the next roundup. The hook finds `rl` on
`PATH`, so it keeps working when ringleader is reinstalled elsewhere; `rl update hooks` rewrites
entries an older version wrote. `--dry-run` previews the change. A config file loadout generates
is left alone, and the entry to add to loadout's source is printed instead. Wired for Claude Code, Codex,
Droid, Pi and Cursor CLI (in `~/.cursor/hooks.json`); OpenCode has no session-end event, so the sweep there runs from `rl roundup` and
`rl session refresh` instead.

Droid's hooks file needs one caveat. Droid reads `~/.factory/hooks.json` *or* the legacy
`~/.factory/hooks/hooks.json`, never both, so `install` writes into whichever you already have
and `uninstall` **deletes** a `hooks.json` it emptied rather than leaving `{}` behind — an empty
one would keep shadowing the legacy file. If your `~/.factory/settings.json` declares its own
`SessionEnd` hook, `install` warns you: droid lets the hooks file win per event, so ours would
replace yours rather than run alongside it.

`rl doctor` reports per agent whether it's installed.

## The status-line capture

```sh
rl install statusline [--agent claude|antigravity] [--settings PATH] [--yes]
rl uninstall statusline [--agent claude|antigravity] [--settings PATH] [--yes]
```

Captures the subscription limits that Claude Code and Antigravity hand to their status line, so
Ringleader can show them.

**Which agent.** Without a flag, every agent found is handled: Claude Code if `~/.claude` exists,
Antigravity if `~/.gemini/antigravity-cli` exists. One that is not there is skipped with a line
saying so. `--agent` picks one. `--settings PATH` names that agent's settings file, and without
`--agent` it means Claude's.

### Claude Code's status line

Wires a snippet into Claude Code's statusLine command so `rl usage windows` can report 5h and
weekly limits. Path resolution is `--settings PATH` → `RINGLEADER_CLAUDE_SETTINGS` →
`~/.claude/settings.json`.

`install` shows a diff and asks for confirmation, backs the file up to `settings.json.bak`, and
**only inserts the snippet into the existing statusLine command** — nothing else in the file is
touched. Running `rl install statusline` again updates an older snippet in place (with the same
diff, confirmation, and backup), and is a no-op ("already installed") once current; `uninstall`
removes either version cleanly, restoring the original command.

The snippet dates each capture from the payload's `prompt_cache` (`expires_at` minus its `5m` or
`1h` TTL, capped at now) and skips writing when an existing capture is newer, so an idle session's
redraw cannot stamp an old figure as fresh or overwrite a newer session's figure. This requires
Claude Code **v2.1.251+** (earlier versions do not send `prompt_cache`, so nothing is saved).
Subagent requests do not move `prompt_cache`, so the recorded time tracks the parent session's last
request.

**Both statusLine shapes are supported.** If `statusLine.command` is an **inline command**, the
snippet goes into that command. If it's a **path to a script** (as the official docs and tools
like `claude-pace` recommend), `install` reads the script, splices the snippet in after the line
that captures stdin, and backs the script up first — same diff/confirm/insert-only/reversible
contract.

If the referenced file doesn't exist, or neither target has a recognizable stdin capture,
`install` **refuses rather than guessing** and prints the snippet for you to paste yourself,
right after the line that reads stdin (e.g. `input=$(cat)`).

`rl doctor` reports which target is in use, whether the snippet is installed, and whether a
current capture exists.

### Antigravity's status line

The settings file is `--settings PATH` → `RINGLEADER_ANTIGRAVITY_SETTINGS` →
`~/.gemini/antigravity-cli/settings.json`. `install` shows the diff, asks, and keeps the old file
as `settings.json.bak`. Restart Antigravity afterwards.

**With a status line of your own**, `statusLine.command` becomes a short shell command that
starts [`rl usage capture antigravity`](cli.md#rl-usage-capture-antigravity) in the background and
then turns into your command (`exec sh -c`), with the same payload, byte for byte, on stdin. So
its output and exit code are what Antigravity sees, and Antigravity can still stop it when it
hangs. Your script is not edited. A script that already runs `rl usage capture antigravity` is
left as it is.

**With no status line**, it adds one that only captures and prints nothing, with
`"stack_with_default": true`, so Antigravity's built-in line stays.

Your command reads the payload from a temporary file instead of a pipe. The file is in `TMPDIR`,
readable only by you, and loses its name before the payload is written to it, so a stopped redraw
can leave an empty `rl-status.*` file there and never the payload. Preparing it adds about 20 ms
to a redraw. Without a temporary folder your command still runs, and nothing is captured.

If `rl` is later removed or moved, your status line still shows; run `rl install statusline` again
to point at the new `rl` or state folder. `statusLine.enabled: false` is left as it is, and
nothing is captured while the status line is off.

A file loadout generates is not edited: `install` prints the `"statusLine"` entry to put in
loadout's source. `uninstall` puts the settings file back as it was, keeping any `statusLine` key added since, and
refuses if the installed command has been edited by hand. Neither writes a file that changed while
it was asking. Windows is not supported.

`rl doctor` reports whether the capture is installed and how old the capture file is.

## On-demand usage

Quota and provider reports use credentials supplied by the shell or an agent login that you
enable explicitly. Claude defaults to `CLAUDE_CODE_OAUTH_TOKEN` with the `user:profile` scope.
OpenRouter accepts `OPENROUTER_API_KEY` for key spend and `OPENROUTER_MANAGEMENT_KEY` for activity
and credits. Supply these through the environment of the terminal that runs `rl` or opens the
inbox. Ringleader's config holds the auth preferences.

To reuse a signed-in agent profile for on-demand fetches, choose the provider you want to enable.
For the default Codex home (`~/.codex`), the session-end hook (`rl install hooks`) also saves the
limits Codex writes to its rollouts into `codex-limits.json` automatically without enabling
`usage.codex_auth` (sessions under another `CODEX_HOME` are ignored because rollouts name no
account).

```sh
rl config set usage.claude_auth agent
rl config set usage.codex_auth agent
```

Claude checks the selected profile and requires an unexpired token with `user:profile`. Renew
expired credentials by signing in to Claude Code. Codex requires CLI 0.170.0 or newer and uses
the existing Codex login. `rl config set usage.claude_auth env` and `rl config set
usage.codex_auth disabled` restore the defaults. See the [usage guide](usage-analytics.md) for
profile selection, macOS Keychain availability and test commands.

## The AI engine

`rl session enrich` and `rl session harvest` need a model. Ringleader's config **stores no secrets** — by
default it drives an already-installed agent CLI one-shot, reusing that CLI's own auth.

```sh
rl config show                     # engine, model, and the resolved active model
rl config set ai claude            # pin one: claude | codex | llm | camlock
rl config set model <name>
rl config set ai.command_prefix sops-exec   # launch claude/codex through a wrapper; none clears it
```

To use OpenRouter, run `rl config connect` once and select `rl config set ai camlock`.
Existing compaction users can reuse their connection. Session and memory harvests, enrichment,
and requested analysis labels send redacted input to OpenRouter and bill that account.

Auto-pick order is `claude`, then `codex`. The `llm` engine calls a provider API directly via
the [`llm`](https://llm.datasette.io/) library with your own key — it is **not** a dependency,
so `pip install llm` first; `rl config set ai llm` reports the install hint if it's missing.

`ai.command_prefix` is for an agent CLI whose credentials come from a shell function or alias
rather than its own login: `rl` starts the binary off `PATH`, so a wrapper that only your
interactive shell applies never runs. The prefix is the executable that does the same job. It
stays empty by default, and an engine whose prefix is not on `PATH` counts as unavailable.

With no engine available, `enrich` and `harvest` are clean no-ops and classifying by hand inside
the triage skill remains the way to do it.

## Uninstalling is safe

Removal is ownership-scoped. A skill symlink counts as ringleader's only if its name starts with
`ringleader-` **and** it points inside the bundled skills directory; a hook entry only if its
command path lies inside that directory. Your own `SessionEnd` hook is never touched.

## Trying the skills from a zero state

`rl` takes every input from the environment, so a throwaway world needs no support from the tool:

```sh
just sandbox              # enter an isolated sandbox shell
just sandbox-reset        # restore the frozen fixture before a new scenario
```

The first run builds `.sandbox/` from a frozen fixture; later runs preserve whatever the test
changed. The command opens an interactive child shell and puts the
checkout's `rl` on `PATH` (run `rl install skills --yes` beforehand if the bundled skills
are not yet linked). Start an agent there and invoke a skill — every `rl` call lands in
`.sandbox/`, and your real sessions, registry and settings are untouched. Exit the child shell
when finished.

The fixture holds 100 verbatim sessions from nine verified public repositories (70 Claude Code,
30 Codex; evenly split named/unnamed), scanned for identifiers and credential shapes and
reviewed semantically. Raw transcripts stay out of git under
`~/.local/share/ringleader/fixtures/init-v1`. The committed descriptor pins the manifest
fingerprint, source counts and byte count, so an incomplete extraction is rejected before
`.sandbox/` is touched.

See `skills/SMOKE.md` for the manual end-to-end checklist.
