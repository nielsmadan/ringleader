from __future__ import annotations

import os
import stat
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from . import exclusions, paths, registry, scanner
from .agents import source_of
from .sources.base import FingerprintMemo, memo_by_fingerprint, stat_fingerprint
from .sources.codex import CodexSource, RolloutInventory, parse_codex_rollout, read_history_base

EXCLUDED = "excluded Codex sessions were not checked"

type _Stamp = tuple[int, int, int, int, int]
type _HeaderMemo = dict[str, tuple[_Stamp, str | None]]
_mutation_headers: ContextVar[_HeaderMemo | None] = ContextVar("mutation_headers", default=None)


@contextmanager
def reuse_headers() -> Iterator[None]:
    if _mutation_headers.get() is not None:
        yield
        return
    token = _mutation_headers.set({})
    try:
        yield
    finally:
        _mutation_headers.reset(token)


class ForkHistoryError(RuntimeError):
    pass


class IncompleteHistory(ForkHistoryError):
    def __init__(self, warnings: tuple[str, ...]) -> None:
        super().__init__(" ".join(warnings))
        self.warnings = warnings


@dataclass(frozen=True)
class Check:
    fork: str | None = None
    unreadable: str | None = None
    excluded: bool = False
    archiving: bool = False
    inventory_error: bool = False

    @property
    def warnings(self) -> tuple[str, ...]:
        unreadable = (
            f"could not check Codex fork history in {self.unreadable}" if self.unreadable else ""
        )
        return tuple(filter(None, (unreadable, EXCLUDED if self.excluded else "")))

    @property
    def blocker(self) -> str | None:
        if self.fork:
            return f"Codex fork codex:{self.fork} still needs this conversation's history"
        if self.inventory_error:
            return "could not list all Codex rollouts to check fork history"
        return None

    def require(self, *, complete: bool = False) -> tuple[str, ...]:
        if reason := self.blocker:
            raise ForkHistoryError(reason)
        warnings = self.warnings
        if warnings and complete:
            raise IncompleteHistory(warnings)
        if self.unreadable and not self.archiving:
            raise ForkHistoryError(" ".join(warnings))
        return warnings


