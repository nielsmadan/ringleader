import hashlib
import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from ringleader import bundled, slimetrail
from ringleader.presence import RunResult
from ringleader.slimetrail import (
    SearchRequest,
    SlimetrailError,
    SlimetrailNotStaged,
    SlimetrailUnavailable,
    Snippet,
)

BINARY = "/v/slimetrail"


def _raw_hit(**kw):
    hit = {
        "agent": "codex",
        "id": "t1",
        "ref": "codex:t1",
        "source": "/s/rollout.jsonl",
        "title": "Fix the flaky test",
        "cwd": "/w/api",
        "branch": "main",
        "first_ts": "2026-12-01T10:00:00Z",
        "last_ts": "2026-12-01T11:00:00Z",
        "parent_ref": None,
        "archived": False,
        "score": 6,
        "matches": 2,
        "by_kind": {"message": 2},
        "snippets": ["[user/message] the flaky test again", "[assistant/message] flaky"],
        "snippet_locations": [3, 4],
        "first_match_ts": "2026-12-01T10:05:00Z",
    }
    hit.update(kw)
    return hit


def _envelope(results=(), *, diagnostics=(), incomplete=False, version=1):
    return json.dumps(
        {
            "version": version,
            "incomplete": incomplete,
            "diagnostics": list(diagnostics),
            "data": {
                "query": "flaky",
                "agents": ["codex"],
                "sort": "recent",
                "count": len(results),
                "results": list(results),
            },
        }
    )


def _diag(code, agent=None, message="detail"):
    return {"agent": agent, "source": None, "code": code, "message": message}


# --- argv -------------------------------------------------------------------


def test_the_argv_searches_every_directory_newest_first_case_insensitively():
    argv = slimetrail.search_argv(BINARY, SearchRequest("flaky", ("claude-code", "codex")))
    assert argv == [
        BINARY,
        "search",
        "--format",
        "json",
        "--ignore-case",
        "--scope",
        "all",
        "--sort",
        "recent",
        "--max-results",
        "50",
        "--max-snippets",
        "3",
        "--with-locations",
        "--archived",
        "include",
        "--agent",
        "claude,codex",
        "--",
        "flaky",
    ]


def test_the_argv_narrows_to_a_directory_tree_and_passes_the_filters():
    request = SearchRequest(
        "t(ime)?out",
        ("pi",),
        archived="only",
        regex=True,
        days=7,
        within=slimetrail.Within("/w/api"),
        limit=5,
    )
    argv = slimetrail.search_argv(BINARY, request)
    assert argv[argv.index("--scope") + 1] == "subtree"
    assert argv[argv.index("--archived") + 1] == "only"
    assert argv[argv.index("--max-results") + 1] == "5"
    assert "--regex" in argv
    assert argv[argv.index("--days") + 1] == "7"
    assert argv[argv.index("--cwd") + 1] == "/w/api"
    assert argv[-2:] == ["--", "t(ime)?out"]


def test_a_query_that_looks_like_a_flag_follows_the_separator():
    argv = slimetrail.search_argv(BINARY, SearchRequest("--force", ("codex",)))
    assert argv[-2:] == ["--", "--force"]


def test_the_index_argv_builds_the_selected_agents_in_slimetrail_names():
    argv = slimetrail.index_argv(BINARY, ("claude-code", "pi"))
    assert argv == [BINARY, "index", "--format", "json", "--agent", "claude,pi"]


def test_only_agents_slimetrail_reads_are_searched_in_its_order():
    assert slimetrail.searchable(["qwen", "pi", "claude-code", "kimi"]) == ("claude-code", "pi")


# --- parsing ----------------------------------------------------------------


def test_a_complete_result_parses_into_hits():
    outcome = slimetrail.parse_search(RunResult(0, _envelope([_raw_hit()])), limit=50)
    [hit] = outcome.hits
    assert (hit.agent, hit.id, hit.ref, hit.title, hit.cwd) == (
        "codex",
        "t1",
        "codex:t1",
        "Fix the flaky test",
        "/w/api",
    )
    assert (hit.matches, hit.archived, hit.last_ts) == (2, False, "2026-12-01T11:00:00Z")
    assert hit.snippets == (
        Snippet("[user/message] the flaky test again", 3),
        Snippet("[assistant/message] flaky", 4),
    )
    assert (hit.parent, outcome.incomplete, outcome.limited) == (None, False, False)


