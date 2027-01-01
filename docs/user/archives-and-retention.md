# Archives and retention

## What archiving does

For file-backed sessions, `rl session archive <id>` **moves** the transcript out of the agent's store into
`~/.local/share/ringleader/archive/`. Because Claude Code builds its resume picker by scanning
the project directory, a moved file is genuinely invisible to `claude --resume` — treat
archiving as ending the thread.

Archiving deletes nothing by itself. `rl session unarchive <id>` moves it back and drops the tombstone until a retention cutoff below passes.

If `rl` is killed (for example by `SIGKILL` or power loss) after moving a transcript into the default archive directory (`~/.local/share/ringleader/archive/`) and before saving `registry.json`, the next scan checks the archive for any missing thread by filename and records it under `archived` instead of marking it deleted. `rl session unarchive <id>` does the same lookup before the next scan, refuses if a file already exists at the original path or multiple archive matches exist, and points to the hand-restore steps below if an earlier scan already marked the session deleted. Excluded sessions are left alone without being opened.

Unarchive leaves companions that are still in the live store where they are. If the agent
recreated the transcript, close the session and move the recreated transcript aside before
retrying. `rl prune --delete` removes a recreated transcript only after finding the recorded
archived transcript and verifying a byte-for-byte archive copy of each live companion file.

A Codex thread can have several rollouts. After a revert, the replacement rollout can reference
earlier turns through `history_base`, so older rollouts can still be needed to read the conversation.
Ringleader moves the rollouts together and restores each to its original path. Archive and restore
require all rollouts of a thread to be in dated directories directly under `sessions/` or within
the same immediate subfolder of `sessions/`. Both the plain and compressed copies travel when both
exist. An exclusion on any part protects the whole thread. Multi-file moves require the live and
archive directories to share a filesystem that supports hard links.

If a Codex archive or unarchive stops between rollouts, run the same command again. Prune and
retention keep any thread split across the live store and archive. For a split left by an older
version, run `rl session unarchive <id>` to bring the parts back together before archiving again.

Some Codex forks read their opening turns from another rollout. Ringleader names the fork and
keeps the original in Codex's store while that fork is there, including before `finish` or
`sweep`. To archive both, pass both IDs to `rl session archive`. It moves forks before their
originals. Restore the original first when you want to resume a fork.

Deletion, prune, archive expiry and removal after compaction keep any rollout a visible fork
still needs, including references from forks already in Ringleader's archive. The check uses the
first row Codex writes. Empty rollouts and complete first-row objects without a history reference
count as independent. An unreadable header blocks deletion and is named in the output. Archive
can proceed with a warning.
If a rollout store cannot be listed, Ringleader keeps the conversation in place.
Excluded Codex rollouts are never opened. When any are skipped, Ringleader reports that it could
not check them. If you exclude a fork, add its original to the exclusion list too.
If a delete stops between parts, rerun it to remove the remaining files.

OpenCode and Devin CLI sessions are rows rather than files. Ringleader opens those databases
read-only, so archive, unarchive, delete, prune, finish, complete and sweep explicitly decline
their sessions instead of changing an archival timestamp or deleting rows.

## Retention: compact, then delete

Archived files accumulate, so two durations bound them. Both count from the day the session was
archived. Compaction skips Codex threads with multiple rollouts. The delete cutoff still applies
to intact archived threads.

```sh
rl config show
rl config set archive.compact_after 4mo     # default; 0 = never compact
rl config set archive.delete_after 12mo     # default; 0 = keep forever
```

A duration is `0` (never) or a count with a unit: `d` days, `w` weeks, `mo` months, `y` years
(`90d`, `3w`, `4mo`, `1y`). `compact_after` must be shorter than `delete_after` unless one of them
is `0`.

`rl retention` applies them. It previews by default and acts only with `--apply`:

```sh
rl retention                      # preview: what would be deleted, removed and compacted, with a cost estimate
rl retention --apply              # asks first; --yes skips the question
rl retention --apply --max-cost 2 # stop compacting before spending more than $2
rl retention --apply --limit 5    # compact at most five sessions
rl retention --apply --no-delete  # compact only; deletes nothing
rl retention --project ringleader
```

`--apply` first deletes sessions past `delete_after`, then removes the originals of sessions whose
grace period ended, then compacts sessions past `compact_after`. A session past both cutoffs is
only deleted.

**Deleting is permanent.** After it, neither `rl session unarchive` nor a hand restore can bring the
session back, and its record moves to `deleted` with reason `purged`. `rl prune --delete` and
`rl roundup` purge past `delete_after` too, but they never compact.

The first deleting `rl prune --delete`, `rl roundup`, `rl retention --apply` or inbox roundup after
upgrading prints a notice and skips the purge. A preview (or setting `archive.delete_after` yourself)
acknowledges it, and later runs purge. The inbox roundup shows the notice but does not acknowledge
it, so it keeps skipping the purge until `rl roundup --preview` or `rl prune` has run once. The 12-month default applies to configs that kept archives
forever before. If you had set `archive.retention_days`, that number carries over as
`archive.delete_after` in days. If it was about four months or shorter, compaction is turned off for you
(`archive.compact_after 0`), and it stays off when you later change `archive.delete_after`; turn
it on with `rl config set archive.compact_after 4mo`.

`delete_after` also covers the Markdown handoff exports that `rl resume --to` writes under
`handoffs/`: an unscoped `rl prune --delete`, `rl roundup` and `rl retention --apply` delete those
older than it.

Pending harvest-queue files survive an archive purge only until they're published; afterward the
durable knowledge lives in the repository docs and the handled queue items are deleted.

## Compaction

