"""Move a workspace directory and take its sessions with it.

Three things have to change together, and they are owned by three different places:

  the directory      — moved on disk here
  session storage    — reached through the source seam, in one of two shapes:
                       an agent that keys storage by launch cwd has it relocated
                       (`WorkspaceRelocatingSource`), while one that files
                       transcripts flat and records the cwd in its own index has
                       that entry rewritten in place (`WorkspaceRebindingSource`);
                       without this the sessions stay unreachable from the new path
  the registry       — retargeted and pinned, or the next scan reverts it from the
                       transcript's stale baked-in cwd

`move` does all three. `retarget` does the last two, for when the directory was
already moved by hand — which is also what makes `move` re-runnable, since a failure
after the directory moved leaves exactly that state.

A fourth kind of state also breaks, and is deliberately NOT repaired here: build
artifacts inside the tree that bake in an absolute path (`.venv`, `node_modules`,
`target`). Those are reported, never rewritten. The dividing line is who else can
fix it — an editable `.pth` under `~/.local/share/uv/tools` lives outside the moved
tree and nothing but this command knows the move happened, whereas a virtualenv is
derived state whose own package manager regenerates it correctly. Rewriting the
paths inside build artifacts would mean tracking every one of those formats forever,
and a subtly wrong rewrite leaves something that half-works.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

from .. import exclusions, gitinfo, publish_state, refresh, registry, scanner
from ..agents import source_of
from ..slug import is_beneath, normalize, remap
from ..sources.base import IndexUpdate, WorkspaceRebindingSource, WorkspaceRelocatingSource
from ..stateio import publish_lock, sigterm_deferred
from . import default_registry


@dataclass
class _Plan:
    old: str
    new: str
    threads: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    arch: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    whole: list[tuple[str, str, str]] = field(default_factory=list)
    per: list[tuple[dict[str, Any], str, str]] = field(default_factory=list)
    rebind: list[tuple[dict[str, Any], str, str]] = field(default_factory=list)
    unsupported: list[dict[str, Any]] = field(default_factory=list)  # storage can't be followed
    receipts: list[publish_state.PublishReceipt] = field(default_factory=list)
    already_done: bool = False  # nothing beneath OLD, but NEW already has sessions


@cache
def _git_for(new_project: str) -> dict[str, str | None] | None:
    return gitinfo.project_record(new_project)


@dataclass(frozen=True)
class _Sources:
    """The two source shapes a move drives, resolved once and carried together. They
    are always needed as a pair: a plan built with only one silently misclassifies
    every session belonging to the other."""

    relocating: dict[str, WorkspaceRelocatingSource]
    rebinding: dict[str, WorkspaceRebindingSource]


def _resolve_sources() -> _Sources:
    return _Sources(
        relocating=scanner.sources_with("relocates_workspace", WorkspaceRelocatingSource),
        rebinding=scanner.sources_with("rebinds_workspace", WorkspaceRebindingSource),
    )


def _drifted(thread: dict[str, Any], srcs: _Sources) -> bool:
    """True when the session's recorded cwd is not the directory it was launched in
    — a worktree, or any session that cd'd. Its storage lives under the launch dir's
    slug, so it can never ride along with a rename keyed on the recorded cwd.

    Takes the sources already resolved for this plan rather than re-resolving one
    per thread, which is what made planning many sessions expensive."""
    name = source_of(thread)
    relocating = srcs.relocating.get(name)
    if relocating is None:
        raise ValueError(f"{name} does not file sessions under a workspace directory")
    stored = relocating.storage_dir(thread["file"])
    return stored.name != relocating.storage_for(thread["project"]).name


def _listing(relocating: WorkspaceRelocatingSource, slug_dir: Path) -> list[Path]:
    """The transcripts stored in `slug_dir`, read once per directory rather than once
    per thread."""
    key = str(slug_dir)
    if _LISTINGS.get(key) is None:
        try:
            _LISTINGS[key] = relocating.stored_transcripts(slug_dir)
        except OSError:
            _LISTINGS[key] = []
    return _LISTINGS[key]


_LISTINGS: dict[str, list[Path]] = {}


def build_plan(
    reg: dict[str, Any],
    old: str,
    new: str,
    srcs: _Sources,
    *,
    registry_path: str | None = None,
    move_files: bool = True,
) -> _Plan:
    _LISTINGS.clear()
    for record in (*reg.get("threads", []), *reg.get("archived", [])):
        if is_beneath((record.get("thread") or record).get("project"), old):
            exclusions.check_record(record)
    plan = _Plan(old=old, new=new)
    plan.threads = [
        (t, remap(t["project"], old, new))
        for t in reg.get("threads", [])
        if is_beneath(t.get("project"), old)
    ]
    for record in reg.get("archived", []):
        embedded = record.get("thread") or {}
        if is_beneath(embedded.get("project"), old):
            plan.arch.append((record, remap(embedded["project"], old, new)))
    if registry_path is not None:
        plan.receipts = list(
            publish_state.matching_worktree_receipts(
                registry_path,
                old,
                new,
                old_real=os.path.realpath(old),
                new_real=os.path.realpath(new),
                verify_at="old" if move_files else "new",
            )
        )

    if not plan.threads and not plan.arch and not plan.receipts:
        plan.already_done = any(is_beneath(t.get("project"), new) for t in reg.get("threads", []))
    matched = {t.get("file") for t, _ in plan.threads}
    seen: set[str] = set()
    movable_by_dir: dict[str, bool] = {}
    for thread, new_project in plan.threads:
        source = source_of(thread)
        if not thread.get("file"):
            plan.unsupported.append(thread)
            continue
        # Checked before the slug-directory logic below: these sources move no
        # transcript, so a slug dir and its siblings say nothing about them.
        if source in srcs.rebinding:
            plan.rebind.append((thread, source, new_project))
            continue
        if source not in srcs.relocating:
            plan.unsupported.append(thread)
            continue
        relocating = srcs.relocating[source]
        slug_dir = relocating.storage_dir(thread["file"])
        key = str(slug_dir)
        if key not in movable_by_dir:
            names = {str(x) for x in _listing(relocating, slug_dir)}
            # A whole directory may only be renamed when we own every session in it, and
            # only when none of them has drifted — a drifted sibling would otherwise be
            # scheduled for a second, per-session move out of a directory already gone.
            movable_by_dir[key] = (
                bool(names)
                and names <= matched
                and not any(_drifted(t, srcs) for t, _ in plan.threads if t.get("file") in names)
            )
        if movable_by_dir[key]:
            if str(slug_dir) not in seen:
                seen.add(str(slug_dir))
                exclusions.check_tree(slug_dir)
                plan.whole.append((source, thread["project"], new_project))
        else:
            plan.per.append((thread, source, new_project))
    return plan


def _same_session_at(relocating: WorkspaceRelocatingSource, dst: Path, session_id: str) -> bool:
    """True when `dst` is a transcript whose parsed session ID matches `session_id`."""
    if not dst.is_file():
        return False
    discover = getattr(relocating, "discover_files", None)
    parse = getattr(relocating, "parse", None)
    if not callable(discover) or not callable(parse):
        return False
    try:
        refs = list(discover([dst]))
        return len(refs) == 1 and bool(parse(refs[0]).session_id == session_id)
    except (OSError, ValueError, RuntimeError):
        return False


def _session_already_moved(
    relocating: WorkspaceRelocatingSource,
    old_file: Path,
    dst: Path,
    session_id: str,
) -> bool:
    """True when the old transcript is gone and `dst` holds the same session."""
    if not dst.exists():
        return False
    if old_file != dst and old_file.exists():
        return False
    return _same_session_at(relocating, dst, session_id)


def _whole_already_moved(
    plan: _Plan,
    relocating: WorkspaceRelocatingSource,
    source: str,
    old_cwd: str,
    new_cwd: str,
) -> bool:
    src = relocating.storage_for(old_cwd)
    dst = relocating.storage_for(new_cwd)
    if src != dst and src.exists():
        return False
    members = [
        (t, new_project)
        for t, new_project in plan.threads
        if source_of(t) == source
        and t.get("file")
        and relocating.storage_dir(t["file"]) in (src, dst)
    ]
    if not members:
        return False
    for t, new_project in members:
        old_file = Path(t["file"])
        stored = relocating.storage_dir(t["file"])
        dst_file = relocating.storage_for(new_project) / old_file.relative_to(stored)
        if not _session_already_moved(relocating, old_file, dst_file, t["sessionId"]):
            return False
    return True


def collisions(plan: _Plan, srcs: _Sources, *, allow_already_moved: bool = False) -> list[str]:
    """Destinations that already hold session storage. Refused rather than merged:
    merging renames the colliding session and rewrites its sessionId, which is the
    registry's primary key."""
    out = []
    for source, old_cwd, new_cwd in plan.whole:
        relocating = srcs.relocating[source]
        dst = relocating.storage_for(new_cwd)
        if dst.exists() and not (
            allow_already_moved and _whole_already_moved(plan, relocating, source, old_cwd, new_cwd)
        ):
            out.append(str(dst))
    for thread, source, new_project in plan.per:
        relocating = srcs.relocating[source]
        transcript = Path(thread["file"])
        stored = relocating.storage_dir(thread["file"])
        dst = relocating.storage_for(new_project) / transcript.relative_to(stored)
        already_moved = allow_already_moved and _session_already_moved(
            relocating, transcript, dst, thread["sessionId"]
        )
        if dst.exists() and not already_moved:
            out.append(str(dst))
        for companion, companion_dst in scanner.companion_moves(source, transcript, dst):
            # only ones we would actually move: that is what relocate_session refuses on
            if (
                companion.exists()
                and companion != companion_dst
                and companion.is_relative_to(stored)
                and companion_dst.exists()
            ):
                out.append(str(companion_dst))
    return out


