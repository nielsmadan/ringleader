# Session portability internals

`portability/` is independent of cheap `sources/` discovery and metadata parsing.
`adapters.py` binds deep readers, native writers, launchers, roots, optional identity
allocation, native name-index operations, and DB registration, for Claude Code,
Codex, OpenCode, Pi, and Droid. Command handlers resolve capabilities; they do not
branch on native transcript formats.
See [the preservation decision](../decisions/0012-preserve-native-session-semantics.md)
and [its native-conversion amendments](../decisions/0013-native-conversion-behind-resume.md)
for the model, publication, concurrency, and self-verification tradeoffs.

## Detached Pi checkpoint handoff

`rl session fork-checkpoint` takes an exact, out-of-band Pi native UUID and SHA-256
for a sealed, detached v3 JSONL. The producer selects a completed turn and owns
staging. File safety checks do not prove that the bytes came from the selected
session. Do not pass an actual Pi store or use this interface to capture a session.
Use canonical absolute directories without symlinks, and a relative `.jsonl` under
`--source-home`. The file must be a regular file owned by the caller, with one link.
Both destination directories must already exist. Use separate, caller-controlled source,
destination home, and operation directories. The destination cwd must be outside source
staging. Directory identity checks include physical ancestors on case-insensitive volumes.

```sh
rl doctor --verify-conversion pi --verified "$verification_file"
rl session fork-checkpoint \
  --source-home "$detached_staging" --source-file completed-a.jsonl \
  --source-agent pi --source-id "$native_uuid" --source-sha256 "$checkpoint_sha256" \
  --destination-home "$pi_agent_dir" --destination-cwd "$workspace" \
  --destination-provider "$provider" --destination-model "$model_id" \
  --operation-id "$operation_id" --operations "$journal_dir" --verified "$verification_file"
```

The fork carries a full working session: tool calls and results, images, custom messages,
branch summaries and compactions. It reads and writes through the ordinary Pi adapter and
`ConversionService`. `pi_checkpoint.py` adds the rules for the sealed copy, the destination
model and the installed Pi; `pi_history.py` puts rows that the ordinary reader refuses into the
form in which Pi sends them to the model.

**Pi must be verified again after every update.** The record binds a digest of the `pi`
executable on `PATH` and of the package files it runs, so an updated Pi refuses with
`unsupported_writer` until `rl doctor --verify-conversion pi` has passed for it. The same holds
after a Ringleader build that changes the conversion code. There is no fixed version. The check
lets the installed Pi write a session offline, forks it, and compares the fork's next request
with the one that Pi sends when it continues the copy itself. If only that case fails,
conversion stays verified, `rl doctor` prints why, and this command refuses.

`--destination-home` is exactly `PI_CODING_AGENT_DIR`; no suffix is added. The
writer publishes into its `sessions/` directory, with receipt registry state
under `.ringleader-checkpoints/`. The explicit caller-owned operation directory
and 32 lowercase hex operation ID form the retry key. Keep the same namespace
on retry; that includes retries against a different destination, which conflict.
A matching retry checks the existing child against its receipt; missing, edited,
or retired children are never silently recreated. Retry the creation step before
launch: once Pi appends to the child, the creation receipt no longer matches. This command
never launches Pi, loads model configuration or checks credentials.
There are no default stores, fuzzy IDs, or writer fallbacks.

### Pi input

- The copy holds the session's unedited bytes from offset 0, with all branches, through the
  newline of its last row. That row is a `message` row with `role` `assistant`, `stopReason`
  `stop`, answer text and no tool call. Anything else refuses with `unfinished_turn`, and so
  does a tool call in the last turn without a result.
- The active branch is the chain of parents of that last row. Other branches are left out.
- The file mode is exactly 0400 and the size at most 128 MiB. No staging path component may
  be `.pi` or `sessions`.
- The provider and the complete model ID are exact, and both are bound to the operation.
- Content the Pi reader refuses in an ordinary conversion refuses here with
  `unsupported_history`, apart from the rows below. That includes unfamiliar row types, a
  tool call that is answered only after a later message, and a compaction with no message
  before it.

