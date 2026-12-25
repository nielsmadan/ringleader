"""The Antigravity half of `rl install/uninstall statusline` and its `rl doctor` rows.

The installed `statusLine.command` is shell, run by Antigravity with `sh -c`: it starts
`rl usage capture antigravity` on the payload and `exec`s the command that was there before
with the same payload on stdin. Its first line records what it replaced, so uninstall puts
the settings file back byte for byte.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from .. import safe_write
from ..generated import TOOL, loadout_outputs
from ..paths import ensure_state_dir, state_dir
from ..usage import antigravity_limits
from ..usage.antigravity_capture import FILE_NAME
from .statusline import (
    _confirm_and_write,
    _object_entries,
    _object_key_span,
    _top_level_key_count,
    _ws_end,
    changed_note,
)

MARKER = "# ringleader-antigravity-capture "
CAPTURE_WORDS = "usage capture antigravity"
_MAX_SCRIPT_BYTES = 1024 * 1024
_OFF_NOTE = (
    "note: the status line is off (statusLine.enabled is false), so nothing is captured "
    "until you turn it on with /statusline on"
)


class Refused(Exception):
    pass


class Installed(NamedTuple):
    rl: str
    state: str
    was: dict[str, Any] | None


def default_settings_path() -> Path:
    if explicit := os.environ.get("RINGLEADER_ANTIGRAVITY_SETTINGS"):
        return Path(explicit)
    return Path.home() / ".gemini" / "antigravity-cli" / "settings.json"


def installed_command(installed: Installed) -> str:
    header = MARKER + json.dumps(installed._asdict(), ensure_ascii=False)
    capture = (
        f"{shlex.quote(installed.rl)} {CAPTURE_WORDS} --state-dir {shlex.quote(installed.state)}"
    )
    original = _original_command(installed.was)
    if original is None:
        return f"{header}\n{capture} >/dev/null 2>&1 || :"
    # Antigravity kills only the process it started, so the previous command must `exec`
    # into it, with stdin from a file: a pipe would leave a second process behind. The
    # kill can't be trapped, so the file loses its name before the payload goes in.
    return "\n".join(
        [
            header,
            f"_rl_cmd={shlex.quote(original)}",
            '_rl_f=$(mktemp "${TMPDIR:-/tmp}/rl-status.XXXXXX" 2>/dev/null) || exec sh -c "$_rl_cmd"',
            'exec 3>"$_rl_f" 4<"$_rl_f" 5<"$_rl_f"',
            'rm -f "$_rl_f"',
            "_rl_in=$(cat; printf x); _rl_in=${_rl_in%x}",
            "if printf '%s' \"$_rl_in\" 2>/dev/null >&3; then",
            f"  {capture} <&4 >/dev/null 2>&1 3>&- 4<&- 5<&- &",
            '  exec sh -c "$_rl_cmd" <&5 3>&- 4<&- 5<&-',
            "fi",
            'printf \'%s\' "$_rl_in" 2>/dev/null | sh -c "$_rl_cmd" 3>&- 4<&- 5<&-',
        ]
    )


def _original_command(was: dict[str, Any] | None) -> str | None:
    if was is None or "command" not in was:
        return None
    command: str = json.loads(was["command"])
    return command


def parse_installed(command: str) -> Installed | None:
    """What an installed command recorded; None for any other command. Raises `Refused`
    when the command carries the marker but is no longer what install wrote."""
    if not command.startswith(MARKER):
        return None
    try:
        record = json.loads(command.split("\n", 1)[0][len(MARKER) :])
        installed = Installed(record["rl"], record["state"], record["was"])
        unchanged = installed_command(installed) == command
    except (ValueError, KeyError, TypeError) as error:
        raise Refused("its first line is damaged") from error
    if not unchanged:
        raise Refused("it was edited by hand")
    return installed


def _command_of(data: dict[str, Any]) -> str | None:
    status_line = data.get("statusLine")
    command = status_line.get("command") if isinstance(status_line, dict) else None
    if command is not None and not isinstance(command, str):
        raise Refused("statusLine.command is not a string")
    return command or None


def _parsed(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise Refused(f"invalid JSON ({error})") from error
    if not isinstance(data, dict):
        raise Refused("the top level is not an object")
    if _top_level_key_count(raw, "statusLine") > 1:
        raise Refused('duplicate top-level "statusLine" key; refusing to guess which is live')
    return data


def _script_with_capture(command: str) -> Path | None:
    """A script the command names that runs the capture itself."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    for word in words:
        script = Path(os.path.expanduser(os.path.expandvars(word)))
        # `Path.is_file` raises on a folder that can't be searched, before Python 3.14
        if not script.is_absolute() or not os.path.isfile(script):
            continue
        try:
            with script.open("rb") as handle:
                text = handle.read(_MAX_SCRIPT_BYTES).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if CAPTURE_WORDS in text:
            return script
    return None


