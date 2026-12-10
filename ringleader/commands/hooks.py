"""`rl install/update/uninstall/status hooks` — register ringleader's session-end hook
into each detected agent's own configuration.

Three formats: Claude Code, Codex, Droid and Cursor keep JSON hook files
(read/patch/write) — a list of `SessionEnd` matcher groups under `hooks`, except that
Droid's standalone `hooks.json` is keyed by event name directly and Cursor lists bare
entries under `hooks.sessionEnd`; Pi loads a copy of the bundled extension from its
extensions dir; OpenCode has no session-end event at all and is only ever reported on,
never written to.

The entry is the command `rl session sweep --from-hook`, found on PATH, so it survives a
reinstall anywhere. Entries naming a bundled `session_end.sh`, and Pi symlinks into a
bundled dir, are older forms: install and update rewrite them, uninstall removes them.
A file loadout generates is never edited; the entry to add to its source is printed instead.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple

from .. import safe_write, stateio
from ..generated import TOOL, GeneratedFiles, loadout_outputs
from ..paths import (
    cursor_cli_installed,
    exists_or_report,
    factory_dir,
    factory_label,
)

HOOK_EVENT = "SessionEnd"
SESSION_END_COMMAND = "rl session sweep --from-hook"
_CURRENT_FORM = re.compile(r"(?:\S*/)?rl session sweep --from-hook")
_LEGACY_SCRIPT_SUFFIX = "/ringleader/hooks/session_end.sh"
_LEGACY_PI_SUFFIX = "/ringleader/hooks/pi-ringleader-finish.ts"
_PI_MARKER = "// ringleader:"


class JsonAgent(NamedTuple):
    label: str
    path: Path
    flat: bool
    timeout: int
    prune_when_empty: bool = False
    event: str = HOOK_EVENT
    grouped: bool = True
    version: int | None = None


def bundled_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "hooks"


def _pi_extension() -> Path:
    return bundled_dir() / "pi-ringleader-finish.ts"


def _droid_agent(factory: Path) -> JsonAgent:
    """Droid reads `hooks.json` *or* the legacy `hooks/hooks.json`, never both, so
    creating the former would silently disable everything in the latter — and an empty
    one shadows it just as well. `prune_when_empty` therefore only applies where there
    is no legacy file to un-shadow: deleting an emptied `hooks.json` beside one would
    re-activate hooks the user had shadowed, whoever created the file."""
    standalone = factory / "hooks.json"
    legacy = factory / "hooks" / "hooks.json"
    if not exists_or_report(standalone) and exists_or_report(legacy):
        return JsonAgent("droid", legacy, flat=True, timeout=5)
    return JsonAgent(
        "droid", standalone, flat=True, timeout=5, prune_when_empty=not exists_or_report(legacy)
    )


def _json_agents(home: Path) -> list[JsonAgent]:
    """One entry per detected JSON-hook agent: where its hooks file lives and how that
    file is shaped."""
    out: list[JsonAgent] = []
    if exists_or_report(home / ".claude"):
        out.append(JsonAgent("claude", home / ".claude" / "settings.json", flat=False, timeout=5))
    if exists_or_report(home / ".codex"):
        out.append(JsonAgent("codex", home / ".codex" / "hooks.json", flat=False, timeout=3))
    factory = factory_dir()
    if exists_or_report(factory):
        out.append(_droid_agent(factory))
    if cursor_cli_installed(home):
        # Cursor reads hooks from $HOME/.cursor, never from CURSOR_CONFIG_DIR
        hooks = home / ".cursor" / "hooks.json"
        out.append(
            JsonAgent(
                "cursor",
                hooks,
                flat=False,
                timeout=5,
                event="sessionEnd",
                grouped=False,
                version=1,
            )
        )
    return out


def _pi_dir(home: Path) -> Path | None:
    if exists_or_report(home / ".pi"):
        return home / ".pi" / "agent" / "extensions"
    return None


def _opencode_detected(home: Path) -> bool:
    return exists_or_report(home / ".config" / "opencode")


def _is_legacy(command: str) -> bool:
    return command.strip().strip("'\"").endswith(_LEGACY_SCRIPT_SUFFIX)


def _is_ours(command: object) -> bool:
    """What `uninstall` matches on, so a user's own session-end hook is never touched."""
    if not isinstance(command, str):
        return False
    return _CURRENT_FORM.fullmatch(command.strip()) is not None or _is_legacy(command)