How the fork treats rows that Pi itself treats specially:

| Row | In the fork |
|---|---|
| shell command (`!`) | the user text that Pi sends for it; it no longer looks like a shell command in Pi |
| shell command kept from the model (`!!`) | left out |
| aborted or failed turn | left out, as Pi does when it sends the history |
| completed answer with an error text | the answer stays, the error text goes |
| tool call without a result in an earlier turn | Pi's own result `No result provided` |
| failed tool result with an image | kept, with the image |
| custom message, also a hidden one | kept, with its type, and hidden if it was hidden |
| context edit | applied: the fork holds the edited text, and the last edit of an entry counts |
| context edit that removes the summary of the latest compaction | refused with `unsupported_history` |
| compaction | kept, with the history before it |
| compaction inside the range that a later one keeps | its summary is left out, because Pi ignores it; the messages stay |
| context edit in a compacted session, if it changes what follows the summary or was kept | the fork holds only what the model sees: summary, kept messages and later turns. `omitted_setup` then names `summarized_history` |
| OpenAI item ID in a tool call ID (`call_…\|fc_…`) | dropped: OpenAI refuses it without its reasoning item |
| token usage | zero, marked by `ringleaderCheckpoint.importedUsage` in the header; the original turns are not charged to the fork |

### Pi result

Success (exit 0) is one JSON object with `version: 1`, `status: "created"` or
`"already_created"`, `operation_id`, `harness: "pi"`, `session_id`,
`destination_home`, `cwd`, `native_path`, `destination_provider`, `destination_model`,
`omitted_setup` and `hidden_context`. The new session's title is `Fork of <source UUID>`.

- `omitted_setup` names what was left out: `reasoning`, `system_prompt`, `session_settings`
  (model and thinking level changes), `title`, `other_branches`, `failed_turns`,
  `error_details`, `excluded_commands`, `edited_messages` (their text before the edit),
  `superseded_summaries`, `summarized_history` (messages before a compaction that had to become
  ordinary history), `extension_state`, `labels`, `usage_records`, `message_details` (fields
  that the model never sees, such as provider metadata, signatures and tool result details)
  and `session_records`. `system_prompt` is always listed: the fork never holds the source's
  recorded prompt.
- `hidden_context` lists the hidden messages in the model's context, as `kind` and `count`. The
  kind is `custom_message:` and the type that the extension gave it. A type that does not look
  like an identifier is listed as `unrecognized`.

Refusal (nonzero) is `{ "version": 1, "status": "refused", "error": {
"code": "…", "message": "…" } }`. Branch on `code`, not the explanatory
message: `invalid_request`, `unsupported_harness`, `unsafe_path`, `unsafe_source`,
`source_changed`, `source_identity_mismatch`, `unfinished_turn`, `unsupported_history`,
`unsupported_writer`, `writer_changed`, `operation_conflict`, `operation_discarded`,
`cleanup_failed` or `publication_failed`.

