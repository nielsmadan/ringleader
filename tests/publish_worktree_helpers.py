from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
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


def _contents(root: Path) -> dict[Path, bytes]:
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@dataclass(frozen=True)
class Start:
    root: Path
    files: dict[Path, bytes]
    harvest: Path
    publication: dict[str, Any]

    def copy_to(
        self, root: Path, present: dict[Path, bytes]
    ) -> tuple[harvests.Harvest, dict[str, Any]]:
        """Adds what the start has beyond the files already `present` in `root`."""
        assert present.keys() <= self.files.keys()
        old, new = os.fsencode(self.root), os.fsencode(root)
        for folder in (path for path in self.root.rglob("*") if path.is_dir()):
            (root / folder.relative_to(self.root)).mkdir(exist_ok=True)
        for path, data in self.files.items():
            if data != present.get(path):
                shutil.copy2(self.root / path, root / path)
                if old in data:
                    (root / path).write_bytes(data.replace(old, new))
        # macOS also spells /private/var as /var
        other_spelling = old.removeprefix(b"/private")
        left = [str(path) for path, data in _contents(root).items() if other_spelling in data]
        assert left == [], "a copied file still names the folder it was copied from"
        publication = json.dumps(self.publication).replace(str(self.root), str(root))
        return harvests.load_harvest_path(root / self.harvest), json.loads(publication)


@dataclass
class Template:
    """The repository every test copies, and the states most tests begin from: each made with the
    real commands once."""

    folder: Path
    repository: dict[Path, bytes]
    starts: dict[str, Start] = field(default_factory=dict)

    @classmethod
    def build(cls, folder: Path) -> Template:
        return cls(folder, _contents(build_repository(folder / "main")))

    def get(self, name: str, capsys: pytest.CaptureFixture[str]) -> Start:
        if name not in self.starts:
            root = self.folder / name
            shutil.rmtree(root, ignore_errors=True)  # left by a build that failed
            root.mkdir()
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("XDG_DATA_HOME", str(root / "_data"))
                world = build_world(root, self, capsys)
                if name == "begun":
                    item, publication = write_harvest(), world.begin()["publication"]
                else:
                    item, publication = world.copy_begun()
                    world.edit()
                    publication = world.commit(publication["receiptId"])["publication"]
            harvest = item.path.relative_to(root)
            self.starts[name] = Start(root, _contents(root), harvest, publication)
        return self.starts[name]

    def check_unchanged(self) -> None:
        saved = {self.folder / "main": self.repository}
        saved |= {start.root: start.files for start in self.starts.values()}
        for root, files in saved.items():
            assert _contents(root) == files, "a test changed the state others copy"


@dataclass
class World:
    root: Path
    main: Path
    registry: Path
    capsys: pytest.CaptureFixture[str]
    template: Template
    untouched: dict[Path, bytes]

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

    def _copy(self, name: str) -> tuple[harvests.Harvest, dict[str, Any]]:
        assert _contents(self.root) == self.untouched, "copy a start before changing the world"
        return self.template.get(name, self.capsys).copy_to(self.root, self.untouched)

    def copy_begun(self) -> tuple[harvests.Harvest, dict[str, Any]]:
        """The state after `write_harvest()` and `begin()`; call it first in a test."""
        return self._copy("begun")

    def copy_published(self) -> tuple[harvests.Harvest, dict[str, Any]]:
        """The state after `write_harvest()` and `published()`; call it first in a test."""
        return self._copy("published")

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
    git(main, "init", "-q", "--initial-branch=main", "--template=")
    (main / ".git" / "info").mkdir()
    git(main, "config", "maintenance.auto", "false")
    git(main, "config", "gc.auto", "0")
    git(main, "config", "user.email", "test@example.com")
    git(main, "config", "user.name", "Test")
    git(main, "remote", "add", "origin", f"https://{REMOTE}.git")
    (main / "README.md").write_text("before\n")
    git(main, "add", "README.md")
    git(main, "commit", "-qm", "initial")
    return main


def build_world(tmp_path: Path, template: Template, capsys: pytest.CaptureFixture[str]) -> World:
    main = tmp_path / "main"
    shutil.copytree(template.folder / "main", main)
    (tmp_path / "private").mkdir()
    registry_path = tmp_path / "registry.json"
    registry.save_registry(registry_path, registry.empty_registry())
    return World(tmp_path, main, registry_path, capsys, template, _contents(tmp_path))