class References:
    def __init__(
        self,
        reg: Mapping[str, Any],
        groups: RolloutInventory | None = None,
        *,
        archive: Path | None = None,
        fresh: bool = False,
    ) -> None:
        self.archives = tuple(
            dict.fromkeys(
                (paths.archive_root().resolve(), (archive or paths.archive_root()).resolve())
            )
        )
        self.archived = reg.get("archived", ())
        self.groups = groups or RolloutInventory()
        self.mutation_headers = _mutation_headers.get() if fresh else None
        self.headers: FingerprintMemo[str | None] = {
            row["file"]: (row["fileFingerprint"], base)
            for row in (() if fresh else reg.get("threads", ()))
            if row.get("file")
            and row.get("fileFingerprint")
            and isinstance(base := row.get("codexHistoryBase"), str)
        }
        self.views: dict[Path, _Store] = {}
        self.reported_exclusion = False

    def _base(self, path: Path, st: os.stat_result) -> str | None:
        if self.mutation_headers is None:
            return memo_by_fingerprint(self.headers, path, stat_fingerprint(st), read_history_base)[
                1
            ]
        key = str(path)
        stamp = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        if (cached := self.mutation_headers.get(key)) is not None and cached[0] == stamp:
            return cached[1]
        base = read_history_base(path)
        self.mutation_headers[key] = stamp, base
        return base

    @exclusions.rollout_snapshot()
    def _view(self, root: Path) -> _Store:
        if root in self.views:
            return self.views[root]
        view = _Store()
        excluded = exclusions.current(codex_dir=root)
        native_stores = (root, root.parent / "archived_sessions")
        recorded = {
            Path(row["archivePath"]).parent
            for row in self.archived
            if source_of(row) == "codex" and row.get("archivePath")
        }
        if any(not place.is_absolute() for place in recorded):
            view.unreadable[""] = "a recorded Codex archive with a relative path"
        resolved = {place.resolve() for place in recorded if place.is_absolute()}
        custom = {
            place
            for place in resolved
            if not any(place.is_relative_to(folder) for folder in self.archives)
        }
        inventories = []
        for folder in dict.fromkeys((*native_stores, *self.archives, *sorted(custom))):
            try:
                inventories.append((folder in native_stores, self.groups(folder)))
            except OSError:
                view.inventory_error = True
        hidden = (
            {
                owner
                for _, groups in inventories
                for owner, files in groups.items()
                if excluded.covers_session("codex", owner) or any(map(excluded.covers, files))
            }
            if excluded
            else set()
        )
        view.excluded = bool(hidden)
        for native, groups in inventories:
            for owner, files in groups.items():
                if owner in hidden:
                    continue
                for path in files:
                    rollout = owner.casefold()
                    if "_" in path.name and (name := parse_codex_rollout(path)):
                        rollout = name.rollout_id.casefold()
                        view.extra_rollouts[owner].add(rollout)
                    try:
                        st = path.lstat()
                        base = self._base(path, st) if stat.S_ISREG(st.st_mode) else None
                    except exclusions.SessionExcluded:
                        view.excluded = True
                        continue
                    except (OSError, ValueError, RecursionError):
                        base = None
                    if base is None:
                        view.unreadable.setdefault(owner, path.name)
                    elif base:
                        view.incoming[base.casefold()].append((owner, rollout, native))
        self.views[root] = view
        return view

    def check(self, thread: dict[str, Any], *, archiving: bool = False) -> Check:
        source = scanner.source_for_thread(thread) if source_of(thread) == "codex" else None
        if not isinstance(source, CodexSource):
            return Check()
        view = self._view(source.root)
        owner = thread["sessionId"]
        return Check(
            min(view.forks(owner, archiving), default=None),
            next((name for other, name in view.unreadable.items() if other != owner), None),
            view.excluded,
            archiving=archiving,
            inventory_error=view.inventory_error,
        )

    def allows(self, thread: dict[str, Any], report: Callable[[str], None]) -> bool:
        check = self.check(thread)
        if check.excluded and not self.reported_exclusion:
            report(EXCLUDED)
            self.reported_exclusion = True
        try:
            check.require()
        except ForkHistoryError as error:
            report(f"skipped {thread['sessionId']}: {error}")
            return False
        return True


class _Store:
    def __init__(self) -> None:
        self.extra_rollouts: dict[str, set[str]] = defaultdict(set)
        self.incoming: dict[str, list[tuple[str, str, bool]]] = defaultdict(list)
        self.unreadable: dict[str, str] = {}
        self.excluded = False
        self.inventory_error = False

    def forks(self, owner: str, archiving: bool) -> set[str]:
        pending = [owner.casefold(), *self.extra_rollouts.get(owner, ())]
        visited = set(pending)
        found = set()
        while pending:
            for child, rollout, native in self.incoming.get(pending.pop(), ()):
                if child != owner and (native or not archiving):
                    found.add(child)
                if archiving and rollout not in visited:
                    visited.add(rollout)
                    pending.append(rollout)
        return found


def archive_order(reg: Mapping[str, Any], threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    codex = {t["sessionId"]: t for t in threads if registry.identity(t)[0] == "codex"}
    if len(codex) <= 1:
        return threads
    references = References(reg)
    sorter = TopologicalSorter(
        {
            native_id: references._view(source.root).forks(native_id, True) & codex.keys()
            for native_id, thread in codex.items()
            if isinstance(source := scanner.source_for_thread(thread), CodexSource)
        }
    )
    try:
        ordered = iter(codex[native_id] for native_id in sorter.static_order())
        return [next(ordered) if registry.identity(t)[0] == "codex" else t for t in threads]
    except CycleError:
        return threads
