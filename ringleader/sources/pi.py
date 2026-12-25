from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from .. import exclusions
from ..slug import pi_slug
from ..stateio import sync_directory
from .base import (
    NormalizedSession,
    RawRef,
    append_jsonl_line,
    iso_mtime,
    iso_timestamp,
    stat_fingerprint,
)


def default_sessions_dir() -> Path:
    env = os.environ.get("PI_SESSIONS_DIR")
    return (
        Path(env)
        if env
        else Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi/agent") / "sessions"
    )


def _session_id(path: Path) -> str:
    return path.stem.split("_", 1)[-1]


def _physical(cwd: str) -> str:
    # pi records process.cwd(), which has every symlink resolved
    return os.path.realpath(os.path.expanduser(cwd))


def _split_header(fh: BinaryIO, path: Path) -> tuple[bytes, dict[str, Any], bytes]:
    """The bytes before the header line, the header record, and its line ending; `fh`
    is left at the start of the body."""
    lead = b""
    for raw in iter(fh.readline, b""):
        if not raw.strip():
            lead += raw
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            record = None
        if (
            not isinstance(record, dict)
            or record.get("type") != "session"
            or not isinstance(record.get("id"), str)
        ):
            break
        return lead, record, raw[len(raw.rstrip(b"\r\n")) :]
    raise RuntimeError(f"{path} does not start with a pi session header")