def _already_fed(command: str) -> str | None:
    if CAPTURE_WORDS in command:
        return "the status line command"
    script = _script_with_capture(command)
    return str(script) if script else None


def _dumped(value: dict[str, Any], lead: str) -> str:
    if "\n" not in lead:
        return json.dumps(value, ensure_ascii=False)
    indent = lead.rsplit("\n", 1)[1]
    return json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\n" + indent)


def _replaced(raw: str, span: tuple[int, int], text: str) -> str:
    return raw[: span[0]] + text + raw[span[1] :]


def _with_key(raw: str, value: dict[str, Any]) -> str:
    """`raw` with `statusLine` added as the first key, repeating the whitespace around it."""
    inside = _ws_end(raw, 0) + 1
    first = _ws_end(raw, inside)
    lead = raw[inside:first]
    entry = f'"statusLine": {_dumped(value, lead)}'
    if raw[first] != "}":
        entry += "," + lead
    return raw[:first] + entry + raw[first:]


def _without_key(raw: str) -> str:
    start, end = next(
        (key_start, value_end)
        for name, key_start, _, value_end in _object_entries(raw)
        if name == "statusLine"
    )
    after = _ws_end(raw, end)
    if raw[after] == ",":
        return raw[:start] + raw[_ws_end(raw, after + 1) :]
    before = len(raw[:start].rstrip())
    if raw[before - 1] == ",":
        return raw[: before - 1] + raw[end:]
    return raw[:start] + raw[end:]


def _with_command(raw: str, literal: str) -> str:
    status = _object_key_span(raw, "statusLine")
    if status is None:
        raise Refused("could not find statusLine in the file")
    inner = raw[slice(*status)]
    command = _object_key_span(inner, "command")
    if command is None:
        raise Refused("could not find statusLine.command in the file")
    return _replaced(raw, status, _replaced(inner, command, literal))


def _capture_entry(installed: Installed, previous: object) -> dict[str, Any]:
    """The `statusLine` object for a settings file that had no command."""
    kept = previous if isinstance(previous, dict) else {}
    return {
        **kept,
        "type": "command",
        "command": installed_command(installed),
        "stack_with_default": True,
    }


