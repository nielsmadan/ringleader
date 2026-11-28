# Archive compaction

`ringleader/compaction/`, `ringleader/durations.py`, `ringleader/archive_paths.py`,
`ringleader/commands/retention.py`: how an archived session becomes a digest, and how the archive
clocks are evaluated. The decision is [0017](../decisions/0017-digest-compaction-of-archived-sessions.md);
the credential path is [0018](../decisions/0018-inference-credentials-through-camlock.md).

## Purpose

Bound the archive. `rl retention` deletes archived sessions past `archive.delete_after` and replaces
those past `archive.compact_after` with a Markdown digest, both measured from the row's
`archivedAt`.

## How it works

### Durations and policy

`durations.py` parses `0` (never) or `<n>d|w|mo|y`. `cutoff()` and `is_past()` do calendar
arithmetic for months and years (day clamped to month end); `is_past()` is false for a `None` or
unparseable timestamp, so such rows never expire. `config.retention_policy(cfg)` returns a
`RetentionPolicy(compact_after, delete_after)` and raises `ValueError` naming the key when a value
does not parse or when `compact_after` is not shorter than `delete_after` (unless either is never).

`load_config` migrates a legacy `archive_retention_days` above 0 into `archive_delete_after` in
days. When the migrated value is not longer than the default `compact_after`, `compact_after`
loads as `0` so the policy stays valid. `archive_delete_after` absent and no legacy value yields
the `12mo` default, and `delete_default_notice()` returns the one-time notice until a preview
acknowledges it or the key is set. Every deleting path (`rl prune`, `rl roundup`, `rl retention`
and the inbox `RoundupScreen`) runs it through `config.delete_gate`, which returns the effective
`delete_after` (`NEVER` on a deleting run while the notice is pending) and whether to acknowledge;
the CLI applies that with `announce_delete_gate`, and the inbox shows the notice without
acknowledging it. `save_config` merges over the existing JSON object, writes
`archive.*` keys that were set explicitly even when they equal the default, pins
`archive_compact_after: "0"` when the stored file has no such key and the derived value is `0`
(so a later `archive.delete_after` change cannot turn compaction on for a legacy short-retention
config), and omits
`compact_model` and `compact_effort` while they hold the shipped defaults, so unset users follow a
changed default.

### The pipeline

1. **Plan** (`retention.build_plan`). Delete candidates come from
   `prune.archive_purge_candidates` and `handoff_purge_candidates`. Compaction candidates are
   archived rows not yet `compactedAt`, past `compact_after` and not past `delete_after`
   (`apply.compaction_candidates`); rows whose source has no filesystem lifecycle, with no
   `archivePath`, or whose file is gone are returned with a skip reason. `grace_expired` selects
   compacted rows past 7 days (`COMPACT_GRACE_DAYS`) without `originalsRemovedAt`. Pricing and
   context length come from the OpenRouter models endpoint, with a short timeout, and feed the
   estimate; an unknown price makes `--max-cost` exit 2.
2. **Render** (`render.render_for_compaction`). Claude Code and Codex transcripts become
   `## USER` / `## ASSISTANT` Markdown: prompts and replies in full, tool arguments and results
   cut to a head and tail, thinking, system records, attachments, progress, metadata and Claude
   `agent-acompact-*` subagent files dropped, Codex injected context dropped. Other file-backed
   sources go through a simpler text-only pass. Redaction runs per record before truncation and the
   count is `RenderedSession.redactions`. A render with no turns, under 200 characters, with more
   than 20% of its lines unreadable or above 3,000,000 characters is refused, and the refusal is
   recorded on the row as `compactionSkipped` (see step 6) so later runs neither re-render it nor
   spend a `--limit` slot on it.
3. **Redact** (`redact.redact`). Best-effort pattern matching, not a guarantee. Covered: private
   key blocks; Anthropic, OpenRouter, OpenAI, Stripe (`sk_live_`/`sk_test_`/`rk_live_`), Google
   (`AIza…`), GitHub, GitLab (`glpat-`), Hugging Face (`hf_`), npm (`npm_`), Slack and AWS keys;
   JWTs; bearer and basic `Authorization` credentials; credentials in URLs, `curl -u user:pass`
   and `mysql`/`mariadb` `-p<pass>`; docker config `"auth"` values; `--token`/`--password`/
   `--api-key`/`--secret` flag values of 6+ characters; and values of 6+ characters assigned to
   names containing `password`, `passwd`, `secret`, `token` or `api_key` (pure numbers of up to
   11 digits excepted under `token` names only). Values may be plain, quoted or JSON-escaped
   (`\"x\"`, as in tool-call arguments). Every pattern is linear-time. It runs on every outbound
   prompt, including reduce calls, and errs toward over-redacting (the token after `mysql -p ` is
   replaced even when it is a database name).
4. **Chunk and compact** (`chunking`, `engine.compact_text`). The text splits on `## ` turn
   boundaries into chunks sized from the model's context window. One chunk is a single call that
   writes the digest. More chunks are a map step writing notes per chunk and a reduce step merging
   them. The target is 10% of the input in words (250 to 6,000), asked for in words and
   checked in code, never enforced by truncation. Chunk text is wrapped as data with closing tags
   escaped, and the system prompt tells the model not to follow instructions inside it. The
   output must contain the nine sections in order (`validate_digest`). Map notes are cached under
   `compaction/notes/`, keyed by chunk, model id and effort, and pruned after 30 days, so a rerun
   after a failure does not pay for them twice.
