# Changelog

User-facing changes to ringleader. While it is on `0.x`, a minor release may break things.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 0.14.0 - 2027-01-02

### Features

- Show Codex limits in usage limits without the login opt-in (#118)

## 0.13.0 - 2027-01-01

### Features

- Show Vercel Token Pass usage in usage limits (#117)

### Fixes

- Keep the analysis index of each agent home when rl analyze runs under another (#111)
- Prune shows the expired-archive line when it opens during a redraw (#114)
- Preserve nested Codex rollout paths (#115)
- Rl usage daily counts Codex sessions in worker folders, live and archived (#116)

## 0.12.0 - 2026-12-30

### Features

- Report search index status in rl data exclusions (#98)
- Price Gemini Helium in usage reports (#99)

### Fixes

- Closing a screen right after opening it no longer crashes rl (#96)
- Credit copied Claude messages to their original session (#97)
- The inbox keeps updating after a screen closes (#101)
- Update hooklinesinker to 1.10.0
- Update slimetrail to 0.7.0

## 0.11.0 - 2026-12-29

### Features

- Add --title option to fork-checkpoint (#95)

### Fixes

- Let rl data exclusions --forget finish on a large search index (#87)
- Let the presence install plan name a declared active executable (#89)
- Let the fake codex in the account tests end by itself (#90)
- Let the keychain deadline test stand independent of Python start speed (#91)
- Credit copied Claude daily totals to their origin session (#92)
- Update hooklinesinker to 1.9.1
- Update slimetrail to 0.6.0

## 0.10.0 - 2026-12-28

### Features

- Report day completeness and subagent parents in rl usage daily (#65)
- Pass exclusion lists to slimetrail 0.5.0 in content search and forget (#66)
- Add --totals and root_session_id to rl usage daily (#67)
- Report search index as not checked in rl data exclusions (#68)
- Add list-price cost and cost_partial to rl usage daily --totals (#70)
- Add rl session locate command (#71)
- Count Claude workflow agents and growing sessions in daily usage (#82)
- Show saved environment account limits without the key (#83)
- Add --refresh and --older-than to rl usage limits (#86)

### Fixes

- Ignore carry-over usage row in Codex forks (#64)
- Date Claude statusline captures by request time and guard against stale overwrites (#72)
- Report codex verification failures (#73)
- Write Codex target multi_agent_version on converted sessions (#69)
- Recover unrecorded archived sessions on scan and unarchive (#75)
- Report invalid usage roots (#74)
- Mark dropped usage files incomplete (#76)
- Count Claude answers by their last usable row (#77)
- Preserve companions after interrupted session moves (#78)
- Manage Codex rollouts as one session (#79)
- Count pathless exclusions in daily usage (#80)
- Keep Codex conversations that a fork still needs (#81)
- Update hooklinesinker to 1.9.0

## 0.9.0 - 2026-12-26

### Features

- Export daily native usage observations (#30)
- Fork detached Pi text checkpoints
- Fork detached Codex text checkpoints
- Add rl usage limits with Antigravity's allowance (#33)
- Publish harvests on a branch with nobody watching (#34)
- Fork Claude Code checkpoints (#35)
- Capture Antigravity's allowance with rl install statusline (#36)
- Clean up named sessions unattended and exclude sessions from every command (#37)
- Sign in and show allowance on codex account add (#39)
- Add on-demand Antigravity subscription usage (#38)
- Name harvest repositories, filter injected instructions, and re-read cleanup outcomes (#40)
- Require worthless outcome for cleanup deletion (#42)
- Show queued messages, summaries and subagent reports in rl cleanup read (#46)
- Search session content with a slimetrail from the PATH when none is bundled (#49)
- Read archived sessions with rl cleanup read (#50)
- Settle a landed publication after its repository moves (#55)
- Fork checkpoint of ordinary Pi sessions with tools, branches and compactions (#58)
- Add --check to rl data exclusions (#59)
- Fork ordinary Codex sessions from a sealed copy (#61)
- Skip excluded sessions in rl usage daily instead of refusing (#62)

### Fixes

- Repair setup-uv update check failure (#22) (#24)
- Defer SIGTERM and SIGHUP process-wide during state transitions and stop inbox writer on exit (#41)
- Keep workspace move and retarget consistent when interrupted (#44)
- Act on the named repository when started from a Git hook (#43)
- Keep an agent started from a Git hook in its own repository (#45)
- Report damaged Claude and Antigravity usage captures in plain words (#47)
- Keep reading past damaged Codex records and unreadable conversion journals (#48)
- Finish removing excluded text from the analysis index after an interruption (#51)
- Say when rl data exclusions --forget finds no analysis index (#54)
- Name a possible wrapper script when a conversion check or fork fails (#52)
- Count each usage home store once when it matches the default (#57)
- Refuse copying sessions forked from excluded parents (#60)
- Propagate exclusions across checkpoint forks and source parents (#63)
- Update slimetrail to 0.4.0

## 0.8.0 - 2026-12-20

### Features

- Move pi sessions to another directory
- Show resume refresh progress
- Append target agent name on cross-agent resume
- Add pricing for GPT-6, Gemini 4, and Muse Wonder models
- Support multiple named harness homes in usage reporting

### Fixes

- Report a broken config file instead of crashing
- Drop an abandoned transcript search without handing it back to the app (#21)
- Improve session conversion reader compatibility and verification
- Update hooklinesinker to 1.7.1
- Update hooklinesinker to 1.8.0

## 0.7.0 - 2026-12-13

### Features

- Add launch profiles and accept current agents in conversion self-checks
- Make hook setup respect hooklinesinker and loadout installs
- Log every caught error when debug is on
- Search session transcripts with slimetrail
- Search transcripts from the resume picker

### Fixes

- Convert pi sessions with hidden context across compactions
- Update slimetrail to 0.3.1
- Update hooklinesinker to 1.6.0

## 0.6.0 - 2026-12-06

### Features

- Show live devin sessions
- Scan devin sessions
- Count devin usage
- Group usage by git repository

### Fixes

- Keep scan notes out of triage and overview json
- Update slimetrail to 0.2.0

## 0.5.0 - 2026-12-04

### Features

- Duration-based archive retention with legacy path repair
- Camlock-backed compaction of archived sessions into digests
- Rl retention compacts and deletes archived sessions
- Support Camlock for harvests, enrichment and labels
- Add usage accounts with keychain-stored keys
- Report usage per account
- Report droid and opencode go subscription usage
- List every usage account in the inbox usage screen

### Fixes

- Reap tui runner children whose group kill races their exit
- Keep usage account keys and caches consistent after failed updates and removes
- Report an unwritable usage lock dir as list_failed

## 0.4.0 - 2026-11-27

### Features

- Publish the sdist with each release

### Fixes

- Update hooklinesinker to 1.5.3

## 0.3.0 - 2026-11-26

### Features

- Support cursor cli sessions
- View the Projects screen by repo, folder, tree or date
- Add --fork to rl resume
- Name claude and pi forks with a fork counter
- Curate native agent memories
- Ask where to open a session from another directory
- Expose kept sessions and unkeep in the json contract
- Expose snoozed sessions and wake in the json contract
- Add provider usage reports
- Checkpoint local usage reports
- Bundle the slimetrail binary

### Fixes

- Tolerate unfamiliar standalone claude records
- Size centered dialogs to their content
- Return unkept sessions to the triage inbox
- Keep harvested sessions out of the snoozed list
- Return reviewed sessions to the inbox when their snooze ends
- Store plain snooze until times in utc
- Read compressed and daemon-hosted codex sessions

## 0.2.0 - 2026-11-09

### Features

- Package ringleader with an rl console entry point
- Move state to the home directory with rl migrate
- Add --json output to overview and triage
- Regroup the rl command surface into namespaces
- Add Codex as a second session source
- Add session name setting for codex
- Add a Model seam with claude, codex, and api backends
- Add rl config for selecting the model backend
- Add rl session enrich for tool-native classification
- Add the ringleader plugin and skill layer
- Add tool-native session harvesting
- Package the ringleader skills for multiple agents
- Add rl roundup
- Add a selected-for-day marker to threads
- Add a fuzzy duration parser and a desktop notify helper
- Add the rl inbox TUI
- Add a keep-long-term disposition for sessions
- Rework the archive lifecycle with retention and unarchive
- Add rl usage across claude, codex, opencode and pi
- Install and sync bundled skills
- Let RINGLEADER_CLAUDE_SETTINGS redirect the settings doctor reads
- Add a sandbox recipe for testing the skills from zero state
- Capture and report Claude rate limits
- Freeze real sessions for the sandbox
- Filter overview by status
- Add current-directory overview
- Restore the sandbox from a private fixture
- Add an isolated sandbox shell
- Add recoverable harvest publishing
- Add documentation publishing skill
- Make install, update and uninstall top-level verbs
- Add the plumbing to finish a session from inside it
- Add rl session sweep to archive finished sessions once quiet
- Add the ringleader-finish skill
- Install session-end hooks for claude, codex and pi
- Add rl workspace move and retarget
- Hide noisy sessions with rl config filter
- Report build artifacts a workspace move invalidates
- Follow codex sessions when a workspace moves
- Make --current work in Codex, Pi and OpenCode
- Add OpenCode session support
- Group the kept-sessions view by project
- Scan Pi sessions
- Add rl session search
- Add agent presence client
- Detect droid, qwen, and kimi agents
- Integrate shared agent presence
- Add a session launching capability to the source seam
- Share ctrl+j and ctrl+k navigation across ringleader tuis
- Add rl resume
- Add rl resume --last
- Add factory droid support
- Add session conversion commands
- Convert real sessions natively across agents behind rl resume --to
- Bundle hooklinesinker 1.1.0
- Add native fork choice to resume picker
- Add per-task model setting with bounded model calls
- Enrich sessions concurrently from a bounded transcript tail
- Plan roundup up front and revalidate before deleting
- Rebuild rl inbox as the daily home
- Add a command prefix setting for the agent CLI engines
- Add rl analyze session analysis with labels, reports and skills
- Show resume progress
- Clarify resume picker session status
- Support ctrl+c cancellation in the tui
- Add the rl gui list, scan and tail commands
- Add rl gui decide and qualified ids in rl resume
- Add the gui contract doc, a synthetic gui world and sigterm-safe decide archives
- Refresh sessions from the resume picker
- Fork sessions into worktrees
- Add rl inbox --json with --scan and rl data export --json
- Add --json and --if-mtime guards to the rl session verbs and remove rl gui
- Start fresh sessions in worktrees
- Prepare the 0.2.0 release for the circus app

### Fixes

- Migrate a leftover archive when the registry already moved
- Test the api backend and recurse codex schema additionalProperties
- Handle rl skills permission errors and show resolved target dirs
- List the skills group in rl help
- Correct codex session identity and picker cleanup
- Clear the codex picker entry when deleting a session
- Skip unreadable directories instead of aborting the scan
- Create the state dir before writing under it
- Name the triage outcomes by what they do and fix their order
- Surface Claude API envelope errors
- Require complete harvest responses
- Harden harvest publishing recovery
- Stop re-registering a transcript an agent recreated after archiving
- Make the archive and config-writing paths safe under failure
- Correct rl install --help and the finish skill's first step
- Keep the mode and follow the symlink when rewriting an agent config
- Report a malformed config even when the install is declined
- Guard the resurrected-stub unlink against an OS error
- Repoint editable installs when a workspace moves
- Carry a cached git root across a workspace move
- Align overview totals with triage
- Reinstall rl on just install-local instead of auditing
- Stop forcing a harvest on a session with nothing to keep
- Clarify claude-only refresh path and pi hook limitation
- Cap codex session-end hook timeout
- Count archived codex tokens in rl usage
- Keep moved sessions in the agent's resume picker
- Scrub QWEN_HOME and KIMI_CODE_HOME in tests
- Render pi conversations in export
- Preserve concurrent registry updates
- Verify cross-agent session preservation
- Harden session conversion lifecycle
- Clarify command ownership
- Eliminate session picker delays
- Resume converted claude sessions on the configured model
- Make resume --last see the session just left
- Remove the slow paths found in the performance review
- Count subagent, nested-run and forked-rollout spend correctly in usage
- Resolve clean code review findings
- Isolate reconciled registry snapshots
- Exclude Droid exec runs from session discovery