def _header(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return _split_header(fh, path)[1]


def _rewrite_header(path: Path, changes: dict[str, str]) -> None:
    with path.open("rb") as src:
        st = os.fstat(src.fileno())
        lead, header, eol = _split_header(src, path)
        updated = {**header, **changes}
        if updated == header:
            return
        line = json.dumps(updated, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        tmp = Path(raw_tmp)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(lead + line + (eol or b"\n"))
                shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
            now = os.fstat(src.fileno())
            if (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                raise RuntimeError(f"{path} changed while it was being moved — is pi running it?")
            os.chmod(tmp, stat.S_IMODE(st.st_mode))
            # keeps the session's place in recency-sorted pickers
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, path)
            sync_directory(path.parent, follow_symlinks=True)
        finally:
            tmp.unlink(missing_ok=True)


def _recorded_cwd(header: dict[str, Any]) -> str | None:
    cwd = header.get("cwd")
    return _physical(cwd) if isinstance(cwd, str) and cwd else None


def _reparented(header: dict[str, Any], src: Path, dst: Path) -> dict[str, str]:
    """A fork names its parent's transcript path, which pi's /resume tree nests by."""
    parent = header.get("parentSession")
    if not isinstance(parent, str) or Path(parent).parent != src:
        return {}
    return {"parentSession": str(dst / Path(parent).name)}


def _text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text", "")
                if isinstance(t, str) and t:
                    parts.append(t)
        return " ".join(parts).strip()
    return ""


def _session_fields(path: Path, tail_turns: int) -> dict[str, Any]:
    cwd: str | None = None
    session_id: str | None = None
    custom_title: str | None = None
    turns: deque[tuple[str, str]] = deque(maxlen=max(tail_turns, 0))
    last_prompt: str | None = None
    message_count = 0
    started_at: str | None = None

    with path.open(encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue

            if started_at is None:
                started_at = iso_timestamp(o.get("timestamp"))

            t = o.get("type")

            if t == "session":
                if session_id is None and o.get("id"):
                    session_id = o["id"]
                if cwd is None and o.get("cwd"):
                    cwd = o["cwd"]

            elif t == "session_info":
                name = o.get("name")
                if isinstance(name, str):
                    sanitized = name.replace("\r", " ").replace("\n", " ").strip()
                    custom_title = sanitized if sanitized else None

            elif t == "message":
                msg = o.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role not in ("user", "assistant"):
                    continue
                message_count += 1
                text = _text_from_content(msg.get("content")).strip()
                if not text:
                    continue
                if role == "user":
                    last_prompt = text[:500]
                    turns.append(("USER", text))
                else:
                    turns.append(("ASSISTANT", text))

    tail_text = "\n".join(f"{s}: {x}" for s, x in turns)

    return {
        "started_at": started_at,
        "cwd": cwd,
        "session_id": session_id,
        "custom_title": custom_title,
        "last_prompt": last_prompt,
        "message_count": message_count,
        "tail_text": tail_text,
    }


@dataclass
class PiSource:
    parser_version: ClassVar[int] = 2
    sessions_dir: Path = field(default_factory=default_sessions_dir)
    tail_turns: int = 30
    name: str = "pi"
    capabilities: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "applies_names",
                "companion_files",
                "filesystem_lifecycle",
                "launches_sessions",
                "forks_sessions",
                "names_forks",
                "names_launches",
                "relocates_workspace",
            }
        )
    )

    def __post_init__(self) -> None:
        self.sessions_dir = Path(self.sessions_dir)

    @property
    def root(self) -> Path:
        return self.sessions_dir

    def resume_argv(self, session_id: str) -> tuple[str, ...]:
        return ("pi", "--session", session_id)

    def fork_argv(self, session_id: str) -> tuple[str, ...]:
        return ("pi", "--fork", session_id)

    def named_fork_argv(self, session_id: str, name: str) -> tuple[str, ...]:
        return (*self.fork_argv(session_id), "--name", name)

    def launch_argv(self, prompt: str | None = None) -> tuple[str, ...]:
        if prompt is None:
            return ("pi",)
        # without the terminator pi reads a leading `-` as a flag
        return ("pi", "--", prompt)

    def named_launch_argv(self, name: str, *, prompt: str | None = None) -> tuple[str, ...]:
        if prompt is None:
            return ("pi", "--name", name)
        return ("pi", "--name", name, "--", prompt)

    def storage_for(self, cwd: str) -> Path:
        return self.sessions_dir / pi_slug(_physical(cwd))

    def storage_dir(self, file_path: str) -> Path:
        return Path(file_path).parent

    def stored_transcripts(self, storage: Path) -> list[Path]:
        return sorted(storage.glob("*.jsonl"))

    def companion_paths(self, file_path: str) -> tuple[Path, ...]:
        return (Path(file_path).with_suffix(""),)  # pi-subagents' <transcript stem>/ runs

    def companion_destination(self, companion: Path, file_path: str) -> Path:
        return Path(file_path).parent / companion.name

    def relocate_storage(self, old_cwd: str, new_cwd: str) -> dict[str, str]:
        """Pi runs a session in its header's cwd, so every header is repointed before the
        rename. Refuses a directory shared with a cwd the encoding cannot tell apart."""
        src, dst = self.storage_for(old_cwd), self.storage_for(new_cwd)
        if not src.is_dir():
            return {}
        if dst.exists():
            raise RuntimeError(f"{dst} already exists")
        old, new = _physical(old_cwd), _physical(new_cwd)
        headers = {p: _header(p) for p in self.stored_transcripts(src)}
        if strays := [p.name for p, h in headers.items() if _recorded_cwd(h) not in (old, new)]:
            raise RuntimeError(
                f"{src} also holds sessions launched elsewhere ({', '.join(strays)})"
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        for p, header in headers.items():
            _rewrite_header(dst / p.name, {"cwd": new, **_reparented(header, src, dst)})
        return {str(p): str(dst / p.name) for p in headers}

    def relocate_session(self, file_path: str, new_cwd: str) -> str:
        """The header goes last: a scan reads the old cwd until the session is complete."""
        src = Path(file_path)
        dst_dir = self.storage_for(new_cwd)
        dst = dst_dir / src.name
        runs = self.companion_paths(file_path)[0]
        if src == dst:
            header = _header(dst)
            was = self.storage_for(_recorded_cwd(header) or new_cwd)
            _rewrite_header(dst, {"cwd": _physical(new_cwd), **_reparented(header, was, dst_dir)})
            return str(dst)
        targets = [dst, *([dst_dir / runs.name] if runs.is_dir() else [])]
        if taken := [p for p in targets if p.exists()]:
            raise RuntimeError(f"{taken[0]} already exists")
        _header(src)
        dst_dir.mkdir(parents=True, exist_ok=True)
        if runs.is_dir():
            shutil.move(str(runs), str(dst_dir / runs.name))
        shutil.move(str(src), str(dst))
        _rewrite_header(dst, {"cwd": _physical(new_cwd)})
        return str(dst)

    def discover(self) -> Iterator[RawRef]:
        if not self.sessions_dir.exists():
            return
        # One directory level includes sessions but excludes nested subagent runs.
        yield from self.discover_files(sorted(self.sessions_dir.glob("*/*.jsonl")))

    def files_named(self, session_id: str) -> list[Path]:
        found = self.sessions_dir.glob(f"*/*_{session_id}.jsonl")
        return sorted(p for p in found if _session_id(p) == session_id)

    def discover_files(self, files: Iterable[Path]) -> Iterator[RawRef]:
        for p in exclusions.current().visible(files):
            try:
                st = p.stat()
            except OSError as e:
                print(f"skipped {p}: {e}", file=sys.stderr)
                continue
            yield RawRef(
                source=self.name,
                source_ref=_session_id(p),
                file=str(p),
                mtime=iso_mtime(st),
                size_bytes=st.st_size,
                fingerprint=stat_fingerprint(st),
            )

    def parse(self, ref: RawRef) -> NormalizedSession:
        path = ref.file_path()
        fields = _session_fields(path, self.tail_turns)
        session_id = fields["session_id"] or _session_id(path)
        return NormalizedSession(
            source=self.name,
            session_id=session_id,
            cwd=fields["cwd"],
            started_at=fields["started_at"],
            mtime=ref.mtime,
            size_bytes=ref.size_bytes,
            custom_title=fields["custom_title"],
            summary=None,
            last_prompt=fields["last_prompt"],
            file=ref.file,
            ai_title=None,
            message_count=fields["message_count"],
            tail_text=fields["tail_text"][:6000],
        )

    def apply_name(self, session_id: str, file_path: str, name: str) -> None:
        path = Path(file_path)
        header_id: str | None = None
        last_id: str | None = None
        with path.open(encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") == "session" and o.get("id"):
                    header_id = o.get("id") if header_id is None else header_id
                entry_id = o.get("id")
                if isinstance(entry_id, str) and entry_id:
                    last_id = entry_id
        expected = header_id or _session_id(path)
        if expected != session_id:
            raise ValueError(f"session id mismatch in {file_path}")
        sanitized = name.replace("\r", " ").replace("\n", " ").strip()
        parent_id = last_id
        entry_id = secrets.token_hex(4)
        line = json.dumps(
            {
                "type": "session_info",
                "id": entry_id,
                "parentId": parent_id,
                "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "name": sanitized,
            },
            ensure_ascii=False,
        )
        path.stat()
        append_jsonl_line(path, line)
