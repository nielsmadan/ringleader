# Resume and fresh starts

`resume.py`, `picker/app.py`, `commands/resume.py`, `commands/start.py`: selecting a dormant
session or starting a fresh one, then handing the process to an agent through `launch.py`.

Contents: [selection](#selection-resumepy) · [picker](#the-picker-pickerapppy) ·
[resume command](#the-command-commandsresumepy) · [launchers](#launchers-launcherspy) ·
[fresh starts](#fresh-starts-commandsstartpy) ·
[native conversion](#native-conversion-_native-in-commandsresumepy) · [gotchas](#gotchas)

## Purpose

Three layers, split so the two interesting ones are testable without a terminal:

- **`resume.py`** — pure selection logic. Scope filtering, the fuzzy scorer, ranking, badges,
  and launch-directory resolution. No Textual, no disk, no subprocess.
- **`picker/app.py`** — the Textual TUI. Renders, filters, and **returns a `Choice`**. It never
  execs.
- **`commands/resume.py`** — argument parsing, validation, the handoff write, and launch
  dispatch. `commands/start.py` shares the final `launch.exec_agent` boundary for fresh starts.

The split exists because the process is replaced. Nothing may exec until Textual has released the
terminal, so the app returns a decision and the command carries it out.

## How it works

### Selection (`resume.py`)

`candidates(reg, scope=, cwd=)` filters `reg["threads"]` by `eligible` (a non-empty `sessionId` —
deliberately permissive) and `in_scope`, then sorts by `mtime` descending. `rank(threads, query,
haystack_of)` keeps the matches, best tier first and most recent first within equal scores; a blank
query is recency order. `haystack_of` maps a thread to its `Haystack` — the cleaned, lowercased text
`match()` reads, which `Haystack.of` lowercases and the constructor refuses to accept unlowered — and defaults to building one per call; the picker passes a cache instead.

`Scope` is `CWD` / `RECURSIVE` / `ALL`, compared as paths with directory-boundary awareness.
Deliberately **not** `projects.matches()`, which also matches git labels and roots — see
[sources.md](sources.md) for the same distinction in `slug.is_beneath`.

`score(query, text)` is a hand-rolled fzf-style subsequence scorer — no third-party dependency,
matching the reasoning in `namefilter.matches`. It scores **both** a left-to-right and a
right-to-left alignment and takes the better: a single-direction greedy scan is blind to a literal
run at the other end, which ranked an exact substring below a scattered match.

Four weighted ratios — consecutive run, word boundary, earlier first match, shorter text — sum to
at most `_MAX_SCORE`. That bound is load-bearing: `match()` adds `_TIER_BONUS = _MAX_SCORE + 1`
per tier, which is what guarantees a lower tier can never outrank a higher one regardless of query
length. From best to worst:

1. the name (title, suggested name, else AI title) equals the query;
2. the name starts with it;
3. every whitespace-separated query word is a substring of the name;
4. fuzzy: the query, spaces removed, is a subsequence of the name or of the project label
   (`gitProjectLabel`, else the project directory's basename), or a prefix of the session id;
5. blurb: every query word is a substring somewhere in the name, project label, AI title,
   `whatItIs`, `summary` or `lastPrompt`.

Subsequence matching stops at the short identifying fields on purpose. Run over a several-hundred
character summary, almost any three letters appear in order — on a real 1,935-session registry
`gvw` matched 731 sessions — so blurbs match by substring only. This deliberately reverses the earlier rule of "subsequence over
every field, permissive by design" in `docs/plans/2026-09-21-rl-resume-ledger.md`; do not restore it.

The picker's ranking is deliberately not `rl session search`'s (`search.py`: name, id, blurb tiers,
literal substring or glob). The picker is an interactive fuzzy filter that re-ranks on every
keystroke and tolerates typos and abbreviations; search is a scripted lookup that must return
only literal hits. Sharing a matcher would make one of them worse, so they stay separate.

`badges(thread, now_iso)` reports `filtered`, `snoozed`, `kept`, `finishing`, `harvested`,
`abandoned`, `drifted`, in that order.

`launch_cwd(thread, threads)` answers "which directory must the agent start in". Usually the
recorded `project`. For a session whose agent files transcripts by launch directory, where
`drifted()` finds the transcript under a different directory's slug, it scans `threads` for an undrifted
sibling filed in the same place and uses that sibling's cwd. **Pass the full thread list**, or
recovery silently falls through to the drifted directory.

### The picker (`picker/app.py`)

In name mode, `PickerScreen` shows `Header`, `Input#filter`, a refresh banner,
`Label#columns`, `OptionList#rows` (or `Label#empty`), and `Footer`.
`PickerApp` is a thin shell that pushes one on mount and exits with whatever it
dismisses, so `rl resume` behaves as before; a host app can push the same screen, where `escape`
dismisses `None` back to the screen below instead of quitting. The screen touches `self.app` only
to notify, push modals and check that the app is running. Its row renderer is `_render_rows`, not
`_render` (every `Widget` already has one). App-level queries resolve against the default screen,
so tests reach the picker through the `PickerScreen` on `app.screen_stack`.
The picker labels separate Last active (`mtime`, the source modification time) and Started
(`startedAt`, the first recorded timestamp or source creation timestamp) columns. Unknown starts
show `?`. The non-focusable refresh banner shows an animated glyph while a scan is pending.
The glyph changes even without color and stays still when Textual animations are disabled. The
animation timer stops on success, partial results, or failure; the labeled outcome stays visible.
Partial refreshes name the unavailable sources whose cached rows remain. Hosted pickers keep
showing refresh progress until the inbox scan finishes.
Source parser versions invalidate older caches once to populate start times.
For Claude Code, Droid and Pi, Started follows the first valid recorded timestamp, including
inherited history in copied transcripts. It does not measure when a fork was made.
The picker's structured `full_refresher` returns `Refreshed` on completion and raises on
failure; unavailable sources travel with the completed result.

The result list holds Rich text options, avoiding a widget per match. It keeps every result,
clips long rows with an ellipsis, and preserves the highlighted `(source, sessionId)` across
filtering, scope changes and refreshes. Filtering is debounced: each input change restarts a
`FILTER_DELAY` (120 ms) timer and only the last one renders. Row navigation, scope changes,
mode changes and `enter` run on the filter input's queue in keystroke order. On `enter` the
picker applies the filter and captures the selected row, or in transcript mode decides whether
to search, wait or resume. A render reuses three things: each thread's `Haystack` and each row's `Option` (its rendered text, per wall-clock minute) until a scan returns different threads (an identical rescan keeps them), held in one `_RowCache`, and one instance
of each slug-keyed source from `resume.slug_sources()` for the whole drift check. When the ranked
`(source, sessionId)` list, presence and the wall-clock minute are all unchanged, the option list is left
alone. `scripts/benchmark_picker.py` measures result replacement on a fixed workload.

The screen's `on_mount` renders **synchronously from the registry**, then starts an async Textual worker
which receives staged results through a queue from a daemon thread. Standalone `PickerApp`
runs `workspace_refresh()` first, publishes its result, then runs the full scan. Recursive
scope includes descendants; everywhere scope still prioritizes the launch directory. The full
result is published before the presence probe, so badge lookup cannot hold back new sessions.
With `--dry-run`, both stages update the displayed results without saving the registry. The
picker carries the last scan snapshot between stages and cycles, preserving unvisited rows
and reusing parsed sessions even when the disk registry remains unchanged.
It always scans on open, including when `lastScan` is recent. Only the async
worker touches widgets; cancelling it on exit drops late results and signals the thread to
skip any presence probe it has not started. The scan can outlive the UI, but cannot hold up
resume or process exit. Using Textual's `@work(thread=True)` here would put it in asyncio's
default executor, whose shutdown waits for running threads even after worker cancellation.

`ctrl+r` and `F5` request another refresh; `ctrl+t` widens to this tree and `ctrl+a` to
everywhere. Refreshes run serially and repeated requests during one cycle coalesce into one
rerun. The hosted picker forwards requests immediately to the inbox scan service, so a queued
scan survives leaving Resume. It polls the service's current attempt outcome on the UI thread;
the last usable snapshot remains separate from a failed attempt. It applies the current
generation and decision overlay when displaying the result. Failure keeps the latest
displayed rows; a failed workspace pass still proceeds to the full scan.
The inbox owns scan notifications, so its picker does not repeat the scan's delta note.

Presence comes from `PresenceClient.require_running_session_ids()`, matched on the
`(agent, session_id)` **pair** — presence names agents `claude` where the registry says
`claude-code`, so `agent_name()` maps between them, and an id colliding across two agents does not
produce a false badge. Any failure degrades to no badges and never fails the app, but the
picker keeps presence as `_live_ids: frozenset | None`, `None` meaning unknown (before the probe
lands, or after a failed one), and hands `ask_resume_choice` `contract.is_running(thread,
live_ids)` — `None` rather than `False` when unknown. Resume confirmation treats `None` as not
running; a move does not. The probe runs on its own daemon thread beside the scan, so a move
need not wait for a slow full scan; `_receive_refresh` returns once both have reported. The
hosted picker adopts the inbox scan's `live_ids` whenever a scan finishes, even one that failed.

`Choice(thread, target, threads, confirmed, action, name, placement, launcher)` is the result; quitting
exits `None`. `threads` is the registry the picker converged on, and `confirmed` records that the
user already answered the running-session modal, so the command does not ask a second time.
`action` is `resume` (default) or `fork` or `worktree`. `placement` (`resume.Placement`) is
`there` (default), `follow` (there, and the shell follows) or `here` — with `resume` that means
move the session here, with `fork` fork it into here. `AgentModal` returns an
`AgentChoice(target, action, launcher)`, with resume, fork, and worktree entries for the original
agent, then other-agent handoffs, then one row per configured launcher (`resume` action; the row
shows the launcher name and, dimmed, the command it runs). `launcher` reaches the command through
`Choice.launcher`. The modal half of choosing lives in
`ask_resume_choice(screen, thread, *, target, running, threads, cwd, known, action,
shell_wrapped)`, so any screen can reuse it from an async `@work` worker (it awaits
`push_screen_wait`). It computes `launch_cwd` once; when nothing is preset and
`launched_elsewhere(launch, cwd)`, `_ask_where` shows a `ChoiceModal` of `location_options`
(a closed `Where` literal: `there`, `follow`, `move-here`, `fork-here`, filtered by
`moves_sessions`, `forks_across_directories` and `running`). Choosing `follow` without the shell
function, or `move-here` with presence unknown, notifies and returns to the picker. `move-here`
returns at once; `fork-here` confirms a running session and always asks a name (a converted
fork takes a title in every agent); `there`/`follow` go on to `_ask_agent` — a preset target skips
the agent modal, a same-agent resume of a running session asks `ConfirmModal`, and a fork asks a
name only where the agent `names_forks`. `resume.CONVERTING_AGENTS` copies
`builtin_adapters().agents()` (a test pins the two) so the picker never imports the converter.
The exclusive `_choose` worker takes the row captured at submission and handles dialogs and
dismissal. The picker must still be the top screen before it can start or finalize a choice.

`AgentChoice`, `agent_row_text`, `AgentModal` and `ConfirmModal` live in `tui/modals.py` (and are
re-exported from `picker/app.py`) beside the other shared modals: `ChoiceModal[T]` (enter, digits
`1`–`9`, escape), `SnoozeModal(now)` (a `fuzzytime.parse_duration` input with an inline error) and
`AgentPickModal(title, agents)` (canonical source names in and out). Dialogs are centered and
content-height, bounded by the terminal size; the resume agent list scrolls in short terminals.
Each binds its own keys, because app bindings do not fire under a `ModalScreen`. `tui/rows.py:set_rows(option_list, rows,
keep=)` rebuilds an `OptionList` keyed by option id and restores the highlight — the kept key,
else the previous index clamped — since `set_options` resets it.

### Transcript mode (`picker/transcripts.py`)

`ctrl+f` (or `PickerScreen(content=True)`, from `rl resume --content`) swaps the name filter for
a slimetrail search, adding `Label#search-status` above the rows and a fixed-height
`Static#snippets` preview below them. `picker/transcripts.py` holds everything that does not
touch a widget: `begin()` picks the agents to read (or fails with no store), `request()` maps
the picker's scope to `SearchRequest.within`, `run()` turns slimetrail's failures into a
cleaned message (and a real timeout into `after_timeout`), `join()` joins an outcome to the
registry into `Found` — `(thread, match)` rows for resumable live sessions in scope, a count
filed `elsewhere` by registry project, and a count `unlisted` (archived or untracked) — and
`enter_action`, `status`, `empty_hint`, `row_detail` and `preview` decide what `enter` does and
what each label says. Key names reach those messages as `KeyHints` from the screen, which owns
the bindings. The `TranscriptSearch` seam carries the search, store detection, `index_absent`,
`start_index`, the runner factory and the clock, so tests drive the screen without a binary or
real time; `PickerApp`, `PickerScreen` and `InboxApp` all take it as `transcript_search=`.

One search runs at a time, as a `_Flight`: a `KillableRunner`, a ticker counting seconds in the
status line, and a daemon thread running `transcripts.run`. Its answer reaches the screen in a
`SearchLanded` message posted from the worker thread; `_search_landed` queues it behind submitted
keys. `_complete_search` rechecks that the flight is still current, then publishes the result and
its rows together.
`_cancel_search` (a newer search, `ctrl+f`, leaving, unmount) kills the runner. When a search
is abandoned rather than replaced and its flight began with no slimetrail index, it starts
`slimetrail index` there and then (`settle=0`, on the UI thread), because a killed search never
schedules slimetrail's own build and `rl resume` may exec the agent right after; a replacement
search leaves the build to whichever search is abandoned last. The last result is kept as
`Searched(query, result)`, where `result` is the outcome, the failure text, or `None` while it
runs, and `_found` caches its join so typing redraws only the status line; a rescan, `ctrl+t` or
`ctrl+a` re-joins it. A scope key searches again only when the scope changes (with the input
cleared, the last search's text).

### The command (`commands/resume.py`)

`cmd_resume` (and `cmd_inbox`, which hands it on through `run_intent(cwd_file=)`) pops
`RINGLEADER_CWD_FILE` with `shell.take_cwd_file` before anything else runs, so no child process
inherits it; it returns the path only for an empty regular file the user owns with one link, so
a stray exported value does not count, and `shell_wrapped` for the picker is whether it did. A
subcommand added to the wrapper's `case` list must pop the variable the same way. For `follow`, `_following`
wraps the `runner` and `launch` seams to `shell.record_launch_dir` the actual launch directory
(worktree or converted target included) just before exec — `O_NOFOLLOW`, regular, owned by the
user and still empty, else a warning and the launch goes ahead. `shell.init_script` prints the
`rl` function that creates the file, runs `command rl`, and `cd`s into what was written; it wraps
only bare `rl`, `rl inbox` and `rl resume`.

A `here` plan dispatches to `_place_here`. `_plan_here` accepts a move only where
`relocation.storage_follows(source)` — the same active-source decision the move makes.
`_move_here` refuses through `_move_refusal` — a running session, or no complete answer: its
`move_presence` seam is `require_complete_running_session_ids`, which treats an answer with
`problems` as unknown, and the refusal text is `revalidate.running_reason`'s — then calls
`relocation.relocate()` (shared
with `rl session relocate`: one `_storage()` decision picks rebind, relocate or registry-only,
and `planned_storage()` previews the same decision for `--dry-run`) and resumes in the current
directory. `_fork_here` calls the `native_fork` seam (`portability.native_resume.native_fork`,
typed by the `NativeForker` protocol) with `workspace=` the current directory and `title=` the
chosen name; a published fork launches through `_launch_published`, shared with `_native`,
which reports a launch failure with the retained identity and a resume command.

Worktree choices dispatch through `worktrees.py` after Textual releases the terminal. The
resume action is conversation fork plus separate checkout; native naming, setup, base revision,
and cleanup remain with each harness. Claude, Codex, and Droid receive native CLI flags.
OpenCode v2 uses its API, obtains the project ID from the source session, and waits for
`session.move` to become visible before launch, bounding each poll by the remaining deadline.
Preparation returns the created session identity separately from launch argv. Its returned
fork is registered by partial reconciliation without advancing scan clocks, resolving Git
identity at the new checkout. Pi uses a persistent Git checkout and an
absolute transcript path so cwd-scoped lookup cannot choose another session.

The `--worktree` flag supplies the action to the picker before selection, so it asks only for
the session and never shows a contradictory resume/handoff menu or live-resume confirmation.
The fallback name is generated at the command boundary and passed into planning. Native argv
comes from `SessionLaunchingSource`; worktree code adds the native flag without duplicating
the harness's fork syntax.

Preparation checks required harness CLI capabilities before mutations. Dry-run performs Git
inspection only; it does not contact OpenCode's server. Partial failures retain checkout/session
resources and report their known identities, including when OpenCode preparation is cancelled
with Ctrl+C (exit 130). A launch failure cannot trigger cleanup because the harness may
already have written work. No exit-time cleanup runs after exec.

`--last` prints flushed status lines to stderr before loading the registry, refreshing,
checking live sessions, and launching the agent. Refresh completion includes elapsed time;
the launch line includes total ringleader preparation time. A missing scan baseline or an
empty scope announces the full scan. Dry runs show refresh progress but skip presence and launch.

Validates, then execs exactly once. Order matters — every check runs before any side effect,
because after `execvpe` there is no recovering:

1. resolve the target agent name (`claude` → `claude-code`)
2. resolve the session — `--last` takes the newest candidate in scope, an exact id (bare, or
   qualified as `<source>:<sessionId>`) or an unambiguous prefix of at least four characters
   skips the picker, and anything else pre-fills
   it. Both non-interactive paths earn one scan on a miss, then refuse; neither falls back to the
   picker. `--last` also rescans its scope *before* choosing, through `refresh.scoped_refresh`
   (see [scanning and refresh](scanning-and-refresh.md#refresh)): the session just left is the
   likeliest answer and the one a registry scanned earlier lacks, while a full scan costs ~20s on
   a large machine. The baseline is each source's entry in `sourcesScannedAt`, not `lastScan`,
   because memory scans advance `lastScan` without looking at a session. An empty scope earns
   a full scan only if the rescan was not already one
3. resolve and verify the launch directory
4. check the binary is on `PATH` — before the render, so a missing binary costs nothing
5. **same agent**: select the source’s `resume_argv` or `fork_argv`. Resuming asks if presence
   reports it already running; forking creates a separate session without that confirmation.
   Then `os.chdir(dir)` + `os.execvpe`.
   **`--to` a different agent**: try `_native()` first (below); only on refusal does it fall
   back to steps 6–7 below, after asking
6. render the Markdown handoff transcript
7. ask, if presence reports the session already running and the target is its own agent (never
   reached for a cross-agent handoff, which starts a new session)
8. write the transcript; `os.chdir(dir)`; `os.execvpe(argv[0], argv, environ)`

The running-session guard lives here rather than only in the picker, because `rl resume <id>` and
`rl resume <id> --to <its own agent>` never construct one. A probe that cannot answer
(`PresenceUnavailable`) degrades to not asking, never to "nothing is running".

### Launchers (`launchers.py`)

A launcher is a named agent plus extra argv from the `launchers` object in `config.json`
(`rl config launcher add|list|remove`). `launchers.py` is pure: `parse()` validates each entry
on its own and returns the good ones plus one problem string per bad one, so a bad entry never
hides the rest. `launcher()` refuses a name that is an agent's canonical or display name, NUL
bytes, and any flag that picks the session, its store or the model provider, which rl sets
itself: `resume.launcher_agents()` collects each agent's dash flags from its own
`resume_argv`/`fork_argv`, and `EXTRA_MANAGED_FLAGS` adds the rest, with attached short forms
(`-pwork`) and Codex `-c`/`--config` values naming `model_provider`, `model_providers.*` or
`profile` caught too.

`resume.saved_launchers()` loads them for `rl resume` and `rl start`, which print each problem
as a warning (an unreadable `config.json` drops all launchers with one warning) and carry on.
The inbox parses `config.launchers` once with `resume.configured_launchers()` and toasts the
problems whenever it opens a resume menu.

The launcher travels with the decision: `AgentChoice.launcher` → `Choice.launcher` →
`_Pick.launcher`, or `--to <launcher>` through `_requested_target`, which resolves a launcher
name before agent names. `_resolve` applies it last through `_launched_with`, which refuses a
launcher whose agent is not the plan's target, rewrites `_Plan.argv` with
`launchers.with_args`, and keeps the args in `_Plan.launcher_args` for the native path
(`_launch_published` and `_report_native` apply them to the converted target's launch).
`with_args` appends after the agent's own args (before any `--`), so a launcher's
`--model` overrides a default rl added, such as Claude's `--model default` on a converted
session. A launch that carries a prompt (Markdown handoff, digest start, `prompted=True`) gets
them right after the executable instead, because the prompt may be a bare positional,
`--prompt TEXT` or `-- TEXT`. Launchers never apply to fork, worktree, move-here or fork-here,
and the JSON contract does not carry them.

### Fresh starts (`commands/start.py`)

`rl start <agent>` resolves the required agent name, alias or launcher name and launches in the
current cwd; a launcher's args are appended to the fresh argv (and to the worktree argv).
With no arguments it prints help. It calls the source's promptless `launch_argv()` and the shared
`launch.exec_agent`, which changes directory, flushes stdout and stderr, and replaces the
process with the inherited environment. This path needs no registry, picker, scan, presence
lookup, or source session.
Explicit opening prompts remain available to the seeded-handoff path.

`--worktree` uses the same `worktrees.plan` and `prepare` seam as resume. A plan with
`session_id=None` starts fresh; a string identifies an existing conversation to fork. Claude,
Codex, and Droid add `--worktree` to the fresh launch argv and retain native ownership. Pi
creates the same persistent Git checkout as the resume path, then launches bare `pi`; it needs
neither a transcript nor the CLI's `--fork` capability.

For a fresh OpenCode session, `_project_id` calls `location.get` with an explicit
`location[directory]` query parameter. It reads `project.id`, passes it to
`worktree.create`, and launches bare `opencode` in the returned directory. Only the existing
session path calls `session.fork` and `session.move` and reconciles the returned fork into the
registry. Fresh starts leave session creation and later discovery to the agent and scanner.

`--dry-run` prints the argv and ownership plan. Worktree previews inspect Git but skip harness
help and OpenCode API calls; native destination, setup, and cleanup therefore remain governed
by the harness at launch. A missing binary is reported without preventing the preview. Real
preparation and launch failures retain any created worktree. Ctrl+C before launch exits 130;
Pi reports its planned checkout path, and OpenCode reports any resource identity already
returned by its API. Once exec succeeds, the harness handles cancellation.

### Native conversion (`_native()` in `commands/resume.py`)

`--to <agent>` without `--markdown` calls `portability.native_resume.native_resume()` — the same
`ConversionService` that backs `rl session convert`/`fork` — before ever considering the
Markdown fallback:

1. an already-converted, still-**active** target for this source+target pair is reopened
   directly, skipping the version gate below (reopening writes nothing, and requiring
   verification to reopen a session the agent already owns would block every resume after an
   agent update); an archived/deleted/missing one is forked fresh instead, and later resumes
   reopen that fork. Reopening needs the prior conversion to match the current source snapshot
   (so a source that gained turns converts anew), `PORTABLE_TRANSFORM_VERSION`, target store and
   workspace, writer profile and title, and to belong to the same `--registry`
2. otherwise, `inspect_target()` checks whether the installed target version is pinned or
   already self-verified on this machine. If not, and the session is interactive, it runs the
   agent's offline self-verification harness (`verify.workflow.verify_and_record`, the same
   workflow as `rl doctor --verify-conversion`) and records the result
   in `verified-targets.json` before retrying; non-interactively (scripted, `--dry-run`) it
   either reports `would-verify` or refuses. When the harness itself fails, `_native` and
   `_fork_here` pass `confirm_unverified=_unverified_confirmer()`, which asks "Self-verification
   of <agent> <version> failed. Convert to it anyway?" on a TTY outside an agent session; yes
   converts Claude Code, Pi or Droid under an in-memory `user-override` record (see
   [session portability](session-portability.md#self-verification)), no falls through to the
   Markdown-handoff offer
3. the conversion publishes through the normal journal (`operations/`), and the launch
   constructed from the fresh (or reopened) target replaces steps 6–7 above

Only `PreservationError` (including `NeedsVerification`) and I/O errors before publication are
refusals that offer the Markdown fallback; any other exception is a conversion failure. The
launch request sets a native root variable (`HOME`, `XDG_*`, `TMPDIR`, `CLAUDE_CONFIG_DIR`,
`CODEX_HOME`, `PI_CODING_AGENT_DIR`, `FACTORY_HOME_OVERRIDE`, `OPENCODE_DB`) only when the
recorded root differs from what the agent resolves from the inherited environment — Claude
names its keychain item after `CLAUDE_CONFIG_DIR` whenever it is set, so exporting an unset one
would log the user out.

`--dry-run --to <agent>` prints which of these branches would fire (`would-verify`,
`would-convert`, `reused`, `forked`, or `refused` with what the fallback would do) and launches
nothing, the same contract as the same-agent dry run.

Cross-agent continuation therefore has two layers: `_native()`'s native conversion, with the
`_fallback()` seeded Markdown handoff only reached on refusal or explicit `--markdown`.
[ADR 0013](../decisions/0013-native-conversion-behind-resume.md) records why conversion comes
first; [ADR 0011](../decisions/0011-seeded-handoff-over-native-conversion.md) still governs the
fallback itself.

`runner`, `picker`, `which`, `refresher`, `scoper` and `presence` are all injectable, so no test execs,
chdirs or prompts the test process.

## Key entry points

- `resume.candidates`, `resume.rank`, `resume.launch_cwd`, `resume.badges`
- `resume.agent_name` / `resume.source_name`, `resume.launchable_agents` — shared by the picker
  and the command
- `picker.app.PickerScreen`, `picker.app.PickerApp`, `picker.app.Choice`, `picker.app.row_text`,
  `picker.app.ask_resume_choice`, `picker.app.location_options`
- `resume.launched_elsewhere`, `resume.moves_sessions`, `resume.forks_across_directories`
- `shell.take_cwd_file`, `shell.record_launch_dir`, `shell.init_script`; `relocation.relocate`
- `tui/modals.py`, `tui/rows.py:set_rows`
- `picker.transcripts.TranscriptSearch`, `picker.transcripts.join`, `picker.transcripts.enter_action`
- `commands.resume.cmd_resume`
- `commands.start.cmd_start`, `launch.exec_agent`, `worktrees.plan`, `worktrees.prepare`
- `launchers.parse`, `launchers.with_args`; `resume.saved_launchers`, `resume.configured_launchers`,
  `resume.launcher_agents`
- `tui/keys.py:nav_bindings(priority=)` — the ctrl+j/ctrl+k motions every ringleader TUI carries

## Gotchas

- **`ctrl+a` and `ctrl+k` collide with the focused `Input`.** Textual binds `home,ctrl+a → home`
  and `ctrl+k → delete_right_all`. Without `priority=True` the user's "move up" key deletes the
  rest of their query. That is why `nav_bindings` takes a `priority` flag rather than being a
  constant. The picker's priority bindings sit on the `PickerScreen`, so a modal pushed above it
  takes them out of the binding chain and keeps its own keys.
- **Row text is `rich.text.Text`, not `str`.** Session names contain brackets —
  `rl config filter add '[cadet-city]*'` is the documented example — and a `Label` markup-parses a
  `str`, silently eating `[cadet-city]` and raising `MarkupError` on `[/]`.
- **`ctrl+f` and `enter` each carry two bindings.** `check_action` enables one per mode, so the
  footer names what the key does now (`transcripts`/`names`, `resume`/`search`; `resume` is
  shown disabled while a search runs), and the screen calls `refresh_bindings()` when the mode or
  the typed text changes. The status and empty
  labels are `markup=False`, since they quote the query.
- **The deferred re-render must check the app is alive.** The scan runs behind an interactive
  picker, so the user can quit or choose before it lands; an unguarded callback then renders
  against a torn-down screen.
- **`launch_cwd` needs the registry the picker converged on**, which only the picker can hand
  over. Textual's shutdown cancels the scan worker without joining its OS thread, so `App.run()`
  can return before the scan has persisted anything; reading the registry back off disk is a
  fallback for a `Choice` that carries no list, not the answer.
- **`--dry-run` writes nothing**, including the handoff transcript. It still renders, so render
  failures are still reported, and prints the path as `would write:`.
- **`handoffs/` shares the archive retention clock.** An unscoped `rl prune --delete`,
  `rl roundup` and `rl retention --apply` remove `handoffs/*.md` older than `archive.delete_after`
  (default `12mo`); at `0` nothing removes them. Files are
  written `0o600` and the directory is created `0o700`, because they are full conversations and
  its listing alone names which sessions were handed off and when.
- **A compacted session resumes from its digest, not its transcript.** Once its originals are
  removed, `_digest_pick` finds the digest, refuses `--fork`, `--worktree` and `--markdown`, and
  `_digest_plan` launches the agent fresh with a prompt to read the file; no conversion or
  handoff is written. See [compaction.md](compaction.md).
- **Self-verification only runs interactively.** `--to <agent>` on an unverified target version
  calls out to `rl doctor`'s harness machinery (`allow_verify=_interactive()`); a non-interactive
  or `--dry-run` invocation reports `would-verify` instead of running it, so a script never blocks
  for a minute on a terminal it cannot write to.
  The convert-anyway prompt after a failed harness is stricter still: it also needs no agent
  session in the environment, so an agent driving `rl` through a pty never answers it.
- **Launcher args are printed.** `--dry-run`, `rl config launcher list` and the agent
  menu all show them, so a launcher must not carry a secret; put keys in the environment.

## Why

The fuzzy filter is hand-rolled rather than a dependency because `textual` is the package's only
runtime dependency and `namefilter.py` already set that precedent deliberately.

Cross-agent continuation tries a native conversion first and only falls back to a *seeded
handoff* — the target reads a Markdown export and starts fresh — when conversion refuses or
`--markdown` asked for it directly. [ADR 0011](../decisions/0011-seeded-handoff-over-native-conversion.md)
records why the seeded handoff exists at all; [ADR 0013](../decisions/0013-native-conversion-behind-resume.md)
records why native conversion now comes first.

## Related

- [features/resuming-sessions.md](../features/resuming-sessions.md)
- [sources.md](sources.md) — `SessionLaunchingSource`, the `launches_sessions` capability
- [inbox.md](inbox.md) — the other Textual TUI, and the `check_action` precedent
- [registry.md](registry.md)
