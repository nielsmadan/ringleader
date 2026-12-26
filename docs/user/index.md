# Using ringleader

Task-oriented guides for people running `rl`. The [README](../../README.md) has the one-minute
quick start; these go deeper.

New here? Start with [Getting started](getting-started.md), then wire the skills into your agent
with [Agent setup](agent-setup.md).

## Getting started

- [Getting started](getting-started.md) — install, first scan, and your first triage pass.
- [Agent setup](agent-setup.md) — skills, the session-end hook, and the status-line capture,
  across Claude Code, Codex, Droid, OpenCode, Pi and Cursor CLI.

## Guides

- [Converting and continuing sessions](session-portability.md) — native conversion, forks,
  handoff, compatibility, and recovery.
- [The triage workflow](triage-workflow.md) — the recurring loop: what to look at, what to
  decide, and how to park what you're not deciding yet.
- [Reviewing native memory](cli.md#rl-mem) — per-entry decisions, publication and source recovery.
- [Finishing a session](finishing-a-session.md) — harvesting from inside a live session, and why
  finishing doesn't archive immediately.
- [Archives and retention](archives-and-retention.md) — what archiving does, how to undo it by
  hand, compacting old archives into digests, and the cutoff after which you can't.
- [Unattended clean-up](unattended-cleanup.md) — `rl cleanup` for sessions you name, the
  exclusion list, and how exclusions are scrubbed from stored text and indexes.
- [Usage analytics](usage-analytics.md) — where your tokens went, subscription windows, and
  combining several machines.

## Reference

- [CLI reference](cli.md) — every `rl` command at a glance.

---

Building ringleader rather than using it? See [`docs/overview.md`](../overview.md) for the
contributor and agent-facing tree.