def _refuse_empty(
    plan: _Plan, old: str, verb: str, *, move_files: bool, allow_empty: bool
) -> int | None:
    """Nothing matched. For `retarget` that is simply an error; for `move` it is a
    near-certain mistake — matching is lexical and case-sensitive while the filesystem
    is neither, so a mistyped, case-differing or symlinked OLD would move the directory
    and orphan every session under it without any error."""
    if plan.threads or plan.arch or plan.receipts:
        return None
    if not move_files:
        if plan.already_done:
            print(f"nothing to retarget — already recorded beneath {plan.new}")
            return 0
        print(f"rl-workspace-{verb}: no sessions recorded beneath {old}", file=sys.stderr)
        return 1
    if allow_empty:
        return None
    print(
        f"rl-workspace-{verb}: {old} has no recorded sessions — check the path's case and "
        "that it is not reached through a symlink, or pass --allow-empty to move anyway",
        file=sys.stderr,
    )
    return 1


def editable_installs(old: str) -> list[Path]:
    """`.pth` files whose editable-install target is `old` or sits beneath it.

    A tool installed with `pip install -e` / `uv tool install -e` resolves its
    source through one of these every time it runs, so moving the checkout
    breaks the installed command — including `rl` itself, whose own source is a
    workspace directory a user may reasonably move.
    """
    roots = [
        Path.home() / ".local/share/uv/tools",
        Path.home() / ".local/share/pipx/venvs",
    ]
    found = []
    for root in roots:
        if not root.is_dir():
            continue
        for pth in root.glob("*/lib/*/site-packages/*.pth"):
            try:
                lines = pth.read_text().splitlines()
            except OSError:
                continue
            for line in lines:
                target = line.strip()
                if not target.startswith("/"):
                    continue
                if target == old or is_beneath(target, old):
                    found.append(pth)
                    break
    return found


