# 0020: Count a harvest as published when its commit lands

## Context

Publishing in a checkout ends with a commit on the branch the user works on, and the harvest is
consumed right after it. An unattended publisher commits on a branch in a separate worktree
instead, and someone reviews that branch. The review can change it, reject it or never happen.
If the harvest were consumed at the commit, a rejected branch would take the knowledge with it,
and nothing would say so.

## Decision

**A worktree publication consumes its harvests only when Git shows the commit on the target.** The
target is a branch recorded at the start, by default the branch the work was based on.

- After the commit the harvests stay in the queue, claimed by a `committed` receipt. The claim
  keeps them out of the next publication.
- `rl harvests worktree settle` consumes them when the commit is reachable from the target, when
  the target has a commit with the same patch, or when the published files are identical there.
  Each of the three survives the removal of the worktree, and the last two cover rebase and
  squash merges.
- A squash or rebase cannot always be recognised: not when review changed the text, and not when
  the target changed a nearby line of the same file, because then neither the patch nor the file
  is the same. The caller names the merged commit. `rl` verifies that it is on the target, is not part of the publication's base and
  changes a published file. It cannot verify that the commit carries the knowledge: an unrelated
  later commit to the same file passes, so the caller vouches for it.
- **Landed once is landed.** A commit that was merged and later reverted counts, and so does a
  merge commit from whose branch a reviewer removed the text first: people saw the text and
  decided. The same rule covers a target that gained and lost an identical patch after the base.
- `rl harvests worktree release` ends a rejected or abandoned publication and returns the
  harvests to the queue. It refuses a publication that has landed.
- **"Cannot tell" is never "not landed".** When the target ref, the branch or the commit is gone,
  the clone is shallow or Git fails, `settle` reports `blocked` and `release` refuses until the
  caller states `--not-landed`. `release` also refuses when the target changed a published file
  since the base, because that can hide a squash. `settle` calls such a publication `open`.
- A harvest that changed during the review goes back to the queue when the others are consumed.
- `rl` reads local refs and never fetches, so the caller decides how fresh the answer is, for
  `release` as much as for `settle`.

## Alternatives considered

- **Consume at the commit and keep a copy to restore.** If nobody acts, the knowledge is gone from
  the queue. With the claim, if nobody acts, it is still there and every `settle` reports it.
- **Ask the hosting service for the pull request's state.** That needs a network, credentials and
  one adapter per service. The caller already knows the state and can name the commit.
- **Release automatically when the branch disappears.** Branches are also deleted after a merge,
  so this would publish some harvests twice.

## Consequences

- The queue holds harvests for as long as their branch is open, and pending counts include them.
- A caller has to run `settle` now and then, and has to say when a branch was rejected.
- Patches are compared as `git cherry` does, which ignores white space. A publication that only
  deletes text counts as landed when the target no longer has that file, even if it was moved.
- Reviewers who reject the knowledge itself get it proposed again after a release, until someone
  accepts a no-change outcome for it.
- `rl` versions before this one cannot read a worktree receipt and stop publishing until it is
  settled or released.

See [tech/publish.md](../tech/publish.md#worktree-publications).