5. **Call** (`camlock_port`). Each call goes through `camlock.Client.complete` with the task name
   `compact`, the configured effort and an output cap that grows with reasoning effort. camlock's
   error codes map to three classes: transient (rate limit, timeout, network, provider; retried up
   to 3 times with backoff and `retry_after`), session (this session is skipped) and fatal (key
   errors, credits, forbidden; the run stops). A 400 from a model that rejects the effort is fatal
   and names `compact.model` and `compact.effort`. A truncated reply is retried once with the cap
   doubled. camlock returns no usage with an incomplete reply, so a truncated attempt's tokens and
   cost are not recorded in the digest's stats (`compaction.inputTokens`/`outputTokens`/`costUsd`
   undercount by those attempts); `--max-cost` charges each one a pessimistic estimate instead.
6. **Publish** (`apply.stage_digest`, `publish_digest`). The digest document (header with session,
   project, dates, model, effort, sizes and redaction count, then the body) is written to a staged
   temp file, then renamed to `<sessionId>.compact.md` beside the archived transcript. The
   registry row is updated through `registry.mutate_registry` after rechecking that the transcript
   has not changed: `compactedAt`, `compaction` (`CompactionStats`: model, effort, sizes, calls,
   tokens, cost, redactions, `digestSha256`, render and prompt versions). A session refused at
   render time gets `compactionSkipped: {"reason", "renderVersion", "at"}` instead
   (`registry.mark_compaction_skipped`); `reason` is one of `no_turns`, `too_short`,
   `unreadable`, `too_large`. `compaction_candidates` reports such a row as skipped while its
   `renderVersion` equals `render.RENDER_VERSION`, so bumping `RENDER_VERSION` makes every refused
   row eligible again. `mark_compacted` drops the field.
7. **Remove originals** (`apply.remove_originals`). After the grace period, companion files first
   and the transcript last, only inside the archive root and only when the digest on disk still
   matches `digestSha256`. It is idempotent, so an interrupted removal finishes on the next run.
   `originalsRemovedAt` marks the row.

### Spend and failure control

`--max-cost` checks each session against an estimate from its real rendered length before
starting it, and adds reported costs afterwards. A circuit breaker stops the run after three
failures with the same error type and code. Ctrl-C stops after the current session. A lock
(`retention.lock`) and the roundup lock keep two runs from overlapping. The connection check
(`open_port`) runs only when something is to be compacted, so deletion needs no key.

### Interactions

- `lifecycle.restore` refuses a compacted session whose originals are removed, naming the digest.
  Within grace it restores the original, clears `compactedAt`/`compaction` and deletes the digest.
- `rl resume <id>` on such a session builds a `_Pick` carrying the digest path
  (`commands/resume._digest_pick`) and launches the agent fresh with a prompt to read it
  (`_digest_plan`); `--fork`, `--worktree` and `--markdown` are refused, and native conversion is
  skipped.
- Purge (`prune.purge_archived`) also deletes the digest and staged temps, located through
  `apply.archived_digest`, which works after the transcript is gone.
- `rl usage --archived` and `rl analyze` read transcripts, so a compacted session stops appearing
  once its originals go. No usage snapshot is kept.
- `rl retention` is left out of the TUI command palette; the TUI prune and roundup screens purge
  but never compact.

## Key entry points

- `commands/retention.py` — `cmd_retention`, `build_plan`, `describe_plan`.
- `compaction/engine.py` — `compact_text`, `validate_digest`, the `CompletionPort` seam and error
  classes.
- `compaction/apply.py` — candidate selection, digest document, publish and removal.
- `compaction/render.py`, `redact.py`, `chunking.py`, `notes_cache.py`, `camlock_port.py`.
- `durations.py`, `config.retention_policy`, `archive_paths.archive_file`.

## Gotchas

- **The notes cache key includes the resolved model id**, not the configured level, so a level that
  later points at a new model does not reuse old notes.
- **A forked Codex session's digest repeats its parent's history**, because the renderer does not
  deduplicate inherited turns.
- **`max_calls` bounds logical calls**; retries are capped separately. A timed-out attempt reports
  no usage, so a run's reported cost can undercount by those attempts.
- **Tests inject a fake `CompletionPort`** or an `httpx.MockTransport`. None makes a network call or
  touches the real keychain.
- **camlock comes from a uv path source** (`../../camlock/dev1/python`) until camlock 0.2.0 is on
  PyPI. The `camlock[keyring]>=0.1` floor admits PyPI 0.1.0, which lacks `reasoning_effort`,
  `max_output_tokens`, `Completion.usage` and `retry_after`; switch to `>=0.2` and drop the path
  source once it is released, and do not cut a ringleader release before then.
- **camlock reports every incomplete reply as `incomplete_response`** with no usage, so the engine's
  doubled-cap retry also fires for non-length failures, and truncated attempts are missing from the
  digest's token and cost stats (`--max-cost` charges them a pessimistic estimate instead).
- **`lifecycle.restore` falls back to the recorded `archivePath`** when `archive_file` finds
  nothing under the archive root. Only restore does this, because it moves rather than deletes;
  purge, compaction and removal resolve files through `archive_file` / `archived_digest` alone.
- **The first deleting run under the new `12mo` default purges nothing.** It announces the default
  and waits for a preview (or an explicit `archive.delete_after`) to acknowledge it.

## Related

- [features/pruning-and-retention.md](../features/pruning-and-retention.md)
- [user/archives-and-retention.md](../user/archives-and-retention.md)
- [models.md](models.md) — the other model seam, for `enrich`, `harvest` and labels

The default model and effort come from the [compaction benchmark](../tests/compaction/README.md);
rerun it when the prompts, the renderer, the size target or the defaults change.