# (directory, sibling file identifying the ecosystem, command that regenerates it).
# Ordered: the first entry whose directory matches and whose sibling exists wins, so
# each name ends with a `None` fallback for an unrecognised toolchain.
DERIVED_STATE = (
    (".venv", "uv.lock", "uv sync --reinstall"),
    (".venv", "pyproject.toml", "uv sync --reinstall"),
    (".venv", None, "recreate the virtualenv"),
    ("node_modules", "pnpm-lock.yaml", "pnpm install --force"),
    ("node_modules", "yarn.lock", "yarn install --force"),
    ("node_modules", None, "npm ci"),
    ("target", "Cargo.toml", "cargo clean"),
    (".build", "Package.swift", "swift build"),
)

# never descended into: the artifacts themselves are large, and .git is irrelevant here
_NO_DESCENT = {".git", ".venv", "node_modules", "target", ".build"}


def _search_roots(root: Path, max_depth: int) -> Iterator[Path]:
    """`root` and its subdirectories down to `max_depth`, skipping the artifact
    directories themselves — a monorepo keeps its package builds one or two levels
    down, and walking the whole tree to find them is not worth the stat calls."""
    level = [root]
    for _ in range(max_depth + 1):
        yield from level
        nxt: list[Path] = []
        for d in level:
            try:
                entries = list(d.iterdir())
            except OSError:
                continue
            nxt.extend(
                c
                for c in entries
                if c.is_dir() and not c.is_symlink() and c.name not in _NO_DESCENT
            )
        level = nxt