def test_a_parent_ref_becomes_ringleaders_agent_and_session_id():
    raw = _raw_hit(agent="claude", ref="claude:agent-1", parent_ref="claude:c1")
    [hit] = slimetrail.parse_search(RunResult(0, _envelope([raw])), limit=50).hits
    assert (hit.agent, hit.parent) == ("claude-code", ("claude-code", "c1"))


def test_a_hit_from_an_agent_ringleader_does_not_know_is_malformed():
    outcome = slimetrail.parse_search(
        RunResult(0, _envelope([_raw_hit(agent="\x1b[2J")])), limit=50
    )
    assert (outcome.hits, outcome.incomplete) == ((), True)


def test_a_full_page_is_limited_even_when_a_hit_on_it_is_malformed():
    stdout = _envelope([_raw_hit(), _raw_hit(id="t2", ref="codex:t2", matches="x")])
    outcome = slimetrail.parse_search(RunResult(0, stdout), limit=2)
    assert (len(outcome.hits), outcome.limited) == (1, True)


def test_a_partial_result_keeps_its_hits_and_separates_problems_from_notes():
    stdout = _envelope(
        [_raw_hit()],
        diagnostics=[_diag("source_unavailable", "cursor"), _diag("search_coverage")],
        incomplete=True,
    )
    outcome = slimetrail.parse_search(RunResult(1, stdout), limit=50)
    assert len(outcome.hits) == 1
    assert outcome.incomplete is True
    assert [d.code for d in outcome.problems] == ["source_unavailable"]
    assert outcome.problems[0].agent == "cursor"
    assert outcome.compact is True


def test_hits_and_diagnostics_carry_ringleader_agent_names():
    stdout = _envelope(
        [_raw_hit(agent="claude", ref="claude:t1")],
        diagnostics=[_diag("source_unavailable", "claude")],
    )
    outcome = slimetrail.parse_search(RunResult(1, stdout), limit=50)
    assert outcome.hits[0].agent == "claude-code"
    assert outcome.hits[0].ref == "claude:t1"
    assert outcome.problems[0].agent == "claude-code"


def test_exit_one_is_incomplete_even_when_the_envelope_says_otherwise():
    outcome = slimetrail.parse_search(RunResult(1, _envelope([])), limit=50)
    assert outcome.incomplete is True


def test_an_envelope_marked_incomplete_is_incomplete_on_exit_zero():
    outcome = slimetrail.parse_search(RunResult(0, _envelope([], incomplete=True)), limit=50)
    assert outcome.incomplete is True


def test_a_fatal_exit_with_results_is_still_an_error():
    with pytest.raises(SlimetrailError, match="exit 2"):
        slimetrail.parse_search(RunResult(2, _envelope([_raw_hit()])), limit=50)


def test_no_output_at_all_names_the_exit_status():
    with pytest.raises(SlimetrailError, match="exit 3, no output"):
        slimetrail.parse_search(RunResult(3, "", ""), limit=50)


def test_a_fatal_envelope_is_an_error_naming_the_failure():
    stdout = json.dumps(
        {
            "version": 1,
            "incomplete": True,
            "diagnostics": [_diag("fatal", message="index directory is not private")],
            "data": None,
        }
    )
    with pytest.raises(SlimetrailError, match="index directory is not private"):
        slimetrail.parse_search(RunResult(2, stdout), limit=50)


def test_rejected_arguments_report_slimetrail_stderr():
    result = RunResult(2, "", "error: unexpected argument '--bogus' found\n\nUsage: …")
    with pytest.raises(SlimetrailError, match="unexpected argument '--bogus'"):
        slimetrail.parse_search(result, limit=50)


@pytest.mark.parametrize("version", [2, True, "1", None])
def test_another_protocol_version_is_refused(version):
    with pytest.raises(SlimetrailError, match=f"protocol {version}, ringleader speaks protocol 1"):
        slimetrail.parse_search(RunResult(0, _envelope([], version=version)), limit=50)


@pytest.mark.parametrize(
    "broken",
    [
        {"id": None},
        {"agent": ""},
        {"ref": 7},
        {"matches": True},
        {"matches": "2"},
        {"snippets": "x"},
    ],
)
def test_an_unreadable_hit_makes_the_result_incomplete_rather_than_vanishing(broken):
    stdout = _envelope([_raw_hit(id="ok"), _raw_hit(**broken)])
    outcome = slimetrail.parse_search(RunResult(0, stdout), limit=50)
    assert [h.id for h in outcome.hits] == ["ok"]
    assert outcome.incomplete is True
    assert [d.code for d in outcome.problems] == ["malformed_hit"]


