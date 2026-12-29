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
  --operation-id "$operation_id" --operations "$journal_dir" --verified "$verification_file" \
  [--title "$title"]
```

The fork carries a full working session: tool calls and results, images, custom messages,
branch summaries and compactions. It reads and writes through the ordinary Pi adapter and
`PrivateConversionService`. `pi_checkpoint.py` adds the rules for the sealed copy, the destination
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
`omitted_setup` and `hidden_context`. The new session's title is the `--title` value, or
`Fork of <source UUID>` when omitted. `--title` must be a single line of printable characters
(1 to 200 characters, no spaces at either end; pass `--title="$title"` when the value may
begin with `-`); anything else refuses with `invalid_request` (exit 2) before opening any
path or writing anything. The effective title is part of the operation's retry key, so
repeating an operation ID with a different title refuses with `operation_conflict` (exit 1).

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
`source_changed`, `source_identity_mismatch`, `excluded_session`, `unfinished_turn`,
`unsupported_history`, `unsupported_writer`, `unsupported_destination` (Claude Code and Codex),
`writer_changed`, `registry_busy`, `operation_conflict`, `operation_discarded`, `cleanup_failed`
or `publication_failed`.

The fork uses the [private journal](#private-journal-and-recovery): retries, discarding, and
what a forced end can leave behind are described there. See
[checkpoint exclusions and lineage](#checkpoint-exclusions-and-lineage) for `excluded_session`,
`registry_busy`, and cross-home lineage propagation.

An operation that an earlier version of this command started for Pi refuses with
`operation_conflict`; see [operations of earlier versions](#operations-of-earlier-versions).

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

`rl session fork-checkpoint --source-agent codex` takes the same flags, refusal shape, path
rules and retry key as the [Pi handoff](#detached-pi-checkpoint-handoff). Like that one it
carries a full working session: tool calls and results, images, compactions and interrupted
turns. Turns that were taken back stay out, as they do in Codex. `codex_checkpoint.py` holds
the rules for the sealed copy, the destination model and the installed executable;
`codex_history.py` decides row by row what a fork keeps.

```sh
rl doctor --verify-conversion codex --verified "$verification_file"
rl session fork-checkpoint \
  --source-home "$detached_staging" --source-file completed-a.jsonl \
  --source-agent codex --source-id "$native_uuid" --source-sha256 "$checkpoint_sha256" \
  --destination-home "$codex_home" --destination-cwd "$workspace" \
  --destination-provider "$provider" --destination-model "$model_id" \
  --operation-id "$operation_id" --operations "$journal_dir" --verified "$verification_file" \
  [--title "$title"]