def _load_json_raw(path: Path) -> tuple[str, dict[str, Any]] | None:
    """The file's own text plus the JSON object it holds — `("", {})` if the file
    doesn't exist yet, or `None` if it exists but can't be read or parsed as a JSON
    object, the signal to leave it untouched rather than risk clobbering something we
    can't understand. The raw text is what the diff is shown against, so a re-indent
    of the whole file is visible rather than silent.

    Deliberately does not pre-check with `exists_or_report()`/`.exists()`: a sandbox can grant
    read and write on a path separately, so "cannot stat" and "does not exist" are not
    the same fact. Only `FileNotFoundError` from the actual read means "absent" — any
    other `OSError` (permission denied, etc.) must fall through to `None`, never `{}`,
    or a config we can't read would get silently replaced with a fresh one instead of
    left alone."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", {}
    except OSError as e:
        print(f"{path}: unreadable ({e.strerror or e})", file=sys.stderr)
        return None
    if not raw.strip():
        return raw, {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"{path}: invalid JSON ({e}); leaving untouched", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        print(f"{path}: top-level JSON is not an object; leaving untouched", file=sys.stderr)
        return None
    return raw, data


def _event_container(data: dict[str, Any], agent: JsonAgent) -> dict[str, Any] | None:
    """The object that holds the event lists: the file's root when it is keyed by event
    name, else its `hooks` value."""
    if agent.flat:
        return data
    hooks = data.get("hooks")
    return hooks if isinstance(hooks, dict) else None


def _hook_entries(events: list[Any], agent: JsonAgent) -> list[dict[str, Any]]:
    """Every hook entry under one event: inside its matcher groups, or the event's
    list itself for an agent that keeps no groups."""
    if not agent.grouped:
        return [h for h in events if isinstance(h, dict)]
    return [
        h
        for group in events
        if isinstance(group, dict) and isinstance(group.get("hooks"), list)
        for h in group["hooks"]
        if isinstance(h, dict)
    ]


def _has_our_entry(data: dict[str, Any], agent: JsonAgent) -> bool:
    container = _event_container(data, agent)
    if container is None:
        return False
    events = container.get(agent.event)
    if not isinstance(events, list):
        return False
    return any(_is_ours(h.get("command")) for h in _hook_entries(events, agent))


def _with_our_entry(data: dict[str, Any], agent: JsonAgent) -> dict[str, Any]:
    """A copy of `data` with our session-end entry appended (and the agent's `version`
    key set if missing), or, if present, its timeout refreshed, an older command form
    rewritten and any duplicate of ours dropped. Raises `ValueError` (caller skips the
    file) if the event key or its container already exist with the wrong shape."""
    data = copy.deepcopy(data)
    if agent.flat:
        container = data
    else:
        container = data.setdefault("hooks", {})
        if not isinstance(container, dict):
            raise ValueError("'hooks' is not an object")
    events = container.setdefault(agent.event, [])
    if not isinstance(events, list):
        key = agent.event if agent.flat else f"hooks.{agent.event}"
        raise ValueError(f"'{key}' is not an array")
    ours = [h for h in _hook_entries(events, agent) if _is_ours(h.get("command"))]
    if ours:
        keep = next((h for h in ours if not _is_legacy(h["command"])), ours[0])
        keep["timeout"] = agent.timeout
        if _is_legacy(keep["command"]):
            keep["command"] = SESSION_END_COMMAND
        if len(ours) > 1:
            container[agent.event], _ = _kept_events(
                events, agent, lambda h: _is_ours(h.get("command")) and h is not keep
            )
        return data
    if agent.version is not None:
        data.setdefault("version", agent.version)
    entry = {"type": "command", "command": SESSION_END_COMMAND, "timeout": agent.timeout}
    events.append({"hooks": [entry]} if agent.grouped else entry)
    return data


def _kept_events(
    events: list[Any], agent: JsonAgent, drop: Callable[[dict[str, Any]], bool]
) -> tuple[list[Any], int]:
    def dropped(h: object) -> bool:
        return isinstance(h, dict) and drop(h)

    if not agent.grouped:
        kept = [h for h in events if not dropped(h)]
        return kept, len(events) - len(kept)
    removed = 0
    new_events = []
    for group in events:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_events.append(group)
            continue
        hooks = [h for h in group["hooks"] if not dropped(h)]
        removed += len(group["hooks"]) - len(hooks)
        if hooks:
            new_events.append({**group, "hooks": hooks})
    return new_events, removed


def _without_our_entries(data: dict[str, Any], agent: JsonAgent) -> tuple[dict[str, Any], int]:
    """A copy of `data` with only our session-end entries removed; a foreign entry in
    the same or another group survives untouched. Returns (new_data, removed_count)."""
    container = _event_container(data, agent)
    if container is None:
        return data, 0
    events = container.get(agent.event)
    if not isinstance(events, list):
        return data, 0
    new_events, removed = _kept_events(events, agent, lambda h: _is_ours(h.get("command")))
    new_container = dict(container)
    if new_events:
        new_container[agent.event] = new_events
    else:
        new_container.pop(agent.event, None)
    if agent.flat:
        return new_container, removed
    new_data = dict(data)
    if new_container:
        new_data["hooks"] = new_container
    else:
        new_data.pop("hooks", None)
    return new_data, removed


def _planned_text(data: dict[str, Any], agent: JsonAgent) -> str | None:
    """The full text to write once our entry is in `data`, or None if it is already
    there. Raises `ValueError` (caller skips the file) on a wrong-shaped event key."""
    after = json.dumps(_with_our_entry(data, agent), indent=2)
    return None if after == json.dumps(data, indent=2) else after + "\n"


def _ensure_dir(folder: Path) -> bool:
    """Whether `folder` exists or could be made. An inaccessible one (e.g. a sandbox
    hiding part of $HOME) is reported but kept out of `failed`: nonzero is reserved for a
    write that should have succeeded and didn't, so an unattended `rl update all --yes`
    isn't failed by an environment condition — the same convention as `skills.py`."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"  {folder}: unreadable ({e.strerror or e})", file=sys.stderr)
        return False
    return True