def test_a_timestamp_python_cannot_read_is_dropped_rather_than_crashing_later():
    stdout = _envelope([_raw_hit(last_ts="yesterday", first_match_ts="2026-12-01T23:59:60Z")])
    [hit] = slimetrail.parse_search(RunResult(0, stdout), limit=50).hits
    assert (hit.last_ts, hit.first_match_ts) == (None, None)


def test_snippets_keep_their_own_locations_when_a_non_text_snippet_is_dropped():
    raw = _raw_hit(
        snippets=["[user/message] a x", 5, "[user/message] b x"], snippet_locations=[1, 2, 3]
    )
    [hit] = slimetrail.parse_search(RunResult(0, _envelope([raw])), limit=50).hits
    assert hit.snippets == (Snippet("[user/message] a x", 1), Snippet("[user/message] b x", 3))


def test_missing_locations_pad_with_none():
    raw = _raw_hit(snippet_locations=[3])
    [hit] = slimetrail.parse_search(RunResult(0, _envelope([raw])), limit=50).hits
    assert [s.location for s in hit.snippets] == [3, None]


# --- running ----------------------------------------------------------------


def test_search_runs_the_binary_and_parses_its_answer():
    seen = []

    def runner(argv):
        seen.append(argv)
        return RunResult(0, _envelope([_raw_hit()]))

    outcome = slimetrail.search(SearchRequest("flaky", ("codex",)), binary=BINARY, runner=runner)
    assert [h.ref for h in outcome.hits] == ["codex:t1"]
    assert seen[0][:2] == [BINARY, "search"]


def test_a_search_that_outlives_its_deadline_is_a_timeout():
    def runner(argv):
        raise subprocess.TimeoutExpired(argv, slimetrail.TIMEOUT_SECONDS)

    with pytest.raises(slimetrail.SlimetrailTimeout, match="timed out"):
        slimetrail.search(SearchRequest("flaky", ("codex",)), binary=BINARY, runner=runner)


class _Process:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


def test_start_index_spawns_a_build_of_the_selected_agents():
    spawned = []

    def spawn(argv):
        spawned.append(argv)
        return _Process(None)

    slimetrail.start_index(("claude-code",), binary=BINARY, spawn=spawn, settle=0)
    assert spawned == [[BINARY, "index", "--format", "json", "--agent", "claude"]]


def test_an_index_build_that_fails_at_once_is_reported():
    with pytest.raises(SlimetrailUnavailable, match="exited with status 2"):
        slimetrail.start_index(("codex",), binary=BINARY, spawn=lambda argv: _Process(2))


def test_an_index_build_that_cannot_start_is_unavailable():
    def spawn(argv):
        raise PermissionError(13, "Permission denied")

    with pytest.raises(SlimetrailUnavailable, match="could not run"):
        slimetrail.start_index(("codex",), binary=BINARY, spawn=spawn)


def test_a_version_probe_that_cannot_start_reports_no_version():
    def runner(argv):
        raise PermissionError(13, "Permission denied")

    assert slimetrail.version(BINARY, runner) is None


def test_a_binary_that_cannot_start_is_unavailable():
    def runner(argv):
        raise PermissionError(13, "Permission denied")

    with pytest.raises(SlimetrailUnavailable, match="could not run"):
        slimetrail.search(SearchRequest("flaky", ("codex",)), binary=BINARY, runner=runner)


# --- the staged binary --------------------------------------------------------


def _stage(root, body=b"#!/bin/sh\necho 'slimetrail 0.3.1'\n", digest=None):
    binary = root / "macos-universal" / "slimetrail"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(body)
    binary.chmod(0o755)
    checksum = digest or hashlib.sha256(body).hexdigest()
    (root / bundled.CHECKSUM_MANIFEST).write_text(f"{checksum}  macos-universal/slimetrail\n")
    return binary


def test_the_staged_binary_is_verified_against_the_manifest(tmp_path):
    binary = _stage(tmp_path)
    assert slimetrail.staged_binary(tmp_path, "Darwin", "arm64") == binary


def test_a_missing_binary_names_the_vendoring_command(tmp_path):
    with pytest.raises(SlimetrailNotStaged, match=bundled.VENDOR_COMMAND):
        slimetrail.staged_binary(tmp_path, "Darwin", "arm64")


