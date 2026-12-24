from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from ringleader import harvests, publish_checks, publish_state
from ringleader.commands.harvests import cmd_harvests

from publish_worktree_helpers import (
    GIT_ENV,
    GITHUB_TOKEN,
    REMOTE,
    World,
    build_repository,
    build_world,
    fingerprint,
    git,
    queue,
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


def test_two_harvests_become_one_commit_and_the_main_checkout_stays_identical(world):
    first, second = write_harvest("s1", "retry twice"), write_harvest("s2", "cache the token")
    before = fingerprint(world.main)

    begun = world.begin("--branch", "docs-from-sessions", "--subject", "chore: keep session notes")
    publication = begun["publication"]
    assert (begun["status"], begun["retained"]) == ("begun", [])
    assert world.bundle.read_text().count("<!-- BEGIN HARVEST -->") == 2
    world.edit("before\nretry twice\ncache the token\n")
    done = world.commit(publication["receiptId"])

    result = done["publication"]
    assert done["status"] == "committed"
    assert result["repository"] == {
        "key": REMOTE,
        "path": str(world.main),
        "gitDir": str(world.main / ".git"),
    }
    assert (result["branch"], result["target"]) == ("docs-from-sessions", "refs/heads/main")
    assert {item["harvestId"] for item in result["harvests"]} == {
        first.harvest_id,
        second.harvest_id,
    }
    assert git(world.main, "rev-parse", "docs-from-sessions") == result["commit"]
    assert git(world.main, "log", "--format=%s", "main..docs-from-sessions") == (
        "chore: keep session notes"
    )
    assert git(world.tree, "status", "--porcelain") == ""
    assert fingerprint(world.main) == before
    assert git(world.main, "rev-parse", "main") == result["base"]


def _linked(world: World, *args: str) -> None:
    git(world.main, "worktree", "add", "-q", *args, str(world.tree), "main")


def _begin_named(world: World, *extra: str, worktree: Path | None = None) -> dict[str, Any]:
    return world.ok(
        *("begin", "--worktree", str(worktree or world.tree), "--bundle", str(world.bundle)),
        *("--registry", str(world.registry), "--target", "main", *extra),
    )


@pytest.mark.parametrize("shape", (("--detach",), ("-b", "parked")))
def test_a_named_worktree_moves_to_a_new_branch(world, shape):
    write_harvest()
    _linked(world, *shape)
    before = fingerprint(world.main)

    publication = _begin_named(world)["publication"]
    world.edit()
    done = world.commit(publication["receiptId"])["publication"]

    assert git(world.tree, "symbolic-ref", "--short", "HEAD") == done["branch"]
    assert done["branch"].startswith("harvest-docs-")
    assert git(world.main, "rev-parse", "main") == done["base"]
    if "parked" in shape:
        assert git(world.main, "rev-parse", "parked") == done["base"]
    assert fingerprint(world.main) == before


def test_a_named_worktree_keeps_the_fresh_branch_its_caller_made(world):
    write_harvest()
    _linked(world, "-b", "docs-today")
    publication = _begin_named(world, "--branch", "docs-today")["publication"]
    world.edit()
    done = world.commit(publication["receiptId"])["publication"]
    assert done["branch"] == "docs-today"
    assert git(world.main, "rev-parse", "docs-today") == done["commit"]


def test_the_main_checkout_is_refused_as_a_worktree(world):
    item = write_harvest()
    before = fingerprint(world.main)
    refused = _begin_named(world, worktree=world.main)
    assert (refused["status"], refused["code"]) == ("refused", "main-checkout")
    assert fingerprint(world.main) == before
    assert queue() == {item.harvest_id}
    assert publish_state.list_receipts()[0] == ()


def test_a_dirty_worktree_keeps_the_harvest_and_the_dirt(world):
    write_harvest()
    _linked(world, "--detach")
    (world.tree / "scratch.txt").write_text("mine")
    refused = _begin_named(world)
    assert (refused["status"], refused["code"]) == ("refused", "dirty-worktree")
    assert (world.tree / "scratch.txt").read_text() == "mine"
    assert publish_state.list_receipts()[0] == ()


def test_a_worktree_in_a_conflict_is_refused(world):
    write_harvest()
    _linked(world, "-b", "side")
    (world.tree / "README.md").write_text("side\n")
    git(world.tree, "commit", "-qam", "side")
    (world.main / "README.md").write_text("main\n")
    git(world.main, "commit", "-qam", "main")
    with pytest.raises(subprocess.CalledProcessError):
        git(world.tree, "merge", "main")
    assert _begin_named(world)["code"] == "operation-in-progress"


def test_a_base_with_commits_of_its_own_is_refused(world):
    write_harvest()
    _linked(world, "-b", "side")
    git(world.tree, "commit", "-q", "--allow-empty", "-m", "unmerged work")
    assert _begin_named(world)["code"] == "base-not-in-target"


@pytest.mark.parametrize(
    ("arguments", "code"),
    (
        (("--branch", "main"), "branch-exists"),
        (("--branch", "a..b"), "bad-branch"),
        (("--target", "nowhere"), "unknown-target"),
        (("--base", "nowhere"), "unknown-base"),
        (("--create", "{main}/tree"), "path-in-checkout"),
        (("--create", "{main}/.git/tree"), "path-in-checkout"),
        (("--create", "{main}"), "path-exists"),
        (("--bundle", "{main}/bundle.md"), "bundle-in-checkout"),
        (("--repo", "{root}/private"), "not-a-worktree"),
    ),
)
def test_begin_refuses_a_bad_request_without_claiming(world, arguments, code):
    write_harvest()
    before = fingerprint(world.main)
    places = {"main": world.main, "root": world.root}
    refused = world.begin(*(argument.format(**places) for argument in arguments))
    assert (refused["status"], refused["code"]) == ("refused", code)
    assert publish_state.list_receipts()[0] == ()
    assert fingerprint(world.main) == before
    assert git(world.main, "branch", "--format=%(refname:short)") == "main"


def test_an_ignored_folder_inside_the_checkout_can_hold_the_worktree(world):
    write_harvest()
    (world.main / ".git" / "info" / "exclude").write_text("trees/\n")
    begun = world.begin("--create", str(world.main / "trees" / "docs"))
    assert begun["status"] == "begun"
    assert git(world.main, "status", "--porcelain") == ""


def test_unclear_destinations_stay_queued_and_are_named(world):
    other = world.root / "other"
    other.mkdir()
    git(other, "init", "-q")
    git(other, "remote", "add", "origin", "https://github.com/me/other.git")
    good = write_harvest("good")
    homeless = write_harvest("homeless", folder=None, remote=None)
    renamed = write_harvest("renamed", folder=str(world.main), remote="github.com/me/old-name")
    reused = write_harvest("reused", folder=str(other), remote=REMOTE)
    elsewhere = write_harvest("elsewhere", folder=str(other), remote="github.com/me/other")

    begun = world.begin()

    assert [row["harvestId"] for row in begun["publication"]["harvests"]] == [good.harvest_id]
    assert {(row["harvestId"], row["code"]) for row in begun["retained"]} == {
        (item.harvest_id, "unclear-destination") for item in (homeless, renamed, reused)
    }
    named = world.ok(
        *("begin", "--create", str(world.root / "second"), "--repo", str(world.main)),
        *("--base", "main", "--bundle", str(world.root / "private" / "b2.md")),
        *("--registry", str(world.registry), "--item", elsewhere.token, "--item", "x:y"),
    )
    assert (named["status"], {row["code"] for row in named["retained"]}) == (
        "empty",
        {"other-repository", "unknown-item"},
    )


def test_a_repository_without_a_remote_matches_by_folder(world):
    git(world.main, "remote", "remove", "origin")
    _linked(world, "--detach")
    from_main = write_harvest("a", folder=str(world.main), remote=None)
    from_worktree = write_harvest("b", folder=str(world.tree), remote=None)
    publication = world.begin("--create", str(world.root / "fresh"))["publication"]
    assert {row["harvestId"] for row in publication["harvests"]} == {
        from_main.harvest_id,
        from_worktree.harvest_id,
    }
    assert publication["repository"]["key"] == str(world.main)


def test_a_backlog_over_the_bundle_limit_goes_oldest_first(world):
    size = publish_state.MAX_BYTES // 2 - 100
    late, early, middle = (
        write_harvest(f"s{day}", "é" * (size // 2), at=f"2026-08-{day}T00:00:00+00:00")
        for day in (29, 27, 28)
    )
    huge = write_harvest("huge", "x" * (publish_state.MAX_BYTES + 1))
    begun = world.begin()
    assert {row["harvestId"] for row in begun["publication"]["harvests"]} == {
        early.harvest_id,
        middle.harvest_id,
    }
    assert {(row["harvestId"], row["code"]) for row in begun["retained"]} == {
        (late.harvest_id, "over-limit"),
        (huge.harvest_id, "too-large"),
    }


def _checker(world: World, body: str) -> str:
    script = world.root / "private" / "check.py"
    script.write_text(f"import sys\ntext = sys.stdin.read()\n{body}\n")
    return f"{sys.executable} {script}"


def test_a_harvest_with_a_secret_is_named_and_left_out(world):
    bad = write_harvest("bad", f"use {GITHUB_TOKEN}")
    good = write_harvest("good")
    begun = world.begin()
    assert [(row["harvestId"], row["code"]) for row in begun["retained"]] == [
        (bad.harvest_id, "secret-found")
    ]
    assert [row["harvestId"] for row in begun["publication"]["harvests"]] == [good.harvest_id]
    assert GITHUB_TOKEN not in json.dumps(begun) + world.bundle.read_text()


def test_the_callers_check_can_refuse_one_harvest(world):
    bad = write_harvest("bad", "about project bluebird")
    write_harvest("good")
    check = _checker(world, "print(text); sys.exit('bluebird' in text)")
    begun = world.begin("--check", check)
    assert [(row["harvestId"], row["code"]) for row in begun["retained"]] == [
        (bad.harvest_id, "check-refused")
    ]
    assert "bluebird" not in json.dumps(begun)


@pytest.mark.parametrize(
    ("text", "path", "check", "code", "paths"),
    (
        (f"before\ntoken {GITHUB_TOKEN}\n", "README.md", None, "secret-found", ["README.md"]),
        ("bluebird\n", "docs/new.md", "'bluebird' in text", "check-refused", ["docs/new.md"]),
        ("fine\n", "docs/bluebird.md", "'bluebird' in text", "check-refused", []),
        ("fine\n", "docs/new.md", "'chore: update docs' in text", "check-refused", []),
    ),
)
def test_a_refused_text_is_not_committed(world, text, path, check, code, paths):
    item = write_harvest()
    extra = ("--check", _checker(world, f"print(text); sys.exit({check})")) if check else ()
    publication = world.begin(*extra)["publication"]
    world.edit(text, path)

    refused = world.commit(publication["receiptId"])

    assert (refused["status"], refused["code"], refused["paths"]) == ("refused", code, paths)
    assert [row["harvestId"] for row in refused["publication"]["harvests"]] == [item.harvest_id]
    assert GITHUB_TOKEN not in json.dumps(refused)
    assert "bluebird" not in json.dumps(refused["message"])
    assert git(world.main, "rev-parse", publication["branch"]) == publication["base"]
    assert queue() == {item.harvest_id}

    (world.tree / path).unlink()
    git(world.tree, "reset", "-q", "--hard")
    world.edit("before\nharmless\n")
    if code == "secret-found":
        assert world.commit(publication["receiptId"])["status"] == "committed"


def test_an_example_key_already_in_the_docs_does_not_block_a_new_line(world):
    (world.main / "README.md").write_text(f"before\nexample: {GITHUB_TOKEN}\n")
    git(world.main, "commit", "-qam", "example")
    write_harvest()
    publication = world.begin()["publication"]
    world.edit(f"before\nexample: {GITHUB_TOKEN}\nretry twice\n")
    assert world.commit(publication["receiptId"])["status"] == "committed"


def test_a_missing_check_stops_begin_before_anything_is_claimed(world):
    write_harvest()
    refused = world.begin("--check", str(world.root / "no-such-check"))
    assert (refused["status"], refused["code"]) == ("refused", "check-failed")
    assert publish_state.list_receipts()[0] == ()
    assert not world.tree.exists()


def _vanish(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    (world.root / "private" / "tool").unlink()


def _crash(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    (world.root / "private" / "tool").write_text("#!/bin/sh\nkill -9 $$\n")


def _hang(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publish_checks.find_failure, "__kwdefaults__", {"timeout": 0.3})
    (world.root / "private" / "tool").write_text("#!/bin/sh\nsleep 30\n")


@pytest.mark.parametrize("breakage", (_vanish, _crash, _hang))
def test_a_check_that_breaks_after_begin_blocks_the_commit(world, monkeypatch, breakage):
    item = write_harvest()
    tool = world.root / "private" / "tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    publication = world.begin("--check", str(tool))["publication"]
    world.edit()
    breakage(world, monkeypatch)

    refused = world.commit(publication["receiptId"])

    assert (refused["status"], refused["code"]) == ("refused", "check-failed")
    assert git(world.main, "rev-parse", publication["branch"]) == publication["base"]
    assert queue() == {item.harvest_id}


def test_the_receipt_listing_does_not_show_check_arguments(world):
    write_harvest()
    world.begin("--check", f"{_checker(world, '')} --key hidden-argument")
    assert cmd_harvests(["recover", "--json", "--registry", str(world.registry)]) == 0
    listing = world.capsys.readouterr().out
    assert json.loads(listing)["receipts"][0]["worktree"]["target"] == "refs/heads/main"
    assert "hidden-argument" not in listing


@pytest.mark.parametrize(
    ("path", "reported", "message"),
    (
        ("src/app.py", "src/app.py", "integrator changed a non-documentation path"),
        ("AGENTS.md", "AGENTS.md", "integrator changed a non-documentation path"),
        ("docs/new.md", "README.md", "integrator report does not match Git status"),
    ),
)
def test_only_reported_documentation_is_committed(world, path, reported, message):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit("text\n", path)
    world.report.write_text(f"{reported}\n")
    refused = world.commit(publication["receiptId"])
    assert (refused["code"], refused["message"]) == ("bad-report", message)
    assert git(world.tree, "diff", "--cached", "--name-only") == ""


def _hook(world: World, body: str) -> None:
    hook = world.main / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{body}\n")
    hook.chmod(0o755)


def test_a_hook_that_refuses_leaves_the_publication_retryable(world):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    _hook(world, "exit 1")
    assert world.commit(publication["receiptId"])["code"] == "commit-failed"
    assert world.settle()[0]["status"] == "unfinished"
    _hook(world, "exit 0")
    assert world.commit(publication["receiptId"])["status"] == "committed"


def test_a_hook_that_changes_the_text_is_not_taken_for_the_checked_commit(world):
    item = write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    _hook(world, "echo unchecked >> README.md; git add README.md")
    assert world.commit(publication["receiptId"])["code"] == "commit-altered"
    assert world.settle()[0]["status"] == "unfinished"
    world.ok("release", publication["receiptId"])
    assert queue() == {item.harvest_id}


def test_a_git_hooks_environment_does_not_redirect_the_publication(world, monkeypatch):
    write_harvest()
    before = fingerprint(world.main)
    monkeypatch.setenv("GIT_DIR", str(world.main / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(world.main / ".git" / "index"))
    publication = world.begin()["publication"]
    world.edit()
    assert world.commit(publication["receiptId"])["status"] == "committed"
    assert fingerprint(world.main) == before


def test_the_checkout_commands_cannot_bypass_the_checks_or_the_landing(world):
    write_harvest()
    receipt_id = world.begin()["publication"]["receiptId"]
    world.edit()
    git(world.tree, "add", "README.md")
    prepare = ["prepare", receipt_id, "--outcome", "changed", "--paths-file", str(world.report)]
    assert cmd_harvests([*prepare, "--tree", git(world.tree, "write-tree")]) == 1
    assert "use rl harvests worktree commit" in world.capsys.readouterr().err
    done = world.commit(receipt_id)["publication"]
    assert cmd_harvests(["consume", receipt_id, "--commit", done["commit"]]) == 1
    assert "has not landed on refs/heads/main" in world.capsys.readouterr().err


def test_a_damaged_receipt_is_reported_and_stops_new_claims(world):
    write_harvest()
    damaged = publish_state.publish_receipts_dir() / f"{'0' * 32}.json"
    damaged.parent.mkdir(parents=True)
    damaged.write_text("{")
    assert world.begin()["code"] == "recovery-required"
    doc = world.ok("settle", "--registry", str(world.registry))
    assert doc["problems"] == [{"path": str(damaged), "message": "invalid JSON"}]


@pytest.mark.parametrize(
    "arguments",
    (
        (),
        ("begin", "--bundle", "b"),
        ("begin", "--create", "x", "--bundle", "b"),
        ("begin", "--worktree", "x", "--base", "main", "--bundle", "b"),
        ("begin", "--worktree", "x", "--bundle", "b", "--subject", "two\nlines"),
        ("begin", "--worktree", "x", "--bundle", "b", "--check", " "),
        ("settle", "--merged-as", "a" * 40),
        ("merge",),
    ),
)
def test_usage_errors_print_no_document(world, arguments: Sequence[str]):
    world.capsys.readouterr()
    with pytest.raises(SystemExit) as stopped:
        cmd_harvests(["worktree", *arguments])
    assert stopped.value.code == 2
    assert world.capsys.readouterr().out == ""


def test_an_unreadable_harvest_is_reported_and_does_not_stop_the_others(world):
    write_harvest()
    broken = harvests.harvests_dir() / "broken.md"
    broken.write_text("no metadata")
    begun = world.begin()
    assert begun["status"] == "begun"
    assert [problem["path"] for problem in begun["problems"]] == [str(broken)]
    assert broken.exists()
