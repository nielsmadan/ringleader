import json
import os
import shutil
from pathlib import Path

import pytest
from ringleader.slug import pi_slug
from ringleader.sources.base import (
    CompanionFileSource,
    NameApplyingSource,
    RawRef,
    SessionLaunchingSource,
    Source,
    WorkspaceRelocatingSource,
)
from ringleader.sources.pi import PiSource

SESSION_ID = "019f9b5d-a83f-7f7f-aae9-b65fc6f1a65a"
FILENAME_ID = "019f9b5d-a83f-7f7f-aae9-b65fc6f1a65b"
CWD = "/Users/me/wrksp/proj"


def _session(
    sessions_dir: Path,
    records: list[dict | str],
    *,
    file_session_id: str = FILENAME_ID,
    trailing_newline: bool = True,
) -> Path:
    project = sessions_dir / "--Users-me-wrksp-proj--"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"2026-08-31T10-20-30-000Z_{file_session_id}.jsonl"
    content = "\n".join(
        json.dumps(record) if isinstance(record, dict) else record for record in records
    )
    path.write_text(content + ("\n" if trailing_newline else ""), encoding="utf-8")
    return path


def test_source_satisfies_protocol(tmp_path):
    source = PiSource(sessions_dir=tmp_path)

    assert isinstance(source, Source)
    assert isinstance(source, NameApplyingSource)
    assert isinstance(source, SessionLaunchingSource)
    assert isinstance(source, WorkspaceRelocatingSource)
    assert isinstance(source, CompanionFileSource)
    assert source.name == "pi"
    assert source.capabilities == frozenset(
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


def test_discover_finds_sessions_and_excludes_nested_subagents(tmp_path):
    transcript = _session(tmp_path, [{"type": "session", "id": SESSION_ID, "cwd": CWD}])
    nested = transcript.with_suffix("") / "a1b2c3d4" / "run-0"
    nested.mkdir(parents=True)
    (nested / "session.jsonl").write_text("{}\n", encoding="utf-8")

    refs = list(PiSource(sessions_dir=tmp_path).discover())

    assert [ref.file for ref in refs] == [str(transcript)]
    assert isinstance(refs[0], RawRef)
    assert refs[0].source == "pi"
    assert refs[0].source_ref == FILENAME_ID
    assert refs[0].fingerprint


def test_discover_missing_dir_yields_nothing(tmp_path):
    assert list(PiSource(sessions_dir=tmp_path / "missing").discover()) == []


def test_parse_extracts_header_messages_latest_name_and_tail(tmp_path):
    _session(
        tmp_path,
        [
            {"type": "session", "id": SESSION_ID, "cwd": CWD, "timestamp": "2026-08-31T10:20:30Z"},
            {"type": "session_info", "id": "name-1", "name": "old name"},
            {
                "type": "message",
                "id": "user-1",
                "message": {"role": "user", "content": "first prompt"},
            },
            "{not-json",
            {
                "type": "message",
                "id": "assistant-1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "internal"},
                        {"type": "text", "text": "the answer"},
                    ],
                },
            },
            {"type": "session_info", "id": "name-2", "name": "  latest\nname  "},
            {
                "type": "message",
                "id": "user-2",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "last"},
                        {"type": "toolResult", "content": "ignored"},
                        {"type": "text", "text": "prompt"},
                    ],
                },
            },
        ],
    )
    source = PiSource(sessions_dir=tmp_path, tail_turns=2)

    parsed = source.parse(next(iter(source.discover())))

    assert parsed.started_at == "2026-08-31T10:20:30+00:00"
    assert parsed.source == "pi"
    assert parsed.session_id == SESSION_ID
    assert parsed.cwd == CWD
    assert parsed.custom_title == "latest name"
    assert parsed.last_prompt == "last prompt"
    assert parsed.message_count == 3
    assert parsed.tail_text == "ASSISTANT: the answer\nUSER: last prompt"


def test_parse_uses_filename_id_without_a_session_header(tmp_path):
    _session(
        tmp_path,
        [
            {
                "type": "message",
                "id": "user-1",
                "message": {"role": "user", "content": "hello"},
            }
        ],
    )
    source = PiSource(sessions_dir=tmp_path)

    parsed = source.parse(next(iter(source.discover())))

    assert parsed.session_id == FILENAME_ID
    assert parsed.last_prompt == "hello"


