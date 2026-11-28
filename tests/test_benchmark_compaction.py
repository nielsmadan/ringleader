import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from ringleader.compaction.engine import (
    MAX_TRANSIENT_RETRIES,
    SECTIONS,
    Attempt,
    FatalError,
    Prompt,
    Reply,
    TransientError,
    Truncated,
    chunk_chars,
    output_cap,
)
from scripts import benchmark_compaction as bench

CATALOG = {
    "data": [
        {
            "id": model,
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "context_length": context,
        }
        for model, context in (("test/a", 128_000), ("test/b", 128_000), ("test/judge", 1_000_000))
    ]
}
SMALL_JUDGE = {
    "data": [
        {**m, "context_length": 128_000} if m["id"] == "test/judge" else m for m in CATALOG["data"]
    ]
}
SECRET = "sk-ant-" + "a1b2c3d4e5f6g7h8i9j0k1l2m3"
BODY = " ".join(f"word{i}" for i in range(40))
DIGEST = "\n\n".join(f"## {s}\n{BODY} `src/app/main.py`" for s in SECTIONS)


def _write(root: Path, sid: str, chars: int) -> dict[str, Any]:
    path = root / "repo" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    turns = [
        {
            "type": "user",
            "message": {
                "content": f"please fix src/app/main.py {SECRET} "
                + "\n".join(["x" * 100] * (chars // 100 + 1))
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "ok " * 100},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": "pytest -q tests"},
                    },
                ]
            },
        },
    ]
    path.write_text("\n".join(json.dumps(t) for t in turns) + "\n", encoding="utf-8")
    return {"sessionId": sid, "source": "claude-code", "archivePath": str(path)}


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    sizes = [1_000, 2_000, 4_000, 8_000, 16_000, 32_000, 64_000, 1_500_000]
    rows = [_write(root, f"s{i}", size) for i, size in enumerate(sizes)]
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"version": 1, "threads": [], "archived": rows}), encoding="utf-8")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return root, reg, tmp_path / "out"


class FakePorts:
    def __init__(
        self,
        *,
        cost: float | None = 0.0001,
        leak: str = "",
        wrong_labels: bool = False,
        truncate_reference: bool = False,
        fatal_at_digest: int | None = None,
    ) -> None:
        self.calls: list[tuple[str, str, list[Prompt]]] = []
        self.cost = cost
        self.leak = leak
        self.wrong_labels = wrong_labels
        self.truncate_reference = truncate_reference
        self.fatal_at_digest = fatal_at_digest

    def __call__(self, model: str, effort: str):
        def port(
            prompts: Sequence[Prompt],
            *,
            max_output_tokens: int,
            schema: Mapping[str, Any] | None = None,
        ) -> Reply:
            system = prompts[0].content
            if schema is None:
                if len(self.kinds("digest")) + 1 == self.fatal_at_digest:
                    raise FatalError("credits_required")
                self.calls.append(("digest", model, list(prompts)))
                notes = "\n".join(f"### {s}\nnote" for s in SECTIONS)
                return self._reply(notes if "take notes" in system else DIGEST + self.leak)
            if "grading key" in system:
                if self.truncate_reference and not self.kinds("truncated"):
                    self.calls.append(("truncated", model, list(prompts)))
                    raise Truncated("cut off")
                self.calls.append(("reference", model, list(prompts)))
                facts = [{"id": f"f{i}", "text": f"fact {i}{self.leak}"} for i in range(1, 11)]
                questions = [
                    {"id": f"q{i}", "question": "?", "answer": "a", "exact": i < 4}
                    for i in range(1, 9)
                ]
                return self._reply("{}", {"facts": facts, "questions": questions})
            self.calls.append(("score", model, list(prompts)))
            labels = re.findall(r'<digest label="(\w)">', prompts[1].content)
            labels = labels[1:] if self.wrong_labels else labels
            digests = [
                {
                    "label": label,
                    "facts": [{"id": f"f{i}", "verdict": "present"} for i in range(1, 11)],
                    "errors": [],
                    "questions": [{"id": f"q{i}", "answerable": True} for i in range(1, 9)],
                    "usefulness": 8,
                }
                for label in labels
            ]
            return self._reply("{}", {"digests": digests})

        return port

    def _reply(self, text: str, parsed: dict[str, Any] | None = None) -> Reply:
        if self.cost is None:
            return Reply(text, "test/model", None, None, None, None, parsed)
        return Reply(text, "test/model", 10, 10, 0, self.cost, parsed)

    def kinds(self, kind: str) -> list[list[Prompt]]:
        return [prompts for k, _, prompts in self.calls if k == kind]