def _write_json(path: Path, text: str) -> tuple[int, int]:
    """Write `text` to `path`, backed up and atomically. Returns (changed, failed)."""
    if not _ensure_dir(path.parent):
        return 0, 0
    try:
        backup = safe_write.backup_and_write(path, text)
    except OSError as e:
        print(f"could not write {path}: {e}", file=sys.stderr)
        return 0, 1
    print(f"  wrote {path}" + (f" (backup: {backup})" if backup else ""))
    return 1, 0


def _remove_json(path: Path) -> tuple[int, int]:
    """Delete a hooks file that held nothing but our entry, backing up nothing: the
    diff above showed all of it. Returns (changed, failed)."""
    try:
        path.unlink()
    except OSError as e:
        print(f"could not remove {path}: {e}", file=sys.stderr)
        return 0, 1
    print(f"  removed {path}")
    return 1, 0


PiState = Literal["current", "outdated", "foreign", "missing", "unreadable"]
_PI_OURS: tuple[PiState, ...] = ("current", "outdated")
_PI_STATUS: dict[PiState, str] = {
    "current": "installed",
    "outdated": "an older copy or link — run `rl update hooks`",
    "foreign": "a file that is not ringleader's sits there",
    "missing": "missing",
    "unreadable": "unreadable",
}


def _pi_state(link: Path) -> tuple[PiState, str]:
    """The state of the Pi extension at `link`, and a description for display: an older
    copy or a link into a bundled dir is `outdated`."""
    try:
        if link.is_symlink():
            state: PiState = (
                "outdated" if os.readlink(link).endswith(_LEGACY_PI_SUFFIX) else "foreign"
            )
            return state, _PI_STATUS[state]
        if not link.exists():
            return "missing", _PI_STATUS["missing"]
        text = link.read_text(encoding="utf-8")
    except OSError as e:
        return "unreadable", f"unreadable ({e.strerror or e})"
    except UnicodeDecodeError:
        return "foreign", _PI_STATUS["foreign"]
    if text == _pi_extension().read_text(encoding="utf-8"):
        return "current", _PI_STATUS["current"]
    state = "outdated" if text.startswith(_PI_MARKER) else "foreign"
    return state, _PI_STATUS[state]


