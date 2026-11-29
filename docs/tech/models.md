# Model seam

`ringleader/models/`: how ringleader reaches a language model without owning a credential.

## Purpose

`rl session enrich` classifies sessions, `rl session harvest` distills finished sessions
into Markdown, and `rl analyze --label` labels flagged episodes, user messages and
recurring issues. All three use a
`Model` protocol with four implementations, and all **no-op cleanly** when none is available
([0009](../decisions/0009-reuse-agent-cli-auth-and-store-no-secrets.md)).

Compaction does not use this seam. It calls OpenRouter through camlock with a key from the
environment or the OS keychain, which ringleader never reads
([0018](../decisions/0018-inference-credentials-through-camlock.md),
[compaction.md](compaction.md)).

## How it works

### The protocol

`Model` (`base.py`) is the whole interface: run a prompt, report whether it is usable.
`ModelError` is the failure type callers catch.

### Implementations

| Class | Mechanism |
|---|---|
| `CamlockModel` | sends a redacted prompt and a strict JSON schema to OpenRouter using the compaction connection |
| `ClaudeCliModel` | drives an installed `claude` binary one-shot, reusing its auth |
| `CodexCliModel` | same, for `codex` |
| `LlmModel` | calls a provider API through the [`llm`](https://llm.datasette.io/) library with the user's own key |

`llm` is **not a dependency**. `LlmModel.available()` returns `False` when it is not installed,
and `rl config set ai llm` reports the install hint.

### Resolution

`active_model(cfg, task)` is the single resolution point (`task` is `"harvest"` by default, or
`"enrich"` or `"analyze"`):

1. `ai = llm` → build `LlmModel` from `llm_provider` + `model`; return it only if available.
2. `ai = claude` / `codex` → build that class; return it only if available.
3. `ai` unset → walk `MODELS` (`[ClaudeCliModel, CodexCliModel]`, in that order) and return the
   first available one.
4. `ai = camlock` → build the named task with its configured connection and timeout when its credential is available.

Camlock checks the task override, then the shared `model` override. Its default level is
`standard` for harvest and `small` for enrich and analyze.

For the other engines the model name is per task (`model_name_for`): harvest uses `model`; enrich uses `enrich_model`,
else the engine default in `ENRICH_DEFAULT_MODELS` (`claude` → `haiku`, others none), else `model`;
analyze uses `analyze_model` (`rl config set analyze.model <name>`, `default` clears it), else
`ANALYZE_DEFAULT_MODELS` (`claude` → `haiku`, others none), else `model`.
CLI and Camlock adapters get `CALL_TIMEOUT_SECONDS[task]` (enrich 120 s, harvest 300 s, analyze 180 s) and CLI adapters get the configured
`ai_command_prefix` as `command_prefix`, which `complete_json` puts in front of the argv. `describe()` renders
the choice, and `with_cancel()` returns a copy of the selected adapter bound to a cancel check.

### Native memory drafts

The inbox uses the harvest model for automatic memory drafting only when its adapter
explicitly supports tool-free completion. Claude uses an empty tool list and strict,
empty MCP configuration. The Camlock and direct `llm` calls supply no tools. Codex CLI retains
the user's provider configuration, which can advertise tools during completion.
Memory review offers native-text editing or an exact-entry skill handoff in that case.
CLI model prompts supplied on standard input use a private temporary file. The child can read
the complete prompt even after a slow startup while the parent polls for cancellation and timeout. See the
[versioned Codex tool inventory check](../reference/agent-memory-management.md#codex-completion-tools).

### Enrich classification

`enrichment.classify` sends `enrich_prompt(thread, tail)` with `ENRICH_SCHEMA`. The prompt is the
project, branch, last prompt and message count, followed by the last `TAIL_CHARS` (6,000)
characters of the rendered transcript. `parse_classification` then accepts only one of
`STATUSES` and non-empty `whatItIs`/`suggestedName`. `ESTIMATED_SECONDS_PER_CALL` (claude 8 s,
codex 15 s, llm and Camlock 5 s) sizes the roundup's enrich warning.

The defaults are **provisional**: `ENRICH_DEFAULT_MODELS` (`claude` → `haiku`), `TAIL_CHARS`
and `ESTIMATED_SECONDS_PER_CALL` stay as they are until the Claude legs of the
[enrich benchmark](../tests/enrich/README.md) run. A nested `claude -p` cannot authenticate in
the sandboxed session that built the harness. The benchmark's bar decides the defaults: on
held-out labelled sessions, status ≥ 90 % and a mean field pass rate ≥ 90 %.

Returning `None` rather than raising is what makes the no-model path a clean no-op: `enrich` and
`harvest` check for `None` and report that nothing was configured, leaving classification to the
triage skill.

### Analyze labelling

`analysis/labels.py` labels what the deterministic analysis flagged, with a cheap model. It is
the only model use in `rl analyze`; everything else there is deterministic.

- **What gets labelled.** `plan_labels` picks three groups. Episodes get a `category`
  (`EPISODE_CATEGORIES`), a `friction` tag (`FRICTION_TAGS`) and a `cause` of at most 140
  characters. Human user messages that no rule classified get a `kind` (`MESSAGE_KINDS`), but
  only in sessions that own a planned or already-labelled episode. Recurring issues get a 3–6
  word name and a one-sentence summary. Each prompt defines every enum value in one sentence and
  asks for JSON keyed by the ids it sent.
- **Scopes.** `--label recent` takes unlabelled episodes from the last `RECENT_DAYS` (7) of the
  scope by severity, capped at `DEFAULT_LABEL_LIMIT` (50); `all` takes every episode in scope.
  Messages are capped at 500 and issue names at 20. `rl analyze session <id> --label` takes that
  session uncapped. Without `--label`, the scope is `recent` only on an interactive non-agent
  TTY (the bare-`rl` inbox rule) and `none` otherwise, with a note naming `--label recent`;
  `--json` never labels unless `--label` is given. An explicit `--label` given non-interactively
  is consent and does not prompt.
- **Cost guard.** Text mode prints `labelling N episodes, M messages, K issues: ~C calls, ~Xs,
  ~$Y via <model>` to stderr first, and an interactive TTY asks `continue? [Y/n]` unless `--yes`
  is given. `calls` is batches of `EPISODE_BATCH` (4) episodes and `MESSAGE_BATCH` (75) messages
  plus one call per issue. Seconds come from `enrichment.estimate_seconds`; dollars from
  `ESTIMATED_PROMPT_TOKENS` at the model family's input price, omitted when the model has no
  known price (codex's own default, most `llm` models).
- **Calls.** `run_labels` runs one `complete_json` per batch on a thread pool sized by
  `enrichment.default_concurrency`. Ids a reply omits, or labels it with a value outside the
  enum, are retried once in a fresh batch and then counted as failed. A `ModelError` fails that
  batch only and feeds the shared `enrichment.Breaker` (the one enrich uses); five identical
  failures in a row trip it, cancel the queued batches and report the reason. Ctrl-C stops scheduling new requests. A Camlock or llm request already sent can still finish and incur charges. For CLI models, Ctrl-C kills
  every running model call.
- **Storage.** Labels live in `labels.sqlite` beside the analysis index (the state dir's
  `analysis/` by default, so `--index DIR` keeps them in `DIR`). Rows are keyed by (episode id
  or message key or issue id, content hash, `LABEL_PROMPT_VERSION`) and record the engine and
  model. A row counts only at the current prompt version, so a prompt or taxonomy change
  re-plans everything, and an episode whose calls changed status gets a new content hash and is
  labelled again. An issue keeps its name while new examples join it: it counts as named by issue id and prompt version alone. Writes happen on the calling thread, one transaction per batch. An index
  rebuild never touches the store, and v1 never garbage-collects it
  ([0015](../decisions/0015-sqlite-analysis-index.md)).
- **No-op paths.** No available model sets `labels.note` to `no model configured — run rl config
  set ai …; labels skipped` and exits 0. An index dir that is not writable skips labelling with
  a note saying so; existing labels are still joined when the store can be read.

The labelling defaults are **provisional** until the [labelling benchmark](../tests/analyze/README.md)
runs: its bar on held-out episodes is category accuracy ≥ 80 % and friction accuracy ≥ 70 %.

`rl config show` prints the resolved enrich, harvest and analyze models, which is the fastest
way to see what a run would actually use.

## Key entry points

- `models/__init__.py` — `MODELS` (the auto-pick order) and `active_model()`.
- `models/base.py` — `Model`, `ModelError`, `CallStats`, `ModelTask`.
- `models/proc.py` — `run_model_process` (the one place a model CLI is spawned) and `kill_all_children`.
- `enrichment.py` — `enrich_prompt`, `TAIL_CHARS`, `ESTIMATED_SECONDS_PER_CALL`, and the
  `Breaker` enrich and analyze labelling share; `scripts/benchmark_enrich.py` measures them.
- `analysis/labels.py` — `plan_labels`, `run_labels`, the label prompts and schemas, and
  `default_label_scope`.
- `commands/config.py` — `_VALID_ENGINES = ("claude", "codex", "llm", "camlock")`.

## Gotchas

- **`ai.command_prefix` exists for credentials injected by a wrapper.** `rl` spawns the agent
  binary off `PATH`, so a zsh function that wraps `claude` in a secrets injector never runs and
  the call fails on auth. A prefix such as `sops-exec` gives only the model call those secrets,
  not the whole `rl` process tree. `available()` also requires the prefix's first word on `PATH`,
  and `describe()` appends `via <prefix>`. A prefix cannot help inside a sandbox that denies the
  injector its secrets store; the call then fails with the injector's own error.

- **`MODELS` is the auto-pick order, not the valid-engine list.** It holds only the two agent
  CLIs; `llm` and `camlock` require an explicit selection, because auto-picking something that
  spends the user's API credit would be wrong.
- **`available()` is checked on every CLI resolution**, so uninstalling an agent CLI silently changes
  which model a run uses when `ai` is unset. Pin it if that matters.
- **CLI calls are trimmed so they leave nothing behind.** The claude argv adds
  `--no-session-persistence` (no stray session in the picker), `--strict-mcp-config` with an empty
  server list, `--settings '{"disableAllHooks":true}'`, `--setting-sources ""`,
  `--disable-slash-commands` and `--no-chrome`; never `--bare`, which needs `ANTHROPIC_API_KEY`.
  Codex gets `--ephemeral --ignore-rules` (verified on codex-cli 0.162.1; an older codex fails every call with `unexpected argument`) but keeps the user's config,
  which carries their model and provider.
- **CLI calls run in their own process group in a neutral cwd** (the system temp dir, so no project
  `AGENTS.md`/`CLAUDE.md` loads). Cancel and timeout kill the whole group (SIGTERM, then SIGKILL
  after 2 s), so a grandchild cannot outlive the call; `kill_all_children()` does the same for
  every call still running.
- **The config stores no secret** — an engine name, a model name, a provider name. Credentials
  belong to the agent CLI, `llm`, or the Camlock connection.

## Why

A protocol with an availability check, rather than a required credential, keeps a
session-curation tool from becoming a credential store on a machine that already has two
authenticated agent CLIs sitting on `PATH`.

## Related

- [0009: reuse agent CLI auth](../decisions/0009-reuse-agent-cli-auth-and-store-no-secrets.md)
- [features/harvest-and-publish.md](../features/harvest-and-publish.md)
- [tests/enrich/](../tests/enrich/README.md) — the enrich model benchmark and its runs
- [tests/analyze/](../tests/analyze/README.md) — the analysis labelling benchmark (run pending)