def test_a_binary_the_manifest_does_not_list_is_unavailable(tmp_path):
    _stage(tmp_path)
    (tmp_path / bundled.CHECKSUM_MANIFEST).write_text("")
    with pytest.raises(SlimetrailUnavailable, match="no entry for macos-universal/slimetrail") as e:
        slimetrail.staged_binary(tmp_path, "Darwin", "arm64")
    assert type(e.value) is SlimetrailUnavailable


@pytest.mark.parametrize("manifest", [None, b"\xff\xfe not text"])
def test_a_binary_without_a_readable_manifest_is_unavailable(tmp_path, manifest):
    _stage(tmp_path)
    path = tmp_path / bundled.CHECKSUM_MANIFEST
    if manifest is None:
        path.unlink()
    else:
        path.write_bytes(manifest)
    with pytest.raises(SlimetrailUnavailable, match="cannot read") as e:
        slimetrail.staged_binary(tmp_path, "Darwin", "arm64")
    assert type(e.value) is SlimetrailUnavailable


def test_a_binary_whose_checksum_differs_is_unavailable(tmp_path):
    _stage(tmp_path, digest="0" * 64)
    with pytest.raises(SlimetrailUnavailable, match="checksum mismatch") as e:
        slimetrail.staged_binary(tmp_path, "Darwin", "arm64")
    assert type(e.value) is SlimetrailUnavailable


def test_an_unsupported_platform_is_not_staged(tmp_path):
    with pytest.raises(SlimetrailNotStaged, match="no bundled binaries for Windows/AMD64"):
        slimetrail.staged_binary(tmp_path, "Windows", "AMD64")


def test_a_binary_that_cannot_be_read_is_unavailable(tmp_path, monkeypatch):
    _stage(tmp_path)

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(bundled, "sha256_file", unreadable)
    with pytest.raises(SlimetrailUnavailable, match="cannot read") as e:
        slimetrail.staged_binary(tmp_path, "Darwin", "arm64")
    assert type(e.value) is SlimetrailUnavailable


def _write_stub(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def test_resolve_binary_prefers_bundled_over_path(tmp_path):
    vendor = tmp_path / "_vendor"
    bundled_bin = _stage(vendor)
    path_dir = tmp_path / "bin"
    _write_stub(path_dir / "slimetrail", "#!/bin/sh\necho 'slimetrail 0.9.9'\n")

    choice = slimetrail.resolve_binary(
        vendor, env={"PATH": str(path_dir)}, system="Darwin", machine="arm64"
    )
    assert choice == slimetrail.BinaryChoice(bundled_bin.resolve(), "bundled")


def test_resolve_binary_falls_back_to_path_when_not_staged(tmp_path):
    path_dir = tmp_path / "bin"
    path_bin = _write_stub(path_dir / "slimetrail", "#!/bin/sh\necho 'slimetrail 0.4.0'\n")

    choice = slimetrail.resolve_binary(
        tmp_path / "_vendor", env={"PATH": str(path_dir)}, system="Darwin", machine="arm64"
    )
    assert choice == slimetrail.BinaryChoice(path_bin, "path")


def test_resolve_binary_ignores_relative_path_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_stub(tmp_path / "slimetrail", "#!/bin/sh\necho 'slimetrail 0.4.0'\n")

    with pytest.raises(SlimetrailNotStaged, match="none on PATH"):
        slimetrail.resolve_binary(
            tmp_path / "_vendor", env={"PATH": "."}, system="Darwin", machine="arm64"
        )


def test_resolve_binary_reports_when_neither_bundled_nor_path_exists(tmp_path):
    with pytest.raises(SlimetrailNotStaged, match="none on PATH"):
        slimetrail.resolve_binary(
            tmp_path / "_vendor", env={"PATH": ""}, system="Darwin", machine="arm64"
        )


def test_damaged_staged_binary_never_falls_back_to_good_path_copy(tmp_path):
    vendor = tmp_path / "_vendor"
    _stage(vendor, digest="0" * 64)
    path_dir = tmp_path / "bin"
    _write_stub(path_dir / "slimetrail", "#!/bin/sh\necho 'slimetrail 0.4.0'\n")

    with pytest.raises(SlimetrailUnavailable, match="checksum mismatch") as e:
        slimetrail.resolve_binary(
            vendor, env={"PATH": str(path_dir)}, system="Darwin", machine="arm64"
        )
    assert type(e.value) is SlimetrailUnavailable


def test_wrong_protocol_names_the_binary_path_and_both_versions(tmp_path):
    path_bin = _write_stub(
        tmp_path / "bin" / "slimetrail",
        '#!/bin/sh\necho \'{"version": 99, "incomplete": false, "diagnostics": [], "data": {"results": []}}\'\n',
    )
    with pytest.raises(
        SlimetrailError, match=rf"{path_bin}.*protocol 99, ringleader speaks protocol 1"
    ):
        slimetrail.search(SearchRequest("flaky", ("codex",)), binary=path_bin)


def test_search_and_index_use_the_same_resolved_binary_per_command(tmp_path, monkeypatch):
    from ringleader import contentsearch, registry
    from ringleader.commands import search as search_cmd

    first_dir = tmp_path / "bin1"
    second_dir = tmp_path / "bin2"
    marker = tmp_path / "called.txt"
    first_bin = _write_stub(
        first_dir / "slimetrail",
        f'#!/bin/sh\necho "$0:$1" >> {marker}\nif [ "$1" = "search" ]; then exit 0; fi\n',
    )
    _write_stub(
        second_dir / "slimetrail",
        f'#!/bin/sh\necho "$0:$1" >> {marker}\n',
    )
    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))
    monkeypatch.setenv("PATH", str(first_dir))
    monkeypatch.setattr(contentsearch, "available_agents", lambda: ["codex"])

    def timeout_after_first_resolve(request, *, binary=None):
        monkeypatch.setenv("PATH", f"{second_dir}{slimetrail.os.pathsep}{first_dir}")
        raise slimetrail.SlimetrailTimeout("slimetrail search timed out after 300s")

    monkeypatch.setattr(slimetrail, "search", timeout_after_first_resolve)
    reg_path = tmp_path / "registry.json"
    registry.save_registry(reg_path, {"version": 2, "threads": [], "archived": []})

    assert search_cmd.cmd_search(["flaky", "--content", "--registry", str(reg_path)]) == 2
    assert marker.read_text().splitlines() == [f"{first_bin}:index"]


