"""Synthetic sessions of every file-backed agent, and a recorder of the files a run opens."""

import atexit
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ringleader import cli, paths
from ringleader.slug import cursor_slug, droid_slug, pi_slug, slugify

AGENTS = ("claude-code", "codex", "cursor", "droid", "pi")
NOW = datetime.now(UTC)
HOOKLINESINKER = """#!/bin/sh
here=$(dirname "$0")
case "$1" in
  sessions) cat "$here/sessions.json" ;;
  hooks) printf '{"protocol":1,"agent":"%s","state":"%s","path":null}\\n' "$4" "$(cat "$here/state")" ;;
  *) echo '{}' ;;
esac
"""
_scripts: list[Path] = []

_opened: list[str] | None = None


def _hook(event, args):
    if (
        _opened is not None
        and event in ("open", "sqlite3.connect")
        and isinstance(args[0], str | bytes | os.PathLike)
    ):
        _opened.append(os.fsdecode(args[0]))


sys.addaudithook(_hook)


@contextmanager
def opened_files():
    global _opened  # noqa: PLW0603 -- an audit hook cannot be removed, only told to rest
    found: list[str] = []
    _opened = found
    try:
        yield found
    finally:
        _opened = None


def session_id(agent, name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{agent}/{name}"))


def canary(agent, name):
    return f"canary-{agent}-{name}"


def _lines(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _blocks(text):
    return [{"type": "text", "text": text}]


def _claude(sid, cwd, turns):
    base = {"sessionId": sid, "cwd": cwd, "timestamp": "2026-09-01T10:00:00Z"}
    path = Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / slugify(cwd) / f"{sid}.jsonl"
    side = path.with_suffix("") / "subagents" / "agent-a1.jsonl"
    _lines(side, [{**base, "type": "user", "message": {"role": "user", "content": "side"}}])
    return _lines(
        path,
        [
            {**base, "type": role, "uuid": f"{sid}-{n}", "message": {"role": role, "content": text}}
            for n, (role, text) in enumerate(turns)
        ],
    )


def _codex(sid, cwd, turns):
    name = f"rollout-2026-09-01T10-00-00-{sid}.jsonl"
    path = Path(os.environ["CODEX_SESSIONS_DIR"]) / "2026" / "09" / "01" / name
    meta = {"id": sid, "cwd": cwd, "timestamp": "2026-09-01T10:00:00Z", "source": "cli"}
    return _lines(
        path,
        [
            {"type": "session_meta", "payload": meta},
            *(
                {
                    "type": "response_item",
                    "payload": {"type": "message", "role": role, "content": _blocks(text)},
                }
                for role, text in turns
            ),
        ],
    )


def _cursor(sid, cwd, turns):
    key = hashlib.md5(cwd.encode()).hexdigest()
    chat = Path(os.environ["CURSOR_CONFIG_DIR"]) / "chats" / key / sid
    chat.mkdir(parents=True)
    meta = {"schemaVersion": 1, "createdAtMs": 1, "hasConversation": True, "cwd": cwd}
    (chat / "meta.json").write_text(json.dumps({**meta, "title": turns[0][1]}))
    with closing(sqlite3.connect(chat / "store.db")) as db, db:
        db.execute("create table meta (key text primary key, value text)")
        db.execute(
            "insert into meta values ('0', ?)", (json.dumps({"agentId": sid}).encode().hex(),)
        )
    projects = Path(os.environ["CURSOR_DATA_DIR"]) / "projects"
    return _lines(
        projects / cursor_slug(cwd) / "agent-transcripts" / sid / f"{sid}.jsonl",
        [{"role": role, "message": {"content": _blocks(text)}} for role, text in turns],
    )


def _droid(sid, cwd, turns):
    path = Path(os.environ["FACTORY_HOME_OVERRIDE"]) / ".factory" / "sessions" / droid_slug(cwd)
    path = _lines(
        path / f"{sid}.jsonl",
        [
            {"type": "session_start", "id": sid, "title": turns[0][1], "cwd": cwd, "version": 2},
            *(
                {
                    "type": "message",
                    "id": f"{sid}-{n}",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "message": {"role": role, "content": _blocks(text)},
                }
                for n, (role, text) in enumerate(turns)
            ),
        ],
    )
    path.with_suffix(".settings.json").write_text("{}")
    return path


def _pi(sid, cwd, turns):
    return _lines(
        Path(os.environ["PI_SESSIONS_DIR"])
        / pi_slug(cwd)
        / f"2026-09-01T10-00-00-000Z_{sid}.jsonl",
        [
            {"type": "session", "id": sid, "timestamp": "2026-09-01T10:00:00Z", "cwd": cwd},
            *(
                {
                    "type": "message",
                    "id": f"{n}",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "message": {"role": role, "content": _blocks(text)},
                }
                for n, (role, text) in enumerate(turns)
            ),
        ],
    )


_WRITERS = {
    "claude-code": _claude,
    "codex": _codex,
    "cursor": _cursor,
    "droid": _droid,
    "pi": _pi,
}


def owned_files(path):
    """Every file that belongs to the session whose transcript is `path`."""
    sid = path.stem.rpartition("_")[2] if "_" in path.stem else path.stem
    chats = Path(os.environ["CURSOR_CONFIG_DIR"]) / "chats"
    roots = [path.with_suffix(""), *chats.glob(f"*/{sid}")]
    return {
        path,
        path.with_suffix(".settings.json"),
        *(p for root in roots for p in root.rglob("*") if p.is_file()),
    }


def add(agent, name, *, days=30.0, turns=2, cwd="/work/app"):
    talk = [
        ("user" if n % 2 == 0 else "assistant", f"{canary(agent, name)} line {n}")
        for n in range(turns)
    ]
    path = _WRITERS[agent](session_id(agent, name), cwd, talk)
    age(path, days)
    return path


def age(path, days):
    when = (NOW - timedelta(days=days)).timestamp()
    for owned in owned_files(path):
        if owned.exists():
            os.utime(owned, (when, when))
    side = path.with_suffix("")
    folders = {p.parent for p in owned_files(path)} | {side, *side.rglob("*/")}
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        if folder.exists():
            os.utime(folder, (when, when))


def snapshot(root):
    """Path, inode, size, mtime and content of every file under `root`."""
    return {
        str(p.relative_to(root)): (
            p.stat().st_ino,
            p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def set_presence(running=(), *, state="installed", problems=()):
    names = {"claude-code": "claude"}
    envelope = {
        "protocol": 1,
        "sessions": [
            {
                "protocol": 1,
                "agent": names.get(agent, agent),
                "running": True,
                "session": {"id": sid},
            }
            for agent, sid in running
        ],
        "problems": list(problems),
    }
    folder = paths.state_dir().parent / "hooklinesinker" / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sessions.json").write_text(json.dumps(envelope))
    (folder / "state").write_text(state)
    if not (folder / "hooklinesinker").is_symlink():
        (folder / "hooklinesinker").symlink_to(_script())


def _script():
    """One script for the whole process: macOS vets every new executable on its first run."""
    if not _scripts:
        path = Path(tempfile.mkdtemp(prefix="rl-hooklinesinker-")) / "hooklinesinker"
        atexit.register(shutil.rmtree, path.parent, ignore_errors=True)
        path.write_text(HOOKLINESINKER)
        path.chmod(0o755)
        _scripts.append(path)
    return _scripts[0]


def install_stub_agents(folder, monkeypatch):
    """Agent programs that only give a version, and no others, whatever this machine has."""
    folder.mkdir()
    for name in ("claude", "codex", "cursor-agent", "droid", "pi"):
        (folder / name).write_text("#!/bin/sh\necho 1.0.0\n")
        (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")


def set_config(**values):
    target = paths.config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    current = json.loads(target.read_text()) if target.exists() else {}
    target.write_text(json.dumps({**current, **values}))


def exclude(tmp_path, *, sessions=(), folders=()):
    target = tmp_path / "exclude.json"
    names = {"claude-code": "claude"}
    target.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": [f"{names.get(a, a)}:{sid}" for a, sid in sessions],
                "paths": [str(p) for p in folders],
            }
        )
    )
    set_config(exclude_file=str(target))
    return target


def allow(tmp_path, *entries):
    target = tmp_path / "allow.json"
    sessions = [{"agent": agent, "id": sid} for agent, sid in entries]
    target.write_text(json.dumps({"version": 1, "kind": "cleanup_sessions", "sessions": sessions}))
    return str(target)


def rl(capsys, *argv):
    capsys.readouterr()
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def rl_json(capsys, *argv):
    code, out, err = rl(capsys, *argv, "--json")
    return code, json.loads(out) if out else {"stderr": err}
