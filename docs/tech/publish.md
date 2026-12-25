# Harvest store and publishing

`harvests.py`, `publish_state.py` and `publish_git.py` take approved knowledge from
sessions and native memory entries through publication into a repository.
`publish_worktree.py` and `publish_checks.py` do it unattended, on a branch in a worktree.

## Purpose

A harvest contains Markdown distilled from a session or approved during review of a
native memory entry. It enters a machine-local queue before publication into a repo’s documentation.
Publishing edits someone's git checkout, so the write path is validated and recoverable rather
than direct.

## How it works

### The harvest store

`harvests_dir()` is `~/.local/share/ringleader/harvests/`. Each harvest is a markdown file with
frontmatter, parsed into a `Harvest` by `_parse_harvest()`.

New memory harvests use their opaque immutable ID as the filename. The private
frontmatter holds their title and exact owning registry path. Existing names and tokens
remain valid. If an older record could name two registries because of trailing whitespace,
publication needs the matching journal operation, full memory origin and approved body
digest. Restore the original journal from backup if ownership cannot be established.
Other explicitly owned items still pass through the requesting registry’s owner filter.
Memory reads and new receipts use the same registry as the approval. Clone metadata
strips HTTP credentials, URL queries and fragments, and SSH passwords.
When an older harvest has a URI clone locator, its public repository key is derived
from the sanitized locator on read and on write. SSH and SCP routes keep their login. For SCP and local paths, literal `#` and `?`
characters remain part of the repository name.

Frontmatter values are validated against `_FRONTMATTER_UNSAFE` — a harvest is model-generated
text, so characters that would break out of the frontmatter block are rejected at write time.
Files that fail to parse become `HarvestProblem` entries rather than exceptions, so one bad
harvest does not take down `rl harvests`.

`snapshot_harvests()` returns a `HarvestSnapshot` of the good and bad together, which is what the
inbox renders.

### Publish receipts

`PublishReceipt` records the intended write set so publishing can resume after an interruption.
Each `ReceiptItem` carries a `harvestId`, `digest`, `token`, and `relativePath`. Session receipts
identify the origin with `sessionId`. Memory receipts carry the immutable memory origin,
including its source scope and project, and the SHA-256 `approvedBodyDigest` of the queued Markdown.

The memory body digest survives destination assignment, which changes the queue token. Successful
consumption records the digest in `memoryPublications`, where memory completion uses it to verify
the exact approved draft. Older memory receipts can finish publication. For an
already-issued receipt naming a different registry, a unique lifecycle journal must
prove the harvest ID, complete native origin and approved body digest. Before unlinking
the queue file, the finisher records the proven owner alongside that item’s origin,
body digest, token and path in the private finishing receipt. A retry can publish to
the same owner after journal loss. If a queue file survives an interrupted receipt
write, retry syncs the receipt directory before unlinking it. A redirect of the recorded
canonical registry path or conflicting surviving evidence stops consumption.
An older finishing receipt with no provable owner stays pending until its original
journal or queue file can be restored from backup. A same-owner publication records the
exact user-selected queue body. Native removal independently requires that digest to
match the lifecycle-approved Markdown.

Receipts live under `paths.publish_receipts_dir()` and are written under `stateio.publish_lock()`.

Validation is deliberately strict, because the receipt drives writes into a user's repo:

- `_validate_repository_relative_path()` rejects absolute paths and any traversal, so a receipt
  cannot address a file outside the checkout.
- `_OID` requires a full 40- (or 64-) character git object id; abbreviations are refused.
- `MAX_ITEMS` (100) and `MAX_BYTES` (128 KiB) cap a receipt's size.

Unassigned memory remains in the pending queue until the user selects a checkout.
`rl harvests assign` verifies the exact token, destination Git identity and receipt claims,
then reconciles the replacement token against the immutable harvest ID. Source scope
and project are immutable provenance. Queue readers surface conflicting and already
published copies as problems. A normal approved memory save reconciles the whole
queue. A superseded terminal operation can reproject metadata idempotently, without
replaying its native transaction. Source backup expiry and restoration are independent
of queue consumption.