```

**Codex must be verified again after every update.** The record binds the SHA-256 of the
`codex` executable on `PATH`, so an updated Codex refuses with `unsupported_writer` until `rl
doctor --verify-conversion codex` has passed for it. The same holds after a Ringleader build
that changes the conversion code. There is no fixed version. The check lets the installed Codex
write a session offline, forks it, and compares the fork's next requests with those that Codex
sends when it continues the source from the same point. If only that case fails, conversion
stays verified, `rl doctor` prints why, and this command refuses.

`--destination-home` is exactly `CODEX_HOME`, initialized by the installed Codex: its
`state_5.sqlite` must have the schema that passed verification and a completed backfill,
otherwise the command refuses with `unsupported_destination`. `CODEX_SQLITE_HOME` and
`sqlite_home` overrides refuse too. To find them the writer reads `config.toml` in the
destination home, `/etc/codex` and `.codex/` in the destination cwd and its ancestors.

### Codex input

- The copy holds the session's unedited rows in the `paginated` format, from the first row
  through the newline of a completed turn's `task_complete` without an error. The names
  `turn_started` and `turn_complete`, which older versions wrote, count as well. Rows that Codex
  only keeps books with may follow it. A turn that is running, interrupted or failed at the end
  refuses with `unfinished_turn`. Interrupted turns and calls without a result further up are
  kept as they are, and Codex treats them as it does in the source.
- The file mode is exactly 0400 and the size at most 128 MiB. No staging path component may be
  `.codex`, `sessions` or `archived_sessions`.
- The provider and the complete model ID are exact, and both are bound to the operation.
- A sub-agent's own thread refuses with `unsupported_history`; fork the main session. What
  sub-agents reported to the main session stays in it. Their threads are not copied.
- A model item, field or content block that this version does not know refuses, because leaving
  it out would change what the model knows. The message names its kind, never its content.
- If a session that is [excluded](../user/unattended-cleanup.md#sessions-that-must-never-be-opened)
  is the source, an ancestor of the source, wrote part of the copy, or is named in one of its
  headers, the command refuses with `excluded_session` (the same code across Claude Code, Codex
  and Pi) and does not name a listed session unless it is the source that the caller named.
  Repeating the command does not help.

**Joining the files of one session.** When turns are taken back, Codex 0.179.0 starts a new file
whose first row, a `session_meta`, has a `history_base`: the older rollout (`thread_id`) and where
to stop reading it (`end_ordinal_exclusive`, `end_byte_offset`). Such a file is only the end of
the session. Put the older file's bytes up to `end_byte_offset` before it, and do the same again
if the older file has a `history_base` too. The writer checks each seam by session, row number and
byte offset, and refuses a copy that lacks its older part.

- The current file is the `rollout_path` of the session's row in `threads` in
  `state_5.sqlite`. That file name is a constant in Codex 0.179.0; another version may use
  another one, and a `sqlite_home` setting moves it.
- An older file is named `rollout-<time>-<session ID>.jsonl` or
  `rollout-<time>-<session ID>_<rollout ID>.jsonl`, optionally with `.zst`. Decompress such a
  file first: `end_byte_offset` counts the uncompressed bytes. The rollout ID is the
  part after `_`, or else the session ID. Codex looks in `sessions` first and then in
  `archived_sessions`, and ignores symlinks.
- The older file can belong to **another session**: a session made with Codex's own fork starts
  in its parent's file. That is accepted, and the result still belongs to the session you asked
  for. Check such a file against your own rules before you open it.
- To choose the end, only the first row and the `task_started`, `task_complete` and
  `turn_aborted` rows are needed.
- A `thread_rolled_back` row refuses with `unsupported_history`. It takes turns back in Codex's
  former format, and Codex 0.179.0 removes such rows when it converts a session to `paginated`.
  Do not cut before such a row: the copy would bring back the turns that it takes back.

How the fork treats rows that need more than a copy:

| Row | In the fork |
|---|---|
| reasoning | left out |
| instructions, `AGENTS.md`, permissions, skills and environment context | left out; the fork gets its own when it starts |
| context added during the conversation (hooks, chosen skills, sub-agent reports, goals) | kept, and counted in `hidden_context` |
| compaction with a readable summary | kept, with the history before it |
| encrypted compaction | see below |
| encrypted text in a tool call or result, or in a sub-agent's message | kept for the same provider and model, otherwise left out |
| encrypted copy beside a plain text | left out, and not listed: the text says the same |
| records about a message or a compaction that only the source needs, IDs of context windows | left out, and not listed |
| item IDs | new, the same ones in a repeat |
| token usage | totals start at zero; the size of the last request is kept, so that Codex compacts in time |

**Encrypted compactions.** Codex can store a compaction as an encrypted block that only the
provider can read. The fork keeps it if the turn that wrote it ran on exactly the destination's
provider and model. That includes a compaction that Codex made at the start of the turn with
the model of the turn before, because Codex itself sends it on to the new model. Otherwise, or
if the copy does not show the model of that turn, the fork gets the messages that the
compaction had replaced, and `omitted_setup` names `encrypted_compaction`. If they are not in
the copy, or do not fit the context window recorded in it, the command refuses.

Whether a provider accepts an encrypted block from another account cannot be checked offline.
OpenAI documents the error `organization_mismatch` for it: "You reuse an item from another
organization, or from a different workspace under a different user." If `hidden_context` lists
`encrypted_compaction` or `encrypted_content`, start the fork only with the account that wrote
the source.

The context window of the destination model is not known to Ringleader and may be smaller than
the recorded one. Codex then compacts at the first turn, or its request fails.

### Codex result

The fields are those of the Pi handoff with `harness: "codex"`. The new session's title is
the `--title` value, or `Fork of <source UUID>` when omitted. It is a new thread: a rollout under `sessions/`, a name in
`session_index.jsonl`, and a `threads` row with the destination provider and model.

- `omitted_setup` names what was left out: `reasoning`, `base_instructions`, `harness_context`,
  `tool_declarations`, `dynamic_tools`, `reasoning_effort`, `thread_settings`, `turn_context`,
  `world_state`, `token_usage`, `goal_state`, `review_records` (what Codex's automatic approval
  review keeps for itself), `response_records` (raw responses of the provider),
  `encrypted_compaction`, `encrypted_content`, `unrecognized_context` (developer or system text
  of a kind this version does not know, or without a kind and a known marker) and
  `unrecognized_records` (rows, or records about a message, that this version does not know and
  that do not reach the model).
- `hidden_context` lists what the model sees and the user may not, as `kind` and `count`:
  `user_message:<kind>`, `developer_message:<kind>`, `system_message:<kind>`, `agent_message`,
  `encrypted_compaction` and `encrypted_content`. A kind that does not look like an identifier
  is listed as `unrecognized`.

Before anything is published, the finished file is read again as Codex would replay it and
compared with the copy, piece by piece. A difference that `omitted_setup` does not name refuses.

These rules differ from those of an ordinary conversion from Codex, which reads the same file
with a reader of its own: that one skips some unknown records with a warning, and refuses some
sessions that a fork carries.

### Codex launch

```sh
cd "$cwd" && CODEX_HOME="$destination_home" codex resume "$session_id" \
  -m "$destination_model" -c "model_provider=$destination_provider" \
  -c "developer_instructions=$notice_as_toml_string"
