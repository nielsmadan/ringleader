import hashlib
import json
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from ringleader import bundled, exclusions, paths, slimetrail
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


def test_a_search_answered_while_the_index_is_being_cleared_is_complete():
    stdout = _envelope([_raw_hit()], diagnostics=[_diag("index_clearing")])
    outcome = slimetrail.parse_search(RunResult(0, stdout), limit=50)
    assert (len(outcome.hits), outcome.incomplete, outcome.problems) == (1, False, ())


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


# --- exclusions ---------------------------------------------------------------


def test_every_argv_builder_places_exclude_file_consistently():
    list_path = Path("/state/slimetrail-exclusions.json")
    s_argv = slimetrail.search_argv(BINARY, SearchRequest("q", ("codex",)), exclude_file=list_path)
    i_argv = slimetrail.index_argv(BINARY, ("codex",), exclude_file=list_path)
    f_argv = slimetrail.forget_argv(BINARY, exclude_file=list_path)
    for argv in (s_argv, i_argv, f_argv):
        idx = argv.index("--exclude-file")
        assert argv[idx + 1] == str(list_path)
    assert s_argv[-2:] == ["--", "q"]
    assert f_argv == [BINARY, "forget", "--format", "json", "--exclude-file", str(list_path)]


@pytest.mark.parametrize(
    ("raw", "supported"),
    [
        ("0.5.0", True),
        ("0.5.1", True),
        ("0.10.0", True),
        ("1.0.0", True),
        ("0.5.1-rc.1", True),
        ("0.5.0-rc.1", False),
        ("0.4.9", False),
        ("0.4.0", False),
        ("0.3.1", False),
        ("not-a-version", False),
        (None, False),
    ],
)
def test_version_gate_requires_0_5_0_or_newer(raw, supported):
    assert slimetrail.supports_exclusions(raw) is supported


def _set_exclusions(tmp_path, *, sessions=(), paths_list=()):
    import cleanup_world as world

    parsed_sessions = [tuple(item.split(":", 1)) for item in sessions]
    return world.exclude(tmp_path, sessions=parsed_sessions, folders=paths_list)


def test_every_call_passes_private_state_exclude_file_when_list_is_active(tmp_path, monkeypatch):
    import stat

    from ringleader import paths as rl_paths
    from ringleader.picker import transcripts

    uid = "3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b11"
    listed_path = str(tmp_path / "projects" / "app" / f"{uid}.jsonl")
    _set_exclusions(tmp_path, sessions=["codex:abc-123"], paths_list=[listed_path])
    seen_log = tmp_path / "argv.log"
    stub = _write_stub(
        tmp_path / "bin" / "slimetrail",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "slimetrail 0.5.0"; exit 0; fi\n'
        f'printf "%s\\n" "$*" >> {seen_log}\n'
        'if [ "$1" = "search" ]; then echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"results":[]}}\'; exit 0; fi\n'
        'if [ "$1" = "forget" ]; then echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"removed":1,"indexes_removed":0,"unmatched":["codex:abc-123"],"unrecognized_files":[]}}\'; exit 0; fi\n'
        "exit 0\n",
    )
    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))
    monkeypatch.setenv("PATH", str(stub.parent))

    expected_file = rl_paths.slimetrail_exclusions_path()
    slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    slimetrail.start_index(("codex",), binary=stub, settle=1.0)
    outcome = slimetrail.forget(binary=stub)
    seam = transcripts.default_transcript_search()
    seam.search(SearchRequest("q", ("codex",)), seam.new_runner())
    seam.start_index(("codex",), settle=1.0)

    assert outcome == slimetrail.ForgetOutcome(removed=1, indexes_removed=0)
    assert expected_file.is_file()
    assert stat.S_IMODE(expected_file.stat().st_mode) == 0o600
    materialized = json.loads(expected_file.read_text(encoding="utf-8"))
    assert "codex:abc-123" in materialized["sessions"]
    assert f"claude:{uid}" in materialized["sessions"]
    assert listed_path in materialized["paths"]
    assert listed_path.removesuffix(".jsonl") in materialized["paths"]

    calls = seen_log.read_text(encoding="utf-8").splitlines()
    assert [line.split()[0] for line in calls] == ["search", "index", "forget", "search", "index"]
    for line in calls:
        assert f"--exclude-file {expected_file}" in line