def _sync_pi(link: Path) -> tuple[int, int]:
    """Copy the Pi extension to `link`, replacing an older copy or link; a file that is
    not ours is skipped with a message. Returns (changed, failed)."""
    state, detail = _pi_state(link)
    if state == "current":
        return 0, 0
    if state not in ("missing", "outdated"):
        print(f"skip {link}: {detail}", file=sys.stderr)
        return 0, 0
    if not _ensure_dir(link.parent):
        return 0, 0
    try:
        stateio.atomic_write_text(link, _pi_extension().read_text(encoding="utf-8"), mode=0o644)
    except OSError as e:
        print(f"could not write {link}: {e}", file=sys.stderr)
        return 0, 1
    print(f"  wrote {link}")
    return 1, 0


class FileChange(NamedTuple):
    label: str
    path: Path
    before: str
    after: str | None


class GeneratedEntry(NamedTuple):
    agent: JsonAgent
    replaces: bool


class JsonPlan(NamedTuple):
    writes: list[FileChange]
    generated: list[GeneratedEntry]
    failed: int


class PiPlan(NamedTuple):
    link: Path
    state: PiState
    generated: bool


def _json_plan(candidates: list[JsonAgent], generated: GeneratedFiles, *, opt_in: bool) -> JsonPlan:
    """The change per writable target (`after` None if already installed), the agents
    whose file needs a change but is generated by another tool, and a count of targets
    skipped as malformed."""
    writes: list[FileChange] = []
    left: list[GeneratedEntry] = []
    failed = 0
    for agent in candidates:
        loaded = _load_json_raw(agent.path)
        if loaded is None:
            continue
        raw, data = loaded
        has_ours = _has_our_entry(data, agent)
        if not (opt_in or has_ours):
            continue
        try:
            text = _planned_text(data, agent)
        except ValueError as e:
            print(f"{agent.path}: {e}; leaving untouched", file=sys.stderr)
            failed += 1
            continue
        if text is not None and generated.owns(agent.path):
            left.append(GeneratedEntry(agent, has_ours))
            continue
        writes.append(FileChange(agent.label, agent.path, raw, text))
    return JsonPlan(writes, left, failed)


def _indented(text: str) -> str:
    return "\n".join(f"    {line}" for line in text.splitlines())


def _print_generated(action: str, lines: list[str]) -> None:
    if lines:
        print(f"Left alone, generated by {TOOL} — {action} in its source instead:")
        print("\n".join(lines))


def _generated_install_lines(entries: list[GeneratedEntry], pi: PiPlan | None) -> list[str]:
    lines = []
    for agent, replaces in entries:
        verb = (
            f"replace ringleader's {agent.event} entry (a ...{_LEGACY_SCRIPT_SUFFIX} path) with"
            if replaces
            else "add"
        )
        lines.append(f"  {agent.label}: {agent.path} — {verb}:")
        lines.append(_indented(json.dumps(_with_our_entry({}, agent), indent=2)))
    if pi is not None and pi.generated:
        lines.append(f"  pi: {pi.link} — a copy of {_pi_extension()}")
    return lines


def _warn_if_droid_settings_shadowed(plan: list[FileChange]) -> None:
    """Droid merges its hooks file over `settings.json` per event, hooks file winning,
    so our SessionEnd replaces one declared there rather than joining it."""
    if not any(change.label == "droid" and change.after is not None for change in plan):
        return
    settings = factory_dir() / "settings.json"
    loaded = _load_json_raw(settings)
    if loaded is None:
        return
    declared = loaded[1].get("hooks")
    if isinstance(declared, dict) and declared.get(HOOK_EVENT):
        print(
            f"warning: {settings} declares a {HOOK_EVENT} hook that droid will ignore "
            "while ours is installed",
            file=sys.stderr,
        )


