import json
from pathlib import Path

import pytest
from ringleader import exclusions
from ringleader.usage.claude import ClaudeUsageReader, is_copied_row, session_of


def _write(dir_, project, session, records):
    d = dir_ / project
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{session}.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def _assistant(  # noqa: PLR0913 -- test data-builder helper, one arg per fixture field
    msg_id, req_id, *, inp=100, out=20, cr=500, cw=50, model="claude-opus-5"
):
    return {
        "type": "assistant",
        "requestId": req_id,
        "timestamp": "2026-08-17T10:00:00.000Z",
        "cwd": "/Users/x/wrksp/foo",
        "message": {
            "id": msg_id,
            "model": model,
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": cw,
            },
        },
    }


def test_maps_claude_buckets_as_disjoint(tmp_path):
    _write(tmp_path, "-Users-x-wrksp-foo", "sess1", [_assistant("m1", "r1")])

    recs = list(ClaudeUsageReader(projects_dir=tmp_path).records())

    assert len(recs) == 1
    r = recs[0]
    assert (r.input, r.output, r.cache_read, r.cache_write) == (100, 20, 500, 50)
    assert r.reasoning == 0  # Claude folds thinking into output
    assert r.total == 670  # all four buckets are disjoint
    assert r.source == "claude"
    assert r.session_id == "sess1"
    assert r.model == "claude-opus-5"


def test_dedupes_repeated_message_id_and_request_id(tmp_path):
    dup = _assistant("m1", "r1")
    _write(tmp_path, "-Users-x-wrksp-foo", "sess1", [dup, dup, _assistant("m2", "r2")])

    recs = list(ClaudeUsageReader(projects_dir=tmp_path).records())

    assert len(recs) == 2


def test_last_usable_row_wins_in_file_order(tmp_path):
    first = _assistant("m", "r", out=2)
    final = _assistant("m", "r", inp=110, out=37)
    final["timestamp"] = "2026-08-16T23:59:59Z"
    empty = _assistant("m", "r")
    empty["message"]["usage"] = {}
    invalid = _assistant("m", "r")
    invalid["message"]["usage"] = {"output_tokens": "unknown"}
    _write(tmp_path, "project", "a", [first, _assistant("m", "r", out=10), final, empty, invalid])
    _write(tmp_path, "project", "b", [first, final])

    (record,) = ClaudeUsageReader(projects_dir=tmp_path).records()
    assert (record.session_id, record.input, record.output) == ("a", 110, 37)
    assert record.timestamp == final["timestamp"]


def test_last_row_keeps_valid_counts_and_zeros_invalid_counts(tmp_path):
    final = _assistant("m", "r", inp=110, out=-1)
    _write(tmp_path, "project", "a", [_assistant("m", "r", out=37), final])

    (record,) = ClaudeUsageReader(projects_dir=tmp_path).records()
    assert (record.input, record.output, record.total) == (110, 0, 660)


def test_skips_non_claude_and_usageless_records(tmp_path):
    _write(
        tmp_path,
        "-Users-x-wrksp-foo",
        "sess1",
        [
            _assistant("m1", "r1", model="<synthetic>"),
            {"type": "user", "message": {"content": "hi"}},
            {"type": "assistant", "message": {"id": "m9", "model": "claude-opus-5"}},
        ],
    )

    assert list(ClaudeUsageReader(projects_dir=tmp_path).records()) == []


def test_decodes_project_label(tmp_path):
    _write(tmp_path, "-Users-x-wrksp-foo", "sess1", [_assistant("m1", "r1")])

    r = next(iter(ClaudeUsageReader(projects_dir=tmp_path).records()))

    assert r.project == "/Users/x/wrksp/foo"  # taken from the record's cwd


def test_available_is_false_without_the_directory(tmp_path):
    assert ClaudeUsageReader(projects_dir=tmp_path / "nope").available() is False


def test_malformed_line_is_skipped(tmp_path):
    d = tmp_path / "-Users-x-wrksp-foo"
    d.mkdir(parents=True)
    (d / "sess1.jsonl").write_text(
        "{not json\n" + json.dumps(_assistant("m1", "r1")) + "\n", encoding="utf-8"
    )

    assert len(list(ClaudeUsageReader(projects_dir=tmp_path).records())) == 1


def test_project_fallback_is_an_absolute_path(tmp_path):
    rec = _assistant("m1", "r1")
    del rec["cwd"]
    _write(tmp_path, "-Users-x-wrksp-foo", "sess1", [rec])

    r = next(iter(ClaudeUsageReader(projects_dir=tmp_path).records()))

    assert r.project == "/Users/x/wrksp/foo"  # matches what the cwd branch yields