def derived_state(root: str, *, max_depth: int = 2) -> list[tuple[Path, str]]:
    """Build artifacts under `root` that bake in an absolute path, each with the
    command that regenerates it. Reported to the user, never rewritten — see the
    module docstring for why this side of the line is not ours to repair."""
    found = []
    for parent in _search_roots(Path(root), max_depth):
        matched: set[str] = set()
        for name, sibling, command in DERIVED_STATE:
            path = parent / name
            if name in matched or not path.is_dir():
                continue
            if sibling is not None and not (parent / sibling).exists():
                continue
            matched.add(name)
            found.append((path, command))
    return found


def repoint_editables(pths: list[Path], old: str, new: str) -> list[Path]:
    """Rewrite each `.pth` onto the new location. Returns the ones that failed,
    which the caller must report: a silently unrepaired `.pth` leaves a working
    directory and a broken command, and the breakage surfaces later somewhere
    unrelated."""
    failed = []
    for pth in pths:
        try:
            lines = pth.read_text().splitlines()
            out = [
                new + line.strip()[len(old) :]
                if line.strip() == old or is_beneath(line.strip(), old)
                else line
                for line in lines
            ]
            pth.write_text("\n".join(out) + "\n")
        except OSError:
            failed.append(pth)
    return failed


def _preflight(old: str, new: str, *, move_files: bool) -> str | None:
    if is_beneath(new, old):
        return f"{new} is inside {old}"
    if not move_files:
        return None if Path(new).is_dir() else f"{new} is not a directory"
    if not Path(old).is_dir():
        return f"{old} is not a directory"
    if Path(new).exists():
        return f"{new} already exists"
    if not Path(new).parent.is_dir():
        return f"{Path(new).parent} does not exist"
    return None


def _describe(plan: _Plan, srcs: _Sources, *, move_files: bool) -> None:
    if move_files:
        print(f"move {plan.old} -> {plan.new}")
    for _source, old_cwd, new_cwd in plan.whole:
        relocating = srcs.relocating[_source]
        print(
            f"  storage  {relocating.storage_for(old_cwd).name} -> "
            f"{relocating.storage_for(new_cwd).name}"
        )
    for thread, _source, _new_project in plan.per:
        why = "cwd drifted from its launch dir" if _drifted(thread, srcs) else "shared directory"
        print(f"  session  {thread['sessionId'][:8]}  moved on its own ({why})")
    for thread, _source, _new_project in plan.rebind:
        print(f"  session  {thread['sessionId'][:8]}  rebound in place ({thread.get('source')})")
    for thread in plan.unsupported:
        print(f"  session  {thread['sessionId'][:8]}  registry only ({thread.get('source')})")
    for receipt in plan.receipts:
        print(f"  receipt  {receipt.receipt_id[:8]}  will be updated to the new location")
    print(f"{len(plan.threads)} session(s), {len(plan.arch)} archived")
    if move_files:
        for pth in editable_installs(plan.old):
            print(f"  editable  {pth.name} will be repointed at the new location")
    tree = plan.old if move_files else plan.new
    for path, command in derived_state(tree):
        rel = path.relative_to(tree)
        print(f"  derived   {rel} keeps the old path — regenerate it with `{command}`")


def _stderr(line: str) -> None:
    print(line, file=sys.stderr)


def _whole_moved_map(
    plan: _Plan,
    relocating: WorkspaceRelocatingSource,
    source: str,
    src: Path,
    dst: Path,
) -> dict[str, str]:
    moved: dict[str, str] = {}
    for thread, new_project in plan.threads:
        if (
            source_of(thread) == source
            and thread.get("file")
            and relocating.storage_dir(thread["file"]) in (src, dst)
        ):
            old_file = Path(thread["file"])
            stored = relocating.storage_dir(thread["file"])
            moved[thread["file"]] = str(
                relocating.storage_for(new_project) / old_file.relative_to(stored)
            )
    return moved


