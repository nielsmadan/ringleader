import json
import os
import re
import signal
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from ringleader import registry, stateio
from ringleader.commands import retention
from ringleader.compaction.apply import digest_path, document_sha256
from ringleader.compaction.engine import SECTIONS, FatalError, Reply, TransientError
from ringleader.compaction.render import RENDER_VERSION
from ringleader.paths import archive_root, handoffs_dir, state_dir

NOW = datetime(2026, 11, 28, tzinfo=UTC)
MODEL = "test/compact-model"
COMPACT_DUE = "2026-06-01T00:00:00+00:00"
OLDER_COMPACT_DUE = "2026-05-01T00:00:00+00:00"
PAST_DELETE = "2025-10-01T00:00:00+00:00"
RECENT = "2026-11-01T00:00:00+00:00"
CONNECTION = {"provider": "openrouter", "credential_source": "environment"}
PROMPT_PRICE = 0.000001
COMPLETION_PRICE = 0.000004


def _digest_markdown() -> str:
    body = " ".join(["the session did useful work worth keeping"] * 4)
    return "\n\n".join(f"## {section}\n{body}" for section in SECTIONS)


class FakePort:
    def __init__(
        self, *, cost: float | None = 0.002, text: str | Callable[[int], str] | None = None
    ) -> None:
        self.calls = 0
        self.cost = cost
        self.text = _digest_markdown() if text is None else text
        self.before_reply: list[Any] = []

    def __call__(self, prompts, *, max_output_tokens, schema=None):
        self.calls += 1
        for hook in self.before_reply:
            hook()
        text = self.text(self.calls) if callable(self.text) else self.text
        return Reply(text, MODEL, 1_000, 400, 100, self.cost)


@pytest.fixture
def reg_path(tmp_path):
    return tmp_path / "registry.json"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(retention, "_now", lambda: NOW)
    monkeypatch.setattr(retention, "pricing_transport", lambda: httpx.MockTransport(_models))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    _write_config(ai_connection=CONNECTION)


@pytest.fixture
def port(monkeypatch):
    fake = FakePort()
    monkeypatch.setattr(retention, "open_port", lambda cfg, **_: fake)
    return fake


def _models(request: httpx.Request) -> httpx.Response:
    assert "authorization" not in request.headers
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "id": MODEL,
                    "context_length": 200_000,
                    "pricing": {"prompt": str(PROMPT_PRICE), "completion": str(COMPLETION_PRICE)},
                }
            ]
        },
    )


def _write_config(**extra: Any) -> None:
    path = state_dir() / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "archive_delete_after": "12mo",
        "archive_compact_after": "4mo",
        "compact_model": MODEL,
        "compact_effort": "low",
        **extra,
    }
    path.write_text(json.dumps(data))


def _conversation(turns: int = 6) -> str:
    lines = []
    for n in range(turns):
        kind = "user" if n % 2 == 0 else "assistant"
        text = f"turn {n}: we looked at the parser and changed how it handles empty input lines"
        lines.append(json.dumps({"type": kind, "message": {"role": kind, "content": text}}))
    return "\n".join(lines) + "\n"


def _archived(sid: str, archived_at: str, content: str | None = None) -> dict[str, Any]:
    transcript = archive_root() / "-repo" / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(_conversation() if content is None else content)
    return {
        "sessionId": sid,
        "source": "claude-code",
        "project": "/repo",
        "archivedAt": archived_at,
        "archivePath": str(transcript),
        "summary": f"{sid}-summary",
    }


def _save(reg_path: Path, rows: list[dict[str, Any]]) -> None:
    reg = registry.empty_registry()
    reg["archived"] = rows
    reg_path.write_text(json.dumps(reg))


def _rows(reg_path: Path) -> dict[str, dict[str, Any]]:
    return {row["sessionId"]: row for row in json.loads(reg_path.read_text())["archived"]}


def _transcript(sid: str) -> Path:
    return archive_root() / "-repo" / f"{sid}.jsonl"