def test_record_id_pairs_message_id_with_request_id(tmp_path):
    _write(tmp_path, "-Users-x-wrksp-foo", "sess1", [_assistant("m1", "r1")])

    r = next(iter(ClaudeUsageReader(projects_dir=tmp_path).records()))

    assert r.record_id == "m1|r1"


def _write_at(dir_, relpath, records):
    p = dir_ / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def test_session_of_names_the_parent_of_the_nearest_subagents_dir(tmp_path):
    root = tmp_path / "-p"
    assert session_of(root / "sid.jsonl", root) == "sid"
    assert session_of(root / "sid" / "subagents" / "agent-a1.jsonl", root) == "sid"
    assert (
        session_of(root / "sid" / "subagents" / "workflows" / "wf_1" / "agent-b.jsonl", root)
        == "sid"
    )


def test_session_of_ignores_a_subagents_dir_above_the_projects_root(tmp_path):
    root = tmp_path / "subagents" / "x" / "projects"
    assert session_of(root / "-p" / "sid.jsonl", root) == "sid"


def test_subagent_and_workflow_subagent_records_are_credited_to_the_parent(tmp_path):
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", [_assistant("m1", "r1")])
    _write_at(tmp_path, "-Users-x-wrksp-foo/sid/subagents/agent-a1.jsonl", [_assistant("m2", "r2")])
    _write_at(
        tmp_path,
        "-Users-x-wrksp-foo/sid/subagents/workflows/wf_1/agent-b2.jsonl",
        [_assistant("m3", "r3", inp=7)],
    )

    recs = list(ClaudeUsageReader(projects_dir=tmp_path).records())

    assert sorted((r.session_id, r.record_id) for r in recs) == [
        ("sid", "m1|r1"),
        ("sid", "m2|r2"),
        ("sid", "m3|r3"),
    ]


def test_subagent_project_falls_back_to_the_project_dir_name(tmp_path):
    rec = _assistant("m2", "r2")
    del rec["cwd"]
    _write_at(tmp_path, "-Users-x-wrksp-foo/sid/subagents/agent-a1.jsonl", [rec])

    r = next(iter(ClaudeUsageReader(projects_dir=tmp_path).records()))

    assert r.project == "/Users/x/wrksp/foo"


def test_request_duplicated_across_main_and_fork_counts_once_in_str_order(tmp_path):
    dup = _assistant("m1", "r1")
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", [dup])
    _write_at(tmp_path, "-Users-x-wrksp-foo/sid/subagents/agent-a1.jsonl", [dup])
    _write(tmp_path, "-Users-x-wrksp-foo", "aaa-fork", [dup])

    recs = list(ClaudeUsageReader(projects_dir=tmp_path).records())

    assert [r.session_id for r in recs] == ["aaa-fork"]


def test_session_prefix_includes_the_sessions_subagent_records(tmp_path):
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", [_assistant("m1", "r1")])
    _write_at(tmp_path, "-Users-x-wrksp-foo/sid/subagents/agent-a1.jsonl", [_assistant("m2", "r2")])
    _write(tmp_path, "-Users-x-wrksp-foo", "other", [_assistant("m3", "r3")])

    recs = list(ClaudeUsageReader(projects_dir=tmp_path).records(session_prefix="sid"))

    assert sorted(r.record_id for r in recs) == ["m1|r1", "m2|r2"]


def test_latest_day_sees_a_subagent_only_newest_day(tmp_path):
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", [_assistant("m1", "r1")])
    late = _assistant("m2", "r2")
    late["timestamp"] = "2026-08-19T10:00:00.000Z"
    _write_at(tmp_path, "-Users-x-wrksp-foo/sid/subagents/agent-a1.jsonl", [late])

    assert ClaudeUsageReader(projects_dir=tmp_path).latest_day() == "2026-08-19"


def test_one_hour_cache_writes_are_a_subset_of_cache_write(tmp_path):
    rec = _assistant("m1", "r1", cw=50)
    rec["message"]["usage"]["cache_creation"] = {
        "ephemeral_5m_input_tokens": 20,
        "ephemeral_1h_input_tokens": 30,
    }
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", [rec])

    r = next(iter(ClaudeUsageReader(projects_dir=tmp_path).records()))

    assert (r.cache_write, r.cache_write_1h) == (50, 30)