def install_edit(raw: str | None, rl: str, state: str) -> tuple[str | None, str]:
    """The settings text to write, or None when there is nothing to do, and why."""
    if raw is None:
        installed = Installed(rl, state, {"created": True})
        entry = _capture_entry(installed, None)
        return json.dumps({"statusLine": entry}, indent=2, ensure_ascii=False) + "\n", "installed"
    data = _parsed(raw)
    command = _command_of(data)
    if command is None:
        span = _object_key_span(raw, "statusLine")
        if span is None:
            installed = Installed(rl, state, None)
            return _with_key(raw, _capture_entry(installed, None)), "installed"
        installed = Installed(rl, state, {"statusLine": raw[slice(*span)]})
        entry = _capture_entry(installed, data["statusLine"])
        return _replaced(raw, span, json.dumps(entry, ensure_ascii=False)), "installed"
    present = parse_installed(command)
    if present is not None:
        if (present.rl, present.state) == (rl, state):
            return None, "already installed"
        moved = installed_command(Installed(rl, state, present.was))
        return _with_command(raw, json.dumps(moved, ensure_ascii=False)), "updated its paths"
    if fed_by := _already_fed(command):
        return None, f"already captured: {fed_by} runs `rl {CAPTURE_WORDS}`"
    status = _object_key_span(raw, "statusLine")
    inner = raw[slice(*status)] if status else ""
    if _top_level_key_count(inner, "command") > 1:
        raise Refused('duplicate "command" key in statusLine; refusing to guess which is live')
    span = _object_key_span(inner, "command")
    if span is None:
        raise Refused("could not find statusLine.command in the file")
    installed = Installed(rl, state, {"command": inner[slice(*span)]})
    wrapped = installed_command(installed)
    return _with_command(raw, json.dumps(wrapped, ensure_ascii=False)), "installed"


def _restored_status_line(current: object, installed: Installed, literal: str | None) -> str | None:
    """The `statusLine` text where there was no command before: what was there, plus any
    key added since. None when nothing is left of it."""
    previous = None if literal is None else json.loads(literal)
    if not isinstance(current, dict) or current == _capture_entry(installed, previous):
        return literal
    before = previous if isinstance(previous, dict) else {}
    ours = ("command", "type", "stack_with_default")
    merged = {
        **{k: v for k, v in current.items() if k not in ours},
        **{k: before[k] for k in ours if k in before},
    }
    if not merged and literal is None:
        return None
    return json.dumps(merged, ensure_ascii=False)


def uninstall_edit(raw: str, installed: Installed) -> str | None:
    """The settings text without ringleader's command; None when the file should go."""
    was = installed.was or {}
    if "command" in was:
        return _with_command(raw, was["command"])
    span = _object_key_span(raw, "statusLine")
    assert span is not None
    current = json.loads(raw)["statusLine"]
    restored = _restored_status_line(current, installed, was.get("statusLine"))
    if restored is not None:
        return _replaced(raw, span, restored)
    without = _without_key(raw)
    return None if was.get("created") and json.loads(without) == {} else without


def _read(path: Path) -> str | None:
    """The file's text with its line endings, or None when there is no file."""
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"could not read it ({error})") from error


def _rl_program() -> str | None:
    """The absolute path `rl` was started by, symlinks unresolved so upgrades keep it."""
    started = Path(sys.argv[0])
    if started.name == "rl" and os.access(started, os.X_OK):
        return os.path.abspath(started)
    found = shutil.which("rl")
    return os.path.abspath(found) if found else None


def _is_off(raw: str) -> bool:
    status_line = json.loads(raw).get("statusLine")
    return isinstance(status_line, dict) and status_line.get("enabled") is False


def install(path: Path, yes: bool) -> int:
    if sys.platform == "win32":
        print("antigravity: the status line capture is not supported on Windows", file=sys.stderr)
        return 1
    rl = _rl_program()
    if rl is None:
        print("antigravity: cannot find the rl program on PATH", file=sys.stderr)
        return 1
    state = os.path.abspath(ensure_state_dir())
    try:
        raw = _read(path)
        if raw is None and not path.parent.is_dir():
            raise Refused("Antigravity was not found; name its settings file with --settings")
        new_raw, message = install_edit(raw, rl, state)
        if new_raw is None:
            print(f"antigravity: {message}")
            if raw is not None and _is_off(raw):
                print(_OFF_NOTE)
            return 0
    except Refused as error:
        print(f"antigravity: left {path} alone: {error}", file=sys.stderr)
        return 1
    generated = loadout_outputs(os.environ, Path.home()).owns(path)
    rc = _written(path, raw, new_raw, yes, f"{message} the Antigravity capture")
    if rc:
        return rc
    if generated:
        entry = json.dumps(json.loads(new_raw)["statusLine"], indent=2, ensure_ascii=False)
        print(f'the "statusLine" entry for {TOOL}\'s source:\n"statusLine": {entry}')
    if _is_off(new_raw):
        print(_OFF_NOTE)
    if not generated and _read(path) == new_raw:
        print("restart Antigravity for the change to take effect")
    return 0