def _relocate_storage(
    plan: _Plan,
    srcs: _Sources,
    verb: str,
    *,
    report: Callable[[str], None] = _stderr,
    allow_already_moved: bool = False,
) -> tuple[dict[str, str], set[str]]:
    """Returns the old->new transcript paths, and the session ids whose storage did
    NOT move. A failed session must not be pinned: pinning rewrites its `project`, and
    `retarget` finds threads by the old path — so pinning a stranded session puts it
    beyond the reach of the one command that could repair it."""
    moved: dict[str, str] = {}
    stranded: set[str] = set()
    for source, old_cwd, new_cwd in plan.whole:
        relocating = srcs.relocating[source]
        src, dst = relocating.storage_for(old_cwd), relocating.storage_for(new_cwd)
        if (
            allow_already_moved
            and (src == dst or not src.is_dir())
            and _whole_already_moved(plan, relocating, source, old_cwd, new_cwd)
        ):
            members = _whole_moved_map(plan, relocating, source, src, dst)
            projects = {t.get("file"): p for t, p in plan.threads}
            for file, destination in members.items():
                relocating.relocate_session(destination, projects[file])
            moved.update(members)
            continue
        try:
            moved.update(relocating.relocate_storage(old_cwd, new_cwd))
        except (RuntimeError, OSError) as e:
            report(f"rl-workspace-{verb}: {old_cwd}: {e}")
            for thread, _ in plan.threads:
                if thread.get("project") == old_cwd:
                    stranded.add(registry.qualified_id(thread))
    for thread, source, new_project in plan.per:
        relocating = srcs.relocating[source]
        transcript = Path(thread["file"])
        stored = relocating.storage_dir(thread["file"])
        dst = relocating.storage_for(new_project) / transcript.relative_to(stored)
        try:
            if allow_already_moved and _session_already_moved(
                relocating, transcript, dst, thread["sessionId"]
            ):
                relocating.relocate_session(str(dst), new_project)
                moved[thread["file"]] = str(dst)
            else:
                moved[thread["file"]] = relocating.relocate_session(thread["file"], new_project)
        except (RuntimeError, OSError) as e:
            report(f"rl-workspace-{verb}: {thread['sessionId'][:8]}: {e}")
            stranded.add(registry.qualified_id(thread))
    for thread, source, new_project in plan.rebind:
        sid = thread["sessionId"]
        try:
            outcome = srcs.rebinding[source].rebind_workspace(sid, thread["file"], new_project)
        except (RuntimeError, OSError) as e:
            report(f"rl-workspace-{verb}: {sid[:8]}: {e}")
            stranded.add(registry.qualified_id(thread))
            continue
        if outcome is IndexUpdate.NO_INDEX:
            # Strand rather than pin. The index being absent is usually temporary — a
            # Codex home mid-migration, a mis-set CODEX_SESSIONS_DIR — and a pinned
            # thread is one `retarget` can never find again.
            report(f"rl-workspace-{verb}: {sid[:8]}: {source} has no session index here")
            stranded.add(registry.qualified_id(thread))
        elif outcome is IndexUpdate.NO_ENTRY:
            report(
                f"rl-workspace-{verb}: {sid[:8]}: no {source} index entry for "
                f"{thread['file']} — it stays resumable by id"
            )
    _rebind_archived(plan, srcs, verb, report=report)
    return moved, stranded


def _rebind_archived(
    plan: _Plan,
    srcs: _Sources,
    verb: str,
    *,
    report: Callable[[str], None] = _stderr,
) -> None:
    """An archived session still has an index entry, still keyed to the path the
    transcript had before archiving — so it needs the same rebind, or unarchiving it
    after a move restores a session the picker still filters to the old workspace."""
    for record, new_project in plan.arch:
        source = (record.get("thread") or {}).get("source")
        original = record.get("originalPath")
        if not original or source not in srcs.rebinding:
            continue
        sid = record["sessionId"]
        try:
            srcs.rebinding[source].rebind_workspace(sid, original, new_project)
        except (RuntimeError, OSError) as e:
            report(f"rl-workspace-{verb}: {sid[:8]} (archived): {e}")