def _pi_plan(pi_dir: Path | None, generated: GeneratedFiles, *, opt_in: bool) -> PiPlan | None:
    if pi_dir is None:
        return None
    link = pi_dir / _pi_extension().name
    state, _ = _pi_state(link)
    if not (opt_in or state in _PI_OURS):
        return None
    return PiPlan(link, state, state != "current" and generated.owns(link))


def _go_ahead(*, yes: bool, dry_run: bool) -> bool:
    if dry_run:
        print("dry run — nothing written")
        return False
    if not yes and input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
        print("aborted")
        return False
    return True


def _print_install_plan(plan: JsonPlan, pi: PiPlan | None) -> None:
    print("Will register the session-end hook for:")
    for change in plan.writes:
        if change.after is None:
            print(f"  {change.label}: {change.path} (already installed)")
            continue
        print(f"  {change.label}: {change.path}")
        print(safe_write.diff(change.path, change.before, change.after), end="")
    if pi is not None and not pi.generated:
        note = {"current": " (already installed)", "outdated": " (replacing an older copy or link)"}
        print(f"  pi: {pi.link}{note.get(pi.state, '')}")


def _apply_install(plan: JsonPlan, pi: PiPlan | None) -> tuple[int, int]:
    results = [_write_json(c.path, c.after) for c in plan.writes if c.after is not None]
    if pi is not None and not pi.generated:
        results.append(_sync_pi(pi.link))
    return sum(c for c, _ in results), sum(f for _, f in results)


def _sync(home: Path, *, yes: bool, opt_in: bool, dry_run: bool) -> int:
    """Shared body for `install` (opt_in=True: wires up every detected agent) and
    `update` (opt_in=False: re-syncs only agents that already carry our entry, and
    never opts a new one in — the contract `just install`'s unattended
    `rl update all --yes` depends on)."""
    candidates = _json_agents(home)
    pi_dir = _pi_dir(home)
    if not candidates and pi_dir is None:
        print(
            f"no supported agents detected (~/.claude, ~/.codex, {factory_label()}, ~/.pi,"
            " ~/.cursor)"
        )
        return 0

    generated = loadout_outputs(os.environ, home)
    plan = _json_plan(candidates, generated, opt_in=opt_in)
    pi = _pi_plan(pi_dir, generated, opt_in=opt_in)
    generated_lines = _generated_install_lines(plan.generated, pi)

    if not plan.writes and (pi is None or pi.generated):
        _print_generated("add the session-end hook", generated_lines)
        if not generated_lines:
            print("nothing to do" if opt_in else "no agents currently carry the ringleader hook")
        return 1 if plan.failed else 0

    _print_install_plan(plan, pi)
    _print_generated("add the session-end hook", generated_lines)
    _warn_if_droid_settings_shadowed(plan.writes)
    if not _go_ahead(yes=yes, dry_run=dry_run):
        return 1 if plan.failed else 0

    changed, failed = _apply_install(plan, pi)
    failed += plan.failed
    print(f"synced {changed} target(s)" + (f", {failed} failed" if failed else ""))
    return 1 if failed else 0


def _parse(prog: str, argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog=prog)
    ap.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    ap.add_argument(
        "--dry-run", action="store_true", help="show what would change and write nothing"
    )
    return ap.parse_args(argv)


def cmd_install(argv: list[str]) -> int:
    args = _parse("rl install hooks", argv)
    return _sync(Path.home(), yes=args.yes, opt_in=True, dry_run=args.dry_run)


def cmd_update(argv: list[str]) -> int:
    args = _parse("rl update hooks", argv)
    return _sync(Path.home(), yes=args.yes, opt_in=False, dry_run=args.dry_run)


class UninstallPlan(NamedTuple):
    removals: list[FileChange]
    generated: list[JsonAgent]
    pi: PiPlan | None


