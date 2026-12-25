from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ringleader import harvests, publish_git, publish_state, publish_worktree, registry
from ringleader.commands.harvests import cmd_harvests

from publish_worktree_helpers import (
    GIT_ENV,
    REMOTE,
    Killed,
    World,
    build_repository,
    build_world,
    fingerprint,
    git,
    queue,
    squash,
    write_harvest,
)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_repository(tmp_path_factory.mktemp("template") / "main")


@pytest.fixture
def world(
    tmp_path: Path,
    template: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> World:
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    return build_world(tmp_path, template, capsys)


def test_a_harvest_is_consumed_when_its_commit_lands_and_not_before(world):
    item = write_harvest()
    publication = world.published()

    (waiting,) = world.settle()
    assert (waiting["status"], waiting["landedAs"]) == ("open", None)
    assert waiting["targetCommit"] == git(world.main, "rev-parse", "main")
    assert queue() == {item.harvest_id}

    world.merge(publication["branch"])
    (landed,) = world.settle()
    assert (landed["status"], landed["landedAs"]) == ("published", "commit")
    assert landed["targetCommit"] == git(world.main, "rev-parse", "main")
    assert queue() == set()
    assert world.settle() == []


def test_a_harvest_in_review_is_not_published_twice(world):
    item = write_harvest()
    publication = world.published()

    again = world.ok(
        *("begin", "--create", str(world.root / "again"), "--repo", str(world.main)),
        *("--base", "main", "--bundle", str(world.root / "private" / "b2.md")),
        *("--registry", str(world.registry)),
    )
    assert again["status"] == "empty"
    assert [(row["harvestId"], row["code"]) for row in again["retained"]] == [
        (item.harvest_id, "claimed")
    ]
    assert not (world.root / "again").exists()
    assert cmd_harvests(["--registry", str(world.registry)]) == 0
    assert f"waiting for branch {publication['branch']} to land" in world.capsys.readouterr().out


def test_a_squashed_branch_lands_even_after_worktree_and_branch_are_gone(world):
    write_harvest()
    publication = world.published()
    squash(world, publication["branch"])
    git(world.main, "worktree", "remove", str(world.tree))
    git(world.main, "branch", "-qD", publication["branch"])

    (landed,) = world.settle()

    assert (landed["status"], landed["landedAs"]) == ("published", "equivalent")
    assert landed["publication"]["worktreeExists"] is False
    assert landed["publication"]["branchExists"] is False
    assert queue() == set()


def test_the_same_documentation_on_the_target_counts_as_landed(world):
    write_harvest()
    publication = world.published()
    (world.main / "README.md").write_text("before\nhalf\n")
    git(world.main, "commit", "-qam", "first half")
    (world.main / "README.md").write_text((world.tree / "README.md").read_text())
    git(world.main, "commit", "-qam", "second half")

    (landed,) = world.settle()

    assert (landed["status"], landed["landedAs"]) == ("published", "content")
    assert landed["publication"]["commit"] == publication["commit"]


def test_a_merge_that_review_changed_needs_the_merged_commit(world):
    write_harvest()
    publication = world.published()
    receipt_id = publication["receiptId"]
    merged = squash(world, publication["branch"], extra="reviewer's words\n")
    unrelated = git(world.main, "rev-parse", "HEAD~1")

    assert world.settle()[0]["status"] == "open"
    (refused,) = world.settle(receipt_id, "--merged-as", unrelated)
    assert (refused["status"], refused["message"]) == (
        "blocked",
        "merged commit changes none of the published paths",
    )
    (foreign,) = world.settle(receipt_id, "--merged-as", publication["commit"])
    assert foreign["message"] == "merged commit is not reachable from refs/heads/main"
    assert len(queue()) == 1

    (landed,) = world.settle(receipt_id, "--merged-as", merged)
    assert (landed["status"], landed["landedAs"]) == ("published", "stated")
    assert queue() == set()


def test_a_rejected_branch_gives_its_harvest_back(world):
    item = write_harvest()
    publication = world.published()

    released = world.ok("release", publication["receiptId"])

    assert released["status"] == "released"
    assert queue() == {item.harvest_id}
    assert git(world.main, "rev-parse", publication["branch"]) == publication["commit"]
    shutil.rmtree(world.tree)
    git(world.main, "worktree", "prune")
    assert world.begin()["status"] == "begun"


def test_a_landed_publication_cannot_be_released_and_published_again(world):
    write_harvest()
    publication = world.published()
    world.merge(publication["branch"])

    refused = world.ok("release", publication["receiptId"], "--not-landed")

    assert (refused["status"], refused["code"]) == ("refused", "landed")
    assert world.settle()[0]["status"] == "published"


def test_a_remote_tracking_base_is_the_target_even_when_local_main_is_old(world):
    write_harvest()
    git(world.main, "update-ref", "refs/remotes/origin/main", "main")
    begun = world.ok(
        *("begin", "--create", str(world.tree), "--repo", str(world.main)),
        *("--base", "origin/main", "--bundle", str(world.bundle)),
        *("--registry", str(world.registry)),
    )["publication"]
    assert begun["target"] == "refs/remotes/origin/main"
    world.edit()
    done = world.commit(begun["receiptId"])["publication"]
    old = git(world.main, "rev-parse", "main")

    git(world.main, "update-ref", "refs/remotes/origin/main", done["commit"])
    (landed,) = world.settle()

    assert (landed["status"], landed["targetCommit"]) == ("published", done["commit"])
    assert git(world.main, "rev-parse", "main") == old


def _killed_at(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *, after: bool = False
) -> Callable[[], None]:
    real = getattr(module, name)

    def kill(*args: Any, **kwargs: Any) -> None:
        if after:
            real(*args, **kwargs)
        raise Killed

    monkeypatch.setattr(module, name, kill)
    return lambda: monkeypatch.setattr(module, name, real)


@pytest.mark.parametrize("after", (False, True))
def test_a_begin_killed_around_the_worktree_is_released_and_redone(world, monkeypatch, after):
    item = write_harvest()
    restore = _killed_at(monkeypatch, publish_worktree, "_open_branch", after=after)
    with pytest.raises(Killed):
        world.begin()
    restore()

    (left,) = world.settle()
    assert left["status"] == "unfinished"
    assert left["publication"]["worktreeExists"] is after
    world.ok("release", left["publication"]["receiptId"])
    assert queue() == {item.harvest_id}
    redone = world.begin("--create", str(world.root / "redone"))
    assert [row["harvestId"] for row in redone["publication"]["harvests"]] == [item.harvest_id]


@pytest.mark.parametrize("step", ("_check_tree", "prepare_publish", "run_unattended"))
def test_a_commit_killed_before_git_commits_can_be_repeated(world, monkeypatch, step):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    restore = _killed_at(monkeypatch, publish_worktree, step)
    with pytest.raises(Killed):
        world.commit(publication["receiptId"])
    restore()

    assert world.settle()[0]["status"] == "unfinished"
    done = world.commit(publication["receiptId"])["publication"]
    assert git(world.main, "rev-list", "--count", f"main..{done['branch']}") == "1"


@pytest.mark.parametrize("removed", (False, True))
def test_a_commit_killed_before_it_was_recorded_is_adopted(world, monkeypatch, removed):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    restore = _killed_at(monkeypatch, publish_worktree, "record_commit")
    with pytest.raises(Killed):
        world.commit(publication["receiptId"])
    restore()
    if removed:
        shutil.rmtree(world.tree)

    if not removed:
        assert world.commit(publication["receiptId"])["status"] == "committed"
    (found,) = world.settle()
    assert found["status"] == "open"
    assert found["publication"]["commit"] == git(world.main, "rev-parse", publication["branch"])
    world.merge(publication["branch"])
    assert world.settle()[0]["status"] == "published"
    assert queue() == set()


@pytest.mark.parametrize(
    ("module", "name", "after"),
    (
        (publish_state, "_save_receipt_unlocked", False),
        (publish_state, "_save_receipt_unlocked", True),
        (registry, "commit_registry", False),
        (registry, "commit_registry", True),
        (publish_state, "_remove_receipt_unlocked", False),
    ),
)
def test_a_settle_killed_at_any_step_consumes_exactly_once(world, monkeypatch, module, name, after):
    item, other = write_harvest(), write_harvest("other", remote="github.com/me/other")
    publication = world.published()
    world.merge(publication["branch"])
    restore = _killed_at(monkeypatch, module, name, after=after)
    with pytest.raises(Killed):
        world.settle()
    restore()
    shutil.rmtree(world.tree)

    (resumed,) = world.settle()

    assert resumed["status"] == "published"
    assert [row["harvestId"] for row in resumed["publication"]["harvests"]] == [item.harvest_id]
    assert queue() == {other.harvest_id}
    assert publish_state.list_receipts() == ((), ())


def test_a_worktree_removed_before_the_commit_gives_the_harvest_back(world):
    item = write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    shutil.rmtree(world.tree)

    refused = world.commit(publication["receiptId"])

    assert (refused["status"], refused["code"]) == ("refused", "worktree-missing")
    assert refused["publication"]["worktreeExists"] is False
    world.ok("release", publication["receiptId"])
    assert queue() == {item.harvest_id}


def test_a_removed_worktree_inside_the_checkout_never_falls_through_to_it(world):
    write_harvest()
    (world.main / ".git" / "info" / "exclude").write_text("trees/\n")
    inside = world.main / "trees" / "docs"
    publication = world.begin("--create", str(inside))["publication"]
    shutil.rmtree(inside)
    inside.mkdir()
    (world.main / "README.md").write_text("someone's work\n")
    world.report.write_text("README.md\n")
    before = fingerprint(world.main)
    assert world.commit(publication["receiptId"])["code"] == "worktree-missing"
    assert fingerprint(world.main) == before


def _only_released_on_the_callers_word(world: World, receipt_id: str) -> None:
    pending = queue()
    assert world.settle()[0]["status"] == "blocked"
    refused = world.ok("release", receipt_id)
    assert (refused["status"], refused["code"]) == ("refused", "landing-unknown")
    assert len(publish_state.list_receipts()[0]) == 1
    assert world.ok("release", receipt_id, "--not-landed")["status"] == "released"
    assert queue() == pending


def test_a_vanished_repository_does_not_count_as_a_rejection(world):
    write_harvest()
    publication = world.published()
    shutil.rmtree(world.main)
    _only_released_on_the_callers_word(world, publication["receiptId"])


def _drop_branch(world: World, branch: str) -> None:
    git(world.main, "worktree", "remove", "--force", str(world.tree))
    git(world.main, "branch", "-qD", branch)


def _collect_garbage(world: World) -> None:
    git(world.main, "reflog", "expire", "--expire=now", "--all")
    git(world.main, "gc", "-q", "--prune=now")


def test_a_squashed_commit_that_git_deleted_does_not_count_as_a_rejection(world):
    write_harvest()
    publication = world.published()
    squash(world, publication["branch"])
    _drop_branch(world, publication["branch"])
    _collect_garbage(world)
    _only_released_on_the_callers_word(world, publication["receiptId"])


def test_the_merged_commit_can_be_named_after_git_deleted_the_original(world):
    write_harvest()
    publication = world.published()
    merged = squash(world, publication["branch"])
    _drop_branch(world, publication["branch"])
    _collect_garbage(world)
    (landed,) = world.settle(publication["receiptId"], "--merged-as", merged)
    assert (landed["status"], landed["landedAs"]) == ("published", "stated")
    assert queue() == set()


@pytest.mark.parametrize("command", ("merge-base", "cherry", "ls-tree"))
def test_a_failing_git_does_not_count_as_a_rejection(world, monkeypatch, command):
    write_harvest()
    publication = world.published()
    real = publish_git._run

    def broken(checkout: str, *args: str) -> subprocess.CompletedProcess[bytes]:
        failed = subprocess.CompletedProcess(args, 128, b"", b"fatal")
        return failed if args[0] == command else real(checkout, *args)

    monkeypatch.setattr(publish_git, "_run", broken)
    _only_released_on_the_callers_word(world, publication["receiptId"])


def test_a_shallow_clone_does_not_count_as_a_rejection(world):
    write_harvest()
    publication = world.published()
    head = git(world.main, "rev-parse", "main")
    (world.main / ".git" / "shallow").write_text(f"{head}\n")
    _only_released_on_the_callers_word(world, publication["receiptId"])


def test_a_renamed_target_can_be_named(world):
    write_harvest()
    publication = world.published()
    receipt_id = publication["receiptId"]
    world.merge(publication["branch"])
    git(world.main, "branch", "-m", "main", "trunk")

    assert world.settle()[0]["status"] == "blocked"
    assert world.ok("release", receipt_id)["code"] == "landing-unknown"
    own = world.ok("settle", receipt_id, "--target", publication["branch"])
    assert (own["status"], own["code"]) == ("refused", "unknown-target")
    (landed,) = world.settle(receipt_id, "--target", "trunk")

    assert (landed["status"], landed["landedAs"]) == ("published", "commit")
    assert landed["publication"]["target"] == "refs/heads/trunk"
    assert queue() == set()


@pytest.mark.parametrize("older", (0, 1))
def test_a_commit_from_before_the_publication_cannot_be_the_merged_one(world, older):
    item = write_harvest()
    for text in ("before\none\n", "before\ntwo\n"):
        (world.main / "README.md").write_text(text)
        git(world.main, "commit", "-qam", "earlier")
    publication = world.published()
    early = git(world.main, "rev-parse", f"main~{older}")
    (refused,) = world.settle(publication["receiptId"], "--merged-as", early)
    assert (refused["status"], refused["message"]) == (
        "blocked",
        "merged commit is older than the publication",
    )
    assert queue() == {item.harvest_id}


@pytest.mark.parametrize("change", ("edit", "damage", "delete"))
def test_a_changed_harvest_does_not_hold_up_the_others(world, change):
    changed, _other = write_harvest("s1"), write_harvest("s2", "cache")
    publication = world.published()
    world.merge(publication["branch"])
    if change == "edit":
        changed.path.write_text(changed.path.read_text() + "\nmore\n")
    elif change == "damage":
        changed.path.write_text("no metadata")
    else:
        changed.path.unlink()
    assert world.ok("release", publication["receiptId"])["code"] == "landed"

    (landed,) = world.settle()

    left = [] if change == "delete" else [changed.harvest_id]
    assert (landed["status"], landed["changedHarvests"]) == ("published", left)
    assert [path.name for path in harvests.harvests_dir().rglob("*.md")] == (
        [changed.path.name] if left else []
    )
    assert publish_state.list_receipts() == ((), ())


def test_changed_harvests_are_still_reported_after_an_interruption(world, monkeypatch):
    changed = write_harvest("s1")
    write_harvest("s2", "cache")
    publication = world.published()
    world.merge(publication["branch"])
    changed.path.write_text(changed.path.read_text() + "\nmore\n")
    restore = _killed_at(monkeypatch, registry, "commit_registry")
    with pytest.raises(Killed):
        world.settle()
    restore()
    assert world.settle()[0]["changedHarvests"] == [changed.harvest_id]
    assert queue() == {changed.harvest_id}


def test_a_half_consumed_publication_is_finished_without_its_repository(world, monkeypatch):
    write_harvest()
    publication = world.published()
    world.merge(publication["branch"])
    restore = _killed_at(monkeypatch, registry, "commit_registry")
    with pytest.raises(Killed):
        world.settle()
    restore()
    shutil.rmtree(world.main)
    assert world.settle(publication["receiptId"], "--target", "main")[0]["status"] == "published"
    assert publish_state.list_receipts() == ((), ())


def test_a_squash_beside_another_change_does_not_count_as_a_rejection(world):
    lines = [f"line {number}\n" for number in range(8)]
    (world.main / "README.md").write_text("".join(lines))
    git(world.main, "commit", "-qam", "long")
    write_harvest()
    receipt_id = world.begin()["publication"]["receiptId"]
    world.edit("".join([*lines[:6], "learned\n", *lines[6:]]))
    publication = world.commit(receipt_id)["publication"]
    (world.main / "README.md").write_text("".join([*lines[:3], "changed\n", *lines[4:]]))
    git(world.main, "commit", "-qam", "nearby")
    merged = squash(world, publication["branch"])

    (waiting,) = world.settle()
    assert (waiting["status"], "--merged-as" in waiting["message"]) == ("open", True)
    assert world.ok("release", receipt_id)["code"] == "landing-unknown"
    assert world.settle(receipt_id, "--merged-as", merged)[0]["status"] == "published"


def test_a_merged_commit_cannot_be_named_when_none_was_made(world, monkeypatch):
    item = write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    restore = _killed_at(monkeypatch, publish_worktree, "run_unattended")
    with pytest.raises(Killed):
        world.commit(publication["receiptId"])
    restore()
    (world.main / "README.md").write_text("typo\n")
    git(world.main, "commit", "-qam", "typo")
    typo = git(world.main, "rev-parse", "main")
    (unfinished,) = world.settle(publication["receiptId"], "--merged-as", typo)
    assert unfinished["status"] == "unfinished"
    assert queue() == {item.harvest_id}


def test_the_publications_own_branch_on_any_remote_is_no_target(world):
    write_harvest()
    publication = world.published()
    branch = publication["branch"]
    git(world.main, "remote", "add", "my/fork", "https://github.com/me/fork.git")
    for remote in ("origin", "my/fork", "gone/remote"):
        git(world.main, "update-ref", f"refs/remotes/{remote}/{branch}", publication["commit"])
        refused = world.ok("settle", publication["receiptId"], "--target", f"{remote}/{branch}")
        assert refused["code"] == "unknown-target"


def test_an_unreadable_harvest_file_is_not_taken_for_a_changed_one(world, monkeypatch):
    item = write_harvest()
    publication = world.published()
    world.merge(publication["branch"])
    real = harvests.load_harvest_path

    def broken(path: Path) -> harvests.Harvest:
        raise OSError("input/output error")

    monkeypatch.setattr(harvests, "load_harvest_path", broken)
    assert world.settle()[0]["status"] == "blocked"
    monkeypatch.setattr(harvests, "load_harvest_path", real)
    assert queue() == {item.harvest_id}
    assert world.settle()[0]["status"] == "published"


def test_a_harvest_edited_during_review_stays_claimed(world):
    item = write_harvest()
    world.published()
    item.path.write_text(item.path.read_text() + "\nmore\n")
    again = world.begin("--create", str(world.root / "again"))
    assert (again["status"], [row["code"] for row in again["retained"]]) == ("empty", ["claimed"])
    token = harvests.load_harvest_path(item.path).token
    base = git(world.main, "rev-parse", "main")
    code = cmd_harvests(
        [
            *("begin", "--repo-key", REMOTE, "--checkout", str(world.main), "--branch"),
            *("refs/heads/main", "--base", base, "--bundle", str(world.root / "private" / "b2.md")),
            *("--registry", str(world.registry), "--item", token),
        ]
    )
    assert code == 1
    assert "item is already claimed" in world.capsys.readouterr().err


def test_a_commit_merged_before_it_was_recorded_is_consumed(world, monkeypatch):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    restore = _killed_at(monkeypatch, publish_worktree, "record_commit")
    with pytest.raises(Killed):
        world.commit(publication["receiptId"])
    restore()
    world.merge(publication["branch"])
    _drop_branch(world, publication["branch"])

    (landed,) = world.settle()

    assert (landed["status"], landed["landedAs"]) == ("published", "commit")
    assert queue() == set()


def test_an_unrecorded_commit_without_its_branch_needs_the_callers_word(world, monkeypatch):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    restore = _killed_at(monkeypatch, publish_worktree, "record_commit")
    with pytest.raises(Killed):
        world.commit(publication["receiptId"])
    restore()
    merged = squash(world, publication["branch"])
    _drop_branch(world, publication["branch"])

    assert world.settle()[0]["status"] == "blocked"
    assert world.ok("release", publication["receiptId"])["code"] == "landing-unknown"
    (landed,) = world.settle(publication["receiptId"], "--merged-as", merged)
    assert (landed["status"], landed["landedAs"]) == ("published", "stated")
    assert queue() == set()


def test_an_unchecked_commit_that_landed_is_not_given_back(world):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    hook = world.main / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho more >> README.md; git add README.md\n")
    hook.chmod(0o755)
    assert world.commit(publication["receiptId"])["code"] == "commit-altered"
    hook.unlink()
    world.merge(publication["branch"])

    assert world.settle()[0]["status"] == "blocked"
    assert world.ok("release", publication["receiptId"])["code"] == "landed"
    tip = git(world.main, "rev-parse", publication["branch"])
    assert world.settle(publication["receiptId"], "--merged-as", tip)[0]["status"] == "published"


def test_a_landed_text_that_was_reverted_stays_published(world):
    write_harvest()
    publication = world.published()
    world.merge(publication["branch"])
    git(world.main, "revert", "--no-edit", "-m", "1", "HEAD")
    assert world.settle()[0]["status"] == "published"
    assert queue() == set()


def _live_session(world: World, item: harvests.Harvest, decision: str) -> Path:
    transcript = world.root / "s1.jsonl"
    transcript.write_text('{"type":"user","message":{"content":"hi"}}\n')
    reg = registry.empty_registry()
    reg["threads"] = [
        {
            "sessionId": "s1",
            "file": str(transcript),
            "project": "/gone/repo",
            "gitProjectLabel": "repo",
            "decision": decision,
            "harvestPath": [str(item.path)],
        }
    ]
    registry.save_registry(world.registry, reg)
    return transcript


def _without_paths(record: dict[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in record.items() if key != "harvestPath"}
    if isinstance(kept.get("thread"), dict):
        kept["thread"] = _without_paths(kept["thread"])
    return kept


@pytest.mark.parametrize("decision", ("harvested", "finished"))
def test_no_step_touches_a_session(world, monkeypatch, decision):
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a publication reached a session or started a scan")

    for target in (
        "ringleader.refresh.refresh_registry",
        "ringleader.lifecycle.archive_thread",
        "ringleader.compressed.open_text",
        "ringleader.export.render_conversation",
    ):
        monkeypatch.setattr(target, refuse)
    item = write_harvest()
    transcript = _live_session(world, item, decision)
    seen = (transcript.read_bytes(), transcript.stat().st_mtime_ns, transcript.stat().st_atime_ns)
    before = registry.load_registry(world.registry)["threads"]
    publication = world.published()
    world.merge(publication["branch"])

    (blocked,) = world.settle()

    assert (blocked["status"], blocked["liveSessions"]) == ("blocked", ["s1"])
    assert registry.load_registry(world.registry)["threads"] == before
    assert queue() == {item.harvest_id}
    stat = transcript.stat()
    assert (transcript.read_bytes(), stat.st_mtime_ns, stat.st_atime_ns) == seen

    reg = registry.load_registry(world.registry)
    reg["archived"], reg["threads"] = reg["threads"], []
    registry.save_registry(world.registry, reg)
    (archived,) = registry.load_registry(world.registry)["archived"]
    assert world.settle()[0]["status"] == "published"
    (record,) = registry.load_registry(world.registry)["archived"]
    assert record["harvestPath"] is None
    assert _without_paths(record) == _without_paths(archived)


def test_an_accepted_no_change_consumes_without_a_commit(world):
    write_harvest()
    publication = world.begin()["publication"]
    receipt_id = publication["receiptId"]
    assert cmd_harvests(["prepare", receipt_id, "--outcome", "no-change"]) == 0
    (settled,) = world.settle()
    assert (settled["status"], settled["publication"]["outcome"]) == ("published", "no-change")
    assert git(world.main, "rev-parse", publication["branch"]) == publication["base"]
    assert queue() == set()


def test_settle_leaves_another_registrys_publications_alone(world):
    write_harvest()
    world.published()
    foreign = world.root / "foreign.json"
    registry.save_registry(foreign, registry.empty_registry())
    assert world.ok("settle", "--registry", str(foreign))["results"] == []


def test_the_documents_keep_their_keys(world):
    write_harvest()
    begun = world.begin()
    world.edit()
    receipt_id = begun["publication"]["receiptId"]
    refused = world.ok("commit", receipt_id, "--report", str(world.root / "missing"))
    done = world.commit(receipt_id)
    settled = world.ok("settle", "--registry", str(world.registry))
    released = world.ok("release", receipt_id)

    common = {"version", "kind"}
    assert set(begun) == common | {"status", "publication", "bundle", "retained", "problems"}
    assert set(refused) == common | {"status", "code", "message", "paths", "publication"}
    assert set(done) == set(released) == common | {"status", "publication"}
    assert set(settled) == common | {"results", "problems"}
    assert set(settled["results"][0]) == {
        "status",
        "message",
        "targetCommit",
        "landedAs",
        "liveSessions",
        "changedHarvests",
        "publication",
    }
    assert [doc["kind"] for doc in (begun, done, settled, released)] == [
        f"harvest-worktree-{name}" for name in ("begin", "commit", "settle", "release")
    ]
    assert set(done["publication"]) == {
        "receiptId",
        "state",
        "outcome",
        "createdAt",
        "repository",
        "worktree",
        "worktreeExists",
        "branch",
        "branchExists",
        "base",
        "target",
        "subject",
        "commit",
        "changedPaths",
        "harvests",
    }
