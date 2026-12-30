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


_NOT_DOCS = "integrator changed a non-documentation path"
_INSTRUCTIONS = "integrator changed an agent instruction path"


@pytest.mark.parametrize("path", ("docs/a/guide.rst", "README", "SECURITY.txt", "CHANGELOG.md"))
def test_documents_can_be_committed(world, path):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit("text\n", path)
    assert world.commit(publication["receiptId"])["publication"]["changedPaths"] == [path]


@pytest.mark.parametrize(
    ("path", "reported", "message"),
    (
        ("src/app.py",) * 2 + (_NOT_DOCS,),
        ("AGENTS.md",) * 2 + (_INSTRUCTIONS,),
        (".github/workflows/security.yml",) * 2 + (_NOT_DOCS,),
        ("src/security.py",) * 2 + (_NOT_DOCS,),
        ("prompts/support-agent.md",) * 2 + (_NOT_DOCS,),
        ("security.sh",) * 2 + (_NOT_DOCS,),
        ("docs/conf.py",) * 2 + (_NOT_DOCS,),
        ("docs/requirements.txt",) * 2 + (_NOT_DOCS,),
        ("docs/.gitattributes",) * 2 + (_NOT_DOCS,),
        ("docs/.claude/rules.md",) * 2 + (_NOT_DOCS,),
        ("docs/GEMINI.md",) * 2 + (_INSTRUCTIONS,),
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


def _hook(world: World, body: str, name: str = "pre-commit") -> None:
    hook = world.main / ".git" / "hooks" / name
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


@pytest.mark.parametrize(
    ("name", "body"),
    (
        ("pre-commit", "echo unchecked >> README.md; git add README.md"),
        ("commit-msg", 'printf "\\nunchecked\\n" >> "$1"'),
        (
            "post-commit",
            '[ -n "$AGAIN" ] || { echo unchecked >> README.md; AGAIN=1 git commit -qam more; }',
        ),
    ),
)
def test_a_hook_that_adds_text_is_not_taken_for_the_checked_commit(world, name, body):
    item = write_harvest()
    publication = world.begin()["publication"]
    world.edit()
    _hook(world, body, name)
    assert world.commit(publication["receiptId"])["code"] == "commit-altered"
    assert world.settle()[0]["status"] == "unfinished"
    world.ok("release", publication["receiptId"])
    assert queue() == {item.harvest_id}


def test_a_git_hooks_environment_does_not_redirect_the_publication(world, monkeypatch):
    write_harvest()
    before = fingerprint(world.main)
    monkeypatch.setenv("GIT_DIR", str(world.main / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(world.main))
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
        ("settle", "--target", "main"),
        ("settle", "--repo", "x"),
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


def _refs(world: World) -> list[str]:
    return git(world.main, "for-each-ref", "--format=%(refname)").splitlines()


def _during_the_harvest_check(world: World, action: str) -> str:
    return _checker(
        world,
        f"import pathlib, subprocess\nif 'retry twice' in text:\n    {action}",
    )


def _add_worktree(world: World, branch: str, path: Path) -> str:
    add = ["git", "-C", str(world.main), "worktree", "add", "-q", "-b", branch, str(path)]
    return f"subprocess.run({add})"


def test_a_branch_made_by_someone_else_meanwhile_is_left_alone(world):
    item = write_harvest()
    theirs = world.root / "theirs"
    check = _during_the_harvest_check(world, _add_worktree(world, "docs-x", theirs))
    refused = world.begin("--branch", "docs-x", "--check", check)
    assert (refused["status"], refused["code"]) == ("refused", "git-failed")
    assert git(theirs, "rev-parse", "docs-x") == git(world.main, "rev-parse", "main")
    assert queue() == {item.harvest_id}
    assert publish_state.list_receipts()[0] == ()


@pytest.mark.parametrize("branch", ("theirs", "docs-x"))
def test_a_worktree_made_by_someone_else_meanwhile_is_left_alone(world, branch):
    write_harvest()
    (world.main / ".git" / "info" / "exclude").write_text(".env\n")
    env = world.tree / ".env"
    made = _add_worktree(world, branch, world.tree)
    check = _during_the_harvest_check(
        world, f"{made}; pathlib.Path({str(env)!r}).write_text('local')"
    )
    refused = world.begin("--branch", "docs-x", "--check", check)
    assert refused["code"] == "git-failed"
    assert refused["message"].count(str(world.tree)) == 1
    assert refused["message"].endswith("branch docs-x")
    assert env.read_text() == "local"
    assert f"refs/heads/{branch}" in _refs(world)


def test_a_failed_begin_removes_the_worktree_and_branch_it_made(world):
    write_harvest()
    _hook(world, '[ -n "$AGAIN" ] || AGAIN=1 git switch -q --detach', "post-checkout")
    assert world.begin("--branch", "docs-x")["code"] == "git-failed"
    assert not world.tree.exists()
    assert not world.bundle.exists()
    assert _refs(world) == ["refs/heads/main"]
    assert publish_state.list_receipts()[0] == ()


def test_a_failed_begin_keeps_a_worktree_that_a_hook_wrote_into(world):
    write_harvest()
    _hook(world, "echo stray > README.md", "post-checkout")
    refused = world.begin("--branch", "docs-x")
    assert (refused["code"], str(world.tree) in refused["message"]) == ("git-failed", True)
    assert (world.tree / "README.md").read_text() == "stray\n"


@pytest.mark.parametrize(
    ("data", "code"),
    (
        (f"token {GITHUB_TOKEN}\n".encode("utf-16"), "not-text"),
        (b"caf\xe9 " + GITHUB_TOKEN.encode(), "not-text"),
        (b"text\0" + GITHUB_TOKEN.encode(), "not-text"),
        (b"\xef\xbb\xbf" + GITHUB_TOKEN.encode(), "secret-found"),
        (b"word\n" * 40_000, None),
        (b"".join(b"line %d of a long file\n" % n for n in range(12_000)), "too-large"),
    ),
)
def test_text_that_the_checks_cannot_read_is_refused(world, data, code):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit("", "docs/new.md")
    (world.tree / "docs/new.md").write_bytes(data)
    assert world.commit(publication["receiptId"]).get("code") == code


def test_a_file_behind_a_git_filter_is_refused(world):
    (world.main / ".gitattributes").write_text("docs/*.md filter=pointer\n")
    git(world.main, "add", ".gitattributes")
    git(world.main, "commit", "-qm", "attributes")
    git(world.main, "config", "filter.pointer.clean", "shasum")
    write_harvest()
    publication = world.begin()["publication"]
    world.edit(f"{GITHUB_TOKEN}\n", "docs/new.md")
    refused = world.commit(publication["receiptId"])
    assert (refused["code"], refused["paths"]) == ("filtered-path", ["docs/new.md"])


def test_a_symlink_is_not_a_document(world):
    write_harvest()
    publication = world.begin()["publication"]
    (world.tree / "docs").mkdir()
    (world.tree / "docs" / "link.md").symlink_to("../README.md")
    world.report.write_text("docs/link.md\n")
    refused = world.commit(publication["receiptId"])
    assert (refused["code"], refused["message"]) == ("bad-report", "not a regular file")


@pytest.mark.parametrize("by_git", (False, True))
def test_a_renamed_document_is_committed(world, by_git):
    write_harvest()
    publication = world.begin()["publication"]
    (world.tree / "docs").mkdir()
    if by_git:
        git(world.tree, "mv", "README.md", "docs/guide.md")
    else:
        (world.tree / "README.md").rename(world.tree / "docs" / "guide.md")
    world.report.write_text("README.md\ndocs/guide.md\n")
    done = world.commit(publication["receiptId"])["publication"]
    assert git(world.main, "ls-tree", "-r", "--name-only", done["branch"]) == "docs/guide.md"


@pytest.mark.parametrize(
    "arguments", (("--subject", f"docs {GITHUB_TOKEN}"), ("--branch", f"docs/{GITHUB_TOKEN}"))
)
def test_a_secret_in_the_subject_or_branch_stops_begin(world, arguments):
    write_harvest()
    refused = world.begin(*arguments)
    assert (refused["status"], refused["code"]) == ("refused", "secret-found")
    assert GITHUB_TOKEN not in json.dumps(refused)
    assert publish_state.list_receipts()[0] == ()


@pytest.mark.parametrize("branch", ("Docs-Notes", "Main"))
def test_a_branch_that_differs_only_in_case_is_the_same_branch(world, branch):
    write_harvest()
    git(world.main, "branch", "docs-notes")
    git(world.main, "pack-refs", "--all")
    assert world.begin("--branch", branch)["code"] == "branch-exists"
    assert _refs(world) == ["refs/heads/docs-notes", "refs/heads/main"]


@pytest.mark.parametrize("path", ("docs/guide.md", "docs/commands/new.md"))
def test_agent_instructions_behind_a_link_are_not_documents(world, path):
    (world.main / "docs" / "commands").mkdir(parents=True)
    (world.main / "docs" / "guide.md").write_text("guide\n")
    (world.main / "docs" / "commands" / "run.md").write_text("run\n")
    (world.main / "AGENTS.md").symlink_to("docs/guide.md")
    (world.main / ".claude").mkdir()
    (world.main / ".claude" / "commands").symlink_to("../docs/commands")
    git(world.main, "add", "-A")
    git(world.main, "commit", "-qm", "links")
    write_harvest()
    publication = world.begin()["publication"]
    world.edit("changed\n", path)
    refused = world.commit(publication["receiptId"])
    assert (refused["code"], refused["message"]) == (
        "bad-report",
        "integrator changed an agent instruction path",
    )


def test_a_refused_new_file_can_be_dropped_for_the_retry(world):
    write_harvest()
    publication = world.begin()["publication"]
    world.edit(f"{GITHUB_TOKEN}\n", "docs/new.md")
    assert world.commit(publication["receiptId"])["code"] == "secret-found"
    (world.tree / "docs" / "new.md").unlink()
    world.edit()
    assert world.commit(publication["receiptId"])["publication"]["changedPaths"] == ["README.md"]


def test_a_harvests_title_counts_towards_the_limit(world):
    item = write_harvest("s1", "x" * (publish_state.MAX_BYTES - 1))
    begun = world.begin()
    assert [(row["harvestId"], row["code"]) for row in begun["retained"]] == [
        (item.harvest_id, "too-large")
    ]


def test_an_existing_bundle_file_is_never_overwritten(world):
    write_harvest()
    mine = world.root / "private" / "mine.md"
    mine.write_text("mine")
    assert world.begin("--bundle", str(mine))["code"] == "bundle-exists"
    assert mine.read_text() == "mine"


def test_a_bundle_that_appears_during_begin_is_not_overwritten(world):
    write_harvest()
    check = _during_the_harvest_check(world, f"open({str(world.bundle)!r}, 'w').write('mine')")
    assert world.begin("--check", check)["code"] == "bundle-exists"
    assert world.bundle.read_text() == "mine"
    assert publish_state.list_receipts()[0] == ()


@pytest.mark.parametrize("where", ("case", "separate", "unrelated"))
def test_paths_inside_any_checkout_are_recognised(world, where):
    write_harvest()
    source = world.main
    if where == "case":
        checkout = world.main.with_name("MAIN")
        if not checkout.exists():
            pytest.skip("the file system tells upper and lower case apart")
    else:
        checkout = world.root / "elsewhere"
        checkout.mkdir()
        git(checkout, "init", "-q", "--separate-git-dir", str(world.root / "gitdir"))
        if where == "separate":
            git(checkout, "remote", "add", "origin", f"https://{REMOTE}.git")
            git(checkout, "fetch", "-q", str(world.main), "main:main", "--update-head-ok")
            git(checkout, "reset", "-q", "--hard", "main")
            source = checkout
    inside = world.begin("--repo", str(source), "--create", str(checkout / "tree"))
    assert inside["code"] == "path-in-checkout"
    bundle = world.begin("--repo", str(source), "--bundle", str(checkout / "bundle.md"))
    assert bundle["code"] == "bundle-in-checkout"
    assert not (checkout / "tree").exists()


def test_the_local_namesake_of_the_target_is_not_a_fresh_branch(world):
    write_harvest()
    git(world.main, "update-ref", "refs/remotes/origin/main", "main")
    git(world.main, "switch", "-qc", "work")
    git(world.main, "worktree", "add", "-q", str(world.tree), "main")
    refused = _begin_named(world, "--branch", "main", "--target", "origin/main")
    assert (refused["status"], refused["code"]) == ("refused", "bad-branch")
