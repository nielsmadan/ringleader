# Documentation

Map of the `docs/` tree. `README.md` (repo root) is the authoritative user-facing manual;
`AGENTS.md` holds agent/contributor guidance. These docs go deeper, split by
**audience and format**.

## Two audiences

- **Using ringleader** (you run `rl`): start at `README.md`; deeper walkthroughs in
  [`user/`](user/index.md). Verbose, task-oriented, example-driven.
- **Building ringleader** (contributors + coding agents): [`features/`](features/overview.md)
  for *what* each feature does (a terse behavior reference) and [`tech/`](tech/overview.md) for
  *how* it's implemented. Concise and symbol-first, without brittle numeric source anchors.

## Sections

- [user/](user/index.md): how-to guides for people running `rl` (first setup, the triage loop,
  finishing and converting sessions). README links here. Human-format; agents don't load these by default.
- [features/](features/overview.md): what each feature does, kept in sync with the code. The
  behavior reference for contributors and agents. Owned by the `doc` skill.
- [tech/](tech/overview.md): module internals, the scan/reconcile data flow, and the
  cross-cutting patterns (the `Source` seam, the registry-as-cache contract, timestamps at the
  edge), including the [JSON contract](tech/json-contract.md) for the circus desktop app.
  Owned by the `doc` skill. Archive compaction is in [tech/compaction.md](tech/compaction.md).
- [decisions/](decisions/overview.md): append-only records of cross-cutting choices and their
  tradeoffs, including [0017 digest compaction](decisions/0017-digest-compaction-of-archived-sessions.md)
  and [0018 camlock credentials](decisions/0018-inference-credentials-through-camlock.md). Current behavior remains in `features/` and `tech/`.
- [reference/](reference/agent-session-management.md): how the **external** agent CLIs store and
  index sessions — verified findings stamped with date and version. Not our code; it goes stale
  when an agent ships, not when we refactor.
  [Native agent memory](reference/agent-memory-management.md) records CLI capability,
  pinned memory schemas and the native lock verification procedure.
  [Agent worktrees](reference/agent-worktrees.md) compares native creation, session binding,
  setup, isolation, and cleanup across the five harnesses, separating CLI and desktop behavior.
  [Provider usage](reference/provider-usage.md) records quota and reporting protocols and
  manual verification commands.
  [Cass comparison](reference/coding-agent-session-search.md) covers overlap with an external
  session-search tool and possible complementary uses.
- tests/: repeatable manual measurements and recorded baselines — the
  [picker](tests/picker/README.md), the [enrich model benchmark](tests/enrich/README.md), the
  [inbox responsiveness benchmark](tests/inbox/README.md), the
  [analyze labelling benchmark](tests/analyze/README.md), the
  [compaction model benchmark](tests/compaction/README.md), plus the
  [local usage checkpoint benchmark](tests/local-usage-checkpoints/README.md). The analysis
  signal calibration against real transcripts is recorded in [tech/analysis.md](tech/analysis.md#calibration).

## Layering

`features/` (what it does, tracks code) → `tech/` + source in `ringleader/` (how). `user/` is the
human-facing view of the same behavior, in walkthrough form. `decisions/` records why
cross-cutting constraints were adopted, and `reference/` records what the agents around us
actually do. `doc --update` keeps `features/` and `tech/` in sync with code; `reference/` is
re-verified when a dependency moves, not when we change.

## Open work

Open work is tracked as tasks in the Cadet project `ringleader`, not in this tree.

## A note on state

Nothing under `docs/` describes machine-local state. `registry.json`, `archive/`, `harvests/`,
`publish/`, `memory/`, `conversion/`, `analysis/` and `usage/` live under
`~/.local/share/ringleader/` (`$XDG_DATA_HOME/ringleader` if set) and are never committed.
[State directory](tech/registry.md)