def test_a_one_hour_write_above_the_total_is_clamped_to_the_total(tmp_path):
    rec = _assistant("m1", "r1", cw=50)
    rec["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 80}
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", [rec])

    r = next(iter(ClaudeUsageReader(projects_dir=tmp_path).records()))

    assert (r.cache_write, r.cache_write_1h) == (50, 50)


def test_session_report_grows_over_the_parent_turns_and_totals_include_the_subagent(tmp_path):
    from ringleader.usage.session import analyze

    parent = [
        {**_assistant("m1", "r1", inp=1000, cr=0), "timestamp": "2026-08-17T10:00:00Z"},
        {**_assistant("m2", "r2", inp=2000, cr=0), "timestamp": "2026-08-17T10:02:00Z"},
    ]
    child = [{**_assistant("m3", "r3", inp=10, cr=0), "timestamp": "2026-08-17T10:01:00Z"}]
    _write(tmp_path, "-Users-x-wrksp-foo", "sid", parent)
    _write_at(tmp_path, "-Users-x-wrksp-foo/sid/subagents/agent-a1.jsonl", child)

    recs = list(ClaudeUsageReader(projects_dir=tmp_path).records())
    rep = analyze(recs)

    assert [r.nested for r in sorted(recs, key=lambda r: r.timestamp)] == [False, True, False]
    assert rep.context_growth == [1000, 2000]
    assert [t for _, t in rep.top_turns] == [2070, 1070]
    assert rep.turns == 3
    assert rep.totals.input == 3010


@pytest.mark.parametrize(
    "marker",
    [
        lambda orig_id: {"requestSessionId": orig_id},
        lambda orig_id: {"requestSessionId": orig_id.upper()},
        lambda orig_id: {"forkedFrom": {"sessionId": orig_id}},
        lambda orig_id: {"forkedFrom": {"sessionId": orig_id.upper(), "messageUuid": "u1"}},
    ],
    ids=[
        "requestSessionId",
        "requestSessionId-case",
        "forkedFrom",
        "forkedFrom-case",
    ],
)
def test_copied_claude_messages_credit_original_across_before_and_after_forks(tmp_path, marker):
    orig_id = "mmm-orig"
    before_id = "aaa-fork"
    after_id = "zzz-fork"
    orig_msg = {**_assistant("m-orig", "r-orig", inp=100, out=20), "sessionId": orig_id}
    before_copy = {**orig_msg, "sessionId": before_id, **marker(orig_id)}
    before_own = {**_assistant("m-before", "r-before", inp=30, out=5), "sessionId": before_id}
    after_copy = {**orig_msg, "sessionId": after_id, **marker(orig_id)}
    after_own = {**_assistant("m-after", "r-after", inp=40, out=6), "sessionId": after_id}

    _write(tmp_path, "-Users-x-wrksp-a", before_id, [before_copy, before_own])
    _write(tmp_path, "-Users-x-wrksp-b", orig_id, [orig_msg])
    _write(tmp_path, "-Users-x-wrksp-c", after_id, [after_copy, after_own])

    reader = ClaudeUsageReader(projects_dir=tmp_path)
    all_recs = list(reader.records())
    by_session = {
        sid: [r.record_id for r in all_recs if r.session_id == sid]
        for sid in (before_id, orig_id, after_id)
    }

    assert by_session == {
        before_id: ["m-before|r-before"],
        orig_id: ["m-orig|r-orig"],
        after_id: ["m-after|r-after"],
    }
    assert sum(r.total for r in all_recs) == (100 + 20 + 550) + (30 + 5 + 550) + (40 + 6 + 550)
    assert [r.record_id for r in reader.records(session_prefix=orig_id)] == ["m-orig|r-orig"]
    assert [r.record_id for r in reader.records(session_prefix=before_id)] == ["m-before|r-before"]
    assert [r.record_id for r in reader.records(session_prefix=after_id)] == ["m-after|r-after"]


def test_copied_claude_messages_fall_back_to_earliest_fork_when_original_gone(tmp_path):
    orig_id = "mmm-orig"
    before_id = "aaa-fork"
    after_id = "zzz-fork"
    shared = _assistant("m-orig", "r-orig", inp=100, out=20)
    _write(
        tmp_path,
        "-Users-x-wrksp-foo",
        before_id,
        [
            {**shared, "sessionId": before_id, "requestSessionId": orig_id},
            {**_assistant("m-before", "r-before", inp=30, out=5), "sessionId": before_id},
        ],
    )
    _write(
        tmp_path,
        "-Users-x-wrksp-foo",
        after_id,
        [
            {**shared, "sessionId": after_id, "forkedFrom": {"sessionId": orig_id}},
            {**_assistant("m-after", "r-after", inp=40, out=6), "sessionId": after_id},
        ],
    )

    reader = ClaudeUsageReader(projects_dir=tmp_path)
    all_recs = list(reader.records())
    assert sorted((r.session_id, r.record_id) for r in all_recs) == [
        (before_id, "m-before|r-before"),
        (before_id, "m-orig|r-orig"),
        (after_id, "m-after|r-after"),
    ]
    assert sorted(r.record_id for r in reader.records(session_prefix=before_id)) == [
        "m-before|r-before",
        "m-orig|r-orig",
    ]
    assert [r.record_id for r in reader.records(session_prefix=after_id)] == ["m-after|r-after"]


def test_copied_claude_messages_excluded_session_is_not_opened_or_named(tmp_path, monkeypatch):
    orig_id = "mmm-orig"
    before_id = "aaa-fork"
    after_id = "zzz-fork"
    shared = _assistant("m-orig", "r-orig", inp=100, out=20)
    orig_path = _write(tmp_path, "-Users-x-wrksp-foo", orig_id, [{**shared, "sessionId": orig_id}])
    _write(
        tmp_path,
        "-Users-x-wrksp-foo",
        before_id,
        [{**shared, "sessionId": before_id, "requestSessionId": orig_id}],
    )
    _write(
        tmp_path,
        "-Users-x-wrksp-foo",
        after_id,
        [{**shared, "sessionId": after_id, "forkedFrom": {"sessionId": orig_id}}],
    )

    exclude_file = tmp_path / "exclude.json"
    exclude_file.write_text(
        json.dumps({"version": 1, "sessions": [f"claude:{orig_id}"], "paths": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr(exclusions, "configured_file", lambda: exclude_file)

    opened: list[Path] = []
    real_open = Path.open

    def spy(self, *args, **kwargs):
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    reader = ClaudeUsageReader(projects_dir=tmp_path)
    recs = list(reader.records())
    prefix_recs = list(reader.records(session_prefix=before_id))

    assert orig_path not in opened
    assert [r.session_id for r in recs] == [before_id]
    assert [r.session_id for r in prefix_recs] == [before_id]
    assert orig_id not in {r.session_id for r in recs}


def test_copied_claude_checkpoint_round_trip_and_resolved_prefix_fast_path(tmp_path, monkeypatch):
    orig_id = "aaa-orig"
    fork_id = "zzz-fork"
    shared = _assistant("m-orig", "r-orig", inp=100, out=20)
    _write(tmp_path, "-Users-x-wrksp-foo", orig_id, [{**shared, "sessionId": orig_id}])
    _write(
        tmp_path,
        "-Users-x-wrksp-foo",
        fork_id,
        [
            {**shared, "sessionId": fork_id, "requestSessionId": orig_id},
            {**_assistant("m-fork", "r-fork", inp=30, out=5), "sessionId": fork_id},
        ],
    )
    other_path = _write(
        tmp_path,
        "-Users-x-wrksp-other",
        "other",
        [{**_assistant("m-o", "r-o"), "sessionId": "other"}],
    )

    reader = ClaudeUsageReader(projects_dir=tmp_path)
    first = list(reader.records())
    assert sorted((r.session_id, r.record_id) for r in first) == [
        (orig_id, "m-orig|r-orig"),
        ("other", "m-o|r-o"),
        (fork_id, "m-fork|r-fork"),
    ]

    opened: list[Path] = []
    real_open = Path.open

    def spy_open(self, *args, **kwargs):
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_open)
    second = list(reader.records())
    assert opened == []
    assert sorted((r.session_id, r.record_id) for r in second) == [
        (orig_id, "m-orig|r-orig"),
        ("other", "m-o|r-o"),
        (fork_id, "m-fork|r-fork"),
    ]

    scanned: list[Path] = []
    real_cached = ClaudeUsageReader._cached_credits

    def spy_cached(self, path, checkpoint):
        scanned.append(path)
        return real_cached(self, path, checkpoint)

    monkeypatch.setattr(ClaudeUsageReader, "_cached_credits", spy_cached)
    assert [r.record_id for r in reader.records(session_prefix=fork_id)] == ["m-fork|r-fork"]
    assert other_path not in scanned


def test_is_copied_row_rejects_same_session_and_malformed_markers():
    assert is_copied_row({"sessionId": "s1", "requestSessionId": "s1"}, "s1") is False
    assert is_copied_row({"sessionId": "s1", "requestSessionId": "S1"}, "s1") is False
    assert is_copied_row({"sessionId": "s1", "requestSessionId": " s2 "}, "s1") is False
    assert is_copied_row({"sessionId": "s1", "requestSessionId": "s2\0"}, "s1") is False
    assert is_copied_row({"sessionId": "s1", "requestSessionId": 123}, "s1") is False
    assert is_copied_row({"sessionId": "s1", "forkedFrom": {"sessionId": "s1"}}, "s1") is False
    assert is_copied_row({"sessionId": "s1", "forkedFrom": "bad"}, "s1") is False
    assert (
        is_copied_row(
            {"sessionId": "s1", "requestSessionId": "s1", "forkedFrom": {"sessionId": "s0"}}, "s1"
        )
        is True
    )
    assert is_copied_row({"requestSessionId": "s0"}, "s1") is True
    assert is_copied_row({"forkedFrom": {"sessionId": "s0"}}, "s1") is True
