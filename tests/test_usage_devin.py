import sqlite3
from datetime import date

from ringleader.commands import usage as usage_cmd
from ringleader.usage.devin import DevinUsageReader
from ringleader.usage.pricing import estimate

from devin_helpers import add_chain, add_node, add_session, create, message, prompt, reply


def _metrics(inp, out, cache_read=0, cache_write=None):
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_write,
        "context_input_tokens": inp + cache_read,
    }


def _answer(request_id, inp, out, cache_read=0, cache_write=None, **meta):
    return reply(
        "ok",
        request_id=request_id,
        metrics=_metrics(inp, out, cache_read, cache_write),
        generation_model="claude-opus-5-5-high",
        **meta,
    )


def _store(tmp_path):
    return create(tmp_path / "devin" / "cli" / "sessions.db")


def test_each_assistant_request_becomes_one_unpriced_record(tmp_path):
    db = _store(tmp_path)
    head = add_chain(
        db,
        "serious-camp",
        [
            prompt("go"),
            _answer("req-1", 100, 20, cache_read=1000, created_at="2026-12-01T10:00:00Z"),
            message("tool", "output"),
            _answer("req-2", 50, 5, cache_write=7, created_at="2026-12-02T09:30:00.5Z"),
        ],
    )
    add_session(db, "serious-camp", cwd="/work/slimetrail", head=head)

    records = list(DevinUsageReader(db_path=db).records())

    assert [
        (r.record_id, r.input, r.output, r.cache_read, r.cache_write, r.total, r.timestamp)
        for r in records
    ] == [
        ("req-1", 100, 20, 1000, 0, 1120, "2026-12-01T10:00:00+00:00"),
        ("req-2", 50, 5, 0, 7, 62, "2026-12-02T09:30:00.500000+00:00"),
    ]
    assert {(r.source, r.session_id, r.project, r.provider, r.model) for r in records} == {
        ("devin", "serious-camp", "/work/slimetrail", "devin", "claude-opus-5-5-high")
    }
    assert [estimate(r) for r in records] == [None, None]


def test_copies_from_compaction_and_branches_are_counted_once(tmp_path):
    db = _store(tmp_path)
    add_chain(db, "s", [prompt("go"), _answer("req-1", 100, 10)])
    add_node(db, "s", 2, 0, _answer("req-1", 100, 10), prior_ids=[1])
    add_node(db, "s", 3, 0, _answer("req-1", 100, 10))
    add_node(db, "s", 4, 3, _answer("req-2", 1, 1))
    add_session(db, "s", head=4)

    records = list(DevinUsageReader(db_path=db).records())

    assert [(r.record_id, r.total) for r in records] == [("req-1", 110), ("req-2", 2)]


def test_a_request_a_fork_copied_belongs_to_the_older_session(tmp_path):
    db = _store(tmp_path)
    add_session(db, "fork", head=add_chain(db, "fork", [_answer("shared", 10, 1)]), created=200)
    add_session(db, "origin", head=add_chain(db, "origin", [_answer("shared", 10, 1)]), created=100)

    records = list(DevinUsageReader(db_path=db).records())

    assert [(r.session_id, r.record_id) for r in records] == [("origin", "shared")]


def test_subagent_spend_counts_toward_its_session(tmp_path):
    db = _store(tmp_path)
    head = add_chain(db, "s", [prompt("delegate"), _answer("parent", 10, 1)])
    add_node(db, "s", 10, None, message("user", "explore", source="subagent_task"))
    add_node(db, "s", 11, 10, _answer("child", 20, 2))
    add_session(db, "s", head=head)

    records = list(DevinUsageReader(db_path=db).records())

    assert sum(r.total for r in records) == 33


def test_since_and_session_prefix_filter_after_dedupe(tmp_path):
    db = _store(tmp_path)
    early = _answer("old", 10, 1, created_at="2026-11-01T00:00:00Z")
    late = _answer("new", 20, 2, created_at="2026-12-03T00:00:00Z")
    add_session(db, "alpha", head=add_chain(db, "alpha", [early, late]), created=100)
    add_session(db, "beta", head=add_chain(db, "beta", [early]), created=200)
    reader = DevinUsageReader(db_path=db)

    assert [r.record_id for r in reader.records(since=date(2026, 12, 1))] == ["new"]
    assert list(reader.records(session_prefix="be")) == []
    assert reader.latest_day() == "2026-12-03"


def test_malformed_rows_are_skipped(tmp_path):
    db = _store(tmp_path)
    add_node(db, "s", 0, None, "{not json")
    add_node(db, "s", 1, 0, reply("no metrics"))
    add_node(db, "s", 2, 1, reply("bad metrics", metrics="lots"))
    add_node(db, "s", 3, 2, reply("zero", request_id="zero", metrics=_metrics(0, 0)))
    add_node(db, "s", 4, 3, _answer("good", 3, 4, created_at="not a time"))
    add_session(db, "s", head=4, created=1_796_000_000)

    records = list(DevinUsageReader(db_path=db).records())

    assert [(r.record_id, r.total, r.timestamp) for r in records] == [
        ("good", 7, "2026-11-30T00:53:20+00:00")
    ]


def test_a_store_without_the_schema_is_unavailable(tmp_path):
    wrong = tmp_path / "wrong.db"
    sqlite3.connect(wrong).close()

    assert DevinUsageReader(db_path=tmp_path / "missing.db").available() is False
    assert DevinUsageReader(db_path=wrong).available() is False
    assert DevinUsageReader(db_path=_store(tmp_path)).available() is True


def test_collect_reads_devin_through_the_reader_registry(tmp_path):
    db = _store(tmp_path)
    add_session(db, "s", head=add_chain(db, "s", [_answer("req", 100, 10)]))

    recs = usage_cmd.collect(["devin"], dirs={"devin": {"db_path": db}})

    assert [(r.source, r.total) for r in recs] == [("devin", 110)]