```

- Codex refuses an unconfigured provider before it sends anything. It only warns about an unknown
  model and sends the request anyway, so check the exact model first.
- Text such as "you are a fork" belongs in `developer_instructions`. Pass the **same** text on
  **every** launch, from the first one on. Codex records the text of the launch that sends the
  first request and keeps sending it; later launches do not change it. The text counts from that
  request on, even if Codex is killed before the answer; opening the session without a turn does
  not use it up. At a compaction Codex records the text of the launch that is running then. If
  that one had none, the text is gone, and passing it again has no effect until the next
  compaction. The source's own text never reaches the fork.

### Codex recovery

The fork uses the [private journal](#private-journal-and-recovery). It becomes visible in three
steps: the name in `session_index.jsonl`, the rollout, the `threads` row.

| Interrupted | A repeat | A discard |
|---|---|---|
| before the rollout is in place | finishes the same session | returns no session; a line in `session_index.jsonl` can stay, with the ID of a session that does not exist and no text of the conversation |
| rollout in place, no row | adds the row | keeps the session and returns its ID and path |
| rollout in place, row made by Codex itself | completes that row if the rollout is unchanged | keeps the session and returns its ID and path |
| all three in place | checks them and finishes | keeps the session and returns its ID and path |

Codex makes a row without a model for a rollout that has none, as soon as it lists its sessions.
Repeat an interrupted command before you start Codex in that home: resuming a half-published
session adds to it, and from then on a repeat returns `operation_conflict`. So does a session that
was archived, moved, or given another model or provider. Nothing in the destination is ever
deleted.

An operation that an earlier version of this command started for Codex refuses with
`operation_conflict`; see
[operations of earlier versions](#operations-of-earlier-versions).

On a Mac Studio, a synthetic 128 MiB session with 134,000 rows forked in about 15 s with a peak
of 2.6 GiB of memory. Both grow with the size and the number of rows.

## Detached Claude Code checkpoint handoff

`rl session fork-checkpoint --source-agent claude` takes the same flags, refusal shape,
path rules and retry key as the [Pi handoff](#detached-pi-checkpoint-handoff). Like that one
it carries a full working session, with tool calls and results, images and compactions, and
reads and writes through the ordinary Claude adapter and `PrivateConversionService`. `claude_checkpoint.py` adds only the rules for the sealed copy, the
destination model and the installed executable.

```sh
rl doctor --verify-conversion claude --verified "$verification_file"
rl session fork-checkpoint \
  --source-home "$detached_staging" --source-file completed-a.jsonl \
  --source-agent claude --source-id "$native_uuid" --source-sha256 "$checkpoint_sha256" \
  --destination-home "$claude_config_dir" --destination-cwd "$workspace" \
  --destination-provider anthropic --destination-model "$model_id" \
  --operation-id "$operation_id" --operations "$journal_dir" --verified "$verification_file" \
  [--title "$title"]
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

The fields are those of the Pi handoff with `harness: "claude-code"`. The new session's title is
the `--title` value, or `Fork of <source UUID>` when omitted.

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