def _uninstall_plan(home: Path, generated: GeneratedFiles) -> UninstallPlan:
    """Each JSON file's text without our entries ("" to delete the file), the agents
    whose file another tool generates, and Pi's copy to remove or leave."""
    removals: list[FileChange] = []
    left: list[JsonAgent] = []
    for agent in _json_agents(home):
        loaded = _load_json_raw(agent.path)
        if loaded is None or not _has_our_entry(loaded[1], agent):
            continue
        if generated.owns(agent.path):
            left.append(agent)
            continue
        raw, data = loaded
        new_data, removed = _without_our_entries(data, agent)
        if not removed:
            continue
        gone = agent.prune_when_empty and not new_data
        text = "" if gone else json.dumps(new_data, indent=2) + "\n"
        removals.append(FileChange(agent.label, agent.path, raw, text))

    pi_dir = _pi_dir(home)
    pi = None
    if pi_dir is not None:
        link = pi_dir / _pi_extension().name
        state, _ = _pi_state(link)
        if state in _PI_OURS:
            pi = PiPlan(link, state, generated.owns(link))
    return UninstallPlan(removals, left, pi)


def _generated_uninstall_lines(agents: list[JsonAgent], pi: PiPlan | None) -> list[str]:
    lines = [
        f"  {agent.label}: the {agent.event} hook running `{SESSION_END_COMMAND}` or a"
        f" ...{_LEGACY_SCRIPT_SUFFIX} path, in {agent.path}"
        for agent in agents
    ]
    if pi is not None and pi.generated:
        lines.append(f"  pi: {pi.link}")
    return lines


def _apply_uninstall(plan: UninstallPlan) -> int:
    failed = sum(
        (_write_json(c.path, c.after) if c.after else _remove_json(c.path))[1]
        for c in plan.removals
    )
    if plan.pi is not None and not plan.pi.generated:
        try:
            plan.pi.link.unlink()
        except OSError as e:
            print(f"could not remove {plan.pi.link}: {e}", file=sys.stderr)
            failed += 1
    return failed


def cmd_uninstall(argv: list[str]) -> int:
    args = _parse("rl uninstall hooks", argv)
    plan = _uninstall_plan(Path.home(), loadout_outputs(os.environ, Path.home()))
    generated_lines = _generated_uninstall_lines(plan.generated, plan.pi)
    removes_pi = plan.pi is not None and not plan.pi.generated

    if not plan.removals and not removes_pi:
        _print_generated("remove ringleader's entry", generated_lines)
        if not generated_lines:
            print("nothing installed")
        return 0

    print("Will remove:")
    for change in plan.removals:
        print(f"  {change.label}: {change.path}" + ("" if change.after else " (deleting the file)"))
        print(safe_write.diff(change.path, change.before, change.after or ""), end="")
    if plan.pi is not None and removes_pi:
        print(f"  pi: {plan.pi.link}")
    _print_generated("remove ringleader's entry", generated_lines)
    if not _go_ahead(yes=args.yes, dry_run=args.dry_run):
        return 0

    failed = _apply_uninstall(plan)
    print("removed" + (f", {failed} failed" if failed else ""))
    return 1 if failed else 0


def _json_status(data: dict[str, Any] | None, agent: JsonAgent, *, generated: bool) -> str:
    if data is None:
        return "could not read/parse (see above)"
    where = f"generated by {TOOL}: update its source" if generated else "run `rl update hooks`"
    if not _has_our_entry(data, agent):
        return f"not installed ({where})" if generated else "not installed"
    try:
        current = _planned_text(data, agent) is None
    except ValueError:
        current = False
    return "installed" if current else f"installed, older form ({where})"


def cmd_status(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="rl doctor").parse_args(argv)
    home = Path.home()
    generated = loadout_outputs(os.environ, home)
    any_agent = False

    for agent in _json_agents(home):
        any_agent = True
        print(f"{agent.label}: {agent.path}")
        loaded = _load_json_raw(agent.path)
        status = _json_status(
            None if loaded is None else loaded[1], agent, generated=generated.owns(agent.path)
        )
        print(f"  status: {status}")

    pi_dir = _pi_dir(home)
    if pi_dir is not None:
        any_agent = True
        link = pi_dir / _pi_extension().name
        print(f"pi: {link}")
        _, detail = _pi_state(link)
        owner = f" (generated by {TOOL})" if generated.owns(link) else ""
        print(f"  status: {detail}{owner}")

    if _opencode_detected(home):
        any_agent = True
        print("opencode: no session-end event — archiving happens at the next roundup")

    if not any_agent:
        print("no supported agents detected")
    return 0
