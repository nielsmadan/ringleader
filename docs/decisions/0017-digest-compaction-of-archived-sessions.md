# 0017: Compact old archived sessions into LLM digests

## Context

Archives were kept forever unless `archive.retention_days` was set ([0005](0005-archive-by-moving-not-deleting.md)).
An archive of a few months of work is large, and about 96% of its bytes are tool output, model
thinking and per-record metadata. The conversation a person would want to reread, meaning the
prompts, the replies and the decisions, is a small part of it. The only existing options were to
keep everything or to delete it, and a deleted session is gone for good.

## Decision

**Replace the transcript of an old archived session with a Markdown digest.** `rl retention`
deletes archived sessions past `archive.delete_after` (default `12mo`) and compacts those past
`archive.compact_after` (default `4mo`). Both clocks run from the registry's `archivedAt`, and a
session past both cutoffs is only deleted.

- **The digest is written by an LLM through camlock.** The transcript is rendered to readable
  text (prompts, replies, abbreviated tool calls and results; thinking, metadata and agent
  scaffolding dropped), redacted, and sent to OpenRouter in a map-reduce over chunks sized to the
  model's context window. The digest has a fixed set of sections: Summary, Goal, Outcome, What was
  done, Decisions, Files and commands, Problems and fixes, Open threads and Key details.
- **10% of the readable input is a soft target.** The length is requested in words and checked
  in code, never enforced by truncation, so a dense session can come out longer.
- **The originals go after a 7-day grace.** The digest is written beside the archived transcript
  and recorded in the registry with its sha256. A later `rl retention --apply` removes the
  transcript and its companion files once 7 days have passed. Inside the grace period
  `rl session unarchive` restores the original and discards the digest. Once the originals are removed (the first `rl retention --apply` after it), unarchive refuses
  and points at the digest, and `rl resume` starts a fresh session that reads the digest.
- **Preview by default.** `rl retention` prints the plan with a token and cost estimate and acts
  only with `--apply`. `rl roundup`, `rl prune` and the TUI keep purging past `archive.delete_after`
  but never compact, because compaction costs money and sends text off the machine.

## Alternatives considered

- **A native resumable compacted transcript.** Rewriting a transcript so the agent resumes it as
  a real session needs per-agent knowledge of what a valid shortened history looks like, and it
  must stay valid across agent versions. A digest read by a fresh session needs none of that.
- **A deterministic strip.** Dropping tool output and thinking without a model is free and offline,
  but the remainder is still most of the conversation and does not shrink to a size anyone rereads.
- **A stripped transcript beside the digest.** It would keep an unreadable middle ground alive and
  make the digest's size gain unclear. The digest alone is the record.

## Consequences

- A compacted session leaves `rl usage --archived` and `rl analyze`: its transcript no longer
  exists and no usage snapshot is taken.
- Transcript text goes to OpenRouter and to whichever provider serves the model. Secret-shaped
  strings are redacted from every outbound prompt, but redaction is pattern-based and not a
  guarantee. The preview shows the model and estimated cost before anything is sent.
- Compaction is lossy and cannot be undone after the grace period.
- Compaction needs a connection (`rl config connect`); deletion does not. The credential decision
  is [0018](0018-inference-credentials-through-camlock.md).

See [tech/compaction.md](../tech/compaction.md) and
[user/archives-and-retention.md](../user/archives-and-retention.md).
