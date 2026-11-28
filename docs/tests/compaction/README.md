# Compaction model benchmark

Run this when changing the compaction prompts (`compaction.engine`, bump `PROMPT_VERSION`), the
renderer (`compaction.render`, bump `RENDER_VERSION`), the size target, or the default
`compact.model` / `compact.effort` (`config.DEFAULT_COMPACT_MODEL` / `DEFAULT_COMPACT_EFFORT`). It
answers one question: which model and effort write the most useful digest of an archived session
for the money?

[The script](../../../scripts/benchmark_compaction.py) is read-only on live data: it never writes the
registry, the archive or the config. It needs an OpenRouter connection; to avoid touching the live
config, point `XDG_DATA_HOME` at a scratch state dir holding a copy of `registry.json`, a
`config.json` with `"ai_connection": {"provider": "openrouter", "credential_source":
"environment"}`, and a symlink to the real `archive/`, then pass `--registry` to the copy.

```sh
XDG_DATA_HOME=/tmp/rl-bench uv run python scripts/benchmark_compaction.py \
  --registry /tmp/rl-bench/ringleader/registry.json --out /tmp/rl-bench/out --dry-run
```

## Procedure

1. `--dry-run` first. It prints the selection and, per config, the expected and worst-case cost
   (including judge calls) against `--budget`. The budget is a hard cap: before each config the
   script reserves that config's worst case and stops cleanly if it would not fit.
2. Selection is deterministic: `--sessions N` archived sessions spread across raw-size buckets;
   `--exclude-oversize` drops the session above the chunk window (it dominates cost).
3. Each config (model × effort) compacts every session through the same render → redact →
   `compact_text` path `rl retention` uses, without the notes cache.
4. The judge (`--judge`, a model family outside the grid to avoid self-preference) extracts 10–15
   reference facts and 8 questions per session from the rendered transcript, then scores all of that
   session's digests in one call, shuffled: facts present / partial / missing, factual errors,
   questions answerable from the digest alone, usefulness 1–10.
5. Deterministic metrics: words against the target, section validity, recall of paths and commands
   from the transcript's tool calls.
6. Results append to `results.jsonl` per call; rerunning with the same `--out` resumes.

Read a few digests against their transcripts before trusting the judge. Pick the cheapest config
whose fact recall and questions answered fall within the best config's per-session spread and whose
error rate is no worse.

## Runs

- [2026-11-28](runs/2026-11-28.md) — picked `anthropic/claude-haiku-5.5` at `low`.