def _retarget_registry(  # noqa: PLR0913
    registry_path: str,
    old: str,
    new: str,
    moved: dict[str, str],
    srcs: _Sources,
    stranded: set[str],
    *,
    rescan: bool = False,
    old_real: str | None = None,
    new_real: str | None = None,
) -> _Plan:
    """Commit the move to the registry, under the lock.

    The planning scan (`_planning_registry`) is deliberately not persisted, so it is
    re-run here rather than replayed: the earlier snapshot predates an unbounded
    confirmation prompt, and writing it back would revert whatever another `rl` process
    committed while the prompt was open. Re-scanning inside the lock keeps the sessions
    that scan found without clobbering anyone."""
    with publish_lock():
        if rescan:
            reg, _ = refresh.auto_refresh(
                registry_path, datetime.now(UTC).isoformat(), persist=False
            )
        else:
            reg = registry.load_registry(registry_path)
        plan = build_plan(reg, old, new, srcs)
        destinations, physical = set(moved.values()), os.path.realpath(new)
        targets = {registry.qualified_id(t): (t, p) for t, p in plan.threads}
        # a source whose storage records the cwd, possibly symlink-resolved, was already
        # re-read beneath `new` by the scan
        targets |= {
            registry.qualified_id(t): (t, project)
            for t in reg.get("threads", [])
            if t.get("file") in destinations
            and (project := _beneath_new(t.get("project"), new, physical)) is not None
        }
        plan.threads = [entry for qid, entry in targets.items() if qid not in stranded]
        for thread, new_project in plan.threads:
            registry.pin_thread_location(thread, new_project, _git_for(new_project))
            registry.remap_cached_git_root(thread, old, new)
            if thread.get("file") in moved:
                thread["file"] = moved[thread["file"]]
        for record, new_project in plan.arch:
            embedded = record["thread"]
            was = embedded["project"]
            registry.pin_thread_location(embedded, new_project, _git_for(new_project))
            registry.remap_cached_git_root(embedded, old, new)
            # the tombstone's own `project` is often a git label, not a path
            if record.get("project") == was:
                record["project"] = new_project
        plan.receipts = list(
            publish_state.relocate_worktree_receipts_unlocked(
                registry_path,
                old,
                new,
                old_real=old_real or os.path.realpath(old),
                new_real=new_real or physical,
            )
        )
        registry.commit_registry(registry_path, reg)
        return plan


def _beneath_new(project: str | None, new: str, physical: str) -> str | None:
    if is_beneath(project, new):
        return project
    if project is not None and is_beneath(project, physical):
        return remap(project, physical, new)
    return None


def _planning_registry(registry_path: str, *, no_scan: bool) -> dict[str, Any]:
    """The registry the plan is built from, scanned but never written.

    A session started or forked since the last scan is on disk but absent from the
    registry, and the plan is built from the registry — without scanning it is
    silently left behind at the old path. Nothing is persisted here, so every gate
    between planning and committing leaves the registry untouched; `_retarget_registry`
    re-runs the scan under the lock when the run actually commits.
    """
    if no_scan:
        return registry.load_registry(registry_path)
    refreshed = refresh.auto_refresh(registry_path, datetime.now(UTC).isoformat(), persist=False)
    return refreshed[0]


def _repoint_editables(old: str, new: str) -> None:
    for pth in repoint_editables(editable_installs(old), old, new):
        print(
            f"rl-workspace-move: could not repoint {pth} — the command it "
            f"installs will fail until you run:\n"
            f'  echo "{new}" > {pth}',
            file=sys.stderr,
        )