def test_older_slimetrail_still_works_without_exclusions_but_is_refused_with_a_list(tmp_path):
    ran = tmp_path / "ran.log"
    stub = _write_stub(
        tmp_path / "bin" / "slimetrail",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "slimetrail 0.4.0"; exit 0; fi\n'
        f'echo "$1" >> {ran}\n'
        'echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"results":[]}}\'\n',
    )
    assert slimetrail.search(SearchRequest("q", ("codex",)), binary=stub).hits == ()
    assert ran.read_text().splitlines() == ["search"]
    ran.unlink()

    _set_exclusions(tmp_path, sessions=["codex:abc-123"])
    with pytest.raises(SlimetrailUnavailable, match=r"0\.5\.0"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    with pytest.raises(SlimetrailUnavailable, match=r"0\.5\.0"):
        slimetrail.start_index(("codex",), binary=stub)
    with pytest.raises(SlimetrailUnavailable, match=r"0\.5\.0"):
        slimetrail.forget(binary=stub)
    assert not ran.exists()

    # Unreadable version probe also fails closed
    broken_ver = _write_stub(tmp_path / "bin2" / "slimetrail", "#!/bin/sh\nexit 1\n")
    with pytest.raises(SlimetrailUnavailable, match="cannot verify slimetrail version"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=broken_ver)


def test_missing_or_unwritable_exclude_file_stops_everything_before_slimetrail_starts(
    tmp_path, monkeypatch
):
    from ringleader import exclusions

    ran = tmp_path / "ran.log"
    version_log = tmp_path / "version.log"
    stub = _write_stub(
        tmp_path / "bin" / "slimetrail",
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo "ver" >> {version_log}; echo "slimetrail 0.5.0"; exit 0; fi\n'
        f'echo "$1" >> {ran}\n',
    )
    # 1. Configured user list file is missing -> fails before even --version or search
    list_file = _set_exclusions(tmp_path, sessions=["codex:abc-123"])
    list_file.unlink()
    with pytest.raises(exclusions.ExclusionError):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    with pytest.raises(exclusions.ExclusionError):
        slimetrail.start_index(("codex",), binary=stub)
    with pytest.raises(exclusions.ExclusionError):
        slimetrail.forget(binary=stub)
    assert not version_log.exists()
    assert not ran.exists()

    # 2. Materialized state file cannot be written -> fails before search/index/forget
    _set_exclusions(tmp_path, sessions=["codex:abc-123"])
    monkeypatch.setattr(
        slimetrail.stateio,
        "atomic_write_text",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("read-only state dir")),
    )
    with pytest.raises(SlimetrailUnavailable, match="could not write slimetrail exclusion list"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    with pytest.raises(SlimetrailUnavailable, match="could not write slimetrail exclusion list"):
        slimetrail.start_index(("codex",), binary=stub)
    with pytest.raises(SlimetrailUnavailable, match="could not write slimetrail exclusion list"):
        slimetrail.forget(binary=stub)
    assert not ran.exists()

    # 3. Materialized file missing, non-regular, symlink, or wrong mode -> fails before search
    monkeypatch.setattr(slimetrail, "prepare_exclude_file", lambda _e, **_kw: tmp_path / "gone")
    with pytest.raises(SlimetrailUnavailable, match="missing"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    bad_dir = tmp_path / "not-a-file"
    bad_dir.mkdir()
    monkeypatch.setattr(slimetrail, "prepare_exclude_file", lambda _e, **_kw: bad_dir)
    with pytest.raises(SlimetrailUnavailable, match="not a regular file"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    world_file = tmp_path / "world-readable.json"
    world_file.write_text('{"version":1,"sessions":[],"paths":[]}', encoding="utf-8")
    world_file.chmod(0o644)
    monkeypatch.setattr(slimetrail, "prepare_exclude_file", lambda _e, **_kw: world_file)
    with pytest.raises(SlimetrailUnavailable, match="mode 0600"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    sym = tmp_path / "sym.json"
    sym.symlink_to(world_file)
    monkeypatch.setattr(slimetrail, "prepare_exclude_file", lambda _e, **_kw: sym)
    with pytest.raises(SlimetrailUnavailable, match="not a regular file"):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    assert not ran.exists()


def test_sessions_excluded_is_informational_and_never_leaks_entries(tmp_path):
    from ringleader import jsonout, searchview
    from ringleader.picker import transcripts

    secret_id = "secret-session-9999"
    secret_path = "/Users/private/secret-folder/transcript.jsonl"
    raw_msg = (
        "Sessions or files on the exclusion list were left out. "
        f"List entries that matched nothing: claude:{secret_id}, {secret_path}"
    )
    stdout = _envelope(
        [_raw_hit()],
        diagnostics=[_diag("sessions_excluded", message=raw_msg)],
        incomplete=False,
    )
    outcome = slimetrail.parse_search(RunResult(0, stdout), limit=50)
    assert outcome.incomplete is False
    assert outcome.problems == ()
    assert outcome.excluded is True
    assert outcome.diagnostics[0].message == "sessions on the exclusion list were left out"

    rendered = searchview.render_content_search(
        [], outcome, SearchRequest("q", ("codex",)), "2026-12-11T12:00:00+00:00"
    )
    assert "(sessions on the exclusion list were left out)" in rendered
    assert secret_id not in rendered
    assert secret_path not in rendered

    payload = json.dumps(jsonout.content_search_json([], outcome, "2026-12-11T12:00:00+00:00"))
    assert '"sessions_excluded"' in payload
    assert secret_id not in payload
    assert secret_path not in payload

    line = transcripts.summary(
        transcripts.Found(), outcome, "q", transcripts.KeyHints("names", "ctrl+a", ())
    )
    assert "excluded sessions left out" in line
    assert secret_id not in line
    assert secret_path not in line


def test_error_texts_and_diagnostics_redact_excluded_names_and_paths(tmp_path):
    from ringleader import exclusions

    secret_id = "deadbeef-1111-2222-3333-444455556666"
    secret_path = tmp_path / "secret-dir" / "session.jsonl"
    excluded = exclusions.Exclusions(
        sessions=(("codex", secret_id), ("claude-code", "t1")),
        paths=(secret_path.parent,),
    )
    fatal_stdout = json.dumps(
        {
            "version": 1,
            "incomplete": True,
            "diagnostics": [
                _diag(
                    "fatal",
                    message=f"I/O failure at {secret_path} for codex:{secret_id}: denied",
                )
            ],
            "data": None,
        }
    )
    with pytest.raises(SlimetrailError) as exc_info:
        slimetrail.parse_search(RunResult(2, fatal_stdout), limit=50, excluded=excluded)
    assert (
        str(exc_info.value)
        == "slimetrail search failed: I/O failure at <excluded> for <excluded>: denied"
    )

    stderr_only = RunResult(2, "", f"fatal: session codex:{secret_id} at {secret_path} failed\n")
    with pytest.raises(SlimetrailError) as exc_info2:
        slimetrail.parse_search(stderr_only, limit=50, excluded=excluded)
    assert (
        str(exc_info2.value)
        == "slimetrail search failed: fatal: session <excluded> at <excluded> failed"
    )

    diag_stdout = _envelope(
        [],
        diagnostics=[_diag("source_unavailable", "codex", f"unreadable {secret_path}")],
        incomplete=True,
    )
    outcome = slimetrail.parse_search(RunResult(1, diag_stdout), limit=50, excluded=excluded)
    assert outcome.problems[0].message == "unreadable <excluded>"

    # Real slimetrail prefixed "invalid argument: invalid exclude file ..." is replaced cleanly
    for raw_err in (
        'invalid argument: invalid exclude file /state/list.json: invalid session: "codex:abc"',
        "fatal: invalid argument: invalid exclude file /state/list.json: bad JSON",
    ):
        with pytest.raises(SlimetrailError) as exc_inv:
            slimetrail.parse_search(RunResult(2, "", raw_err + "\n"), limit=50, excluded=excluded)
        assert (
            str(exc_inv.value)
            == "slimetrail search failed: slimetrail rejected the exclusion list file"
        )

    # Direct Exclusions.redact checks: spaces under excluded dir, NFD/NFC, short IDs, aliases, backref-safe
    cafe_dir = tmp_path / "caf\u00e9-dir"
    ex_extra = exclusions.Exclusions(
        sessions=(("claude-code", "t1"),),
        paths=(cafe_dir,),
    )
    assert ex_extra.redact(f"err at {tmp_path}/cafe\u0301-dir/My Project/a.jsonl: denied") == (
        "err at <excluded>: denied"
    )
    assert ex_extra.redact("claude:t1 and claude-code:t1 and rollout-t1.jsonl keep status") == (
        "<excluded> and <excluded> and rollout-<excluded>.jsonl keep status"
    )
    assert ex_extra.redact("claude:t1", replacement=r"\1-safe") == r"\1-safe"


def test_expand_for_tool_and_moved_handle_edge_cases():
    from ringleader import exclusions

    uid_upper = "3F2A7C1E-5B7D-4E55-9D0A-6F1F0F6F2B11"
    payload = {
        "version": 1,
        "sessions": [],
        "paths": [
            f"/work/proj/{uid_upper}.JSONL",
            "/work/proj/rollout-3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b12.jsonl.zst",
            "/work/proj/.jsonl",
            "/work/proj.jsonl.bak/file.txt",
            "/work/proj/plain-name.jsonl",
            "/work/proj/straße.jsonl",
        ],
    }
    widened = exclusions.expand_for_tool(payload)
    assert f"/work/proj/{uid_upper}" in widened["paths"]
    assert "/work/proj/rollout-3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b12" in widened["paths"]
    assert "/work/proj/plain-name" in widened["paths"]
    assert "/work/proj/straße" in widened["paths"]
    # Basename-only: must NOT widen /.jsonl to parent dir or ancestor .jsonl.bak dir
    assert "/work/proj" not in widened["paths"]
    assert "/work/proj/" not in widened["paths"]
    assert "/work/proj.jsonl.bak" not in widened["paths"]
    assert f"claude:{uid_upper}" in widened["sessions"]
    assert f"claude:{uid_upper.lower()}" in widened["sessions"]
    assert "droid:3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b12" in widened["sessions"]

    with pytest.raises(TypeError):
        exclusions.expand_for_tool({"version": 1, "sessions": "not-a-list", "paths": []})

    # _moved preserves original case in archived companion paths
    moved = exclusions._moved(
        Path("/Users/Alice/Projects/MyApp/sess-1/subagents/agent-1.jsonl"),
        {
            "originalPath": "/Users/Alice/Projects/MyApp/sess-1.jsonl",
            "archivePath": "/Users/Alice/Archive/MyApp/sess-1.jsonl",
        },
    )
    assert moved == Path("/Users/Alice/Archive/MyApp/sess-1/subagents/agent-1.jsonl")


def test_exclusions_busy_exit_2_becomes_try_again_message():
    busy = (
        "excluded sessions could not be removed from the index because another slimetrail "
        "process is using it"
    )
    fatal_stdout = json.dumps(
        {
            "version": 1,
            "incomplete": True,
            "diagnostics": [_diag("fatal", message=busy)],
            "data": None,
        }
    )
    for fn in (
        lambda r: slimetrail.parse_search(r, limit=50),
        slimetrail.parse_forget,
    ):
        with pytest.raises(SlimetrailError, match="try again"):
            fn(RunResult(2, fatal_stdout))
        with pytest.raises(SlimetrailError, match="try again"):
            fn(RunResult(2, "", f"fatal: {busy}\n"))


def test_second_line_of_defence_drops_excluded_hits_multihop_and_registry_blocked(tmp_path):
    from ringleader import contentsearch, exclusions

    _set_exclusions(tmp_path, sessions=["codex:secret-1"])
    stdout = _envelope(
        [
            _raw_hit(id="open-1", ref="codex:open-1"),
            _raw_hit(id="secret-1", ref="codex:secret-1"),
            _raw_hit(id="child-1", ref="codex:child-1", parent_ref="codex:secret-1"),
            _raw_hit(id="grand-1", ref="codex:grand-1", parent_ref="codex:child-1"),
        ],
        diagnostics=[_diag("sessions_excluded", message="left out codex:secret-1")],
    )

    def runner(argv):
        if argv[1] == "--version":
            return RunResult(0, "slimetrail 0.5.0\n")
        return RunResult(0, stdout)

    outcome = slimetrail.search(SearchRequest("q", ("codex",)), binary=Path(BINARY), runner=runner)
    assert [h.id for h in outcome.hits] == ["open-1"]
    assert outcome.excluded is True
    # Does not duplicate an already-present sessions_excluded diagnostic
    assert [d.code for d in outcome.diagnostics].count("sessions_excluded") == 1

    # contentsearch.join drops multi-hop subagents AND hits blocked via registry record paths/buckets
    path_only = exclusions.Exclusions(paths=(Path("/secret/custom-dir"),))
    raw_hits = slimetrail.parse_search(
        RunResult(
            0,
            _envelope(
                [
                    _raw_hit(id="open-1", ref="codex:open-1"),
                    _raw_hit(id="PATH-BLOCKED", ref="codex:PATH-BLOCKED"),
                    _raw_hit(id="sub-a", ref="codex:sub-a", parent_ref="codex:path-blocked"),
                    _raw_hit(id="sub-b", ref="codex:sub-b", parent_ref="codex:sub-a"),
                    _raw_hit(id="del-blocked", ref="codex:del-blocked"),
                ]
            ),
        ),
        limit=50,
    ).hits
    reg = {
        "threads": [
            {"sessionId": "path-blocked", "source": "codex", "file": "/secret/custom-dir/x.jsonl"},
        ],
        "archived": [
            {"sessionId": "path-blocked", "source": "codex", "archivePath": "/other/x.jsonl"},
        ],
        "deleted": [
            {"sessionId": "del-blocked", "source": "codex", "file": "/secret/custom-dir/d.jsonl"},
        ],
    }
    joined = contentsearch.join(reg, raw_hits, max_snippets=3, excluded=path_only)
    assert [m.hit.id for m in joined] == ["open-1"]


def test_prepare_exclude_file_serializes_passed_snapshot_and_consulted_registry_uses_ephemeral(
    tmp_path,
):
    from ringleader import exclusions
    from ringleader import paths as rl_paths

    _set_exclusions(tmp_path, sessions=["codex:ambient-1"])
    snap = exclusions.Exclusions(sessions=(("codex", "snapshot-only-99"),))
    out_path = slimetrail.prepare_exclude_file(snap)
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["sessions"] == ["codex:snapshot-only-99"]

    # Consulted custom registry uses an ephemeral 0600 file and cleans it up after search
    custom_reg = tmp_path / "custom-reg.json"
    custom_reg.write_text('{"version": 2, "threads": [], "archived": [], "deleted": []}')
    seen_files: list[Path] = []

    def runner(argv):
        if argv[1] == "--version":
            return RunResult(0, "slimetrail 0.5.0\n")
        seen_files.append(Path(argv[argv.index("--exclude-file") + 1]))
        assert seen_files[-1].is_file()
        return RunResult(0, _envelope([]))

    with exclusions.consulting(custom_reg):
        slimetrail.search(SearchRequest("q", ("codex",)), binary=Path(BINARY), runner=runner)
    assert len(seen_files) == 1
    assert seen_files[0] != rl_paths.slimetrail_exclusions_path()
    assert not seen_files[0].exists()


def test_stale_exclude_file_cleanup_with_pending_start_index_and_dead_pid(tmp_path):
    from ringleader import paths as rl_paths

    import cleanup_world as world

    _set_exclusions(tmp_path, sessions=["codex:abc-123"])
    stub = _write_stub(
        tmp_path / "bin" / "slimetrail",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "slimetrail 0.5.0"; exit 0; fi\n'
        'echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"results":[]}}\'\n',
    )
    slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    state_file = rl_paths.slimetrail_exclusions_path()
    assert state_file.is_file()

    # Refuses to remove while exclusion list is still active
    assert slimetrail.cleanup_exclude_file() is False
    assert state_file.is_file()

    # Clear list -> next search removes stale slimetrail-exclusions.json immediately
    world.set_config(exclude_file=None)
    slimetrail.search(SearchRequest("q", ("codex",)), binary=stub)
    assert not state_file.exists()

    # Drive real pending-marker creation through start_index(..., settle=0) with live PID
    _set_exclusions(tmp_path, sessions=["codex:abc-123"])

    class _FakeProc:
        def __init__(self, pid: int, rc: int | None = None):
            self.pid = pid
            self._rc = rc

        def poll(self) -> int | None:
            return self._rc

    slimetrail.start_index(
        ("codex",),
        binary=stub,
        spawn=lambda _argv: _FakeProc(slimetrail.os.getpid()),
        settle=0.0,
    )
    assert state_file.is_file()
    world.set_config(exclude_file=None)
    assert slimetrail.cleanup_exclude_file() is False
    assert state_file.is_file()
    assert slimetrail.cleanup_exclude_file(now=time.time() + 60.0) is True
    assert not state_file.exists()

    # Dead PID within grace window is cleaned up immediately
    _set_exclusions(tmp_path, sessions=["codex:abc-123"])
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)
    slimetrail.start_index(
        ("codex",),
        binary=stub,
        spawn=lambda _argv: _FakeProc(dead.pid),
        settle=0.0,
    )
    world.set_config(exclude_file=None)
    assert slimetrail.cleanup_exclude_file() is True
    assert not state_file.exists()


def test_forget_fails_while_the_index_is_still_being_cleared():
    payload = {
        "version": 1,
        "incomplete": False,
        "diagnostics": [_diag("index_clearing", message="still clearing")],
        "data": {"removed": 1, "indexes_removed": 0, "unrecognized_files": []},
    }
    with pytest.raises(SlimetrailError, match="still clearing"):
        slimetrail.parse_forget(RunResult(0, json.dumps(payload)))


def test_forget_and_cli_exclusions_forget_cover_success_failure_and_unrecognized_files(
    tmp_path, monkeypatch, capsys
):
    import cleanup_world as world
    from cleanup_world import rl, rl_json

    # forget() returns None without needing a binary when no list is active
    assert slimetrail.forget() is None

    # parse_forget rejects incomplete, problem diagnostics, bool counts, non-list unrecognized_files
    for bad in (
        json.dumps(
            {
                "version": 1,
                "incomplete": True,
                "diagnostics": [],
                "data": {"removed": 0, "indexes_removed": 0, "unrecognized_files": []},
            }
        ),
        json.dumps(
            {
                "version": 1,
                "incomplete": False,
                "diagnostics": [_diag("source_unavailable", "codex", "bad")],
                "data": {"removed": 0, "indexes_removed": 0, "unrecognized_files": []},
            }
        ),
        json.dumps(
            {
                "version": 1,
                "incomplete": False,
                "diagnostics": [],
                "data": {"removed": True, "indexes_removed": 0, "unrecognized_files": []},
            }
        ),
        json.dumps(
            {
                "version": 1,
                "incomplete": False,
                "diagnostics": [],
                "data": {"removed": 0, "indexes_removed": 0, "unrecognized_files": "oops"},
            }
        ),
    ):
        with pytest.raises(SlimetrailError):
            slimetrail.parse_forget(RunResult(0, bad))

    # Timeout and OSError in forget()
    _set_exclusions(tmp_path, sessions=["codex:secret-1"])

    def timeout_runner(argv):
        if argv[1] == "--version":
            return RunResult(0, "slimetrail 0.5.0\n")
        raise subprocess.TimeoutExpired(argv, 120)

    with pytest.raises(slimetrail.SlimetrailTimeout, match="timed out") as timed_out:
        slimetrail.forget(binary=Path(BINARY), runner=timeout_runner)
    direct = slimetrail.forget_argv(BINARY, exclude_file=paths.slimetrail_exclusions_path())
    assert str(timed_out.value).endswith(shlex.join(direct))
    assert paths.slimetrail_exclusions_path().is_file()

    with (
        exclusions.consulting(tmp_path / "other-registry.json"),
        pytest.raises(slimetrail.SlimetrailTimeout, match=r"timed out after \d+s$"),
    ):
        slimetrail.forget(binary=Path(BINARY), runner=timeout_runner)

    def oserr_runner(argv):
        if argv[1] == "--version":
            return RunResult(0, "slimetrail 0.5.0\n")
        raise OSError("boom")

    with pytest.raises(SlimetrailUnavailable, match="could not run"):
        slimetrail.forget(binary=Path(BINARY), runner=oserr_runner)

    # Stub-based `rl data exclusions --forget` when search index dir exists:
    idx_dir = slimetrail.index_dir()
    idx_dir.mkdir(parents=True)
    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))

    # 1. Success (singular & plural)
    ok_stub = _write_stub(
        tmp_path / "bin-ok" / "slimetrail",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "slimetrail 0.5.0"; exit 0; fi\n'
        'echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"removed":1,"indexes_removed":0,"unmatched":["codex:secret-1"],"unrecognized_files":[]}}\'\n',
    )
    monkeypatch.setenv("PATH", str(ok_stub.parent))
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)
    code, out, err = rl(capsys, "data", "exclusions", "--forget")
    assert code == 0
    assert "on a large search index this can take several minutes" in err
    assert f"scrubbed search index: {idx_dir} (1 session removed)" in out
    assert "no analysis index to scrub" not in out
    assert "secret-1" not in out and "secret-1" not in err

    # 2. Unrecognized files -> redacted, NOT reported as scrubbed, exits 1
    unrec_stub = _write_stub(
        tmp_path / "bin-unrec" / "slimetrail",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "slimetrail 0.5.0"; exit 0; fi\n'
        'echo \'{"version":1,"incomplete":false,"diagnostics":[],"data":{"removed":0,"indexes_removed":0,"unmatched":[],"unrecognized_files":["backup-secret-1.db"]}}\'\n',
    )
    monkeypatch.setenv("PATH", str(unrec_stub.parent))
    code_u, doc_u = rl_json(capsys, "data", "exclusions", "--forget")
    assert code_u == 1
    assert doc_u["scrubbedSearchIndex"] is None
    assert doc_u["removedSearchSessions"] == 0
    assert len(doc_u["failedIndexes"]) == 1
    assert "secret-1" not in json.dumps(doc_u)
    assert "<excluded>" in doc_u["failedIndexes"][0]["error"]

    # 3. Binary unavailable/old -> exits 1 with failedIndexes
    old_stub = _write_stub(
        tmp_path / "bin-old" / "slimetrail",
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "slimetrail 0.4.0"; exit 0; fi\n',
    )
    monkeypatch.setenv("PATH", str(old_stub.parent))
    code_f, doc_f = rl_json(capsys, "data", "exclusions", "--forget")
    assert code_f == 1
    assert doc_f["scrubbedSearchIndex"] is None
    assert "0.5.0" in doc_f["failedIndexes"][0]["error"]
    world.set_config(exclude_file=None)