The fork uses the [private journal](#private-journal-and-recovery): retries, discarding, and
what a forced end can leave behind are described there.

An operation that an earlier version of this command started for Pi has no private journal. Its
ID refuses with `operation_conflict`, and so does a discard. The message says whether its session
was published, may exist, or was never published. Look for the session in the destination before
you fork again with a new operation ID, or the conversation can end up there twice. The message
also names the two places that can still hold a copy of the conversation: the operation's folder,
and a `.pending` file in the destination. Both are described for
[Codex](#detached-codex-checkpoint-handoff).

### Pi launch

```sh
cd "$cwd" && PI_CODING_AGENT_DIR="$destination_home" pi --session "$native_path"
```

- The fork records the destination provider and model as its last model selection, and Pi starts
  with them. `--provider` and `--model` may be passed as well. Before launching, confirm that
  the exact pair is usable in the destination's model catalog, or Pi selects another model.
- Text such as "you are a fork" belongs in `--append-system-prompt`. Pass it on **every**
  launch: each request carries the text of the launch that sends it, also after a compaction,
  and a launch without it sends none.

On a Mac Studio, a synthetic 128 MiB session with 42,000 rows and 15 compactions forked in about
27 s with a peak of 1.8 GiB of memory. Both grow with the size and the number of rows.

## Detached Codex checkpoint handoff

`rl session fork-checkpoint --source-agent codex` takes the same flags, result,
refusal shape, path rules and retry key as the
[Pi handoff](#detached-pi-checkpoint-handoff). It is verified for Codex 0.179.0
only. This version gate is separate from the pinned versions `rl session convert`
and `fork` accept.

The producer's artifact is the leading bytes of a native paginated rollout, from
offset 0 through the newline of a successful turn's `task_complete`. The file rules are
those of Pi, except that any read-only mode is accepted and the size is at most 16 MiB. No
staging path component may be `.codex`, `sessions` or `archived_sessions`. Pass the native
thread UUID and the artifact's SHA-256 out of band. Nothing here captures or stages that
artifact, and the writer has not been checked against a capture from a running agent session.

Every turn in the prefix must be exactly one authored text input and one successful
text answer. A turn with reasoning, a tool call, an image, compaction, an error or an
abort refuses the whole checkpoint, as do forked or subagent history and any row or
context kind the writer does not list. A turn in which the model returned reasoning
or used a tool is therefore refused. The harness context Codex generates (permissions, skills,
base, multi-agent and deferred-tool instructions, `AGENTS.md` and environment
context) is omitted and reported by category, as is per-turn bookkeeping. The child
takes its instructions from the destination configuration and project.

```sh
rl doctor --verify-conversion codex --verified "$verification_file"
rl session fork-checkpoint \
  --source-home "$detached_staging" --source-file completed-a.jsonl \
  --source-agent codex --source-id "$native_uuid" --source-sha256 "$checkpoint_sha256" \
  --destination-home "$codex_home" --destination-cwd "$workspace" \
  --destination-provider "$provider" --destination-model "$model_id" \
  --operation-id "$operation_id" --operations "$journal_dir" --verified "$verification_file"
```

`codex` on `PATH` must be the executable that passed verification, byte for byte;
the record and the operation both bind its digest. On 0.179.0 Codex verification runs
an extra checkpoint fork case. If only that case fails, verification still passes for
conversion, `rl doctor` prints why, and this command refuses with `unsupported_writer`.
`--destination-home` is exactly
`CODEX_HOME`, already initialized by Codex 0.179.0: its `state_5.sqlite` must have
the verified schema and a completed backfill, otherwise the command refuses with
`unsupported_destination`. `CODEX_SQLITE_HOME` and `sqlite_home` overrides refuse
too. To find them the writer reads `config.toml` in the destination home, `/etc/codex`
and `.codex/` in the destination cwd and its ancestors.

The child is a new thread: a rollout under `sessions/`, a name in
`session_index.jsonl`, and a `threads` row carrying the destination provider and
model. Launch it only after a success result, with the returned home and cwd:

```sh
CODEX_HOME="$codex_home" codex resume "$session_id" -m "$model_id" -c "model_provider=$provider"
```

Codex refuses an unconfigured provider before sending anything. It only warns about
an unknown model and sends the request anyway, so the consumer must check the exact
model against the destination catalog first.

After an interruption, retry before anything else touches the destination home.
Codex indexes a rollout that has no row, without a model; a retry claims that row
while the rollout is still the published bytes. Resuming a half-published child
instead records the configured default model and appends to it, after which the
operation can no longer succeed. As with Pi, a retry after the child has run turns
returns `operation_conflict`.

**Leftover files after a forced end.** Always retry with the same bound inputs and
`--operation-id` first, before deleting anything and before Codex touches the destination
home. If the process is killed (for example with `SIGKILL`), these owner-only files and folders
can remain — unlike the [private journal](#private-journal-and-recovery) of Claude and Pi forks,
Codex uses the ordinary journal and keeps the projected conversation in `artifacts.json`:

- `.initializing-<random>/` in `--operations` (`0700`): staging folder created while
  initializing the operation directory. If killed before the atomic rename, it holds
  `operation/` (`0700`) with `journal.json` (`0600`, metadata) and `artifacts.json`
  (`0600`, contains the projected conversation text); if killed right after the rename,
  the folder is empty. Retries ignore it, and neither `rl doctor --operations` nor
  `rl data transaction list --operations` shows it. It stays indefinitely until deleted
  by hand; it is safe to delete once no `rl` process is using `--operations`.
- `<operations>/<operation_id>/` (`0700`): holds `journal.json` (`0600`, metadata) and
  `artifacts.json` (`0600`, contains the projected conversation text). While the
  operation is unfinished (`prepared` or `running`), both `rl doctor --operations` and
  `rl data transaction list --operations` list the operation ID. After a retry completes
  it, `rl doctor` drops it and `rl data transaction list` reports `complete`, while
  `artifacts.json` remains indefinitely until the operation directory is removed (or
  rolled back with `rl data transaction rollback` before external visibility).
- `.ringleader-<operation_id>-<index>.pending` (or `...-<token>.pending` on a retry
  generation) beside the target rollout under
  `<destination-home>/sessions/YYYY/MM/DD/` (`0600`; parent directories `0700`): holds
  the converted conversation text once writing starts, or is empty (0 bytes) if killed
  immediately after creation before its inode was journaled. Neither `rl doctor` nor
  `rl data transaction list` prints the `.pending` filename (they show only the
  unfinished operation ID while `running`). On retry with the same operation ID, a
  recorded `.pending` file is reused to finish linking and then unlinked; an empty
  `.pending` file created before its inode was recorded cannot be proved owned, so retry
  abandons it (recording its path in `journal.json`'s `abandoned_private`), publishes
  through a new `-<token>.pending` file, and leaves the empty file behind indefinitely.
  Never delete a `.pending` file before retrying — removing a recorded `.pending` file
  before the target is linked causes retry to refuse (`publication_failed` or
  `operation_conflict`). Delete any remaining `.pending` file only after retry succeeds
  (`complete`), or after you decide not to retry and no `rl` process is running.

## Detached Claude Code checkpoint handoff

`rl session fork-checkpoint --source-agent claude` takes the same flags, refusal shape,
path rules and retry key as the [Pi handoff](#detached-pi-checkpoint-handoff). Like that one
it carries a full working session, with tool calls and results, images and compactions, and
reads and writes through the ordinary Claude adapter and `ConversionService`. `claude_checkpoint.py` adds only the rules for the sealed copy, the
destination model and the installed executable.

```sh
rl doctor --verify-conversion claude --verified "$verification_file"
rl session fork-checkpoint \
  --source-home "$detached_staging" --source-file completed-a.jsonl \
  --source-agent claude --source-id "$native_uuid" --source-sha256 "$checkpoint_sha256" \
  --destination-home "$claude_config_dir" --destination-cwd "$workspace" \
  --destination-provider anthropic --destination-model "$model_id" \
  --operation-id "$operation_id" --operations "$journal_dir" --verified "$verification_file"
```

**Claude must be verified again after every update.** The record binds the SHA-256 of the
`claude` executable on `PATH`, so an updated Claude refuses with `unsupported_writer` until
`rl doctor --verify-conversion claude` has passed for it. The same holds after a Ringleader
build that changes the conversion code. There is no fixed version. The check writes a real
session offline with a tool, reasoning, a compaction and hidden messages, forks it, resumes
the fork and compacts it. If only that case fails, conversion stays verified, `rl doctor`
prints why, and this command refuses.

### Input

- The copy holds the transcript's unedited bytes from offset 0 through the newline of the
  last row of a completed turn. That row is an `assistant` row of the main session with
  `stop_reason` `end_turn` and answer text. Anything else refuses with `unfinished_turn`.
  Claude writes `end_turn` on the row of every block of its final answer, so a cut between
  two text blocks cannot be detected; the producer must choose the last one.
- The file mode is exactly 0400 and the size at most 128 MiB. No staging path component may
  be `.claude` or `projects`.
- The provider is `anthropic`: Claude takes its provider from the environment, not from the
  transcript. The model is an exact ID starting with `claude-`, optionally ending in `[1m]`.
  Aliases such as `opus` refuse because their meaning changes.
- Content the Claude reader refuses in an ordinary conversion refuses here with
  `unsupported_history`. That includes a `content-replacement` row that replaces something
  and a failed tool result that holds an image.

### Result

The fields are those of the Pi handoff with `harness: "claude-code"`. The new session's title is `Fork of <source UUID>`.

- `omitted_setup` names what was left out: `reasoning`, `system_prompt`, `request_records`,
  `generated_context` (reminders Claude writes again itself), `subagent_messages`,
  `file_history`, `session_settings`, `session_records`, `title` and `unrecognized_records`.
  `system_prompt` is always listed: the fork never holds the source's recorded prompt.
- `hidden_context` lists the hidden harness messages that were kept, as `kind` and `count`.
  Nothing is filtered by its text. A kind whose name does not look like an identifier is
  listed as `unrecognized`.

### Launch

```sh
cd "$cwd" && CLAUDE_CONFIG_DIR="$destination_home" claude --resume "$session_id" \
  --model "$destination_model" --system-prompt-snapshot off --append-system-prompt "$notice"
```

Pass all of these on **every** launch and resume, not only the first:

- `--append-system-prompt`: text such as "you are a fork" is not part of the transcript.
  With snapshots off, each request carries the notice of the launch that sends it, before
  and after a compaction. A launch without the notice sends none.
- `--system-prompt-snapshot off`: with snapshots on, Claude keeps sending the text of the
  first resume until a compaction and then records whatever the current launch passed. If
  that launch passed no notice, it is lost, and later launches did not restore it.
- `--model`: Claude does not check the name before it calls the API, so the launcher must.
  The last answer carries the destination model as a fallback, but Claude silently replaces
  an unknown fallback with its default.

### Private journal and recovery

Session content can hold anything a tool printed, so Claude and Pi forks use
`PrivateConversionService` (`private.py`), which any checkpoint writer can use by returning
a `PrivateProjection`. Ordinary conversions keep their full copy in the journal as before.

- `journal.json` and `receipt.json` hold IDs, digests, sizes, paths and kinds. They are
  written before any content.
- `artifacts.json` holds the converted session, never the raw source. It is deleted once
  the published file has been checked by inode, size and digest. `created` is returned
  only after that.
- Refusals name an error type and a function in our code, never the message of the
  underlying error, which may quote the session. `last_error` holds the type only.

A repeated command finishes an interrupted fork and returns `already_created`. If the copy
was not yet stored it converts again. A repeat may use a new sealed copy of the same bytes.
Once the agent has added to the child, a repeat returns `operation_conflict`.

Further refusal codes: `cleanup_failed` means that the session exists but its private copy
could not be deleted; fix access to the folder, then repeat the command or discard.
`operation_discarded` means that the ID was discarded.

`rl session fork-checkpoint-discard --operations PATH --operation-id HEX32` ends an
operation:

| State | Result |
|---|---|
| never started, or not published | `discarded`; the private copy is deleted and the ID blocked |
| session visible but unfinished | `discarded`; the session stays, its ID and path are returned |
| finished | `already_created` with the fork's receipt; the session stays |
| repeated | `already_discarded` |
| ordinary or Codex operation, or a Pi fork that an earlier version started | refused with `operation_conflict` |

The operations directory must exist. Pass the same one as for the fork: with another folder
the answer is `discarded` too, because an ID can be blocked before its first use, and the
copy stays where it is. `unverified_files` lists files that the journal cannot prove to be
its own; they are left alone. If the journal cannot be read, the private copy is still
deleted and the ID blocked, and the list also names the session if one exists at the
recorded path. A crash at the moment such a file is created can leave one, and it is then
empty. `discard_failed` means: repeat the command; if the copy could not be deleted, the
message names its folder.

`rl data transaction resume` and `rollback` refuse these operations. With `--operations`,
`rl doctor` and `rl data transaction list` show the command that ends an unfinished fork, or
a finished one whose copy is still stored. A discarded operation disappears from both once
no private file of it is left. If `unverified_files` names a `.pending` file, delete it by
hand and repeat the discard; it can hold the converted session. A forced end during
directory initialization can also leave an
`.initializing-<random>/` folder (`0700`) in `--operations` holding at most
`operation/journal.json`, `operation/receipt.json`, or `operation/discarded.json`
(`0600`) — never `artifacts.json` or conversation text; retries and `rl doctor` /
`rl data transaction list` ignore it, and it stays until deleted by hand once no `rl`
process is using `--operations`.

On a Mac Studio, a synthetic 127 MiB session with 15 compactions forked in about 11 s with
a peak of 1.0 GiB of memory.

## Self-verification

`verification.py` accepts a target version against each adapter's small upstream-pinned
list (`PINNED` in `claude.py`/`codex.py`/`pi.py`; empty for `droid.py`, which pins
nothing) or a version recorded in a local `verified-targets.json` after an offline
harness pass. A record may also carry the digest of the executable that passed, which the
checkpoint writers require. Harnesses live in `portability/verify/` — a loopback-HTTP model-request
capture for Claude Code/Codex/Pi/Droid (tier `model-request-capture`), a CLI-acceptance
and schema check for OpenCode (tier `cli-acceptance`) — and run via
`rl doctor --verify-conversion [AGENT]` or automatically, interactively only, from
`native_resume.native_resume()` the first time `rl resume --to` needs an unverified
target. A per-agent `HARNESS_VERSION` invalidates stored records when the harness logic
itself changes, and each record carries a digest scoped to that agent — the shared
`portability/*.py` files plus its own adapter, state and harness files — so editing one
agent's reader re-verifies only that agent while a changed shared file re-verifies them all.

The layering runs one way. `verification.py` is a leaf: the record type, the state file,
`HARNESS_VERSION`/`TIERS` and the code digest, which the adapters import to gate versions.
Each `verify/<agent>.py` harness imports its adapter (and those records), and
`adapters.py` registers it as that adapter's `Verifier` (executable plus harness), so
nothing looks a harness up by agent name. `verify/workflow.py` holds the single
`verify_and_record()` both entry points call: it resolves the `Verifier` through the
registry, runs the harness in a scratch directory, keeps failure evidence (the newest
three runs per agent, links copied as links) in `verify-failures/` beside the state file,
records the pass, and reports every line through a callback. Doctor prints those lines on
stdout and `rl resume` on stderr, so the two never word a result differently. A failing
harness raises `HarnessFailed`; a pass that cannot be written raises `RecordingFailed`. Both
are `PreservationError`s, so callers that only refuse need not tell them apart.

**User override.** `native_resume._prepare_or_verify` catches `HarnessFailed` (never
`RecordingFailed` or `NotInstalled`) and hands it to `_without_verification`, which asks the
caller's `ConfirmUnverified` callback. `commands/resume.py:_unverified_confirmer` supplies one
only on an interactive TTY outside an agent session (`session_env.current_session()`), and
`_without_verification` skips any adapter with a `registration` (Codex, OpenCode), which would
write a row into the agent's own database. On yes it builds a fresh service with an extra
in-memory `VerificationRecord` of tier `user-override`; `record_verified` refuses that tier,
so it never reaches `verified-targets.json`. The Claude, Pi and Droid adapters read it
through `overridden_versions()` (kept out of `local_versions()`), and `versions.check_version(overridden=)` accepts the
version with a "not verified" message the writer turns into a stored compatibility warning.
Recovery replays the version gate without the override, so `rl data transaction resume`
cannot finish a failed overridden publish until the agent verifies; the failure message says
to roll back or rerun `rl resume`.

## Preservation and snapshots

`model.py` and `serialization.py` define versioned conversations with separate
visible history and active model context, provenance-bearing instructions and
historical timestamps, call/result pairs, owned attachments, and checkpoints.
`Checkpoint.following_context` preserves an independently identified post-boundary
model suffix. `compare.py` checks both streams, their order/provenance/content,
checkpoint semantics and attachment digests; message IDs may be regenerated.
Claude/Pi's equivalent-stream gate ignores message IDs/parents but retains all
other fields, so genuinely different native visibility/provenance still fails.
`compare.py` is also a write-side library: `CheckpointShape`, `flattened()`,
`model_view()` and `joined_tool_output()` are imported by every writer to flatten a
checkpoint it cannot express (R29), and the gate builds its expected view with the same
`flattened()`. The gate therefore cannot catch a defect in those transforms; the
per-agent harness is what exercises them against the real CLI.

`compact.py` holds two transforms and uses no model in either. `portable()` runs on
every conversion: it swaps `Opaque` content the target agent cannot replay for its
fallback, collapses a checkpoint's opaque summary into its replaced context (deduping
Codex's retained copies of user messages against it), and trims the oldest collapsed
history behind one omission marker when the result exceeds `MAX_PORTABLE_TOKENS`.
`compact()` runs only for `--compact`: it keeps the checkpoint and retained context
contract, retains instructions/prose, and replaces complete contiguous tool exchanges with
verified omission markers. Historical metadata may outlive an omitted tool; for
example OpenCode tool-time provenance remains historical when an explicit omission
marker replaces the native tool parts.

`snapshot.py` bounds and verifies file identity/content and attachment reads with
retries. OpenCode snapshots stable DB/WAL copies then reads the graph in one SQLite
transaction. Neither preview nor schema inspection creates native-store sidecars.
An adapter cannot silently truncate an unfinished source turn. Claude selection
retains the terminal record on the selected branch, so trailing unsupported records
are validated even when the last visible message precedes them. OpenCode attachment
discovery visits native file parts only; file-shaped tool arguments remain inert data.

Claude's deep reader tolerates unknown standalone record types by default. An
unknown type with any `uuid`, `parentUuid`, `logicalParentUuid`, or `message` field
still refuses, as do malformed types and unsupported payloads inside known
conversation records. Lenient reading (`strict=False`, the default) also warns and
skips rather than refusing: Claude skips unfamiliar `compactMetadata` keys, `system`
subtypes and unrendered attachments, and carries unfamiliar attachments that include
`rendered` text as hidden harness messages; Codex skips unfamiliar `response_item`
metadata keys and `developer` content kinds; Droid skips unfamiliar message envelope
keys. `SourceRequest.strict` restores rejection of all unknown types, and staged
read-back (`read_stage()`) is always strict on every adapter. Source snapshots carry
aggregated warnings into result diagnostics and persisted artifacts, including reuse and
recovery. Older snapshots decode with empty warnings. Snapshot identity continues
to include all original file bytes, including skipped records.

## Service and persistence

`ConversionService.convert()` snapshots, resolves target profile/configuration,
transforms, stages, reads back, compares, and checks picker identity/title/cwd
before recording an operation. `operations.py` persists versioned, digest-checked
artifacts and intents under `conversion/`; full execution roots are stored for
recovery. Semantic reuse identity includes target store/cwd/profile/schema/resolved
configuration and source snapshot/options/title, but not incidental TMP/cache paths.
The requested reuse key is computed once before taking the operation lock.
The target cwd is `ConversionRequest.workspace` when set, else the source's recorded cwd;
`prepare()` and `reusable()` overwrite `target_roots.cwd` with it, so it is the only
channel. `native_resume.native_fork()` sets it for `rl resume`'s "fork it here", sharing
`_publish_new` (prepare or self-verify, preview, launch validation, publish) with
`native_resume()`.
`prepare()` reads the staged output back and probes the target once; `publish()` of
that prepared conversion reuses the read-back and replays the recorded version probe,
re-reading only the target's configuration and schema to catch drift since `prepare()`.
Codex's target configuration is its model provider, because Codex refuses to resume a thread
under any provider other than the one it was saved with. `codex.provider_from_config` reads
`$CODEX_HOME/config.toml` only (the selected `profile`'s `model_provider`, else the top-level
one, else `openai`) and the writer stamps it into `session_meta` and the state-db row. A
non-default provider enters `target_configuration`; `openai` stays out of it so older
conversions keep reopening. `reusable()` compares a writer's `current_configuration(roots)`
when it has one, so after a provider switch `rl resume --to codex` converts afresh instead of
reopening a thread Codex would refuse.
Journals recovered from disk get the full checks again. `index.json` in the operations
directory maps each operation to its reuse key and source/target identities, so reuse
and recovery lookups decode only matching journals. It is rewritten under the operation
lock on every create and reconciled against the directory listing on each read, so a
missing, corrupt or stale index costs a rescan, never a wrong answer.

Journal/artifact version 2 binds each operation to its resolved registry path.
Resume, rollback and reuse reject a different registry before changing state, with
the original path in the diagnostic. Legacy unbound version 1 journals fail closed;
they cannot safely infer which registry originally owned the operation.

The conversion operation lock precedes the short registry mutation lock. Slow
snapshot/staging work happens outside it. Registry updates reload current state and
merge bounded mutations. A concurrent scan, inbox edit, or unrelated metadata
update must not overwrite conversion lineage or another writer's fields.

New files use create-only publication with durable ownership evidence; a target
collision is never overwritten. Codex appends its name-index intent before rollout
visibility and then inserts the thread into its schema-gated DB. OpenCode inserts
its new project/session/message/part graph in one transaction. Shared databases
are neither replaced nor migrated. Native creation and recency use current time;
message times stay historical and imported usage is zero.

Each external boundary has an intent/result. A native session may be discoverable
before registry publication completes. Recovery is therefore forward-only after
possible visibility, and acknowledges owned records while preserving subsequent
native modifications. Uncertain ownership or a missing target after an ambiguous
intent fails with inspection guidance. Rollback only removes proven private
staging; private publisher generations and unverified residues are journaled.
`OperationStore.discard_artifacts()` owns artifact-path validation, deletion, and
directory fsync for both initial and repeated rollback.

File publication prepares a hidden sibling beside the target, so the journal and
native store may reside on different filesystems. The complete file is linked into
place without overwriting an existing target. If private preparation cannot establish
ownership, recovery can retain the residue and journal a new publisher generation,
but only before that file's final publication intent. An earlier index append may
already prevent rollback; it does not prevent this private preparation retry.
Once the final-file intent exists, a missing or replaced target requires inspection
rather than another publication attempt. Cleanup never guesses ownership from a path.

Registry `conversionLineage` is authoritative for source/target relationships;
thread `lineage` and `nativeRoots` support discovery/launch and survive lifecycle
transitions and scans. Repeated conversion reports archived/deleted results rather
than recreating them. Fork bypasses reuse with a fresh operation identity.

`selection.py` resolves registry identities/visibility and verified presence.
`commands/conversion.py` constructs requests, per-source batch results, and launch
failure diagnostics; `commands/transactions.py` exposes recovery. `launch.py`
validates executable/cwd and uses `execvpe`, retaining the terminal and normal user
environment. Native roots/cwd overrides are explicit and persisted.

See [format and native verification reference](../reference/session-portability-native.md)
for schema gates, annotation validation, unsupported semantics and offline smoke
commands. `tests/portability/test_matrix.py` separates generated shared-content
roundtrips from independently native-shaped sources and their failure contracts.