Compaction replaces an old archived session with a Markdown digest, written by a language model.
The digest sits next to the archived transcript as `<sessionId>.compact.md`. It opens with the
session, project, dates, model, sizes and redaction count, then a Summary, Goal, Outcome, What was
done, Decisions, Files and commands, Problems and fixes, Open threads and Key details. It aims for
about 10% of the readable conversation, as a soft target: a dense session can come out longer.

**Grace period.** The transcript and its companion files stay for 7 days after compaction. A later
`rl retention --apply` removes them. Until then `rl session unarchive <id>` restores the original and
discards the digest. After that unarchive refuses and names the digest, because the transcript is
gone for good.

**Resuming from a digest.** `rl resume <id>` on a compacted session whose originals are gone starts
a fresh session in the agent that owned it (or `--to <agent>`), with a prompt to read the digest. It
is a new session that has read a summary, not a continuation. Forks and Markdown export are not
offered.

**What it costs and where the text goes.** Compaction needs an OpenRouter connection. Run
`rl config connect` once in a terminal: it uses `OPENROUTER_API_KEY` from the environment or an app
key in the OS keychain, managed by camlock. Ringleader never reads or stores the key. The preview
shows the model, effort and an estimate before anything is sent. The session's text is sent to
OpenRouter and to the provider that serves the model, so do not compact sessions that hold material
you cannot share with them. Before anything is sent, ringleader replaces secret-shaped strings by
best-effort pattern matching. It covers private keys; Anthropic, OpenRouter, OpenAI, Stripe, Google,
GitHub, GitLab, Hugging Face, npm, Slack and AWS keys; JWTs; bearer and basic auth headers;
credentials in URLs, `curl -u user:pass` and `mysql -p<pass>`; docker config `auth` values;
`--token`, `--password`, `--api-key` and `--secret` flag values; and values of six or more
characters assigned to names like `password`, `secret`, `token` or `api_key`. Anything in another
shape (a short password, a token format it does not know, a secret in prose) is sent as written,
so this lowers the risk without removing it.
Deleting and previewing need no key.

```sh
rl config set compact.model standard    # small | standard | large, or an OpenRouter model id (default anthropic/claude-haiku-5.5)
rl config set compact.effort low        # none | minimal | low | medium | high | xhigh | max
```

The defaults, `anthropic/claude-haiku-5.5` at `low` effort, come from the
[compaction benchmark](../tests/compaction/README.md). On seven real sessions it kept the most
facts (about 90%), answered the most follow-up questions and landed at about 10% of the readable
transcript, for about a cent per session. Higher effort and larger models did not do better.

**What you lose.** A compacted session no longer appears in `rl usage --archived` or `rl analyze`,
because its transcript is gone and no usage snapshot is kept.

If a run stops partway (a failing key, repeated errors, `--max-cost`, Ctrl-C), rerun it: sessions
already compacted are skipped and the rest continue.

## Restoring an archived session by hand

If unarchive reports a Codex archive with rollouts split across session folders, its registry
entry lists where each file came from under `originalRolloutPaths`. Use those paths to locate
each file's original directory. Check for collisions before restoring files by hand.

`rl session unarchive <id>` is the supported path. For a manual Claude Code restore — say the
registry record is gone — here is the full procedure. `<slug>` is the encoded-cwd directory name
(e.g. `-Users-you-wrksp-oss-Foo`), identical on both sides.

1. **Move both** `archive/<slug>/<id>.jsonl` **and** its sidecar directory
   `archive/<slug>/<id>/` back into `~/.claude/projects/<slug>/`.

   Leaving the sidecar behind still resumes, but drops the session's `subagents/` and
   `tool-results/` data. Check the live side doesn't already hold either name first —
   `rl session archive` aborts on that collision, and the reverse move deserves the same care.

2. **Delete the session's entry from `archived` in `registry.json`.**

   Refresh skips sessions that still carry an `archived` record. Removing it allows the
   next scan to register the restored session.

3. **Re-scan** — `rl overview`, or any command run without `--no-scan`.

4. Delete the leftover `archive/<slug>/<id>.compact.md` digest if the session was compacted
   (step 2 removed the record that would let ringleader find and purge it), and optionally the
   `archive/<slug>/<id>.md` harvest summary and the emptied archive directory.

Then `cd <project> && claude --resume`.

The manual procedure discards the saved thread metadata. Run triage again to restore the
session's classification.

## Restoring after an interrupted unarchive

If unarchive is killed after moving the transcript back, its companions may still be in the
archive. Prune and retention keep the split session and leave its archived record in place.

1. Close the session. Find its `originalPath` and `archivePath` in the `archived` entry
   in `registry.json` under `~/.local/share/ringleader/` or `$XDG_DATA_HOME/ringleader/`.
2. Pause scheduled cleanup and back up the transcript. Check that the transcript is at
   the original path and the archive path is vacant. Move the transcript to the archive path.
3. Run `rl session unarchive <id>` again. It puts the transcript and any remaining
   companions back in the agent's store and clears the archived record. Resume scheduled cleanup.

## Pruning live sessions

Separately from archives, `rl prune` removes sessions that are both **tiny** and **stale**:

```sh
rl prune                                    # preview only — this is the default
rl prune --delete                           # actually delete
rl prune --older-than 14 --max-turns 5
rl prune --project ringleader
```

Defaults are 7 days and 12 messages; a session must exceed the age **and** fall under the turn
ceiling.

> **`--delete` is not a preview flag.** Don't add it to see what a command would do.
>
> **`rl roundup` deletes** — it runs prune with deletion enabled.

Deleting leaves a tombstone in `deleted` with the reason and any `harvestPath`, so a pruned
session's knowledge outlives its transcript and a later scan won't re-register it as new.

For a daily run with nobody watching, use `rl cleanup` instead: it touches only sessions you name
and deletes only behind its own switch. See [Unattended clean-up](unattended-cleanup.md).