def _run(reg_path: Path, *args: str) -> int:
    return retention.cmd_retention(["--registry", str(reg_path), *args])


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_preview_changes_nothing_and_renders_nothing(reg_path, monkeypatch, capsys):
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])
    before_reg = reg_path.read_text()
    before_tree = _tree(archive_root())

    def refuse(*_: object) -> None:
        raise AssertionError("preview rendered a transcript")

    monkeypatch.setattr(retention, "render_for_compaction", refuse)
    monkeypatch.setattr(retention, "open_port", refuse)

    assert _run(reg_path) == 0

    out = capsys.readouterr().out
    assert "policy: compact after 4mo, delete after 12mo" in out
    assert "1 archived session(s) and 0 handoff export(s) to delete" in out
    assert "1 session(s) to compact" in out
    assert f"{MODEL} effort low, ~$" in out
    assert out.rstrip().endswith("(preview — re-run with --apply)")
    assert reg_path.read_text() == before_reg
    assert _tree(archive_root()) == before_tree


def test_preview_says_cost_unknown_when_pricing_fails(reg_path, monkeypatch, capsys):
    _save(reg_path, [_archived("due", COMPACT_DUE)])
    monkeypatch.setattr(
        retention,
        "pricing_transport",
        lambda: httpx.MockTransport(lambda request: httpx.Response(500)),
    )

    assert _run(reg_path) == 0

    assert f"{MODEL} effort low, cost unknown" in capsys.readouterr().out


def test_apply_deletes_past_delete_after_and_compacts_past_compact_after(reg_path, port, capsys):
    _save(
        reg_path,
        [
            _archived("old", PAST_DELETE),
            _archived("due", COMPACT_DUE),
            _archived("fresh", RECENT),
        ],
    )

    assert _run(reg_path, "--apply", "--yes") == 0

    rows = _rows(reg_path)
    assert set(rows) == {"due", "fresh"}
    assert not _transcript("old").exists()
    compaction = rows["due"]["compaction"]
    assert rows["due"]["compactedAt"] == NOW.isoformat()
    assert compaction["model"] == MODEL
    assert compaction["effort"] == "low"
    assert compaction["calls"] == 1
    assert compaction["costUsd"] == pytest.approx(0.002)
    digest = digest_path(_transcript("due"))
    assert digest.is_file()
    assert compaction["digestSha256"] == document_sha256(digest.read_text())
    assert _transcript("due").is_file()
    assert "originalsRemovedAt" not in rows["due"]
    assert "compactedAt" not in rows["fresh"]
    out = capsys.readouterr().out
    assert "compacted due-summary: " in out
    assert "deleted 1 archived, 0 handoffs; removed originals for 0; compacted 1" in out


def test_a_later_run_past_grace_removes_the_originals(reg_path, port, monkeypatch):
    _save(reg_path, [_archived("due", COMPACT_DUE)])
    assert _run(reg_path, "--apply", "--yes") == 0
    monkeypatch.setattr(retention, "_now", lambda: NOW + timedelta(days=8))

    assert _run(reg_path, "--apply", "--yes") == 0

    row = _rows(reg_path)["due"]
    assert row["originalsRemovedAt"] == (NOW + timedelta(days=8)).isoformat()
    assert not _transcript("due").exists()
    assert digest_path(_transcript("due")).is_file()
    assert port.calls == 1


def test_a_session_past_both_cutoffs_is_only_deleted(reg_path, port):
    _save(reg_path, [_archived("old", PAST_DELETE)])

    assert _run(reg_path, "--apply", "--yes") == 0

    assert _rows(reg_path) == {}
    assert port.calls == 0


