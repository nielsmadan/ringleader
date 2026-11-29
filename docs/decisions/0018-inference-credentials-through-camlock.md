# 0018: Send inference credentials through camlock

## Context

[0009](0009-reuse-agent-cli-auth-and-store-no-secrets.md) kept ringleader from holding any
credential by driving an installed agent CLI as the model. Compaction ([0017](0017-digest-compaction-of-archived-sessions.md))
makes many long, paid calls over a large corpus. An agent CLI one-shot per chunk cannot report
tokens and cost, cap output, set reasoning effort or choose a model by OpenRouter id, so it is the
wrong tool for it. Calling a provider API needs an API key.

## Decision

**Compaction calls OpenRouter through camlock, and the key never passes through ringleader.**

- camlock resolves the key from the environment (`OPENROUTER_API_KEY`) or from an app key in the
  OS keychain, stored by `camlock.KeyringStore("ringleader")`. `rl config connect` chooses between
  them and stores camlock's settings mapping under `ai_connection` in `config.json`. That mapping
  names a provider and a credential source; it holds no key.
- Ringleader never reads, prints or stores the key. `rl config show` reports whether a key is
  available, not what it is.

This supersedes the "store no secrets" decision of 0009. Ringleader's own config still stores no
credential. What changes is that a credential now exists on the machine for ringleader to use, held
by camlock. 0009's other decision stands: `enrich` and `harvest` default to an installed agent CLI.

`rl usage token` and `rl usage subscription` authenticate as they did
([0016](0016-keep-local-and-provider-usage-scopes-separate.md)).

## Consequences

- Compaction and inference with the Camlock engine require a key.
- A second credential path exists next to the agent CLIs' own logins and the usage tokens.
- camlock is a dependency, imported lazily so it stays off the startup path.
- One network call bypasses camlock: the price and context-window lookup that `rl retention` and
  the compaction benchmark make against OpenRouter's public `GET /api/v1/models` endpoint,
  directly over httpx with a short timeout. It sends no key and carries no transcript text.
- Tabled: camlock may later own authentication for every LLM provider ringleader talks to,
  including the OpenRouter key behind `rl usage token`. That is recorded in
  [the roadmap](../roadmap.md) and not decided here.

See [tech/models.md](../tech/models.md) and [tech/compaction.md](../tech/compaction.md).


## Amendment, 2026-11-29

Selecting `ai=camlock` extends this connection to session and memory harvests, enrichment
and requested analysis labels. Connecting for compaction alone leaves engine selection
with the existing configuration. Camlock receives a redacted prompt and a task-specific
JSON schema. The adapter records the resolved model ID for analysis labels.
