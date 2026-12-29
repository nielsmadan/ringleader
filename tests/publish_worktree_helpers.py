from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from ringleader import harvests, registry
from ringleader.commands.harvests import cmd_harvests

GITHUB_TOKEN = "ghp_" + "a1B2" * 9
REMOTE = "github.com/me/repo"
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


class Killed(BaseException):
    """Ends a command where a kill would: no `except Exception` cleanup gets to run."""


def git(checkout: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", "-C", str(checkout), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


def fingerprint(checkout: Path) -> dict[str, tuple[bytes, int]]:
    """Every file of the checkout, plus the parts of `.git` that belong to it alone."""
    own = [checkout / ".git" / name for name in ("HEAD", "index", "config")]
    files = [p for p in checkout.rglob("*") if p.is_file() and ".git" not in p.parts]
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in (*files, *own)}


@dataclass
class World:
    root: Path
    main: Path
    registry: Path
    capsys: pytest.CaptureFixture[str]

    @property
    def tree(self) -> Path:
        return self.root / "trees" / "docs"

    @property
    def bundle(self) -> Path:
        return self.root / "private" / "bundle.md"

    @property
    def report(self) -> Path:
        return self.root / "private" / "report.txt"

    def run(self, *args: str) -> tuple[int, dict[str, Any]]:
        self.capsys.readouterr()
        code = cmd_harvests(["worktree", *args])
        return code, json.loads(self.capsys.readouterr().out)

    def ok(self, *args: str) -> dict[str, Any]:
        code, doc = self.run(*args)
        assert code == 0, doc
        assert doc["version"] == 1
        return doc

    def begin(self, *extra: str) -> dict[str, Any]:
        self.bundle.unlink(missing_ok=True)
        return self.ok(
            *("begin", "--create", str(self.tree), "--repo", str(self.main), "--base", "main"),
            *("--bundle", str(self.bundle), "--registry", str(self.registry), *extra),
        )

    def edit(self, text: str = "before\nlearned: retry twice\n", path: str = "README.md") -> None:
        target = self.tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.report.write_text(f"{path}\n")

    def commit(self, receipt_id: str) -> dict[str, Any]:
        return self.ok("commit", receipt_id, "--report", str(self.report))

    def settle(self, *args: str) -> list[dict[str, Any]]:
        return self.ok("settle", *args, "--registry", str(self.registry))["results"]

    def published(self, *extra: str) -> dict[str, Any]:
        receipt_id = self.begin(*extra)["publication"]["receiptId"]
        self.edit()
        return self.commit(receipt_id)["publication"]

    def merge(self, branch: str) -> None:
        git(self.main, "merge", "-q", "--no-ff", "-m", "merge docs", branch)


def write_harvest(
    session: str = "s1",
    content: str = "retry twice",
    *,
    folder: str | None = "/gone/repo",
    remote: str | None = REMOTE,
    at: str = "2026-08-29T00:00:00+00:00",
) -> harvests.Harvest:
    path = harvests.write_harvest(
        session_id=session,
        name=session,
        folder_path=folder,
        repo_url=remote,
        harvested_at=at,
        content=content,
    )
    return harvests.load_harvest_path(path)


def queue() -> set[str]:
    return {item.harvest_id for item in harvests.snapshot_harvests().items}


def squash(world: World, branch: str, *, extra: str = "") -> str:
    (world.main / "NOTES.md").write_text("unrelated\n")
    git(world.main, "add", "NOTES.md")
    git(world.main, "commit", "-qm", "unrelated")
    git(world.main, "merge", "-q", "--squash", branch)
    if extra:
        with (world.main / "README.md").open("a") as handle:
            handle.write(extra)
        git(world.main, "add", "README.md")
    git(world.main, "commit", "-qm", "docs (#1)")
    return git(world.main, "rev-parse", "HEAD")


def build_repository(main: Path) -> Path:
    main.mkdir()
    git(main, "init", "-q", "--initial-branch=main")
    git(main, "config", "maintenance.auto", "false")
    git(main, "config", "gc.auto", "0")
    git(main, "config", "user.email", "test@example.com")
    git(main, "config", "user.name", "Test")
    git(main, "remote", "add", "origin", f"https://{REMOTE}.git")
    (main / "README.md").write_text("before\n")
    git(main, "add", "README.md")
    git(main, "commit", "-qm", "initial")
    return main


def build_world(tmp_path: Path, template: Path, capsys: pytest.CaptureFixture[str]) -> World:
    main = tmp_path / "main"
    shutil.copytree(template, main)
    (tmp_path / "private").mkdir()
    registry_path = tmp_path / "registry.json"
    registry.save_registry(registry_path, registry.empty_registry())
    return World(tmp_path, main, registry_path, capsys)