def _apply_relocation(  # noqa: PLR0913
    plan: _Plan,
    srcs: _Sources,
    args: argparse.Namespace,
    old: str,
    new: str,
    *,
    move_files: bool,
    old_real: str,
    new_real: str,
) -> int:
    verb = "move" if move_files else "retarget"
    warnings: list[str] = []
    saved = False
    try:
        with sigterm_deferred():
            moved, stranded = _relocate_storage(
                plan,
                srcs,
                verb,
                report=warnings.append,
                allow_already_moved=not move_files,
            )
            applied = _retarget_registry(
                args.registry,
                old,
                new,
                moved,
                srcs,
                stranded,
                rescan=not args.no_scan,
                old_real=old_real,
                new_real=new_real,
            )
            saved = True
    finally:
        ctx = contextlib.nullcontext() if saved else contextlib.suppress(OSError)
        with ctx:
            for warning in warnings:
                print(warning, file=sys.stderr)
    if move_files:
        print(f"moved {old} -> {new}")
    print(f"retargeted {len(applied.threads)} session(s), {len(applied.arch)} archived")
    if applied.receipts:
        print(f"updated {len(applied.receipts)} publish receipt(s)")
    if stranded:
        print(
            f"{len(stranded)} session(s) left in place and NOT retargeted — "
            f"re-run `rl workspace retarget {old} {new}` once the cause is cleared",
            file=sys.stderr,
        )
    return 1 if stranded else 0


def _run(argv: list[str], *, move_files: bool) -> int:
    verb = "move" if move_files else "retarget"
    ap = argparse.ArgumentParser(
        prog=f"rl workspace {verb}",
        description=(
            "Move a workspace directory, relocate its session storage, and retarget the registry."
            if move_files
            else "Retarget sessions after a workspace directory was moved by hand."
        ),
    )
    ap.add_argument("old")
    ap.add_argument("new")
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    ap.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    ap.add_argument(
        "--no-scan",
        action="store_true",
        help="plan from the registry as it stands, without scanning for new sessions",
    )
    if move_files:
        ap.add_argument("--allow-empty", action="store_true", help="move even if no sessions match")
    args = ap.parse_args(argv)
    if not move_files:
        args.allow_empty = False

    old, new = normalize(args.old), normalize(args.new)
    old_real, new_real = os.path.realpath(old), os.path.realpath(new)
    problem = _preflight(old, new, move_files=move_files)
    if problem is not None:
        print(f"rl-workspace-{verb}: {problem}", file=sys.stderr)
        return 1

    srcs = _resolve_sources()
    reg = _planning_registry(args.registry, no_scan=args.no_scan)
    plan = build_plan(
        reg,
        old,
        new,
        srcs,
        registry_path=args.registry,
        move_files=move_files,
    )
    if (
        not move_files
        and not args.no_scan
        and not plan.threads
        and not plan.arch
        and not plan.receipts
        and plan.already_done
    ):
        disk_plan = build_plan(
            registry.load_registry(args.registry),
            old,
            new,
            srcs,
            registry_path=args.registry,
            move_files=move_files,
        )
        if disk_plan.threads or disk_plan.arch or disk_plan.receipts:
            plan = disk_plan
    empty = _refuse_empty(plan, old, verb, move_files=move_files, allow_empty=args.allow_empty)
    if empty is not None:
        return empty

    occupied = collisions(plan, srcs, allow_already_moved=not move_files)
    if occupied:
        print(f"rl-workspace-{verb}: session storage already exists at:", file=sys.stderr)
        for path in occupied:
            print(f"  {path}", file=sys.stderr)
        print("refusing to merge — resolve it by hand, then re-run", file=sys.stderr)
        return 1

    _describe(plan, srcs, move_files=move_files)
    if args.dry_run:
        return 0
    if not args.yes and not _confirmed():
        return 0

    if move_files:
        # re-checked here, not just in preflight: the confirmation above blocks for an
        # unbounded time, and shutil.move does not raise on an existing directory — it
        # moves OLD *inside* it and reports success
        if Path(new).exists():
            print(f"rl-workspace-{verb}: {new} appeared while waiting — aborting", file=sys.stderr)
            return 1
        try:
            shutil.move(old, new)
        except OSError as e:
            print(f"rl-workspace-{verb}: {e}", file=sys.stderr)
            return 1
        _repoint_editables(old, new)

    return _apply_relocation(
        plan, srcs, args, old, new, move_files=move_files, old_real=old_real, new_real=new_real
    )


def _confirmed() -> bool:
    try:
        if input("Proceed? [y/N] ").strip().lower() in ("y", "yes"):
            return True
    except EOFError:
        pass
    print("aborted")
    return False


def cmd_move(argv: list[str]) -> int:
    return _run(argv, move_files=True)


def cmd_retarget(argv: list[str]) -> int:
    return _run(argv, move_files=False)