def _run(world, ports, *extra: str, budget: str = "5", catalog=CATALOG):
    root, reg, out = world
    lines: list[str] = []
    code = bench.main(
        [
            "--models",
            "test/a,test/b",
            "--efforts",
            "low",
            "--judge",
            "test/judge",
            "--sessions",
            "4",
            "--registry",
            str(reg),
            "--out",
            str(out),
            "--budget",
            budget,
            *extra,
        ],
        ports=ports,
        catalog=lambda: catalog,
        root=root,
        sleep=lambda _s: None,
        say=lines.append,
    )
    return code, lines


def test_selection_is_deterministic_bucketed_and_includes_an_oversize_session(world):
    root, reg, _ = world
    from ringleader import registry

    loaded = registry.load_registry(reg)
    first, oversize = bench.select_sessions(loaded, root, 4, chunk_chars(None))
    again, _ = bench.select_sessions(loaded, root, 4, chunk_chars(None))
    assert first == again
    assert oversize
    assert [s.ordinal for s in first] == [1, 2, 3, 4]
    assert [s.raw_bytes for s in first] == sorted(s.raw_bytes for s in first)
    assert len(first[-1].text) > chunk_chars(None)
    assert first[-1].bucket == "oversize"
    assert [s.bucket for s in first[:-1]] == ["1/3", "2/3", "3/3"]


def test_dry_run_makes_no_calls_and_prints_selection_and_estimate(world):
    def refuse(model, effort):
        raise AssertionError("dry run must not open a port")

    code, lines = _run(world, refuse, "--dry-run")
    assert code == 0
    assert any(line.startswith("4 sessions selected") for line in lines)
    per_config = [line for line in lines if line.startswith(("test/a@low:", "test/b@low:"))]
    figures = r": expected \$\d+\.\d\d, worst case \$\d+\.\d\d .*cumulative worst case"
    assert len(per_config) == 2
    assert all(re.search(figures, line) for line in per_config)
    assert per_config[0].endswith(": within budget")
    assert per_config[1].endswith(": over budget")
    assert any(line.startswith("total: expected $") for line in lines)
    assert not (world[2] / "results.jsonl").exists()


def test_every_config_the_dry_run_fits_in_the_budget_also_runs(world):
    _, lines = _run(world, FakePorts(), "--dry-run")
    ports = FakePorts()
    _run(world, ports)
    ran = {f"{model}@low:" for kind, model, _ in ports.calls if kind == "digest"}
    fits = {line.split()[0] for line in lines if line.endswith(": within budget")}
    assert fits == {"test/a@low:"}
    assert fits <= ran


def test_one_reference_call_and_one_scoring_call_per_session(world):
    ports = FakePorts()
    code, lines = _run(world, ports)
    assert code == 0
    assert len(ports.kinds("reference")) == 4
    scoring = ports.kinds("score")
    assert len(scoring) == 4
    assert all(len(re.findall(r'<digest label="', p[1].content)) == 2 for p in scoring)
    assert all(p[1].content.count("src/app/main.py") >= 2 for p in scoring)
    assert any("test/a@low" in line for line in lines)


def test_every_outbound_prompt_is_redacted(world):
    ports = FakePorts(leak=f" leaked {SECRET}")
    _run(world, ports, budget="10")
    scoring = [p.content for prompts in ports.kinds("score") for p in prompts]
    assert scoring
    assert all(SECRET not in text for text in scoring)
    assert all(text.count("leaked [REDACTED:anthropic_key]") >= 2 for text in scoring[1::2])
    sent = [p.content for _, _, prompts in ports.calls for p in prompts]
    assert all(SECRET not in text for text in sent)


def test_a_rerun_resumes_from_results_and_makes_no_calls(world):
    first = FakePorts()
    _run(world, first)
    results = (world[2] / "results.jsonl").read_text()
    second = FakePorts()
    code, _ = _run(world, second)
    assert code == 0
    assert second.calls == []
    assert (world[2] / "results.jsonl").read_text() == results