def test_picker_transcript_search_resolves_the_binary_once_per_session(tmp_path, monkeypatch):
    from ringleader.picker import transcripts

    first_dir = tmp_path / "bin1"
    second_dir = tmp_path / "bin2"
    marker = tmp_path / "called.txt"
    first_bin = _write_stub(
        first_dir / "slimetrail",
        f'#!/bin/sh\necho "$0:$1" >> {marker}\n'
        'if [ "$1" = "search" ]; then echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"results":[]}}\'; fi\n',
    )
    _write_stub(
        second_dir / "slimetrail",
        f'#!/bin/sh\necho "$0:$1" >> {marker}\n',
    )
    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))
    monkeypatch.setenv("PATH", str(first_dir))

    seam = transcripts.default_transcript_search()
    seam.search(SearchRequest("flaky", ("codex",)), seam.new_runner())
    monkeypatch.setenv("PATH", f"{second_dir}{slimetrail.os.pathsep}{first_dir}")
    seam.start_index(("codex",), settle=2.0)

    assert marker.read_text().splitlines() == [f"{first_bin}:search", f"{first_bin}:index"]


def test_missing_or_broken_program_gives_plain_message_on_cli(tmp_path, monkeypatch, capsys):
    from ringleader import contentsearch, registry
    from ringleader.commands import search as search_cmd

    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(contentsearch, "available_agents", lambda: ["codex"])
    reg_path = tmp_path / "registry.json"
    registry.save_registry(reg_path, {"version": 2, "threads": [], "archived": []})

    assert search_cmd.cmd_search(["flaky", "--content", "--registry", str(reg_path)]) == 2
    err = capsys.readouterr().err
    assert "no slimetrail artifact staged" in err
    assert "none on PATH" in err
    assert "Traceback" not in err

    path_dir = tmp_path / "bin"
    _write_stub(path_dir / "slimetrail", "#!/bin/sh\necho 'not json' >&2\nexit 2\n")
    monkeypatch.setenv("PATH", str(path_dir))
    assert search_cmd.cmd_search(["flaky", "--content", "--registry", str(reg_path)]) == 2
    err2 = capsys.readouterr().err
    assert f"slimetrail search failed: not json ({path_dir / 'slimetrail'})" in err2
    assert "Traceback" not in err2