def test_apply_name_appends_native_session_info(tmp_path):
    records = [
        {"type": "session", "id": SESSION_ID, "cwd": CWD},
        {
            "type": "message",
            "id": "turn-1",
            "parentId": SESSION_ID,
            "message": {"role": "user", "content": "hello"},
        },
    ]
    transcript = _session(tmp_path, records, trailing_newline=False)
    source = PiSource(sessions_dir=tmp_path)

    source.apply_name(SESSION_ID, str(transcript), "  fresh\nname  ")

    entries = [json.loads(line) for line in transcript.read_text().splitlines()]
    appended = entries[-1]
    assert entries[:-1] == records
    assert appended["type"] == "session_info"
    assert appended["parentId"] == "turn-1"
    assert appended["name"] == "fresh name"
    assert len(appended["id"]) == 8
    assert appended["timestamp"].endswith("Z")
    assert source.parse(next(iter(source.discover()))).custom_title == "fresh name"


def test_apply_name_rejects_a_different_session_id_without_writing(tmp_path):
    transcript = _session(tmp_path, [{"type": "session", "id": SESSION_ID, "cwd": CWD}])
    before = transcript.read_bytes()
    source = PiSource(sessions_dir=tmp_path)

    with pytest.raises(ValueError, match="session id mismatch"):
        source.apply_name(FILENAME_ID, str(transcript), "wrong session")

    assert transcript.read_bytes() == before


def test_apply_name_rejects_a_missing_transcript(tmp_path):
    missing = tmp_path / f"2026-08-31T10-20-30-000Z_{SESSION_ID}.jsonl"

    with pytest.raises(FileNotFoundError):
        PiSource(sessions_dir=tmp_path).apply_name(SESSION_ID, str(missing), "ghost")


NEW_CWD = "/Users/me/wrksp/moved"
HEADER = {"type": "session", "version": 3, "id": SESSION_ID, "timestamp": "t", "cwd": CWD}
BODY = '{"type":"message","id":"u1","parentId":null,"message":{"role":"user","content":"héllo"}}\n'


def _pi_file(sessions_dir: Path, header: dict, *, cwd: str = CWD, name: str = "s.jsonl") -> Path:
    path = sessions_dir / pi_slug(cwd) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(header, separators=(",", ":")) + "\n" + BODY, encoding="utf-8")
    return path