Session content can hold anything a tool printed, so all checkpoint forks publish through
`PrivateConversionService` (`private.py`). Ordinary conversions keep using `ConversionService`
with their full copy in the journal as before.

- `journal.json` and `receipt.json` hold IDs, digests, sizes, paths and kinds. They are
  written before any content. A caller-supplied `--title` is hashed into the operation key in
  `journal.json` and is not stored in plaintext in `journal.json` or `receipt.json`; it is kept
  in the published session (and Codex's `session_index.jsonl` and `state_5.sqlite`), in
  `<destination>/.ringleader-checkpoints/registry.json`, and in `artifacts.json` (and any
  in-flight `.ringleader-<operation_id>-*.pending` file) only until publication is confirmed.
- `artifacts.json` holds the converted session, never the raw source. It is deleted once
  the published file has been checked by inode, size and digest, and for Codex also its
  `threads` row. `created` is returned only after that.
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
| ordinary conversion, or a Pi or Codex fork that an earlier version started | refused with `operation_conflict` |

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

On a Mac Studio, a synthetic 127 MiB Claude Code session with 15 compactions forked in about
11 s with a peak of 1.0 GiB of memory.

#### Operations of earlier versions

Before they used the private journal, Pi and Codex forks were ordinary operations, which keep the
converted conversation. Their IDs refuse with `operation_conflict`, and so does a discard. The
message says whether the session was published, may exist, or was never published. Look for it in
the destination before you fork again with a new operation ID, or the conversation can end up
there twice. Two places can still hold a copy of the conversation, both readable only by the
owner:

- `<operations>/<operation_id>/artifacts.json`;
- `.ringleader-<operation_id>-*.pending` beside the target file in the destination, if the
  command was killed before it finished.

Delete both by hand once you have looked for the session and no `rl` process is running.

## Checkpoint exclusions and lineage

Every checkpoint fork (Claude Code, Codex, and Pi) records its lineage — including any parents
the source transcript named — into the default registry's `conversionLineage` before publishing
any session file, index entry or database row, without adding a row to `threads`, `archived` or
`deleted`. A fork of a fork across homes is therefore covered by the exclusion list for
`fork-checkpoint`, conversion, `rl data exclusions --check`, search, usage and clean-up, and
refuses `fork-checkpoint` with `excluded_session` without opening the file.

- If the default registry's lock is held for more than 5 s (for example by a concurrent scan or
  clean-up), the command refuses with `registry_busy` before publishing anything; a repeat with
  the same operation ID is safe. `rl session fork-checkpoint-discard` does not wait for the
  default registry and deletes the private copy even while that lock is held.
- If the default registry cannot be written, the command refuses with `publication_failed` before
  publishing anything, so no session is published without lineage.
- Lineage of a publication that never finished (interrupted or discarded before any file was
  published) stays recorded in `conversionLineage`; it is harmless and creates no session row.
- If a source transcript had an unreadable parent field while no exclusion list was in use, the
  fork proceeds and marks `sourceParentsIncomplete: true` in its lineage entry; a later exclusion
  list does not exclude the fork based on that unknown field alone.
- **Forks made before this change** have their lineage only in
  `<destination>/.ringleader-checkpoints/registry.json`. Ringleader reads that file automatically
  for default agent homes, configured `usage_homes` and the current `--destination-home` (without
  opening any transcript). A fork made before this change in another, unconfigured home is only
  seen if you pass `--registry <destination>/.ringleader-checkpoints/registry.json` or register
  that home with `rl config usage-home add`.

## Self-verification

`verification.py` accepts a target version against each adapter's small upstream-pinned
list (`PINNED` in `claude.py`/`codex.py`/`pi.py`; empty for `droid.py`, which pins
nothing) or a version recorded in a local `verified-targets.json` after an offline
harness pass. A record may also carry the digest of the executable that passed, which the
checkpoint writers require, and for Codex the `multi_agent_version` observed on a freshly
started session so ordinary conversions stamp the target's sub-agent tool version (rather
than falling back to `v1` on resume) without claiming a version an older target cannot parse. Harnesses live in `portability/verify/` — a loopback-HTTP model-request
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
read-back (`read_stage()`) is always strict on every adapter. A Codex checkpoint fork is read
back [row by row](#codex-result) instead. Source snapshots carry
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