def test_exclusion_error_handled_in_after_timeout_and_picker_transcripts(tmp_path):
    from ringleader import exclusions
    from ringleader.picker import transcripts

    def broken(_agents):
        raise exclusions.ExclusionError("exclusion list missing")

    note = slimetrail.after_timeout(slimetrail.SlimetrailTimeout("timed out"), ("codex",), broken)
    assert note == "timed out; exclusion list missing"

    seam = transcripts.TranscriptSearch(
        search=lambda _req, _r: (_ for _ in ()).throw(exclusions.ExclusionError("bad list")),
        start_index=lambda _agents, *, settle=0.5: (_ for _ in ()).throw(
            exclusions.ExclusionError("bad list")
        ),
    )
    assert transcripts.run(seam, SearchRequest("q", ("codex",)), slimetrail.KillableRunner(5)) == (
        "bad list"
    )
    transcripts.build_index(seam, ("codex",))


def test_doctor_works_with_0_5_0_and_warns_on_older_binary_with_exclusions(tmp_path):
    _stage(tmp_path / "_vendor")
    list_file = _set_exclusions(tmp_path, sessions=["codex:abc-123"])
    ok_rows = _rows(tmp_path, runner=lambda argv: RunResult(0, "slimetrail 0.5.0\n"))
    assert ok_rows[0]["state"] == "ok"
    assert "0.5.0" in ok_rows[0]["detail"]

    warn_rows = _rows(tmp_path, runner=lambda argv: RunResult(0, "slimetrail 0.4.0\n"))
    assert warn_rows[0]["state"] == "warn"
    assert "0.5.0" in warn_rows[0]["detail"]

    # Broken exclusion file must not break rl doctor, and still warns for < 0.5.0
    list_file.unlink()
    still_ok = _rows(tmp_path, runner=lambda argv: RunResult(0, "slimetrail 0.5.0\n"))
    assert still_ok[0]["state"] == "ok"
    still_warn = _rows(tmp_path, runner=lambda argv: RunResult(0, "slimetrail 0.4.0\n"))
    assert still_warn[0]["state"] == "warn"


def test_forget_limit_grows_with_the_index(tmp_path, monkeypatch):
    _set_exclusions(tmp_path, sessions=["codex:secret-1"])
    limits: list[float] = []

    def runner_for(timeout):
        def run(argv):
            if argv[1] == "--version":
                return RunResult(0, "slimetrail 0.5.0\n")
            limits.append(timeout)
            raise subprocess.TimeoutExpired(argv, timeout)

        return run

    monkeypatch.setattr(slimetrail.presence, "subprocess_runner", runner_for)
    for size in (0, 4_400_000_000, 40_000_000_000, None):
        sizes = {slimetrail.index_dir(): size}
        monkeypatch.setattr(slimetrail, "index_bytes", sizes.__getitem__)
        with pytest.raises(slimetrail.SlimetrailTimeout):
            slimetrail.forget(binary=Path(BINARY))
    small, observed, large, unsized = limits
    assert small < observed < large
    # 4.4 GB took 134 s with the rows already deleted
    assert min(observed, unsized) > 5 * 134