def _header(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8").split("\n", 1)[0])


def _runs(transcript: Path) -> Path:
    run = transcript.with_suffix("") / "a1b2c3d4" / "run-0"
    run.mkdir(parents=True)
    (run / "session.jsonl").write_text("{}\n", encoding="utf-8")
    return transcript.with_suffix("")


@pytest.mark.parametrize(
    ("cwd", "slug"),
    [
        ("/Users/me/wrksp/proj", "--Users-me-wrksp-proj--"),
        ("/Users/me/my_proj/v1.2/with space", "--Users-me-my_proj-v1.2-with space--"),
        ("/Users/me/a:b/", "--Users-me-a-b--"),
        ("/Users/me/a\\b", "--Users-me-a-b--"),
        ("/Users/me/x/../proj", "--Users-me-proj--"),
    ],
)
def test_storage_for_encodes_the_cwd_as_pi_does(tmp_path, cwd, slug):
    assert PiSource(sessions_dir=tmp_path).storage_for(cwd) == tmp_path / slug


def test_storage_for_files_a_symlinked_cwd_under_its_physical_path(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    source = PiSource(sessions_dir=tmp_path / "sessions")

    assert source.storage_for(str(tmp_path / "link")) == source.storage_for(str(real))


def test_relocate_session_points_the_header_at_the_new_cwd_and_carries_subagent_runs(tmp_path):
    transcript = _pi_file(tmp_path, HEADER)
    runs = _runs(transcript)
    transcript.chmod(0o640)
    os.utime(transcript, ns=(1_000_000_000, 2_000_000_000))
    source = PiSource(sessions_dir=tmp_path)

    destination = Path(source.relocate_session(str(transcript), NEW_CWD))

    assert destination == tmp_path / pi_slug(NEW_CWD) / "s.jsonl"
    header, body = destination.read_text(encoding="utf-8").split("\n", 1)
    assert json.loads(header) == {**HEADER, "cwd": NEW_CWD}
    assert body == BODY
    assert destination.stat().st_mtime_ns == 2_000_000_000
    assert destination.stat().st_mode & 0o777 == 0o640
    assert (destination.with_suffix("") / "a1b2c3d4" / "run-0" / "session.jsonl").is_file()
    assert (transcript.exists(), runs.exists()) == (False, False)


def test_relocate_session_records_the_physical_cwd_pi_will_run_in(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    transcript = _pi_file(tmp_path / "sessions", HEADER)
    source = PiSource(sessions_dir=tmp_path / "sessions")

    destination = Path(source.relocate_session(str(transcript), str(tmp_path / "link")))

    assert destination.parent == tmp_path / "sessions" / pi_slug(real)
    assert _header(destination)["cwd"] == str(real)


def test_relocate_session_keeps_blank_lead_lines_and_crlf_endings(tmp_path):
    transcript = tmp_path / pi_slug(CWD) / "s.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b"\n" + json.dumps(HEADER).encode() + b"\r\n" + BODY.encode())
    source = PiSource(sessions_dir=tmp_path)

    destination = Path(source.relocate_session(str(transcript), NEW_CWD))

    lead, header, body = destination.read_bytes().split(b"\n", 2)
    assert (lead, header.endswith(b"\r"), body) == (b"", True, BODY.encode())
    assert json.loads(header)["cwd"] == NEW_CWD


@pytest.mark.parametrize("taken", ["s.jsonl", "s"])
def test_relocate_session_refuses_a_destination_that_is_taken(tmp_path, taken):
    transcript = _pi_file(tmp_path, HEADER)
    _runs(transcript)
    (tmp_path / pi_slug(NEW_CWD)).mkdir(parents=True)
    (tmp_path / pi_slug(NEW_CWD) / taken).mkdir()
    source = PiSource(sessions_dir=tmp_path)

    with pytest.raises(RuntimeError, match=rf"moved--/{taken} already exists"):
        source.relocate_session(str(transcript), NEW_CWD)

    assert _header(transcript) == HEADER


def test_relocate_session_aborts_when_pi_appends_while_it_copies(tmp_path, monkeypatch):
    transcript = _pi_file(tmp_path, HEADER)
    dst = tmp_path / pi_slug(NEW_CWD) / transcript.name
    copy = shutil.copyfileobj

    def copy_then_append(src, out):
        copy(src, out)
        with dst.open("a", encoding="utf-8") as fh:
            fh.write(BODY)

    monkeypatch.setattr("ringleader.sources.pi.shutil.copyfileobj", copy_then_append)
    source = PiSource(sessions_dir=tmp_path)

    with pytest.raises(RuntimeError, match="changed while it was being moved"):
        source.relocate_session(str(transcript), NEW_CWD)

    assert not transcript.exists()
    assert dst.read_text(encoding="utf-8").count(BODY) == 2
    assert _header(dst) == HEADER

    monkeypatch.setattr("ringleader.sources.pi.shutil.copyfileobj", copy)
    assert source.relocate_session(str(dst), NEW_CWD) == str(dst)
    assert dst.read_text(encoding="utf-8").count(BODY) == 2
    assert _header(dst)["cwd"] == NEW_CWD


@pytest.mark.parametrize(
    "first_line",
    [
        json.dumps({"type": "message", "id": "x"}),
        "{not json",
        json.dumps({"type": "session", "id": 7}),
    ],
)
def test_relocate_session_refuses_a_file_without_a_session_header(tmp_path, first_line):
    transcript = tmp_path / pi_slug(CWD) / "s.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(first_line + "\n" + BODY, encoding="utf-8")
    source = PiSource(sessions_dir=tmp_path)

    with pytest.raises(RuntimeError, match="session header"):
        source.relocate_session(str(transcript), NEW_CWD)

    assert transcript.is_file()


def test_relocate_session_leaves_an_already_rewritten_header_byte_for_byte(tmp_path):
    transcript = tmp_path / pi_slug(CWD) / "s.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({**HEADER, "cwd": NEW_CWD}) + "\n" + BODY, encoding="utf-8")
    before = transcript.read_bytes()
    source = PiSource(sessions_dir=tmp_path)

    destination = Path(source.relocate_session(str(transcript), NEW_CWD))

    assert destination.read_bytes() == before


def test_relocate_storage_renames_the_directory_and_rewrites_every_header(tmp_path):
    first = _pi_file(tmp_path, HEADER, name="a.jsonl")
    second = _pi_file(tmp_path, {**HEADER, "id": "other"}, name="b.jsonl")
    _runs(first)
    source = PiSource(sessions_dir=tmp_path)

    moved = source.relocate_storage(CWD, NEW_CWD)

    destination = tmp_path / pi_slug(NEW_CWD)
    assert moved == {
        str(first): str(destination / "a.jsonl"),
        str(second): str(destination / "b.jsonl"),
    }
    assert [_header(p)["cwd"] for p in source.stored_transcripts(destination)] == [
        NEW_CWD,
        NEW_CWD,
    ]
    assert (destination / "a" / "a1b2c3d4" / "run-0" / "session.jsonl").is_file()


def test_relocate_storage_has_nothing_to_move_for_a_cwd_pi_never_ran_in(tmp_path):
    assert PiSource(sessions_dir=tmp_path).relocate_storage(CWD, NEW_CWD) == {}


def test_relocate_storage_repoints_forks_at_their_moved_parent(tmp_path):
    parent = _pi_file(tmp_path, HEADER, name="a.jsonl")
    elsewhere = str(tmp_path / "--other--" / "p.jsonl")
    fork = _pi_file(tmp_path, {**HEADER, "id": "f", "parentSession": str(parent)}, name="b.jsonl")
    foreign = _pi_file(tmp_path, {**HEADER, "id": "g", "parentSession": elsewhere}, name="c.jsonl")
    source = PiSource(sessions_dir=tmp_path)

    moved = source.relocate_storage(CWD, NEW_CWD)

    assert _header(Path(moved[str(fork)]))["parentSession"] == moved[str(parent)]
    assert _header(Path(moved[str(foreign)]))["parentSession"] == elsewhere


def test_relocate_storage_finishes_a_directory_whose_headers_were_partly_rewritten(tmp_path):
    _pi_file(tmp_path, HEADER, name="a.jsonl")
    _pi_file(tmp_path, {**HEADER, "id": "other", "cwd": NEW_CWD}, name="b.jsonl")
    source = PiSource(sessions_dir=tmp_path)

    moved = source.relocate_storage(CWD, NEW_CWD)

    assert [_header(Path(p))["cwd"] for p in sorted(moved.values())] == [NEW_CWD, NEW_CWD]


@pytest.mark.parametrize("stray", [{"cwd": "/Users/me/wrksp-proj"}, {"cwd": None}])
def test_relocate_storage_refuses_a_directory_shared_with_another_cwd(tmp_path, stray):
    ours = _pi_file(tmp_path, HEADER, name="a.jsonl")
    _pi_file(tmp_path, {**HEADER, **stray}, name="b.jsonl")
    source = PiSource(sessions_dir=tmp_path)

    with pytest.raises(RuntimeError, match=r"launched elsewhere \(b.jsonl\)"):
        source.relocate_storage(CWD, NEW_CWD)

    assert _header(ours) == HEADER


def test_relocate_storage_raises_rather_than_merging_onto_an_occupied_destination(tmp_path):
    ours = _pi_file(tmp_path, HEADER)
    _pi_file(tmp_path, {**HEADER, "cwd": NEW_CWD}, cwd=NEW_CWD)
    source = PiSource(sessions_dir=tmp_path)

    with pytest.raises(RuntimeError, match="already exists"):
        source.relocate_storage(CWD, NEW_CWD)

    assert _header(ours) == HEADER


def test_companion_paths_name_the_subagent_runs_dir_beside_the_transcript(tmp_path):
    transcript = _pi_file(tmp_path, HEADER)
    source = PiSource(sessions_dir=tmp_path)
    archived = tmp_path / "archive" / "s.jsonl"

    (runs,) = source.companion_paths(str(transcript))

    assert runs == transcript.parent / "s"
    assert source.companion_destination(runs, str(archived)) == archived.parent / "s"