The receipt and commit protocol covers both origins. Only session origins participate
in session lookup or archival. Memory can be published before source completion.
The user can also choose direct integration outside the publisher, with approved
Markdown and destination evidence recorded before removal and edits left uncommitted.
See [memory approvals](memory.md#approvals-and-journal).

### Git safety

`publish_git.py` inspects the target checkout before writing. `CheckoutState` captures what
matters, and the guards refuse to proceed when:

- an operation is in progress — `_OPERATIONS` covers `MERGE_HEAD`, `rebase-merge`,
  `rebase-apply`, `CHERRY_PICK_HEAD`, `REVERT_HEAD`;
- the target basename is `AGENTS.md` or `CLAUDE.md`;
- a receipt includes memory and a changed path or its resolved target is an agent
  instruction file or area. The guard uses the same basenames and config directory
  names as native memory integration, including instruction directories under the
  active native configuration roots. A metadata-only traversal collects the physical
  targets of protected files and directories, including linked rules. A configuration
  directory reached through a checkout alias also reserves prospective instruction
  children before an editor creates them. Memory and mixed
  bundles list their checkout-relative aliases. The adapter excludes these paths and
  their descendants before editing. Prepare and direct integration recheck physical
  targets. Direct integration outside Git checks the destination directory or the
  enclosing project configuration and active instruction roots. A document directly
  under the user home does not require a recursive home inventory. An unreadable tree or traversal above the entry or alias-size limit
  prevents verification. An external process can still change filesystem links
  between checks. See the [publishing protocol](../../skills/ringleader-publish/references/protocol.md#begin-and-adapter).

### Worktree publications

`publish_worktree.py` runs a publication that nobody watches, behind `rl harvests worktree`. It
adds to the receipt and changes nothing for a publication in a checkout.

A worktree receipt has a `worktree` object: the main checkout, the common Git directory, the
target ref, the commit subject and the caller's checks. History is read through the common
directory, so everything after the commit works when the worktree is gone. The states are:

```text
begun -> prepared -> committed -> finishing -> (removed)
```

| Interrupted | What is left | What ends it |
|---|---|---|
| after the claim | `begun`; worktree and branch may be missing | `release`, then begin again |
| before or while Git commits | `begun` or `prepared`, no commit | `commit` again, or `release` |
| after Git committed | `prepared`, the commit on the branch | `commit` or `settle` finds it by parent, tree and message, as the branch's tip or on the target, and records it |
| the same, and the branch was squashed and deleted | `prepared`, nothing to find | `settle --merged-as`, or `release --not-landed` |
| while harvests are consumed | `finishing` | `settle` resumes; items already removed are skipped |

- **The claim comes before the worktree.** A crash between the two leaves a receipt that `settle`
  reports. The other order would leave a worktree that nothing knows about.
- **The branch holds one commit.** `begin` refuses a base that is not contained in the target, and
  `commit` accepts only a branch whose tip is the checked commit with exactly the given message.
  A hook that adds a line to the message or makes a commit of its own ends in `commit-altered`.
- **`begin` cleans up only what it made.** It removes the worktree and branch when its own
  `git worktree add` succeeded and a later step failed. If the command failed, the path or branch
  may be another process's, and both stay.
- **The bundle is a new file.** An existing file is never overwritten.
- **The main checkout is refused as a worktree,** and `rl` runs no command in it that refreshes
  its index. Git's location variables, which a Git hook sets, are dropped first. A new worktree
  inside a checkout, of any repository, has to be ignored there. Git answers whether a path is
  inside one, so letter case and separate Git directories do not matter. The local branch with
  the target's name is refused as a branch to commit on. Branch names that differ only in case
  count as one, because on macOS and Windows creating the second can move the first.
- **Only prose is committed.** In a checkout the user sees the commit; here a pushed branch can
  start a changed workflow. `publish_git.is_document` allows Markdown, reStructuredText and
  AsciiDoc files under `docs`, `doc` or `documentation`, and in the root the usual names
  (`README`, `CHANGELOG`, `CONTRIBUTING`, `SECURITY`, `SUPPORT`) in those formats, as `.txt` or
  without a suffix. It refuses names that start with a dot, agent instruction files and symlinks.
  A document that an instruction file or folder links to, such as `AGENTS.md -> docs/guide.md`,
  is refused too.
- **A published harvest is a landed one.** `publish_git.find_landing` accepts the commit itself, a
  commit with the same patch, or identical files at the target, in that order. It returns None
  only when Git showed that none of them is there, and raises when Git cannot tell. `settle`
  turns that into `blocked`, and `release` needs `--not-landed`. `consume_publish` calls it under
  the publish lock. See
  [0020](../decisions/0020-count-a-harvest-as-published-when-it-lands.md).
- **`has_landed` is stricter than `find_landing`,** because `release` acts on a "no". It also
  raises when the target changed a published file since the base.
- **A `finishing` receipt needs no Git,** so it can be finished when its repository is gone. When
  a repository moves with `rl workspace move` (or `rl workspace retarget` after a manual move),
  matching worktree receipts whose `baseCommit` is in the moved repository are updated under the
  publish lock. After a plain `mv`, `settle RECEIPT --repo PATH` accepts `PATH` only if it is a Git
  repository containing `baseCommit` and either the receipt's commit or the existing landing
  evidence (`find_landing`, including `--merged-as` when the original commit was garbage-collected),
  updates the receipt, and settles it. Another repository, a clone without that commit or landing, a
  non-repository folder, and a missing path are refused without changing the receipt. `--repo` is
  also refused (`not-moved`) while the recorded repository still exists at its old path with
  `baseCommit` (except when `--repo` names a linked worktree of that same repository). Once the
  original is gone, a second clone that carries the commit is accepted: if the commit landed on the
  target there, the harvest is consumed once; otherwise `settle` reports `open` and leaves the
  harvest pending.
- **The claim is on the harvest, not on its text.** A harvest that is edited while its branch is
  open stays claimed. When the publication lands, the unchanged harvests are consumed and the
  edited one returns to the queue, reported in `changedHarvests`.
- **A consumed harvest needs a session that is archived or gone.** `settle` reports `blocked` for
  any session that is still live, whatever its decision. A publication in a checkout stops only
  for a live session marked `harvested` that has no other pending harvest. The only change to a
  session's registry record is that the consumed queue file leaves its `harvestPath`.

**Checks.** `publish_checks.find_failure` runs the patterns that redact text for compaction, then
each caller command, without a shell, with the text on stdin. Exit 0 accepts. Another exit refuses
the text. A command that cannot start, is killed, or runs for more than two minutes counts as
failed, and both outcomes block. Its output is discarded, because it can quote the secret.

- `begin` first checks the commit subject and branch name. Then it checks each harvest's title and
  body and leaves a refused one out of the bundle, so the report can name it. A check that cannot
  start stops `begin` before anything is claimed.
- `commit` checks what the commit adds: its subject, the names of new files, and in each file the
  lines that were not there before. The text comes from the staged tree, and the commit has to
  have that tree, so a hook that rewrites a file is refused with `commit-altered`.
- What the checks would misread is refused: a file that is not UTF-8 or holds a NUL (`not-text`),
  and a path with a Git filter such as LFS, where the commit holds something else than the file
  (`filtered-path`).
- The built-in patterns have no time limit of their own, and hostile text can make them slow. The
  size of the text bounds them: 128 KiB for a harvest, and 256 KiB of added text for a commit
  (`too-large`).
- **A caller's command inherits the whole environment,** tokens included, like any program the
  caller starts.
- The commands are stored in the receipt. `commit` always runs them and has no flag to skip them.
- Existing lines are not checked, so an example key in the docs does not block later commits.
  **A secret split over a new line and an existing one can be missed**, and pattern checks miss
  secrets that have no recognisable shape. A caller that needs more adds a command.

## Key entry points

- `harvests.snapshot_harvests()` / `load_harvests()` — read the queue.
- `harvests.write_harvest()` — add to it.
- `publish_state` — `PublishReceipt`, `ReceiptItem`, `ConsumeResult`, `PublishStateError`.
- `publish_git.CheckoutState` — the pre-write inspection.
- `publish_worktree.begin()`, `commit()`, `settle()` — the unattended publication;
  `publish_state.release_worktree_receipt()` ends one.
- `stateio.publish_lock()` — serializes receipt mutation.

## Gotchas

- **`harvestPath` is an array and may mix two kinds of path.** Tool-native harvesting records
  pending *queue item* paths; direct agent-driven integration records the *living document*
  paths it wrote. Reconciliation replaces or clears only the queue entries, using the harvest
  store root to tell them apart — living-document paths survive.
- **The queue is durable only until integration.** A published harvest leaves it; it is a
  work queue, not an archive of everything ever learned.
- **`AGENTS.md` and `CLAUDE.md` cannot be publish targets.** Refused by basename, case-folded.
- **A malformed harvest degrades to a `HarvestProblem`,** surfaced in listings rather than raised.

## Why

Receipts and pre-write git inspection are heavier than "write the files", and the weight is the
point: this is the one code path that modifies a repository the user cares about, on the basis of
model-generated text. Refusing mid-rebase and capping the write set makes the failure mode a
declined publish rather than a corrupted checkout.

## Related

- [features/harvest-and-publish.md](../features/harvest-and-publish.md)
- [0006: harvest before finish](../decisions/0006-harvest-before-finish.md)
- [0020: count a harvest as published when its commit lands](../decisions/0020-count-a-harvest-as-published-when-it-lands.md)
- [JSON of `rl harvests worktree`](json-contract.md#harvest-worktree-json-version-1)