def test_non_utf8_bytes_from_stub_are_handled_without_traceback(tmp_path, monkeypatch, capsys):
    from ringleader import contentsearch, registry
    from ringleader.commands import search as search_cmd
    from ringleader.picker import transcripts

    path_dir = tmp_path / "bin"
    path_dir.mkdir(parents=True)
    stub = path_dir / "slimetrail"
    stub.write_bytes(b"#!/bin/sh\nprintf '\\377\\376\\n'\nprintf '\\377bad\\n' >&2\nexit 2\n")
    stub.chmod(0o755)
    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setattr(contentsearch, "available_agents", lambda: ["codex"])
    reg_path = tmp_path / "registry.json"
    registry.save_registry(reg_path, {"version": 2, "threads": [], "archived": []})

    assert search_cmd.cmd_search(["flaky", "--content", "--registry", str(reg_path)]) == 2
    err = capsys.readouterr().err
    assert "slimetrail search failed:" in err
    assert str(stub) in err
    assert "Traceback" not in err

    seam = transcripts.default_transcript_search()
    picker_result = transcripts.run(seam, SearchRequest("flaky", ("codex",)), seam.new_runner())
    assert isinstance(picker_result, str)
    assert "slimetrail search failed:" in picker_result
    assert str(stub) in picker_result

    rows = slimetrail.search_rows(
        tmp_path / "_vendor", index=tmp_path / "index", env={"PATH": str(path_dir)}
    )
    assert rows[0]["state"] == "error"
    assert str(stub) in rows[0]["detail"]


def test_valid_json_with_odd_byte_in_snippet_succeeds(tmp_path):
    path_dir = tmp_path / "bin"
    path_dir.mkdir(parents=True)
    stub = path_dir / "slimetrail"
    data_file = tmp_path / "payload.bin"
    payload = _envelope([_raw_hit(snippets=["SNIPPET_MARKER"])]).encode("utf-8")
    data_file.write_bytes(payload.replace(b"SNIPPET_MARKER", b"hi \xff there"))
    stub.write_text(f"#!/bin/sh\ncat {data_file}\n")
    stub.chmod(0o755)
    outcome = slimetrail.search(SearchRequest("flaky", ("codex",)), binary=stub)
    assert outcome.hits[0].snippets[0].text == "hi \ufffd there"


# --- doctor -------------------------------------------------------------------


def _rows(tmp_path, *, runner=None, index=None, env=None):
    return slimetrail.search_rows(
        tmp_path / "_vendor",
        runner or (lambda argv: RunResult(0, "slimetrail 0.3.1\n")),
        index=index or tmp_path / "index",
        system="Darwin",
        machine="arm64",
        env=env if env is not None else {"PATH": ""},
    )


def test_doctor_warns_when_no_binary_is_staged(tmp_path):
    [row] = _rows(tmp_path)
    assert (row["label"], row["state"]) == ("slimetrail", "warn")


def test_doctor_reports_a_staged_binary_failing_its_checksum_as_an_error(tmp_path):
    _stage(tmp_path / "_vendor", digest="0" * 64)
    [row] = _rows(tmp_path)
    assert row["state"] == "error"
    assert "checksum mismatch" in row["detail"]


def test_doctor_reports_the_version_and_an_index_not_built_yet(tmp_path):
    binary = _stage(tmp_path / "_vendor")
    rows = _rows(tmp_path)
    assert rows[0]["state"] == "ok"
    assert rows[0]["detail"] == f"0.3.1 at {binary.resolve()} (bundled)"
    assert rows[1]["label"] == "search index"
    assert "not built yet" in rows[1]["detail"]


def test_doctor_reports_path_copy_source_path_and_version(tmp_path):
    path_dir = tmp_path / "bin"
    path_bin = _write_stub(path_dir / "slimetrail", "#!/bin/sh\necho 'slimetrail 0.4.2'\n")
    rows = _rows(
        tmp_path,
        runner=lambda argv: RunResult(0, "slimetrail 0.4.2\n"),
        env={"PATH": str(path_dir)},
    )
    assert rows[0]["state"] == "ok"
    assert rows[0]["detail"] == f"0.4.2 at {path_bin} (PATH)"