def test_limit_caps_how_many_are_compacted_oldest_first(reg_path, port):
    _save(reg_path, [_archived("newer", COMPACT_DUE), _archived("older", OLDER_COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--limit", "1") == 0

    rows = _rows(reg_path)
    assert rows["older"]["compactedAt"] == NOW.isoformat()
    assert "compactedAt" not in rows["newer"]


def test_no_delete_keeps_expired_sessions(reg_path, port, capsys):
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--no-delete") == 0

    rows = _rows(reg_path)
    assert set(rows) == {"old", "due"}
    assert _transcript("old").is_file()
    assert rows["due"]["compactedAt"] == NOW.isoformat()
    assert "deleted 0 archived" in capsys.readouterr().out


def test_no_delete_leaves_originals_past_grace_in_place(reg_path, port, monkeypatch):
    _save(reg_path, [_archived("due", COMPACT_DUE)])
    assert _run(reg_path, "--apply", "--yes") == 0
    monkeypatch.setattr(retention, "_now", lambda: NOW + timedelta(days=8))

    assert _run(reg_path, "--apply", "--yes", "--no-delete") == 0

    assert "originalsRemovedAt" not in _rows(reg_path)["due"]
    assert _transcript("due").is_file()


def test_apply_deletes_expired_handoffs(reg_path, port):
    _save(reg_path, [])
    handoff = handoffs_dir() / "old-handoff.md"
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text("# handoff")
    stamp = (NOW - timedelta(days=400)).timestamp()
    os.utime(handoff, (stamp, stamp))

    assert _run(reg_path, "--apply", "--yes") == 0

    assert not handoff.exists()


def test_max_cost_stops_before_a_session_that_would_exceed_it(reg_path, monkeypatch, capsys):
    fake = FakePort(cost=1.0)
    monkeypatch.setattr(retention, "open_port", lambda cfg, **_: fake)
    _save(reg_path, [_archived("newer", COMPACT_DUE), _archived("older", OLDER_COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--max-cost", "1.001") == 0

    rows = _rows(reg_path)
    assert rows["older"]["compactedAt"] == NOW.isoformat()
    assert "compactedAt" not in rows["newer"]
    assert fake.calls == 1
    assert "would exceed --max-cost $1.00" in capsys.readouterr().out


def test_a_missing_connection_exits_2_before_deleting(reg_path, capsys):
    _write_config()
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 2

    assert set(_rows(reg_path)) == {"old", "due"}
    assert _transcript("old").is_file()
    err = capsys.readouterr().err
    assert "rl config connect" in err
    assert "--limit 0" in err
    assert "rl config set archive.compact_after 0" in err


def test_without_a_connection_limit_0_still_deletes(reg_path):
    _write_config()
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--limit", "0") == 0

    assert set(_rows(reg_path)) == {"due"}
    assert not _transcript("old").exists()


def test_a_missing_key_exits_2_before_deleting(reg_path, capsys):
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 2

    assert set(_rows(reg_path)) == {"old", "due"}
    assert "no OpenRouter API key is available" in capsys.readouterr().err


def test_apply_without_a_terminal_or_yes_exits_2(reg_path, port, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    _save(reg_path, [_archived("old", PAST_DELETE)])

    assert _run(reg_path, "--apply") == 2

    assert set(_rows(reg_path)) == {"old"}
    assert "--yes" in capsys.readouterr().err


def test_declining_the_confirmation_changes_nothing(reg_path, port, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply") == 0

    assert set(_rows(reg_path)) == {"old", "due"}
    assert port.calls == 0


@pytest.mark.parametrize("lock", [stateio.retention_lock, stateio.roundup_lock])
def test_a_held_lock_exits_1(reg_path, port, lock, capsys):
    _save(reg_path, [_archived("old", PAST_DELETE)])

    with lock() as held:
        assert held
        assert _run(reg_path, "--apply", "--yes") == 1

    assert set(_rows(reg_path)) == {"old"}
    assert "holds the lock" in capsys.readouterr().err


def test_a_fatal_error_stops_the_run(reg_path, monkeypatch, capsys):
    calls: list[int] = []

    def fatal(prompts, *, max_output_tokens, schema=None):
        calls.append(1)
        raise FatalError("credits_required")

    monkeypatch.setattr(retention, "open_port", lambda cfg, **_: fatal)
    _save(reg_path, [_archived("newer", COMPACT_DUE), _archived("older", OLDER_COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 1

    assert len(calls) == 1
    assert all("compactedAt" not in row for row in _rows(reg_path).values())
    assert "stopping: credits_required" in capsys.readouterr().err


def test_three_identical_session_errors_trip_the_breaker(reg_path, monkeypatch, capsys):
    fake = FakePort(text="no headings at all")
    monkeypatch.setattr(retention, "open_port", lambda cfg, **_: fake)
    stamps = ["2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04"]
    _save(reg_path, [_archived(f"s{n}", f"{day}T00:00:00+00:00") for n, day in enumerate(stamps)])

    assert _run(reg_path, "--apply", "--yes") == 1

    assert fake.calls == 3
    assert "stopping: 3 calls failed in a row" in capsys.readouterr().err


def test_a_row_purged_mid_compaction_leaves_no_digest_or_temp(reg_path, port, capsys):
    _save(reg_path, [_archived("due", COMPACT_DUE)])

    def purge() -> None:
        registry.mutate_registry(reg_path, lambda reg: reg["archived"].clear())

    port.before_reply.append(purge)

    assert _run(reg_path, "--apply", "--yes") == 0

    assert not digest_path(_transcript("due")).exists()
    assert list(_transcript("due").parent.glob("*.compact.*")) == []
    assert "skipped due-summary: changed or left the archive" in capsys.readouterr().err


def test_a_transcript_that_changes_mid_compaction_is_skipped(reg_path, port, capsys):
    _save(reg_path, [_archived("due", COMPACT_DUE)])

    def append() -> None:
        with _transcript("due").open("a") as handle:
            handle.write(json.dumps({"type": "user", "message": {"content": "late"}}) + "\n")

    port.before_reply.append(append)

    assert _run(reg_path, "--apply", "--yes") == 0

    assert "compactedAt" not in _rows(reg_path)["due"]
    assert list(_transcript("due").parent.glob("*.compact.*")) == []
    assert "skipped due-summary: changed or left the archive" in capsys.readouterr().err


def test_an_empty_render_is_skipped_without_a_model_call(reg_path, port, capsys):
    content = json.dumps({"type": "system", "content": "boot"}) + "\n"
    _save(reg_path, [_archived("empty", COMPACT_DUE, content)])

    assert _run(reg_path, "--apply", "--yes") == 0

    assert port.calls == 0
    assert "compactedAt" not in _rows(reg_path)["empty"]
    assert "skipped empty-summary: no user or assistant turns" in capsys.readouterr().err


def test_an_invalid_policy_exits_2_naming_the_key(reg_path, capsys):
    _write_config(archive_compact_after="soon")
    _save(reg_path, [])

    assert _run(reg_path) == 2

    assert "archive.compact_after" in capsys.readouterr().err


def test_nothing_to_do(reg_path, capsys):
    _save(reg_path, [_archived("fresh", RECENT)])

    assert _run(reg_path) == 0

    assert capsys.readouterr().out.splitlines()[-1] == "nothing to do"


def test_project_scopes_the_plan(reg_path, port):
    other = {**_archived("elsewhere", PAST_DELETE), "project": "/other"}
    _save(reg_path, [other, _archived("old", PAST_DELETE)])

    assert _run(reg_path, "--apply", "--yes", "--project", "/repo") == 0

    assert set(_rows(reg_path)) == {"elsewhere"}


def test_estimates_add_a_reduce_pass_for_a_chunked_session():
    single = retention.estimate_tokens(100_000, "low", 200_000)
    chunked = retention.estimate_tokens(20_000_000, "low", 200_000)

    assert single.calls == 1
    assert chunked.calls == 5
    assert chunked.output_tokens > single.output_tokens


def test_estimates_grow_with_the_reasoning_share():
    low = retention.estimate_tokens(100_000, "low", None)
    high = retention.estimate_tokens(100_000, "high", None)

    assert high.output_tokens > low.output_tokens
    assert high.input_tokens == low.input_tokens


def test_pricing_is_read_per_token_from_the_models_list():
    payload = {
        "data": [
            {"id": "other", "pricing": {"prompt": "1", "completion": "1"}},
            {"id": MODEL, "context_length": 1000, "pricing": {"prompt": "0.5", "completion": "2"}},
        ]
    }

    pricing = retention.parse_pricing(payload, MODEL)

    assert pricing == retention.Pricing(0.5, 2.0, 1000)
    assert pricing.cost(10, 1) == pytest.approx(7.0)


def _spent(out: str) -> float:
    match = re.search(r"compacted \d+ \(.*?, \$([\d.]+)\)", out)
    assert match, out
    return float(match.group(1))


def _headings_only(words: int) -> str:
    return "\n\n".join(f"## {section}" for section in SECTIONS) + "\n" + " word" * words


def test_invalid_digests_with_varying_messages_trip_the_breaker(reg_path, monkeypatch, capsys):
    fake = FakePort(text=_headings_only)
    monkeypatch.setattr(retention, "open_port", lambda cfg, **_: fake)
    stamps = ["2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04"]
    _save(reg_path, [_archived(f"s{n}", f"{day}T00:00:00+00:00") for n, day in enumerate(stamps)])

    assert _run(reg_path, "--apply", "--yes") == 1

    captured = capsys.readouterr()
    word_counts = set(re.findall(r"digest has (\d+) words", captured.err))
    assert fake.calls == 3
    assert len(word_counts) == 3
    assert "stopping: 3 calls failed in a row: SessionError:digest_invalid" in captured.err
    assert _spent(captured.out) == pytest.approx(0.006)


def test_a_reply_without_cost_is_charged_from_its_token_counts(reg_path, monkeypatch, capsys):
    fake = FakePort(cost=None)
    monkeypatch.setattr(retention, "open_port", lambda cfg, **_: fake)
    _save(reg_path, [_archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 0

    expected = 1_000 * PROMPT_PRICE + 400 * COMPLETION_PRICE
    assert _spent(capsys.readouterr().out) == pytest.approx(round(expected, 3))
    assert "compactedAt" in _rows(reg_path)["due"]


def test_an_attempt_that_returned_nothing_is_charged_pessimistically(reg_path, port, capsys):
    def time_out_once() -> None:
        if port.calls == 1:
            raise TransientError("timeout", retry_after=0, code="timeout")

    port.before_reply.append(time_out_once)
    _save(reg_path, [_archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 0

    full_output_cap = 4_000 * COMPLETION_PRICE
    assert port.calls == 2
    assert _spent(capsys.readouterr().out) > 0.002 + full_output_cap


def test_max_cost_checks_the_rendered_length_before_calling(reg_path, port, capsys):
    words = " ".join(["the parser now handles empty input lines"] * 1_500)
    content = json.dumps({"type": "user", "message": {"role": "user", "content": words}}) + "\n"
    _save(reg_path, [_archived("long", COMPACT_DUE, content)])

    assert _run(reg_path, "--apply", "--yes", "--max-cost", "0.01") == 0

    assert port.calls == 0
    assert "compactedAt" not in _rows(reg_path)["long"]
    assert "would exceed --max-cost $0.010" in capsys.readouterr().out


def test_max_cost_with_unknown_pricing_exits_2_before_deleting(reg_path, port, monkeypatch, capsys):
    monkeypatch.setattr(
        retention,
        "pricing_transport",
        lambda: httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    _save(reg_path, [_archived("old", PAST_DELETE), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--max-cost", "1") == 2

    assert set(_rows(reg_path)) == {"old", "due"}
    assert port.calls == 0
    assert "--max-cost cannot be enforced" in capsys.readouterr().err


def _turns(*texts: str) -> list[str]:
    roles = ["user", "assistant"]
    return [
        json.dumps({"type": roles[n % 2], "message": {"role": roles[n % 2], "content": text}})
        for n, text in enumerate(texts)
    ]


@pytest.mark.parametrize(
    "case",
    [
        (_turns("hi", "ok"), None, "only "),
        (
            [*_conversation().splitlines(), *["not json"] * 3],
            None,
            "3 of 9 lines could not be read",
        ),
        (_conversation().splitlines(), 100, "above 100"),
    ],
)
def test_unreadable_renders_are_refused_without_a_model_call(
    reg_path, port, monkeypatch, capsys, case
):
    lines, max_chars, reason = case
    if max_chars is not None:
        monkeypatch.setattr(retention, "MAX_RENDER_CHARS", max_chars)
    _save(reg_path, [_archived("odd", COMPACT_DUE, "\n".join(lines) + "\n")])

    assert _run(reg_path, "--apply", "--yes") == 0

    assert port.calls == 0
    assert "compactedAt" not in _rows(reg_path)["odd"]
    assert "skipped odd-summary: " in (err := capsys.readouterr().err)
    assert reason in err


def test_unreadable_subagent_lines_are_measured_against_all_rendered_lines(reg_path, port):
    _save(reg_path, [_archived("due", COMPACT_DUE)])
    subagents = archive_root() / "-repo" / "due" / "subagents"
    subagents.mkdir(parents=True)
    body = _turns(*[f"subagent step {n} read the parser module" for n in range(10)])
    (subagents / "agent-a1.jsonl").write_text("\n".join([*body, "{broken", "{broken"]) + "\n")

    assert _run(reg_path, "--apply", "--yes") == 0

    assert port.calls == 1
    assert _rows(reg_path)["due"]["compactedAt"] == NOW.isoformat()


@pytest.mark.parametrize(
    "error",
    [RuntimeError("digest exists"), OSError("disk full"), registry.AmbiguousSession("two rows")],
)
def test_a_failed_commit_removes_the_staged_digest_and_moves_on(
    reg_path, port, monkeypatch, capsys, error
):
    def fail(staged: Path, transcript: Path, reg: dict[str, Any]) -> Path:
        assert staged.is_file()
        raise error

    monkeypatch.setattr(retention, "publish_digest", fail)
    _save(reg_path, [_archived("first", OLDER_COMPACT_DUE), _archived("second", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 0

    assert list(_transcript("first").parent.glob("*.compact.*")) == []
    assert all("compactedAt" not in row for row in _rows(reg_path).values())
    assert port.calls == 2
    out, err = capsys.readouterr()
    assert f"skipped first-summary: {type(error).__name__}: " in err
    assert "compacted 0 (" in out
    assert "skipped 2" in out


def test_a_registry_that_will_not_parse_mid_run_skips_the_session(reg_path, port, capsys):
    _save(reg_path, [_archived("due", COMPACT_DUE)])
    port.before_reply.append(lambda: reg_path.write_text("{not json"))

    assert _run(reg_path, "--apply", "--yes") == 0

    assert list(_transcript("due").parent.glob("*.compact.*")) == []
    assert "skipped due-summary: JSONDecodeError" in capsys.readouterr().err


def test_a_digest_that_cannot_be_staged_is_skipped_and_charged(reg_path, port, monkeypatch, capsys):
    def fail(transcript: Path, document: str) -> Path:
        raise OSError("read-only file system")

    monkeypatch.setattr(retention, "stage_digest", fail)
    _save(reg_path, [_archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 0

    out, err = capsys.readouterr()
    assert "skipped due-summary: could not write the digest: read-only file system" in err
    assert _spent(out) == pytest.approx(0.002)
    assert "compactedAt" not in _rows(reg_path)["due"]


@pytest.mark.parametrize("outcome", ["refuse", "raise"])
def test_originals_stay_recorded_when_removal_fails(reg_path, port, monkeypatch, capsys, outcome):
    _save(reg_path, [_archived("due", COMPACT_DUE)])
    assert _run(reg_path, "--apply", "--yes") == 0

    def remove(
        row: dict[str, Any], root: Path, report: Callable[[str], None], *, reg: dict[str, Any]
    ) -> int | None:
        if outcome == "raise":
            raise OSError("permission denied")
        report(f"kept originals of {row['sessionId']}: refused")
        return None

    monkeypatch.setattr(retention, "remove_originals", remove)
    monkeypatch.setattr(retention, "_now", lambda: NOW + timedelta(days=8))

    assert _run(reg_path, "--apply", "--yes") == 0

    assert "originalsRemovedAt" not in _rows(reg_path)["due"]
    assert _transcript("due").is_file()
    out, err = capsys.readouterr()
    assert "kept originals of due" in err
    assert "removed originals for 0" in out


def test_the_new_delete_default_is_announced_before_any_purge(reg_path, port, capsys):
    config = state_dir() / "config.json"
    config.write_text(json.dumps({"compact_model": MODEL, "ai_connection": CONNECTION}))
    _save(reg_path, [_archived("old", PAST_DELETE)])

    assert _run(reg_path, "--apply", "--yes") == 0
    assert set(_rows(reg_path)) == {"old"}
    assert "skipping the archive purge" in capsys.readouterr().err

    assert _run(reg_path) == 0
    assert "purged 12mo after archiving" in capsys.readouterr().out
    assert _run(reg_path, "--apply", "--yes") == 0
    assert _rows(reg_path) == {}


def test_a_first_ctrl_c_finishes_the_current_session_then_stops(reg_path, port, capsys):
    port.before_reply.append(lambda: os.kill(os.getpid(), signal.SIGINT))
    _save(reg_path, [_archived("first", OLDER_COMPACT_DUE), _archived("second", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 130

    rows = _rows(reg_path)
    assert rows["first"]["compactedAt"] == NOW.isoformat()
    assert "compactedAt" not in rows["second"]
    assert port.calls == 1
    out = capsys.readouterr().out
    assert "compacted 1 (" in out
    assert _spent(out) == pytest.approx(0.002)


def test_a_second_ctrl_c_removes_the_staged_digest_and_reports(reg_path, port, monkeypatch, capsys):
    def interrupt(staged: Path, transcript: Path, reg: dict[str, Any]) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(retention, "publish_digest", interrupt)
    _save(reg_path, [_archived("first", OLDER_COMPACT_DUE), _archived("second", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 130

    assert list(_transcript("first").parent.glob("*.compact.*")) == []
    assert port.calls == 1
    out = capsys.readouterr().out
    assert "compacted 0 (" in out
    assert _spent(out) == pytest.approx(0.002)


def test_a_plan_of_only_skipped_rows_has_nothing_to_apply(reg_path, monkeypatch, capsys):
    row = _archived("gone", COMPACT_DUE)
    _transcript("gone").unlink()
    _save(reg_path, [row])

    def no_prompt(prompt: str) -> str:
        raise AssertionError(prompt)

    monkeypatch.setattr("builtins.input", no_prompt)

    assert _run(reg_path) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "nothing to do"
    assert "  skip  gone-summary: archived transcript not found under the archive" in lines

    assert _run(reg_path, "--apply") == 0
    assert capsys.readouterr().out.splitlines()[-1] == "nothing to do"


def test_a_render_refusal_is_recorded_and_stops_using_a_limit_slot(
    reg_path, port, monkeypatch, capsys
):
    empty = json.dumps({"type": "system", "content": "boot"}) + "\n"
    _save(reg_path, [_archived("empty", OLDER_COMPACT_DUE, empty), _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--limit", "1") == 0

    rows = _rows(reg_path)
    assert rows["empty"]["compactionSkipped"] == {
        "reason": "no_turns",
        "renderVersion": RENDER_VERSION,
        "at": NOW.isoformat(),
    }
    assert "compactedAt" not in rows["due"]

    rendered: list[str] = []
    real_render = retention.render_for_compaction
    monkeypatch.setattr(
        retention,
        "render_for_compaction",
        lambda row, path: rendered.append(row["sessionId"]) or real_render(row, path),
    )
    capsys.readouterr()
    assert _run(reg_path, "--apply", "--yes", "--limit", "1") == 0

    assert rendered == ["due"]
    assert _rows(reg_path)["due"]["compactedAt"] == NOW.isoformat()
    out = capsys.readouterr().out
    assert (
        "  skip  empty-summary: refused when rendered on 2026-11-28 (no_turns); "
        "retried after a renderer change"
    ) in out


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "lots"])
def test_max_cost_rejects_a_value_that_is_not_a_finite_amount(reg_path, value, capsys):
    _save(reg_path, [_archived("due", COMPACT_DUE)])

    with pytest.raises(SystemExit) as raised:
        _run(reg_path, "--max-cost", value)

    assert raised.value.code == 2
    assert f"--max-cost: must be a finite amount of 0 or more, not '{value}'" in (
        capsys.readouterr().err
    )


def test_grace_removal_records_every_session_across_batches(reg_path, port, monkeypatch):
    monkeypatch.setattr(retention, "GRACE_BATCH", 2)
    sids = ["a", "b", "c"]
    _save(reg_path, [_archived(sid, COMPACT_DUE) for sid in sids])
    assert _run(reg_path, "--apply", "--yes") == 0
    later = NOW + timedelta(days=8)
    monkeypatch.setattr(retention, "_now", lambda: later)

    assert _run(reg_path, "--apply", "--yes") == 0

    rows = _rows(reg_path)
    assert [rows[sid].get("originalsRemovedAt") for sid in sids] == [later.isoformat()] * 3
    assert [_transcript(sid).exists() for sid in sids] == [False] * 3


def test_project_scopes_compaction(reg_path, port):
    other = {**_archived("elsewhere", COMPACT_DUE), "project": "/other"}
    _save(reg_path, [other, _archived("due", COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes", "--project", "/repo") == 0

    rows = _rows(reg_path)
    assert rows["due"]["compactedAt"] == NOW.isoformat()
    assert "compactedAt" not in rows["elsewhere"]
    assert port.calls == 1


def test_project_scopes_grace_removal(reg_path, port, monkeypatch):
    other = {**_archived("elsewhere", COMPACT_DUE), "project": "/other"}
    _save(reg_path, [other, _archived("due", COMPACT_DUE)])
    assert _run(reg_path, "--apply", "--yes") == 0
    later = NOW + timedelta(days=8)
    monkeypatch.setattr(retention, "_now", lambda: later)

    assert _run(reg_path, "--apply", "--yes", "--project", "/repo") == 0

    rows = _rows(reg_path)
    assert rows["due"]["originalsRemovedAt"] == later.isoformat()
    assert "originalsRemovedAt" not in rows["elsewhere"]
    assert _transcript("elsewhere").is_file()


def test_a_run_compacts_through_one_shared_http_client(reg_path, monkeypatch):
    from ringleader import camlock_connection
    from ringleader.compaction import camlock_port

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-" + "0" * 64)
    clients: list[object] = []
    real_client = camlock_connection.camlock_client

    def spy(**kwargs: Any) -> Any:
        clients.append(kwargs.get("http_client"))
        return real_client(**kwargs)

    monkeypatch.setattr(camlock_connection, "camlock_client", spy)
    fake = FakePort()
    monkeypatch.setattr(camlock_port, "camlock_port", lambda *args, **kwargs: fake)
    _save(reg_path, [_archived("a", COMPACT_DUE), _archived("b", OLDER_COMPACT_DUE)])

    assert _run(reg_path, "--apply", "--yes") == 0

    assert len(clients) == 1 and isinstance(clients[0], httpx.Client)
    assert fake.calls == 2
