from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ringleader import harvests, publish_state, publish_worktree, registry
from ringleader.commands.harvests import cmd_harvests

from publish_worktree_helpers import (
    GIT_ENV,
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

    code, doc = world.run("release", publication["receiptId"])

    assert (code, doc["kind"]) == (1, "error")
    assert doc["message"] == "publication has landed on its target; settle it"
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


def test_a_vanished_repository_blocks_settling_but_not_the_release(world):
    item = write_harvest()
    publication = world.published()
    shutil.rmtree(world.main)
    (blocked,) = world.settle()
    assert (blocked["status"], blocked["message"]) == (
        "blocked",
        "target ref is missing: refs/heads/main",
    )
    world.ok("release", publication["receiptId"])
    assert queue() == {item.harvest_id}


def _live_session(world: World, item: harvests.Harvest) -> Path:
    transcript = world.root / "s1.jsonl"
    transcript.write_text('{"type":"user","message":{"content":"hi"}}\n')
    reg = registry.empty_registry()
    reg["threads"] = [
        {
            "sessionId": "s1",
            "file": str(transcript),
            "project": "/gone/repo",
            "gitProjectLabel": "repo",
            "decision": "harvested",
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


def test_no_step_touches_a_session(world, monkeypatch):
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
    transcript = _live_session(world, item)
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