def test_doctor_sizes_the_index_from_every_file_in_it(tmp_path):
    _stage(tmp_path / "_vendor")
    index = tmp_path / "index"
    (index / "staging").mkdir(parents=True)
    (index / "index-v6.sqlite3").write_bytes(b"x" * 1024)
    (index / "staging" / "part").write_bytes(b"x" * 1024)
    rows = _rows(tmp_path, index=index)
    assert rows[1]["detail"] == f"2.0KB at {index}"


def test_doctor_warns_about_an_index_it_cannot_stat(tmp_path, monkeypatch):
    _stage(tmp_path / "_vendor")
    index = tmp_path / "index"
    real_stat = slimetrail.os.stat

    def stat(path, *args, **kwargs):
        if str(path) == str(index):
            raise PermissionError(1, "Operation not permitted", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(slimetrail.os, "stat", stat)
    rows = _rows(tmp_path, index=index)
    assert (rows[1]["state"], rows[1]["detail"]) == ("warn", f"cannot read {index}")


def test_doctor_warns_about_an_index_it_cannot_list(tmp_path):
    _stage(tmp_path / "_vendor")
    index = tmp_path / "index"
    index.mkdir()
    index.chmod(0o000)
    try:
        rows = _rows(tmp_path, index=index)
    finally:
        index.chmod(0o700)
    assert (rows[1]["state"], rows[1]["detail"]) == ("warn", f"cannot read {index}")


def test_doctor_warns_about_an_index_path_that_is_not_a_directory(tmp_path):
    _stage(tmp_path / "_vendor")
    index = tmp_path / "index"
    index.write_text("")
    rows = _rows(tmp_path, index=index)
    assert (rows[1]["state"], rows[1]["detail"]) == ("warn", f"cannot read {index}")


def test_doctor_flags_a_binary_that_reports_no_version(tmp_path):
    _stage(tmp_path / "_vendor")
    rows = _rows(tmp_path, runner=lambda argv: RunResult(1, ""))
    assert rows[0]["state"] == "error"


def test_a_cwd_search_can_stay_in_that_directory():
    request = SearchRequest("q", ("codex",), within=slimetrail.Within("/w/api", "current"))
    argv = slimetrail.search_argv(Path(BINARY), request)
    assert argv[argv.index("--scope") + 1] == "current"


def _python(code):
    return [sys.executable, "-c", code]


def test_a_killable_runner_returns_what_the_command_wrote():
    result = slimetrail.KillableRunner(10)(
        _python("import sys; print('out'); print('err', file=sys.stderr); sys.exit(1)")
    )
    assert result == RunResult(1, "out\n", "err\n")


def test_killing_a_runner_ends_the_command_it_is_running_and_keeps_what_it_wrote(tmp_path):
    printed = tmp_path / "printed"
    code = (
        f"import pathlib, time; print('partial', flush=True); "
        f"pathlib.Path({str(printed)!r}).touch(); time.sleep(30)"
    )
    runner = slimetrail.KillableRunner(30)
    results = []
    worker = threading.Thread(target=lambda: results.append(runner(_python(code))))
    started = time.monotonic()
    worker.start()
    while not printed.exists() and time.monotonic() - started < 10:
        time.sleep(0.01)
    runner.kill()
    worker.join(10)
    assert results[0] == RunResult(-signal.SIGKILL, "partial\n", "")
    assert runner.killed
    assert time.monotonic() - started < 10


def test_a_runner_killed_before_it_starts_runs_nothing(tmp_path):
    runner = slimetrail.KillableRunner(30)
    runner.kill()
    assert runner([str(tmp_path / "no-such-binary")]) == RunResult(-signal.SIGKILL, "", "")


def test_a_killable_runner_that_runs_out_of_time_raises():
    with pytest.raises(subprocess.TimeoutExpired):
        slimetrail.KillableRunner(0.2)(_python("import time; time.sleep(30)"))


def test_after_a_timeout_the_index_build_is_started_and_announced():
    started = []
    note = slimetrail.after_timeout(
        slimetrail.SlimetrailTimeout("timed out after 300s"), ("codex",), started.append
    )
    assert started == [("codex",)]
    assert note.startswith("timed out after 300s; slimetrail is now updating its index")


def test_after_a_timeout_an_index_build_that_fails_is_reported():
    def broken(agents):
        raise SlimetrailUnavailable("slimetrail index exited with status 3")

    note = slimetrail.after_timeout(slimetrail.SlimetrailTimeout("timed out"), ("codex",), broken)
    assert note == "timed out; slimetrail index exited with status 3"