def test_the_budget_drops_whole_configs_never_partial_ones(world):
    root, reg, _ = world
    from ringleader import registry

    samples, _ = bench.select_sessions(registry.load_registry(reg), root, 4, chunk_chars(None))
    pricey = {
        "data": [
            {**m, "pricing": {"prompt": "0.00001", "completion": "0.00002"}}
            if m["id"] == "test/b"
            else m
            for m in CATALOG["data"]
        ]
    }
    grid = bench.build_grid(["test/a", "test/b"], ["low"], pricey)
    judge = bench.Judge("test/judge", "low", bench.parse_pricing(pricey, "test/judge"))
    pricing = grid[0].pricing
    assert pricing is not None
    ledger = bench.Ledger(Path("unused"))
    runner = bench.Runner(samples, grid, judge, ledger, Path("unused"), 0, FakePorts(), str, str)
    needed = runner._base(1) + sum(bench.reserve_cell(pricing, len(s.text), "low") for s in samples)
    ports = FakePorts()
    _run(world, ports, budget=str(needed + 1e-6), catalog=pricey)
    models = {model for kind, model, _ in ports.calls if kind == "digest"}
    assert models == {"test/a"}
    assert len(ports.kinds("digest")) >= 4
    records = [json.loads(line) for line in (world[2] / "results.jsonl").read_text().splitlines()]
    assert {r["config"] for r in records if r["kind"] == "digest"} == {"test/a@low"}
    assert sum(1 for r in records if r["kind"] == "digest") == 4
    assert "Skipped: test/b@low (budget)" in (world[2] / "report.md").read_text()


def _nodes(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    children = [*node.get("properties", {}).values(), *([node["items"]] if "items" in node else [])]
    return [node, *(n for child in children for n in _nodes(child))]


@pytest.mark.parametrize("schema", [bench.REFERENCE_SCHEMA, bench.SCORE_SCHEMA])
def test_judge_schemas_follow_the_strict_openai_rules(schema):
    nodes = _nodes(schema)
    objects = [n for n in nodes if n["type"] == "object"]
    assert len(objects) >= 2
    assert all(isinstance(n.get("type"), str) for n in nodes)
    assert all(o["additionalProperties"] is False for o in objects)
    assert all(sorted(o["required"]) == sorted(o["properties"]) for o in objects)


def test_tool_references_and_invented_paths():
    text = (
        "## ASSISTANT\n### TOOL Bash\n"
        '{"command": "git status --short"}\n'
        "### TOOL Read\n"
        '{"file_path": "/repo/src/app.py"}\n'
    )
    assert bench.tool_references(text) == {"git status", "/repo/src/app.py"}
    metrics = bench.deterministic_metrics("see `/repo/src/app.py` and `/repo/src/ghost.py`", text)
    assert metrics["digest_paths"] == 2
    assert metrics["invented_paths"] == 1
    assert metrics["reference_recall"] == 0.5


def _records(world) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (world[2] / "results.jsonl").read_text().splitlines()]


def _worst(prompts: Sequence[Prompt], schema: Mapping[str, Any], cap: int) -> float:
    pricing = bench.parse_pricing(CATALOG, "test/judge")
    assert pricing is not None
    return bench.charged(pricing, [Attempt(bench.prompt_chars(prompts, schema), cap, None)])


def test_a_rejected_judge_reply_is_ledgered_at_its_cost(world):
    code, _ = _run(world, FakePorts(wrong_labels=True))
    assert code == 0
    failed = [r for r in _records(world) if r["kind"] == "score"]
    assert len(failed) == 4
    assert all(r["status"] == "failed" for r in failed)
    assert all(r["cost_usd"] == pytest.approx(0.0001) for r in failed)


def test_an_unknown_reply_cost_is_ledgered_at_the_worst_case(world):
    ports = FakePorts(cost=None)
    _run(world, ports)
    records = _records(world)
    reference = next(r for r in records if r["kind"] == "reference" and r["ordinal"] == 1)
    cap = output_cap(bench._REFERENCE_OUTPUT_WORDS, "low")
    assert reference["cost_usd"] == pytest.approx(
        _worst(ports.kinds("reference")[0], bench.REFERENCE_SCHEMA, cap)
    )
    assert all(r["cost_usd"] > 0 for r in records)


def test_a_truncated_judge_attempt_counts_on_top_of_the_retry(world):
    ports = FakePorts(truncate_reference=True)
    _run(world, ports)
    reference = next(r for r in _records(world) if r["kind"] == "reference" and r["ordinal"] == 1)
    cap = output_cap(bench._REFERENCE_OUTPUT_WORDS, "low")
    truncated = _worst(ports.kinds("truncated")[0], bench.REFERENCE_SCHEMA, cap)
    assert reference["status"] == "ok"
    assert reference["cost_usd"] == pytest.approx(truncated + 0.0001)