def _changed(path: Path, expected: str | None) -> bool:
    """Whether the file no longer holds what the edit was made from."""
    try:
        return _read(path) != expected
    except Refused:
        return True


def _written(path: Path, before: str | None, after: str, yes: bool, verb: str) -> int:
    try:
        return _confirm_and_write(
            path, before or "", after, yes, verb, stale=lambda: _changed(path, before)
        )
    except OSError as error:
        print(f"antigravity: could not write {path}: {error}", file=sys.stderr)
        return 1


def _remove(path: Path, raw: str, yes: bool) -> int:
    print(safe_write.diff(path, raw, ""), end="")
    if loadout_outputs(os.environ, Path.home()).owns(path):
        print(f"left alone: {path} is generated by {TOOL} — make the change above in its source")
        return 0
    if not yes and input(f"Delete {path}? [y/N] ").strip().lower() not in ("y", "yes"):
        print("aborted")
        return 0
    if _changed(path, raw):
        print(changed_note(path), file=sys.stderr)
        return 1
    try:
        path.unlink()
    except OSError as error:
        print(f"antigravity: could not remove {path}: {error}", file=sys.stderr)
        return 1
    print(f"removed {path}, which install had created")
    return 0


def uninstall(path: Path, yes: bool) -> int:
    try:
        raw = _read(path)
        command = None if raw is None else _command_of(_parsed(raw))
        installed = parse_installed(command) if command else None
        if raw is None or installed is None:
            print("antigravity: not installed")
            if command and (fed_by := _already_fed(command)):
                print(f"{fed_by} runs `rl {CAPTURE_WORDS}` itself; that is yours to remove")
            return 0
        new_raw = uninstall_edit(raw, installed)
    except Refused as error:
        print(f"antigravity: left {path} alone: {error}", file=sys.stderr)
        return 1
    if new_raw is None:
        return _remove(path, raw, yes)
    return _written(path, raw, new_raw, yes, "removed the Antigravity capture")


def _capture_age(path: Path) -> str:
    now = datetime.now(UTC)
    try:
        capture = antigravity_limits.read_capture(path, now)
    except antigravity_limits.CaptureError:
        return f"antigravity capture file: {path} (invalid)"
    if capture is None:
        return f"antigravity capture file: none ({path})"
    age = (now - datetime.fromisoformat(capture[0])).total_seconds()
    return f"antigravity capture file: {path} (age {int(age)}s)"


def status(path: Path) -> int:
    folder = state_dir()
    try:
        raw = _read(path)
        if raw is None and not path.parent.is_dir():
            print(f"antigravity target: none ({path.parent} does not exist)")
            return 0
        print(f"antigravity target: {path}")
        command = None if raw is None else _command_of(_parsed(raw))
        installed = parse_installed(command) if command else None
    except Refused as error:
        print(f"antigravity capture: can't tell ({error})")
        return 1
    if installed is not None:
        folder = Path(installed.state)
        missing = "" if os.access(installed.rl, os.X_OK) else f", but {installed.rl} is missing"
        print(f"antigravity capture: installed{missing}")
    elif command and (fed_by := _already_fed(command)):
        print(f"antigravity capture: run by {fed_by}")
    else:
        print("antigravity capture: not installed")
    if raw is not None and _is_off(raw):
        print(_OFF_NOTE)
    print(_capture_age(folder / FILE_NAME))
    return 0