def test_a_fatal_error_mid_digest_ledgers_the_calls_already_made(world):
    ports = FakePorts(fatal_at_digest=6)
    code, lines = _run(world, ports)
    assert code == bench.FAILURE_EXIT
    cell = [r for r in _records(world) if r["kind"] == "digest" and r["ordinal"] == 4]
    assert [(r["status"], r["error"]) for r in cell] == [("failed", "FatalError")]
    assert cell[0]["cost_usd"] == pytest.approx(0.0002)
    assert any("stopped: fatal: credits_required" in line for line in lines)
    assert (world[2] / "report.md").exists()


def test_a_session_over_the_judge_context_gets_digests_but_no_judge_calls(world):
    ports = FakePorts()
    code, lines = _run(world, ports, catalog=SMALL_JUDGE)
    assert code == 0
    assert len(ports.kinds("reference")) == 3
    assert len(ports.kinds("score")) == 3
    digested = {r["ordinal"] for r in _records(world) if r["kind"] == "digest"}
    assert digested == {1, 2, 3, 4}
    assert any(line.startswith("warning: #4 exceeds the judge's 128,000-token") for line in lines)
    assert "Skipped: judging #4 (exceeds the judge's context)" in lines


def test_exclude_oversize_selects_only_sessions_within_the_window(world):
    root, reg, _ = world
    from ringleader import registry

    window = chunk_chars(None)
    samples, oversize = bench.select_sessions(
        registry.load_registry(reg), root, 4, window, include_oversize=False
    )
    assert not oversize
    assert [s.bucket for s in samples] == ["1/4", "2/4", "3/4", "4/4"]
    assert max(len(s.text) for s in samples) <= window
    _, lines = _run(world, FakePorts(), "--dry-run", "--exclude-oversize")
    assert "4 sessions selected; none exceeds the 256,000-char chunk window" in lines


def test_a_judge_that_is_also_a_grid_model_is_warned_about(world):
    root, reg, _ = world
    lines: list[str] = []
    bench.main(
        ["--models", "test/a", "--judge", "test/a", "--registry", str(reg), "--dry-run"],
        catalog=lambda: CATALOG,
        root=root,
        say=lines.append,
    )
    assert "warning: the judge test/a would grade its own digests (also in the grid)" in lines


def test_a_partial_last_ledger_line_is_dropped_so_the_run_can_resume(tmp_path):
    path = tmp_path / "results.jsonl"
    path.write_text('{"kind": "reference", "cost_usd": 0.5}\n{"kind": "dig', encoding="utf-8")
    ledger = bench.Ledger.open(path)
    assert ledger.records == [{"kind": "reference", "cost_usd": 0.5}]
    ledger.append({"kind": "digest", "cost_usd": 0.25})
    assert bench.Ledger.open(path).spent == pytest.approx(0.75)


class _FlakyPort:
    def __init__(self, failures: int, retry_after: float | None) -> None:
        self.failures = failures
        self.retry_after = retry_after

    def __call__(
        self,
        prompts: Sequence[Prompt],
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
    ) -> Reply:
        if self.failures:
            self.failures -= 1
            raise TransientError("busy", retry_after=self.retry_after, code="rate_limited")
        return Reply("{}", "test/judge", 10, 10, 0, 0.0001, {"ok": True})


def test_a_transient_judge_error_waits_for_its_retry_after_then_retries():
    sleeps: list[float] = []
    attempts: list[Attempt] = []
    parsed, _elapsed = bench.judge_call(
        _FlakyPort(1, 7.0),
        [Prompt("user", "x")],
        {},
        100,
        sleeps.append,
        attempts.append,
    )
    assert parsed == {"ok": True}
    assert sleeps == [7.0]
    assert [a.reply is None for a in attempts] == [True, False]


def test_transient_judge_errors_give_up_after_the_retry_cap():
    sleeps: list[float] = []
    with pytest.raises(bench.JudgeFailure, match="rate_limited"):
        bench.judge_call(
            _FlakyPort(MAX_TRANSIENT_RETRIES + 1, 7.0),
            [Prompt("user", "x")],
            {},
            100,
            sleeps.append,
            lambda _a: None,
        )
    assert sleeps == [7.0] * MAX_TRANSIENT_RETRIES
