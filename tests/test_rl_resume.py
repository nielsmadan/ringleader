from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from ringleader import export, paths, resume, scanner, slug
from ringleader.commands import resume as resume_cmd
from ringleader.config import Config, save_config
from ringleader.launchers import Launcher
from ringleader.picker.app import Choice
from ringleader.portability.capabilities import RunRequest
from ringleader.portability.model import Identity
from ringleader.portability.native_resume import ConversionFailure, NativeResume
from ringleader.presence import PresenceUnavailable
from ringleader.resume import Scope
from ringleader.sources.claude_code import ClaudeCodeSource

TURNS = [
    {"type": "user", "message": {"role": "user", "content": "fix the login bug"}},
    {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "on it"}]},
    },
]

RESUME_ARGV = {
    "claude-code": ("claude", "--resume", "aaa111"),
    "codex": ("codex", "resume", "aaa111"),
    "opencode": ("opencode", "--session", "aaa111"),
    "pi": ("pi", "--session", "aaa111"),
}

HANDOFF_PREFIX = {
    "codex": ("codex",),
    "opencode": ("opencode", "--prompt"),
    "pi": ("pi", "--"),
}


class Runner:
    """Stands in for the chdir+exec runner, so a test can read what would have run."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], str]] = []

    def __call__(self, argv, cwd) -> int:
        self.calls.append((tuple(argv), cwd))
        return 0

    @property
    def argv(self) -> tuple[str, ...]:
        return self.calls[0][0]

    @property
    def cwd(self) -> str:
        return self.calls[0][1]


class Picker:
    """Stands in for the TUI. `scans` is what its background refresh persists before it
    returns, which is how the registry moves on under the command's feet."""

    def __init__(self, choice: Choice | None = None, *, scans: list[dict] | None = None) -> None:
        self.choice = choice
        self.scans = scans
        self.calls: list[dict] = []

    def __call__(self, registry_path, cwd, scope, query, target) -> Choice | None:
        self.calls.append(
            {
                "registry": registry_path,
                "cwd": cwd,
                "scope": scope,
                "query": query,
                "target": target,
            }
        )
        if self.scans is not None:
            _rewrite(registry_path, self.scans)
        return self.choice


class Rescanner:
    """Stands in for `refresh.auto_refresh`, so no test scans the real machine."""

    def __init__(self, threads: list[dict] | None = None) -> None:
        self.threads = threads
        self.calls: list[str] = []

    def __call__(self, registry_path, now_iso) -> tuple[dict, str | None]:
        self.calls.append(registry_path)
        if self.threads is not None:
            _rewrite(registry_path, self.threads)
        return json.loads(Path(registry_path).read_text(encoding="utf-8")), None


class Rescoper:
    """Stands in for `refresh.scoped_refresh`: `threads` is what the scope rescan finds, and
    `full` whether it had to scan everything to find it."""

    def __init__(self, threads: list[dict] | None = None, *, full: bool = False) -> None:
        self.threads = threads
        self.full = full
        self.calls: list[tuple[str, str, Scope]] = []

    def __call__(self, registry_path, now_iso, cwd, scope) -> tuple[dict, bool]:
        self.calls.append((registry_path, cwd, scope))
        if self.threads is not None:
            _rewrite(registry_path, self.threads)
        return json.loads(Path(registry_path).read_text(encoding="utf-8")), self.full


UNSTUBBED = object()  # leaves cmd_resume its own scoped refresh


def test_last_reports_each_stage_before_doing_the_work(tmp_path, monkeypatch, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    monkeypatch.chdir(thread["project"])

    def scan(registry_path, now_iso, cwd, scope):
        output = capsys.readouterr().err
        assert "Loading session registry…" in output
        assert f"Refreshing sessions in {cwd}…" in output
        return Rescoper()(registry_path, now_iso, cwd, scope)

    def probe():
        output = capsys.readouterr().err
        assert "Refresh finished in " in output
        assert "Checking whether the session is already running…" in output
        return frozenset()

    def launch(argv, cwd):
        output = capsys.readouterr().err
        assert "Launching claude --resume aaa111 (ringleader took " in output
        return 0

    assert _run(["--last", "--registry", reg], scoper=scan, presence=probe, runner=launch) == 0


def installed(binary: str) -> str:
    return f"/opt/bin/{binary}"


def missing(binary: str) -> None:
    return None


def _run(  # noqa: PLR0913 -- one keyword per seam cmd_resume exposes
    argv, *, runner=None, picker=None, which=installed, refresher=None, scoper=None, presence=None
) -> int:
    return resume_cmd.cmd_resume(
        argv,
        runner=runner or Runner(),
        picker=picker or Picker(),
        which=which,
        refresher=refresher or Rescanner(),
        scoper=None if scoper is UNSTUBBED else (scoper or Rescoper()),
        presence=presence or frozenset,
    )


def _session(
    tmp_path: Path,
    sid: str,
    *,
    source: str = "claude-code",
    project: Path | None = None,
    stored_for: Path | None = None,
    records=TURNS,
    **fields,
) -> dict:
    """A registry thread whose project directory and transcript both exist on disk.

    `stored_for` files the transcript under another directory's Claude slug, which is
    what a session that cd'd away looks like."""
    project = tmp_path / "work" / "api" if project is None else project
    project.mkdir(parents=True, exist_ok=True)
    store = tmp_path / "store" / slug.slugify(str(stored_for or project))
    store.mkdir(parents=True, exist_ok=True)
    transcript = store / f"{sid}.jsonl"
    transcript.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    thread = {
        "sessionId": sid,
        "source": source,
        "file": str(transcript),
        "project": str(project),
        "title": f"session {sid}",
        "mtime": "2026-09-01T00:00:00+00:00",
        "status": "unfinished",
        "decision": None,
    }
    thread.update(fields)
    return thread


def _registry(tmp_path: Path, *threads: dict, archived: list[dict] | None = None) -> str:
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": list(threads),
                "archived": list(archived or []),
                "deleted": [],
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def _rewrite(registry_path, threads: list[dict]) -> None:
    path = Path(registry_path)
    reg = json.loads(path.read_text(encoding="utf-8")) | {"threads": list(threads)}
    path.write_text(json.dumps(reg), encoding="utf-8")


def _handoffs() -> list[Path]:
    directory = paths.handoffs_dir()
    return sorted(directory.iterdir()) if directory.is_dir() else []


# --- resuming with the session's own agent -----------------------------------


@pytest.mark.parametrize("source", sorted(RESUME_ARGV))
def test_a_same_agent_resume_runs_that_agents_own_resume_argv(tmp_path, source):
    thread = _session(tmp_path, "aaa111", source=source)
    reg = _registry(tmp_path, thread)
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 0
    assert runner.argv == RESUME_ARGV[source]


def test_the_runner_is_given_the_directory_the_session_was_launched_in(tmp_path):
    project = tmp_path / "work" / "api"
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", project=project))
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 0
    assert runner.cwd == str(project)


def test_a_drifted_claude_session_is_launched_where_its_transcript_is_filed(tmp_path):
    """The transcript sits under the slug of /work/api while the session recorded
    /work/api/sub, so only the sibling's undrifted record says where to start."""
    launched = tmp_path / "work" / "api"
    drifted_to = launched / "sub"
    drifted_to.mkdir(parents=True, exist_ok=True)
    drifted = _session(tmp_path, "aaa111", project=drifted_to, stored_for=launched)
    sibling = _session(tmp_path, "bbb222", project=launched)
    reg = _registry(tmp_path, drifted, sibling)
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 0
    assert runner.cwd == str(launched)
    assert drifted["project"] == str(drifted_to)


def test_the_picker_path_launches_where_the_list_the_picker_returned_says(tmp_path):
    """Textual cancels the picker's scan worker without joining its thread, so the sibling
    that recovers the drift can still be missing from the registry on disk."""
    launched = tmp_path / "work" / "api"
    drifted_to = launched / "sub"
    drifted_to.mkdir(parents=True, exist_ok=True)
    drifted = _session(tmp_path, "aaa111", project=drifted_to, stored_for=launched)
    sibling = _session(tmp_path, "bbb222", project=launched)
    reg = _registry(tmp_path, drifted)
    picker = Picker(Choice(thread=drifted, target="claude-code", threads=(drifted, sibling)))
    runner = Runner()

    assert _run(["--all", "--registry", reg], runner=runner, picker=picker) == 0
    assert runner.cwd == str(launched)
    assert json.loads(Path(reg).read_text(encoding="utf-8"))["threads"] == [drifted]


def test_the_picker_path_falls_back_to_the_registry_on_disk_for_its_thread_list(tmp_path):
    """A choice that carries no list — the picker quit before its scan landed — still has
    the sibling to find, and the registry on disk is the only other place to look."""
    launched = tmp_path / "work" / "api"
    drifted_to = launched / "sub"
    drifted_to.mkdir(parents=True, exist_ok=True)
    drifted = _session(tmp_path, "aaa111", project=drifted_to, stored_for=launched)
    sibling = _session(tmp_path, "bbb222", project=launched)
    reg = _registry(tmp_path, drifted)
    picker = Picker(Choice(thread=drifted, target="claude-code"), scans=[drifted, sibling])
    runner = Runner()

    assert _run(["--all", "--registry", reg], runner=runner, picker=picker) == 0
    assert runner.cwd == str(launched)


# --- handing off to another agent --------------------------------------------


@pytest.mark.parametrize("target", sorted(HANDOFF_PREFIX))
def test_a_handoff_launches_the_target_agent_with_a_prompt_naming_the_transcript(tmp_path, target):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", title=None))
    runner = Runner()

    assert _run(["aaa111", "--to", target, "--markdown", "--registry", reg], runner=runner) == 0
    prefix = HANDOFF_PREFIX[target]
    assert runner.argv[: len(prefix)] == prefix
    assert len(runner.argv) == len(prefix) + 1
    written = _handoffs()[0]
    assert str(written) in runner.argv[-1]
    assert "claude" in runner.argv[-1]


def test_a_handoff_writes_the_rendered_conversation_under_the_handoffs_directory(tmp_path):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg]) == 0
    written = _handoffs()
    assert len(written) == 1
    assert written[0].parent == paths.handoffs_dir()
    assert written[0].name.startswith("aaa111-")
    assert written[0].suffix == ".md"
    assert written[0].read_text(encoding="utf-8") == export.render_conversation(thread)
    assert "fix the login bug" in written[0].read_text(encoding="utf-8")


def test_a_handoff_leaves_the_source_sessions_registry_record_as_it_was(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    before = Path(reg).read_text(encoding="utf-8")

    assert _run(["aaa111", "--to", "pi", "--markdown", "--registry", reg]) == 0
    assert Path(reg).read_text(encoding="utf-8") == before


# --- --dry-run ----------------------------------------------------------------


def test_dry_run_prints_the_launch_directory_and_argv_and_launches_nothing(tmp_path, capsys):
    project = tmp_path / "work" / "api"
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", project=project))
    runner = Runner()
    here = os.getcwd()

    assert _run(["aaa111", "--dry-run", "--registry", reg], runner=runner) == 0
    out = capsys.readouterr().out
    assert str(project) in out
    assert "claude --resume aaa111" in out
    assert runner.calls == []
    assert os.getcwd() == here


def test_a_dry_run_handoff_names_the_transcript_it_would_write_but_writes_none(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert (
        _run(
            ["aaa111", "--to", "codex", "--markdown", "--dry-run", "--registry", reg], runner=runner
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "would write:" in out
    assert str(paths.handoffs_dir()) in out
    assert _handoffs() == []
    assert runner.calls == []


def test_a_dry_run_reports_a_missing_binary_as_a_note_and_still_prints_the_argv(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert (
        _run(
            ["aaa111", "--to", "codex", "--markdown", "--dry-run", "--registry", reg],
            runner=runner,
            which=missing,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "codex is not installed" in out
    assert "argv: codex " in out
    assert runner.calls == []


# --- --to ----------------------------------------------------------------------


def test_to_is_handed_to_the_picker_so_it_never_asks_which_agent(tmp_path):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="pi"))
    runner = Runner()

    assert (
        _run(["--all", "--to", "pi", "--markdown", "--registry", reg], runner=runner, picker=picker)
        == 0
    )
    assert picker.calls[0]["target"] == "pi"
    assert runner.argv[0] == "pi"


def test_the_picker_decides_the_agent_when_no_to_flag_names_one(tmp_path):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="codex"))
    runner = Runner()

    assert _run(["--all", "--markdown", "--registry", reg], runner=runner, picker=picker) == 0
    assert picker.calls[0]["target"] is None
    assert runner.argv[0] == "codex"


def test_to_the_sessions_own_agent_resumes_it_without_writing_a_handoff(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--to", "claude", "--registry", reg], runner=runner) == 0
    assert runner.argv == ("claude", "--resume", "aaa111")
    assert _handoffs() == []


def test_an_unknown_to_agent_reports_the_agents_that_exist(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--to", "emacs", "--registry", reg], runner=runner) == 1
    err = capsys.readouterr().err
    assert "emacs" in err
    for agent in ("claude", "codex", "droid", "opencode", "pi"):
        assert agent in err
    assert runner.calls == []


# --- resolving the query --------------------------------------------------------


def test_a_unique_id_prefix_resumes_without_opening_the_picker(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"), _session(tmp_path, "bbb222"))
    runner, picker = Runner(), Picker()

    assert _run(["aaa1", "--registry", reg], runner=runner, picker=picker) == 0
    assert runner.argv == ("claude", "--resume", "aaa111")
    assert picker.calls == []


def test_an_ambiguous_id_prefix_opens_the_picker(tmp_path):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread, _session(tmp_path, "aaa222"))
    picker = Picker(Choice(thread=thread, target="claude-code"))
    runner = Runner()

    assert _run(["--all", "aaa", "--registry", reg], runner=runner, picker=picker) == 0
    assert picker.calls[0]["query"] == "aaa"
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_a_text_query_opens_the_picker_with_that_filter_already_typed(tmp_path):
    thread = _session(tmp_path, "aaa111", title="fix the login bug")
    reg = _registry(tmp_path, thread, _session(tmp_path, "bbb222"))
    picker = Picker(Choice(thread=thread, target="claude-code"))
    runner = Runner()

    assert _run(["--all", "login", "--registry", reg], runner=runner, picker=picker) == 0
    assert picker.calls[0]["query"] == "login"
    assert picker.calls[0]["scope"] is Scope.ALL
    assert runner.argv == ("claude", "--resume", "aaa111")


@pytest.mark.parametrize(
    ("argv", "opened"),
    [
        (["--all", "--content", "aaa111"], [("aaa111", True)]),
        (["--all"], [("", False)]),
    ],
)
def test_the_picker_searches_transcripts_when_content_asks_even_for_an_exact_id(
    tmp_path, monkeypatch, argv, opened
):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    seen = []

    class FakeApp:
        def __init__(self, *args, query, content, **kwargs):
            seen.append((query, content))

        def run(self):
            return None

    monkeypatch.setattr("ringleader.picker.app.PickerApp", FakeApp)
    assert resume_cmd.cmd_resume([*argv, "--registry", reg], presence=frozenset) == 0
    assert seen == opened


@pytest.mark.parametrize("argv", [["--content"], ["--content", " "], ["--content", "--last"]])
def test_content_needs_a_query_to_search_for(tmp_path, capsys, argv):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    picker = Picker()
    assert _run([*argv, "--registry", reg], picker=picker) == 1
    assert "--content searches transcripts for a query" in capsys.readouterr().err
    assert picker.calls == []


def test_quitting_the_picker_exits_cleanly_without_launching_anything(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["--all", "--registry", reg], runner=runner, picker=Picker(None)) == 0
    assert runner.calls == []


# --- failure paths ---------------------------------------------------------------


def test_a_query_no_scan_can_explain_is_refused_as_stale(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner, picker, rescan = Runner(), Picker(), Rescanner()

    assert (
        _run(["--all", "zzz", "--registry", reg], runner=runner, picker=picker, refresher=rescan)
        == 1
    )
    err = capsys.readouterr().err
    assert "zzz" in err
    assert "even after a fresh scan" in err
    assert "— `rl resume --content --all zzz` searches what was said" in err
    assert rescan.calls == [reg]
    assert runner.calls == []
    assert picker.calls == []


@pytest.mark.parametrize(("flags", "shown"), [([], ""), (["--recursive"], " --recursive")])
def test_the_transcript_hint_keeps_the_scope_it_was_refused_in(tmp_path, capsys, flags, shown):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))

    assert _run([*flags, "zzz", "--registry", reg], refresher=Rescanner()) == 1
    assert f"— `rl resume --content{shown} zzz` searches what was said" in (capsys.readouterr().err)


def test_a_glob_query_no_scan_can_explain_gets_no_transcript_hint(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))

    assert _run(["--all", "zz*", "--registry", reg], refresher=Rescanner()) == 1
    err = capsys.readouterr().err
    assert err.rstrip().endswith("even after a fresh scan")


def test_a_dry_run_with_no_match_does_not_persist_its_scan(tmp_path, monkeypatch):
    reg = _registry(tmp_path)
    persisted = []

    def fake_auto_refresh(registry_path, now_iso, *, persist=True, **_kwargs):
        persisted.append(persist)
        return resume_cmd.registry.load_registry(registry_path), None

    monkeypatch.setattr(resume_cmd.refresh, "auto_refresh", fake_auto_refresh)

    rc = resume_cmd.cmd_resume(
        ["zzz", "--registry", reg, "--dry-run"],
        runner=Runner(),
        picker=Picker(),
        which=installed,
        presence=frozenset,
    )

    assert rc == 1
    assert persisted == [False]


@pytest.mark.parametrize("dry_run", [False, True])
def test_interactive_picker_receives_the_scan_persistence_setting(tmp_path, monkeypatch, dry_run):
    reg = _registry(tmp_path)
    persisted = []

    class FakeApp:
        def __init__(self, *args, persist, **kwargs):
            persisted.append(persist)

        def run(self):
            return None

    monkeypatch.setattr("ringleader.picker.app.PickerApp", FakeApp)
    flags = ["--dry-run"] if dry_run else []
    assert resume_cmd.cmd_resume(["--registry", reg, *flags]) == 0
    assert persisted == [not dry_run]


def test_a_query_the_registry_already_answers_opens_the_picker_without_scanning(tmp_path):
    """Opening instantly is the feature: only a query nothing answers pays for a scan."""
    thread = _session(tmp_path, "aaa111", title="fix the login bug")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="claude-code"))
    rescan = Rescanner()

    assert _run(["--all", "login", "--registry", reg], picker=picker, refresher=rescan) == 0
    assert picker.calls[0]["query"] == "login"
    assert rescan.calls == []


def test_an_id_that_resolves_outright_resumes_without_scanning(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner, rescan = Runner(), Rescanner()

    assert _run(["aaa111", "--registry", reg], runner=runner, refresher=rescan) == 0
    assert runner.argv == ("claude", "--resume", "aaa111")
    assert rescan.calls == []


def test_an_id_the_registry_learns_only_on_the_rescan_still_resumes(tmp_path):
    fresh = _session(tmp_path, "ccc333")
    reg = _registry(tmp_path)
    runner, picker = Runner(), Picker()
    rescan = Rescanner([fresh])

    assert _run(["ccc333", "--registry", reg], runner=runner, picker=picker, refresher=rescan) == 0
    assert runner.argv == ("claude", "--resume", "ccc333")
    assert picker.calls == []


class FailingPicker:
    def __call__(self, *_args) -> None:
        pytest.fail("the picker must not open for a qualified id")


def test_a_qualified_id_resumes_without_the_picker(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"), _session(tmp_path, "bbb222"))
    runner = Runner()

    assert (
        _run(
            ["claude-code:aaa111", "--dry-run", "--registry", reg],
            runner=runner,
            picker=FailingPicker(),
        )
        == 0
    )
    assert "claude --resume aaa111" in capsys.readouterr().out
    assert runner.calls == []


@pytest.mark.parametrize("query", ["claude-code:does-not-exist", "codex:does-not-exist"])
def test_an_unknown_qualified_id_scans_once_then_refuses(tmp_path, capsys, query):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    rescan = Rescanner()

    assert (
        _run([query, "--dry-run", "--registry", reg], picker=FailingPicker(), refresher=rescan) != 0
    )
    assert capsys.readouterr().err == (
        f"rl-resume: no session matches '{query}' on this machine, even after a fresh scan\n"
    )
    assert rescan.calls == [reg]


def test_an_archived_id_names_the_command_that_brings_it_back(tmp_path, capsys):
    reg = _registry(tmp_path, archived=[{"sessionId": "zzz999"}])
    runner, picker, rescan = Runner(), Picker(), Rescanner()

    assert _run(["zzz999", "--registry", reg], runner=runner, picker=picker, refresher=rescan) == 1
    err = capsys.readouterr().err
    assert "rl session unarchive zzz999" in err
    assert rescan.calls == []
    assert runner.calls == []
    assert picker.calls == []


def test_an_empty_scope_opens_the_picker_so_its_own_scan_can_fill_it(tmp_path):
    reg = _registry(tmp_path)
    runner, picker = Runner(), Picker()

    assert _run(["--registry", reg], runner=runner, picker=picker) == 0
    assert len(picker.calls) == 1
    assert picker.calls[0]["scope"] is Scope.CWD
    assert runner.calls == []


def test_a_session_with_no_recorded_directory_cannot_be_resumed(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111") | {"project": None})
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 1
    assert "aaa111" in capsys.readouterr().err
    assert runner.calls == []


def test_a_launch_directory_that_is_gone_is_reported_before_anything_runs(tmp_path, capsys):
    thread = _session(tmp_path, "aaa111", project=tmp_path / "work" / "gone")
    Path(thread["project"]).rmdir()
    reg = _registry(tmp_path, thread)
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 1
    assert thread["project"] in capsys.readouterr().err
    assert runner.calls == []


def test_a_source_that_cannot_be_relaunched_points_at_the_handoff_that_works(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source="mystery"))
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 1
    err = capsys.readouterr().err
    assert "mystery" in err
    assert "--to <agent>" in err
    assert runner.calls == []


def test_a_session_from_an_unrelaunchable_source_can_still_be_handed_off(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source="mystery"))
    runner = Runner()

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[0] == "codex"


def test_an_agent_binary_that_is_not_on_path_is_reported_instead_of_being_exec(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--to", "codex", "--registry", reg], runner=runner, which=missing) == 1
    assert "codex is not installed" in capsys.readouterr().err
    assert runner.calls == []
    assert _handoffs() == []


def test_a_missing_binary_for_the_sessions_own_agent_is_reported(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner, which=missing) == 1
    assert "claude is not installed" in capsys.readouterr().err
    assert runner.calls == []


def test_a_handoff_of_an_unreadable_conversation_is_reported(tmp_path, capsys):
    thread = _session(tmp_path, "aaa111")
    Path(thread["file"]).unlink()
    reg = _registry(tmp_path, thread)
    runner = Runner()

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg], runner=runner) == 1
    assert "aaa111" in capsys.readouterr().err
    assert runner.calls == []
    assert _handoffs() == []


def test_a_handoff_of_an_empty_conversation_is_reported(tmp_path, capsys):
    records = [{"type": "custom-title", "customTitle": "x"}]
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", records=records))
    runner = Runner()

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg], runner=runner) == 1
    assert "empty" in capsys.readouterr().err
    assert runner.calls == []
    assert _handoffs() == []


# --- what the handoff file is ---------------------------------------------------


def test_a_handoff_transcript_is_written_readable_only_by_its_owner(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg]) == 0
    assert _handoffs()[0].stat().st_mode & 0o777 == 0o600


def test_two_handoffs_of_one_session_in_the_same_second_are_two_files(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg]) == 0
    assert _run(["aaa111", "--to", "pi", "--markdown", "--registry", reg]) == 0
    assert len(_handoffs()) == 2


def test_a_handoff_prompt_names_the_agent_the_session_came_from(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source="codex"))
    runner = Runner()

    assert _run(["aaa111", "--to", "pi", "--markdown", "--registry", reg], runner=runner) == 0
    assert "a codex session" in runner.argv[-1]


def test_a_handoff_to_claude_launches_claude_with_the_prompt_as_its_only_argument(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source="codex", title=None))
    runner = Runner()

    assert _run(["aaa111", "--to", "claude", "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[0] == "claude"
    assert len(runner.argv) == 2
    assert str(_handoffs()[0]) in runner.argv[-1]


@pytest.mark.parametrize(
    ("source", "target", "expected_prefix"),
    [
        ("codex", "claude", ("claude", "--name", "foo-bar-claude")),
        ("claude-code", "pi", ("pi", "--name", "foo-bar-pi", "--")),
        ("claude-code", "codex", ("codex",)),
        ("claude-code", "opencode", ("opencode", "--prompt")),
    ],
)
def test_a_handoff_of_a_named_session_appends_the_target_agent_name(
    tmp_path, source, target, expected_prefix
):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source=source, title="foo-bar"))
    runner = Runner()

    assert _run(["aaa111", "--to", target, "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[: len(expected_prefix)] == expected_prefix
    assert len(runner.argv) == len(expected_prefix) + 1
    assert str(_handoffs()[0]) in runner.argv[-1]


def test_a_handoff_prompt_carries_a_hostile_session_name_through_verbatim(tmp_path):
    title = 'we"re; rm -rf $HOME `id`\nsecond line'
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", title=title))
    runner = Runner()

    assert _run(["aaa111", "--to", "pi", "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[:4] == (
        "pi",
        "--name",
        'we"re; rm -rf $HOME `id` second line-pi',
        "--",
    )
    assert len(runner.argv) == 5
    assert 'we"re; rm -rf $HOME `id`' in runner.argv[-1]
    assert "second line" in runner.argv[-1]


def test_a_same_agent_resume_leaves_the_registry_record_as_it_was(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    before = Path(reg).read_text(encoding="utf-8")

    assert _run(["aaa111", "--registry", reg]) == 0
    assert Path(reg).read_text(encoding="utf-8") == before


# --- scope and the picker's arguments -------------------------------------------


def test_recursive_opens_the_picker_over_the_whole_directory_tree(tmp_path):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="claude-code"))

    assert _run(["--recursive", "--registry", reg], picker=picker) == 0
    assert picker.calls[0]["scope"] is Scope.RECURSIVE


def test_all_and_recursive_cannot_be_asked_for_together(tmp_path):
    reg = _registry(tmp_path)

    with pytest.raises(SystemExit) as raised:
        _run(["--all", "--recursive", "--registry", reg])
    assert raised.value.code == 2


def test_the_picker_is_given_the_registry_path_and_the_directory_rl_was_run_in(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    picker = Picker()

    assert _run(["--all", "--registry", reg], picker=picker) == 0
    assert picker.calls[0]["registry"] == reg
    assert picker.calls[0]["cwd"] == os.getcwd()


def test_two_sessions_sharing_one_id_go_to_the_picker_rather_than_the_first_of_them(tmp_path):
    claude_side = _session(tmp_path, "same11")
    codex_side = _session(tmp_path, "same11", source="codex")
    reg = _registry(tmp_path, claude_side, codex_side)
    picker = Picker(Choice(thread=codex_side, target="codex"))
    runner = Runner()

    assert _run(["--all", "same11", "--registry", reg], runner=runner, picker=picker) == 0
    assert len(picker.calls) == 1
    assert picker.calls[0]["query"] == "same11"
    assert runner.argv == ("codex", "resume", "same11")


def test_importing_the_resume_command_leaves_textual_unimported(tmp_path):
    """The picker costs ~200ms to import, and `rl resume <id>` never opens one."""
    code = "import sys, ringleader.commands.resume; print('textual' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False"


# --- a session that is running right now ------------------------------------------


def _live(agent: str, session_id: str):
    return lambda: frozenset({(agent, session_id)})


def _refuse_to_be_asked(prompt):
    raise AssertionError(f"asked: {prompt}")


def test_resuming_a_session_presence_reports_as_running_asks_before_launching(
    tmp_path, monkeypatch
):
    """Two agents appending to one transcript is not recoverable, and the id path never
    opens the picker that would otherwise have asked."""
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", title="the login work"))
    runner = Runner()

    rc = _run(["aaa111", "--registry", reg], runner=runner, presence=_live("claude", "aaa111"))
    assert rc == 0
    assert "the login work is running right now" in asked[0]
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_declining_the_running_prompt_leaves_the_session_alone(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    rc = _run(["aaa111", "--registry", reg], runner=runner, presence=_live("claude", "aaa111"))
    assert rc == 0
    assert runner.calls == []


def test_a_session_that_is_not_running_is_resumed_without_a_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    rc = _run(["aaa111", "--registry", reg], runner=runner, presence=_live("claude", "bbb222"))
    assert rc == 0
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_handing_a_running_session_to_another_agent_needs_no_prompt(tmp_path, monkeypatch):
    """A handoff starts a new session and leaves the transcript untouched."""
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    rc = _run(
        ["aaa111", "--to", "codex", "--markdown", "--registry", reg],
        runner=runner,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    assert runner.argv[0] == "codex"


def test_to_the_sessions_own_agent_is_guarded_like_any_other_resume(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    rc = _run(
        ["aaa111", "--to", "claude", "--registry", reg],
        runner=runner,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    assert "is running right now" in asked[0]
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_a_presence_probe_that_cannot_answer_resumes_without_a_prompt(tmp_path, monkeypatch):
    """`PresenceUnavailable` means nobody knows, which is not the same as nothing runs;
    either way it must not stand between the user and their session."""
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)

    def unavailable():
        raise PresenceUnavailable("hooklinesinker is not installed")

    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner, presence=unavailable) == 0
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_a_confirmation_the_picker_already_took_is_not_asked_for_again(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="claude-code", confirmed=True))
    runner = Runner()

    rc = _run(
        ["--all", "--registry", reg],
        runner=runner,
        picker=picker,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_the_picker_path_asks_when_the_picker_itself_did_not(tmp_path, monkeypatch):
    """The picker's own presence probe can fail while the command's answers, so the guard
    holds at the exec site whichever route reached it."""
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="claude-code"))
    runner = Runner()

    rc = _run(
        ["--all", "--registry", reg],
        runner=runner,
        picker=picker,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    assert "is running right now" in asked[0]
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_a_dry_run_of_a_running_session_prints_the_plan_without_asking(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    rc = _run(
        ["aaa111", "--dry-run", "--registry", reg],
        runner=runner,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    assert runner.calls == []


# --- how much of an id counts ------------------------------------------------------


def test_a_one_character_query_filters_the_picker_rather_than_resuming(tmp_path):
    """A fragment that short is what a user types to start filtering, and on a small
    registry it is unique often enough to exec into an unrelated directory."""
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="claude-code"))
    runner = Runner()

    assert _run(["--all", "a", "--registry", reg], runner=runner, picker=picker) == 0
    assert picker.calls[0]["query"] == "a"


def test_an_exact_session_id_resumes_however_short_it_is(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "ab"), _session(tmp_path, "abc"))
    runner, picker = Runner(), Picker()

    assert _run(["ab", "--registry", reg], runner=runner, picker=picker) == 0
    assert runner.argv == ("claude", "--resume", "ab")
    assert picker.calls == []


# --- where the handoff transcript lands ---------------------------------------------


def test_a_session_id_shaped_like_a_path_still_writes_inside_the_handoffs_directory():
    """Ids are copied out of transcripts, not minted here, and `handoffs/` is the only
    directory this command may create."""
    written = resume_cmd._handoff_path("../../../escaped")

    assert written.parent == paths.handoffs_dir()
    assert written.name.startswith("escaped-")


def test_the_handoffs_directory_is_created_owner_only(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))

    assert _run(["aaa111", "--to", "codex", "--markdown", "--registry", reg]) == 0
    assert paths.handoffs_dir().stat().st_mode & 0o777 == 0o700


def test_a_missing_binary_is_reported_before_the_transcript_is_rendered(tmp_path, capsys):
    """Both would fail; the cheap check is the one worth doing first."""
    thread = _session(tmp_path, "aaa111")
    Path(thread["file"]).unlink()
    reg = _registry(tmp_path, thread)
    runner = Runner()

    rc = _run(["aaa111", "--to", "codex", "--registry", reg], runner=runner, which=missing)
    assert rc == 1
    assert "codex is not installed" in capsys.readouterr().err
    assert runner.calls == []


# --- --last ------------------------------------------------------------------


def test_last_resumes_the_most_recent_session_without_opening_the_picker(tmp_path, monkeypatch):
    older = _session(tmp_path, "aaa111", mtime="2026-09-01T00:00:00+00:00")
    newer = _session(tmp_path, "bbb222", mtime="2026-09-20T00:00:00+00:00")
    reg = _registry(tmp_path, older, newer)
    runner, picker = Runner(), Picker()
    monkeypatch.chdir(tmp_path / "work" / "api")

    assert _run(["--last", "--registry", reg], runner=runner, picker=picker) == 0
    assert runner.argv == ("claude", "--resume", "bbb222")
    assert picker.calls == []


def test_last_rescans_its_scope_before_choosing(tmp_path, monkeypatch):
    known = _session(tmp_path, "aaa111", source="droid", mtime="2026-09-01T00:00:00+00:00")
    just_left = _session(tmp_path, "bbb222", mtime="2026-09-20T00:00:00+00:00")
    reg = _registry(tmp_path, known)
    runner, rescope, rescan = Runner(), Rescoper([known, just_left]), Rescanner()
    here = tmp_path / "work" / "api"
    monkeypatch.chdir(here)

    assert _run(["--last", "--registry", reg], runner=runner, scoper=rescope, refresher=rescan) == 0
    assert runner.argv == ("claude", "--resume", "bbb222")
    assert rescope.calls == [(reg, str(here), Scope.CWD)]
    assert rescan.calls == []


def test_last_refuses_without_a_second_scan_when_its_rescan_was_already_full(
    tmp_path, monkeypatch, capsys
):
    reg = _registry(tmp_path)
    rescope, rescan = Rescoper([], full=True), Rescanner()
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")

    assert _run(["--last", "--registry", reg], scoper=rescope, refresher=rescan) == 1
    assert "even after a fresh scan" in capsys.readouterr().err
    assert rescan.calls == []


def test_last_finds_the_session_just_left_before_the_registry_has_seen_it(tmp_path, monkeypatch):
    """A droid session, then a claude one, in the same directory, then --last before
    anything had rescanned: it resumed the droid session, the newest the registry knew."""
    here = tmp_path / "work" / "api"
    droid = _session(tmp_path, "aaa111", source="droid", project=here)
    store = ClaudeCodeSource().storage_for(str(here))
    store.mkdir(parents=True)
    record = {
        "sessionId": "bbb222",
        "cwd": str(here),
        "type": "user",
        "message": TURNS[0]["message"],
    }
    (store / "bbb222.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    reg = _registry(tmp_path, droid)
    scanned = json.loads(Path(reg).read_text(encoding="utf-8")) | {
        "sourcesScannedAt": {"claude-code": "2026-09-02T00:00:00+00:00"}
    }
    Path(reg).write_text(json.dumps(scanned), encoding="utf-8")
    runner, rescan = Runner(), Rescanner()
    monkeypatch.chdir(here)

    rc = _run(["--last", "--registry", reg], runner=runner, refresher=rescan, scoper=UNSTUBBED)
    assert rc == 0
    assert runner.argv == ("claude", "--resume", "bbb222")
    assert rescan.calls == []


@pytest.mark.parametrize(
    ("flags", "rescanned"),
    [
        ([], ("here", False, True)),
        (["--recursive"], ("here", True, True)),
        (["--all"], (None, False, True)),
        (["--dry-run"], ("here", False, False)),
    ],
)
def test_last_rescans_the_scope_its_flags_name(tmp_path, monkeypatch, flags, rescanned):
    here = tmp_path / "work" / "api"
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", project=here))
    calls = []

    def fake_scoped_refresh(registry_path, now_iso, *, cwd, recursive, persist=True, **_kw):
        calls.append((cwd, recursive, persist))
        return resume_cmd.registry.load_registry(registry_path), False

    monkeypatch.setattr(resume_cmd.refresh, "scoped_refresh", fake_scoped_refresh)
    monkeypatch.chdir(here)

    rc = _run(["--last", *flags, "--registry", reg], scoper=UNSTUBBED)
    assert rc == 0
    cwd, recursive, persist = rescanned
    assert calls == [(str(here) if cwd else None, recursive, persist)]


def test_last_re_enters_whichever_agent_the_session_belonged_to(tmp_path, monkeypatch):
    """The reason this beats `claude -c`: the most recent session in a directory may
    belong to any agent, and each agent's own shortcut only knows its own."""
    claude = _session(tmp_path, "aaa111", source="claude-code", mtime="2026-09-01T00:00:00+00:00")
    codex = _session(tmp_path, "bbb222", source="codex", mtime="2026-09-20T00:00:00+00:00")
    runner = Runner()
    monkeypatch.chdir(tmp_path / "work" / "api")

    assert _run(["--last", "--registry", _registry(tmp_path, claude, codex)], runner=runner) == 0
    assert runner.argv == ("codex", "resume", "bbb222")


def test_last_obeys_the_scope_flags(tmp_path, monkeypatch):
    here = _session(tmp_path, "aaa111", mtime="2026-09-01T00:00:00+00:00")
    below = _session(
        tmp_path,
        "bbb222",
        project=tmp_path / "work" / "api" / "sub",
        mtime="2026-09-20T00:00:00+00:00",
    )
    reg = _registry(tmp_path, here, below)
    scoped, recursive = Runner(), Runner()
    monkeypatch.chdir(tmp_path / "work" / "api")

    assert _run(["--last", "--registry", reg], runner=scoped) == 0
    assert scoped.argv == ("claude", "--resume", "aaa111")

    assert _run(["--last", "--recursive", "--registry", reg], runner=recursive) == 0
    assert recursive.argv == ("claude", "--resume", "bbb222")


def test_last_hands_the_most_recent_session_to_another_agent(tmp_path, monkeypatch):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()
    monkeypatch.chdir(tmp_path / "work" / "api")

    assert _run(["--last", "--to", "codex", "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[0] == "codex"
    assert len(_handoffs()) == 1


def test_last_scans_once_before_refusing_an_empty_scope(tmp_path, monkeypatch):
    reg = _registry(tmp_path)
    found = _session(tmp_path, "aaa111")
    runner, rescan = Runner(), Rescanner([found])
    monkeypatch.chdir(tmp_path / "work" / "api")

    assert _run(["--last", "--registry", reg], runner=runner, refresher=rescan) == 0
    assert rescan.calls == [reg]
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_last_reports_an_empty_scope_that_survives_a_scan(tmp_path, capsys):
    runner = Runner()
    rc = _run(["--last", "--registry", _registry(tmp_path)], runner=runner, refresher=Rescanner([]))

    assert rc == 1
    assert "even after a fresh scan" in capsys.readouterr().err
    assert runner.calls == []


def test_last_refuses_to_also_take_a_query(tmp_path, capsys):
    runner = Runner()
    rc = _run(["auth", "--last", "--registry", _registry(tmp_path)], runner=runner)

    assert rc == 1
    assert "cannot also take 'auth'" in capsys.readouterr().err
    assert runner.calls == []


# --- native conversion behind --to ------------------------------------------------


class Native:
    """Stands in for `native_resume`, so a test chooses the outcome the command sees."""

    def __init__(self, outcome=None, *, error: Exception | None = None) -> None:
        self.outcome = outcome
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, source, target=None, **options):
        self.calls.append({"source": source, "target": target, **options})
        if self.error is not None:
            raise self.error
        return self.outcome


class Launches:
    def __init__(self) -> None:
        self.requests: list[RunRequest] = []

    def __call__(self, request: RunRequest) -> None:
        self.requests.append(request)


def _request(tmp_path: Path) -> RunRequest:
    return RunRequest(
        ("codex", "resume", "t-1"),
        tmp_path / "work" / "api",
        (("CODEX_HOME", str(tmp_path / "codex-home")), ("HOME", str(tmp_path))),
    )


def _outcome(tmp_path: Path, outcome: str, **fields) -> NativeResume:
    launches = outcome in ("converted", "reused", "forked", "would-convert")
    defaults = {
        "target": Identity("codex", "t-1"),
        "launch": _request(tmp_path) if launches else None,
        "reason": None,
    }
    return NativeResume(outcome, **(defaults | fields))


def _convert(argv, native, *, runner=None, launch=None, presence=None, which=installed) -> int:
    return resume_cmd.cmd_resume(
        argv,
        runner=runner or Runner(),
        picker=Picker(),
        which=which,
        refresher=Rescanner(),
        presence=presence or frozenset,
        native=native,
        launch=launch or Launches(),
    )


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(resume_cmd, "_interactive", lambda: True)


@pytest.fixture
def no_tty(monkeypatch):
    monkeypatch.setattr(resume_cmd, "_interactive", lambda: False)


@pytest.mark.parametrize("outcome", ["converted", "reused", "forked"])
def test_a_native_conversion_execs_the_whole_run_request_environment_included(
    tmp_path, outcome, no_tty
):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native, launches, runner = Native(_outcome(tmp_path, outcome)), Launches(), Runner()

    assert (
        _convert(
            ["aaa111", "--to", "codex", "--registry", reg], native, runner=runner, launch=launches
        )
        == 0
    )
    assert launches.requests == [_request(tmp_path)]
    assert runner.calls == []
    assert _handoffs() == []


def test_an_exec_failure_after_conversion_names_the_retained_target_to_resume(
    tmp_path, capsys, no_tty
):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native = Native(_outcome(tmp_path, "converted", target=Identity("codex", "t-1")))

    def failing_launch(request) -> None:
        raise OSError("no such file or directory")

    rc = _convert(["aaa111", "--to", "codex", "--registry", reg], native, launch=failing_launch)

    assert rc == 1
    err = capsys.readouterr().err
    assert "codex:t-1" in err
    assert "rl resume codex:t-1" in err


def test_the_native_attempt_is_given_the_source_target_and_state_paths(tmp_path, tty):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native = Native(_outcome(tmp_path, "converted"))
    argv = ["aaa111", "--to", "codex", "--registry", reg]
    argv += ["--operations", str(tmp_path / "ops"), "--verified", str(tmp_path / "v.json")]

    assert _convert(argv, native) == 0
    call = native.calls[0]
    assert (call["source"].identity, call["target"]) == (Identity("claude-code", "aaa111"), "codex")
    assert call["registry_path"] == Path(reg)
    assert call["operations_path"] == tmp_path / "ops"
    assert call["verified_path"] == tmp_path / "v.json"
    assert (call["dry_run"], call["allow_verify"]) == (False, True)


def test_a_native_attempt_off_a_terminal_is_not_allowed_to_self_verify(tmp_path, no_tty):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native = Native(_outcome(tmp_path, "converted"))

    assert _convert(["aaa111", "--to", "codex", "--registry", reg], native) == 0
    assert native.calls[0]["allow_verify"] is False


def test_reopening_a_reused_target_that_is_running_asks_first(tmp_path, monkeypatch, no_tty):
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    launches = Launches()

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        Native(_outcome(tmp_path, "reused")),
        launch=launches,
        presence=_live("codex", "t-1"),
    )
    assert rc == 0
    assert asked == ["codex:t-1 is running right now — resume it anyway? [y/N] "]
    assert launches.requests == [_request(tmp_path)]


def test_declining_a_running_reused_target_launches_nothing(tmp_path, monkeypatch, no_tty):
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    launches = Launches()

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        Native(_outcome(tmp_path, "reused")),
        launch=launches,
        presence=_live("codex", "t-1"),
    )
    assert rc == 0
    assert launches.requests == []


def test_converting_a_running_source_asks_before_the_attempt(tmp_path, monkeypatch, no_tty):
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "n")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", title="the login work"))
    native, launches = Native(_outcome(tmp_path, "converted")), Launches()

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        native,
        launch=launches,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    assert asked == [
        "the login work is running right now — convert its current state anyway? [y/N] "
    ]
    assert native.calls == []
    assert launches.requests == []


def test_a_refusal_hands_off_markdown_when_the_user_says_yes(tmp_path, monkeypatch, tty, capsys):
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner, launches = Runner(), Launches()

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        Native(_outcome(tmp_path, "refused", target=None, reason="Unsupported thing")),
        runner=runner,
        launch=launches,
    )
    assert rc == 0
    assert "native conversion to codex refused: Unsupported thing" in capsys.readouterr().err
    assert asked == ["Hand off a Markdown transcript instead? [y/N] "]
    assert runner.argv[0] == "codex"
    assert str(_handoffs()[0]) in runner.argv[-1]
    assert launches.requests == []


def test_a_refusal_the_user_declines_exits_one_with_nothing_launched(
    tmp_path, monkeypatch, tty, capsys
):
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner, launches = Runner(), Launches()

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        Native(_outcome(tmp_path, "refused", target=None, reason="Unsupported thing")),
        runner=runner,
        launch=launches,
    )
    assert rc == 1
    assert capsys.readouterr().err.endswith("not resumed\n")
    assert (runner.calls, launches.requests, _handoffs()) == ([], [], [])


def test_a_refusal_off_a_terminal_exits_one_without_asking(tmp_path, monkeypatch, no_tty, capsys):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        Native(_outcome(tmp_path, "refused", target=None, reason="Unsupported thing")),
        runner=runner,
    )
    assert rc == 1
    assert capsys.readouterr().err == (
        "native conversion to codex refused: Unsupported thing\nnot resumed\n"
    )
    assert (runner.calls, _handoffs()) == ([], [])


def test_a_conversion_failure_exits_one_without_offering_markdown(
    tmp_path, monkeypatch, tty, capsys
):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner, launches = Runner(), Launches()
    failure = ConversionFailure("native conversion to codex failed: boom; transaction abc")

    rc = _convert(
        ["aaa111", "--to", "codex", "--registry", reg],
        Native(error=failure),
        runner=runner,
        launch=launches,
    )
    assert rc == 1
    assert capsys.readouterr().err == (
        "rl-resume: native conversion to codex failed: boom; transaction abc\n"
    )
    assert (runner.calls, launches.requests, _handoffs()) == ([], [], [])


def test_markdown_hands_off_without_a_native_attempt_or_a_question(tmp_path, monkeypatch, tty):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native, runner = Native(_outcome(tmp_path, "converted")), Runner()

    assert (
        _convert(
            ["aaa111", "--to", "codex", "--markdown", "--registry", reg], native, runner=runner
        )
        == 0
    )
    assert native.calls == []
    assert runner.argv[0] == "codex"
    assert len(_handoffs()) == 1


def test_the_same_agent_path_never_attempts_a_conversion(tmp_path):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native, runner = Native(_outcome(tmp_path, "converted")), Runner()

    assert _convert(["aaa111", "--to", "claude", "--registry", reg], native, runner=runner) == 0
    assert native.calls == []
    assert runner.argv == ("claude", "--resume", "aaa111")


def test_the_picker_agent_modal_takes_the_native_path(tmp_path, no_tty):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    native, launches = Native(_outcome(tmp_path, "converted")), Launches()

    rc = resume_cmd.cmd_resume(
        ["--all", "--registry", reg],
        runner=Runner(),
        picker=Picker(Choice(thread=thread, target="codex")),
        which=installed,
        refresher=Rescanner(),
        presence=frozenset,
        native=native,
        launch=launches,
    )
    assert rc == 0
    assert native.calls[0]["target"] == "codex"
    assert launches.requests == [_request(tmp_path)]


@pytest.mark.parametrize(
    ("outcome", "fields", "line"),
    [
        ("would-convert", {}, "native: would convert to codex (new)"),
        ("reused", {}, "native: would reopen codex:t-1 (reused)"),
        (
            "forked",
            {"target": None, "previous": "archived"},
            "native: would fork codex (previous conversion archived)",
        ),
        (
            "would-verify",
            {"target": None, "version": "9.9.9"},
            "native: would self-verify codex 9.9.9, then convert",
        ),
        (
            "refused",
            {"target": None, "reason": "Unsupported thing"},
            "native: refused — Unsupported thing; fallback would ask",
        ),
    ],
)
def test_a_dry_run_prints_the_one_native_line_and_writes_nothing(
    tmp_path, monkeypatch, capsys, outcome, fields, line
):
    monkeypatch.setattr("builtins.input", _refuse_to_be_asked)
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    before = Path(reg).read_text(encoding="utf-8")
    native, runner, launches = Native(_outcome(tmp_path, outcome, **fields)), Runner(), Launches()

    rc = _convert(
        ["aaa111", "--to", "codex", "--dry-run", "--registry", reg],
        native,
        runner=runner,
        launch=launches,
        presence=_live("claude", "aaa111"),
    )
    assert rc == 0
    native_lines = [row.strip() for row in capsys.readouterr().out.splitlines() if "native:" in row]
    assert native_lines == [line]
    assert native.calls[0]["dry_run"] is True
    assert (runner.calls, launches.requests, _handoffs()) == ([], [], [])
    assert Path(reg).read_text(encoding="utf-8") == before


def test_a_dry_run_reused_native_line_names_the_targets_own_launch_directory(tmp_path, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    target_cwd = tmp_path / "other" / "workspace"
    target_cwd.mkdir(parents=True)
    launch = RunRequest(("codex", "resume", "t-1"), target_cwd, ())
    native = Native(_outcome(tmp_path, "reused", target=Identity("codex", "t-1"), launch=launch))

    rc = _convert(["aaa111", "--to", "codex", "--dry-run", "--registry", reg], native)

    assert rc == 0
    out = capsys.readouterr().out
    assert f"directory: {target_cwd}" in out
    assert str(tmp_path / "work" / "api") not in out


FORK_ARGV = {
    "claude-code": ("claude", "--resume", "aaa111", "--fork-session"),
    "codex": ("codex", "fork", "aaa111"),
    "droid": ("droid", "resume", "aaa111", "--fork"),
    "opencode": ("opencode", "--session", "aaa111", "--fork"),
    "pi": ("pi", "--fork", "aaa111"),
}


@pytest.mark.parametrize("source", sorted(FORK_ARGV))
def test_picker_fork_launches_native_command_each_time_preserving_source(
    tmp_path, source, monkeypatch
):
    thread = _session(tmp_path, "aaa111", source=source)
    reg = _registry(tmp_path, thread)
    original = Path(thread["file"]).read_bytes()
    original_registry = Path(reg).read_bytes()
    runner = Runner()
    picker = Picker(Choice(thread, source, action="fork"))
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("fork must not ask to reopen"))
    live_agent = "claude" if source == "claude-code" else source
    for _ in range(2):
        assert (
            _run(
                ["--registry", reg],
                runner=runner,
                picker=picker,
                presence=lambda: frozenset({(live_agent, "aaa111")}),
            )
            == 0
        )
    assert runner.calls == [(FORK_ARGV[source], thread["project"])] * 2
    assert Path(thread["file"]).read_bytes() == original
    assert Path(reg).read_bytes() == original_registry


@pytest.mark.parametrize("source", sorted(FORK_ARGV))
def test_picker_fork_dry_run_reports_command_without_launching(tmp_path, source, capsys):
    thread = _session(tmp_path, "aaa111", source=source)
    reg = _registry(tmp_path, thread)
    runner = Runner()
    assert (
        _run(
            ["--registry", reg, "--dry-run"],
            runner=runner,
            picker=Picker(Choice(thread, source, action="fork")),
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "argv: " + " ".join(FORK_ARGV[source]) in output
    assert f"directory: {thread['project']}" in output
    assert runner.calls == []


@pytest.mark.parametrize("problem", ["binary", "directory"])
def test_picker_fork_refuses_missing_launch_requirements(tmp_path, problem, capsys):
    thread = _session(tmp_path, "aaa111", source="codex")
    if problem == "directory":
        thread["project"] = str(tmp_path / "missing-workspace")
    reg = _registry(tmp_path, thread)
    runner = Runner()
    assert (
        _run(
            ["--registry", reg],
            runner=runner,
            picker=Picker(Choice(thread, "codex", action="fork")),
            which=missing if problem == "binary" else installed,
        )
        == 1
    )
    expected = "codex is not installed" if problem == "binary" else "no longer exists"
    assert expected in capsys.readouterr().err
    assert runner.calls == []


def test_last_fork_forks_the_most_recent_session_without_asking(tmp_path, monkeypatch):
    older = _session(tmp_path, "aaa111", mtime="2026-09-01T00:00:00+00:00")
    newer = _session(tmp_path, "bbb222", mtime="2026-09-20T00:00:00+00:00")
    reg = _registry(tmp_path, older, newer)
    runner, picker = Runner(), Picker()
    monkeypatch.chdir(tmp_path / "work" / "api")
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("fork must not ask to reopen"))

    rc = _run(
        ["--last", "--fork", "--registry", reg],
        runner=runner,
        picker=picker,
        presence=lambda: frozenset({("claude", "bbb222")}),
    )

    assert rc == 0
    assert runner.argv == (
        "claude",
        "--resume",
        "bbb222",
        "--fork-session",
        "--name",
        "session bbb222-fork-1",
    )
    assert picker.calls == []


def test_fork_numbers_past_the_forks_the_registry_already_holds(tmp_path):
    source = _session(tmp_path, "aaa111", source="pi")
    source["title"] = "foo-fork-1"
    sibling = _session(tmp_path, "bbb222", source="pi")
    sibling["title"] = "foo-fork-2"
    reg = _registry(tmp_path, source, sibling)
    runner = Runner()

    assert _run(["aaa111", "--fork", "--registry", reg], runner=runner) == 0
    assert runner.argv == ("pi", "--fork", "aaa111", "--name", "foo-fork-3")


def test_fork_of_an_agent_that_cannot_name_one_launches_unnamed(tmp_path):
    thread = _session(tmp_path, "aaa111", source="codex")
    reg = _registry(tmp_path, thread)
    runner = Runner()

    assert _run(["aaa111", "--fork", "--registry", reg], runner=runner) == 0
    assert runner.argv == FORK_ARGV["codex"]


def test_a_fork_named_in_the_picker_launches_under_that_name(tmp_path):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    runner = Runner()
    picker = Picker(Choice(thread, "claude-code", action="fork", name="spike"))

    assert _run(["--registry", reg], runner=runner, picker=picker) == 0
    assert runner.argv == ("claude", "--resume", "aaa111", "--fork-session", "--name", "spike")


def test_fork_flag_forks_whatever_the_picker_returns(tmp_path):
    thread = _session(tmp_path, "aaa111", source="codex")
    reg = _registry(tmp_path, thread)
    runner = Runner()

    rc = _run(["--fork", "--registry", reg], runner=runner, picker=Picker(Choice(thread, "codex")))

    assert rc == 0
    assert runner.argv == FORK_ARGV["codex"]


def test_fork_flag_dry_run_reports_the_fork_command(tmp_path, capsys):
    thread = _session(tmp_path, "aaa111", source="pi")
    reg = _registry(tmp_path, thread)
    runner = Runner()

    assert _run(["aaa111", "--fork", "--dry-run", "--registry", reg], runner=runner) == 0
    assert "argv: pi --fork aaa111 --name 'session aaa111-fork-1'" in capsys.readouterr().out
    assert runner.calls == []


@pytest.mark.parametrize("conflict", [["--to", "pi"], ["--markdown"]])
def test_fork_incompatible_flags_refuse_before_picker(conflict, capsys):
    picker = Picker()
    assert _run(["--fork", *conflict], picker=picker) == 1
    assert "--fork forks in the original agent" in capsys.readouterr().err
    assert picker.calls == []


def test_fork_and_worktree_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit) as exit_:
        _run(["--fork", "--worktree"], picker=Picker())
    assert exit_.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_a_qualified_archived_id_names_the_command_that_brings_it_back(tmp_path, capsys):
    reg = _registry(tmp_path, archived=[{"sessionId": "zzz999"}])
    runner, picker, rescan = Runner(), Picker(), Rescanner()

    args = ["claude-code:zzz999", "--registry", reg]
    assert _run(args, runner=runner, picker=picker, refresher=rescan) == 1
    assert "rl session unarchive zzz999" in capsys.readouterr().err
    assert rescan.calls == []
    assert runner.calls == []


@pytest.mark.parametrize("via_picker", [False, True])
def test_worktree_action_delegates_fork_without_presence(tmp_path, monkeypatch, via_picker):
    from ringleader import worktrees

    thread = _session(tmp_path, "aaa111", source="codex")
    reg = _registry(tmp_path, thread)
    value = worktrees.WorktreePlan(
        scanner.source_by_name("codex"),
        "aaa111",
        Path(thread["project"]),
        ("codex", "fork", "aaa111", "--worktree"),
        "codex",
    )
    monkeypatch.setattr(worktrees, "plan", lambda *_, **__: value)
    monkeypatch.setattr(
        worktrees, "prepare", lambda _: worktrees.PreparedWorktree(value.argv, value.cwd)
    )
    runner = Runner()
    picker = Picker(Choice(thread, "codex", action="worktree"))
    args = [] if via_picker else ["aaa111", "--worktree"]
    assert (
        _run(
            [*args, "--registry", reg],
            runner=runner,
            picker=picker,
            presence=lambda: pytest.fail("fork must not probe presence"),
        )
        == 0
    )
    assert runner.argv == ("codex", "fork", "aaa111", "--worktree")
    assert runner.cwd == thread["project"]


@pytest.mark.parametrize("conflict", [["--to", "pi"], ["--markdown"]])
def test_worktree_incompatible_flags_refuse_before_picker(conflict, capsys):
    picker = Picker()
    assert _run(["--worktree", *conflict], picker=picker) == 1
    assert "cannot be combined" in capsys.readouterr().err
    assert picker.calls == []


def test_opencode_worktree_fork_is_registered_for_immediate_resume(tmp_path, monkeypatch):
    from ringleader import worktrees

    thread = _session(tmp_path, "aaa111", source="opencode", messageCount=8)
    reg = _registry(tmp_path, thread)
    destination = tmp_path / "worktree"
    destination.mkdir()
    value = worktrees.WorktreePlan(
        scanner.source_by_name("opencode"),
        "aaa111",
        Path(thread["project"]),
        ("opencode", "--session", "aaa111"),
        "opencode",
    )
    monkeypatch.setattr(worktrees, "plan", lambda *_, **__: value)
    monkeypatch.setattr(
        worktrees,
        "prepare",
        lambda _: worktrees.PreparedWorktree(
            ("opencode", "--session", "fork111"), destination, "fork111"
        ),
    )
    assert _run(["aaa111", "--worktree", "--registry", reg]) == 0
    stored = json.loads(Path(reg).read_text())
    assert {t["sessionId"] for t in stored["threads"]} == {"aaa111", "fork111"}
    fork = next(t for t in stored["threads"] if t["sessionId"] == "fork111")
    assert fork["project"] == str(destination)
    assert fork["messageCount"] == 8
    runner = Runner()
    assert _run(["fork111", "--registry", reg], runner=runner) == 0
    assert (runner.argv, runner.cwd) == (("opencode", "--session", "fork111"), str(destination))


@pytest.mark.parametrize("source", ["pi", "opencode"])
def test_worktree_dry_run_does_not_create_or_launch(tmp_path, monkeypatch, capsys, source):
    from ringleader import worktrees

    thread = _session(tmp_path, "aaa111", source=source)
    root = thread["project"]
    subprocess.run(["git", "init", root], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            root,
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
        capture_output=True,
    )
    reg = _registry(tmp_path, thread)
    before = Path(reg).read_bytes()
    inventory = subprocess.check_output(["git", "-C", root, "worktree", "list", "--porcelain"])
    monkeypatch.setattr(
        worktrees, "prepare", lambda _: pytest.fail("dry-run must not prepare native resources")
    )
    runner = Runner()
    assert _run(["aaa111", "--worktree", "--dry-run", "--registry", reg], runner=runner) == 0
    out = capsys.readouterr().out
    assert "no worktree or session created" in out
    assert (
        "API: worktree.create" if source == "opencode" else "local changes are not copied"
    ) in out
    assert Path(reg).read_bytes() == before
    assert (
        subprocess.check_output(["git", "-C", root, "worktree", "list", "--porcelain"]) == inventory
    )
    assert runner.calls == []


@pytest.mark.parametrize("action", ["fork", "worktree"])
def test_a_cursor_session_cannot_be_forked(tmp_path, action):
    thread = {"sessionId": "c1", "source": "cursor", "project": str(tmp_path)}
    pick = resume_cmd._Pick(thread, [thread], "cursor", action=action)
    with pytest.raises(resume_cmd._Abort, match="cursor cannot fork a session"):
        resume_cmd._plan(pick, "cursor", str(tmp_path))


def test_a_cursor_session_resumes_with_its_own_id(tmp_path):
    thread = {"sessionId": "c1", "source": "cursor", "project": str(tmp_path)}
    plan = resume_cmd._plan(resume_cmd._Pick(thread, [thread], "cursor"), "cursor", str(tmp_path))
    assert (plan.argv, plan.cwd) == (("cursor-agent", "--resume", "c1"), str(tmp_path))


def _cursor_thread(store, session_id, *, project, stored_for):
    folder = (
        store / "projects" / slug.cursor_slug(str(stored_for)) / "agent-transcripts" / session_id
    )
    return {
        "sessionId": session_id,
        "source": "cursor",
        "file": str(folder / f"{session_id}.jsonl"),
        "project": str(project),
    }


def test_a_drifted_cursor_session_is_launched_where_its_transcript_is_filed(tmp_path):
    store, launched = tmp_path / "_cursor", tmp_path / "work" / "api"
    drifted = _cursor_thread(store, "c1", project=launched / "sub", stored_for=launched)
    sibling = _cursor_thread(store, "c2", project=launched, stored_for=launched)

    assert (resume.drifted(drifted), resume.drifted(sibling)) == (True, False)
    assert resume.launch_cwd(drifted, [drifted, sibling]) == str(launched)


# --- a session from another directory ----------------------------------------


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "store"))
    directory = tmp_path / "here"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def _placed(  # noqa: PLR0913 -- one keyword per seam cmd_resume exposes
    argv, choice, *, runner=None, presence=None, native_fork=None, launch=None, native=None
):
    return resume_cmd.cmd_resume(
        argv,
        runner=runner or Runner(),
        picker=Picker(choice),
        which=installed,
        refresher=Rescanner(),
        presence=presence or frozenset,
        native=native,
        native_fork=native_fork,
        launch=launch or Launches(),
    )


def _thread_in(reg, sid):
    return next(t for t in json.loads(Path(reg).read_text())["threads"] if t["sessionId"] == sid)


def test_moving_a_session_here_refiles_it_and_resumes_it_from_here(tmp_path, here):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    runner = Runner()
    choice = Choice(thread, "claude-code", placement="here")

    assert _placed(["--registry", reg], choice, runner=runner) == 0

    moved = tmp_path / "store" / slug.slugify(str(here)) / "aaa111.jsonl"
    assert moved.is_file()
    assert not Path(thread["file"]).exists()
    assert runner.calls == [(("claude", "--resume", "aaa111"), str(here))]
    record = _thread_in(reg, "aaa111")
    assert (record["project"], record["file"], record["locationPinned"]) == (
        str(here),
        str(moved),
        True,
    )


def test_a_running_session_is_never_moved(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    runner = Runner()
    choice = Choice(thread, "claude-code", placement="here")

    rc = _placed(
        ["--registry", reg],
        choice,
        runner=runner,
        presence=lambda: frozenset({("claude", "aaa111")}),
    )

    assert rc == 1
    assert "running right now — quit it before moving it here" in capsys.readouterr().err
    assert Path(thread["file"]).is_file()
    assert runner.calls == []


def test_a_dry_run_move_names_the_move_and_moves_nothing(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    before = Path(reg).read_bytes()
    choice = Choice(thread, "claude-code", placement="here")

    assert _placed(["--dry-run", "--registry", reg], choice) == 0

    out = capsys.readouterr().out
    target = tmp_path / "store" / slug.slugify(str(here)) / "aaa111.jsonl"
    assert f"  move: {thread['file']} → {target}" in out
    assert f"  directory: {here}" in out
    assert Path(thread["file"]).is_file()
    assert Path(reg).read_bytes() == before


def test_an_opencode_session_cannot_move_here(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111", source="opencode")
    reg = _registry(tmp_path, thread)
    choice = Choice(thread, "opencode", placement="here")

    assert _placed(["--registry", reg], choice) == 1
    assert "opencode sessions cannot move to another directory" in capsys.readouterr().err


def test_cd_there_leaves_the_launch_directory_for_the_shell(tmp_path, here, monkeypatch):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))
    runner = Runner()

    assert (
        _placed(
            ["--registry", reg], Choice(thread, "claude-code", placement="follow"), runner=runner
        )
        == 0
    )

    assert runner.cwd == thread["project"]
    assert cwd_file.read_text() == thread["project"]


def test_open_it_where_it_is_leaves_the_shell_where_it_was(tmp_path, here, monkeypatch):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))

    runner = Runner()

    assert _placed(["--registry", reg], Choice(thread, "claude-code"), runner=runner) == 0
    assert runner.calls == [(("claude", "--resume", "aaa111"), thread["project"])]
    assert cwd_file.read_text() == ""


def _forked(here: Path) -> NativeResume:
    return NativeResume(
        "forked",
        Identity("claude-code", "fff999"),
        RunRequest(("claude", "--resume", "fff999"), here, ()),
        None,
    )


def test_forking_here_converts_into_this_directory_and_launches_the_fork(tmp_path, here):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    fork, launches = Native(_forked(here)), Launches()
    choice = Choice(thread, "claude-code", action="fork", name="api-fork-1", placement="here")

    assert _placed(["--registry", reg], choice, native_fork=fork, launch=launches) == 0

    (call,) = fork.calls
    assert call["source"].identity == Identity("claude-code", "aaa111")
    assert (call["workspace"], call["title"], call["dry_run"]) == (here, "api-fork-1", False)
    assert launches.requests == [_forked(here).launch]


def test_a_refused_fork_here_launches_nothing_and_says_what_still_works(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    fork = Native(NativeResume("refused", None, None, "unsupported native shape"))
    launches = Launches()
    choice = Choice(thread, "claude-code", action="fork", placement="here")

    assert _placed(["--registry", reg], choice, native_fork=fork, launch=launches) == 1
    err = capsys.readouterr().err
    assert "unsupported native shape — open it where it is to fork it there" in err
    assert launches.requests == []


def test_a_dry_run_fork_here_reports_the_pending_self_verification(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    fork = Native(NativeResume("would-verify", None, None, None, version="2.1.327"))
    choice = Choice(thread, "claude-code", action="fork", name="api-fork-1", placement="here")

    assert _placed(["--dry-run", "--registry", reg], choice, native_fork=fork) == 0

    out = capsys.readouterr().out
    assert "fork: would self-verify claude 2.1.327, then fork here" in out
    assert "name: api-fork-1" in out
    assert fork.calls[0]["dry_run"] is True


def _presence_down():
    raise PresenceUnavailable("hooklinesinker is not set up — rl data presence install")


def test_a_session_nobody_can_vouch_for_is_never_moved(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    runner = Runner()
    choice = Choice(thread, "claude-code", placement="here")

    assert _placed(["--registry", reg], choice, runner=runner, presence=_presence_down) == 1

    assert "can't tell whether session aaa111 is running — install presence with" in (
        capsys.readouterr().err
    )
    assert Path(thread["file"]).is_file()
    assert runner.calls == []


def test_the_agent_starts_without_the_shells_cwd_file(tmp_path, here, monkeypatch):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))
    seen = []

    def runner(argv, cwd):
        seen.append(os.environ.get("RINGLEADER_CWD_FILE", "absent"))
        return 0

    choice = Choice(thread, "claude-code", placement="follow")
    assert _placed(["--registry", reg], choice, runner=runner) == 0
    assert (seen, cwd_file.read_text()) == (["absent"], thread["project"])


def test_the_shell_function_makes_the_picker_offer_cd_there(tmp_path, monkeypatch):
    reg = _registry(tmp_path)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))
    wrapped = []

    class FakeApp:
        def __init__(self, *args, shell_wrapped, **kwargs):
            wrapped.append(shell_wrapped)

        def run(self):
            return None

    monkeypatch.setattr("ringleader.picker.app.PickerApp", FakeApp)
    assert resume_cmd.cmd_resume(["--registry", reg]) == 0
    assert wrapped == [True]


def test_cd_there_follows_a_conversion_into_another_agent(tmp_path, here, monkeypatch):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))
    launches = Launches()
    choice = Choice(thread, "codex", placement="follow")

    rc = _placed(
        ["--registry", reg], choice, native=Native(_outcome(tmp_path, "converted")), launch=launches
    )

    assert rc == 0
    assert launches.requests == [_request(tmp_path)]
    assert cwd_file.read_text() == str(_request(tmp_path).cwd)


def test_a_tampered_shell_file_is_ignored_and_the_agent_still_launches(tmp_path, here, monkeypatch):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("someone else's")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))
    runner = Runner()

    choice = Choice(thread, "claude-code", placement="follow")
    assert _placed(["--registry", reg], choice, runner=runner) == 0
    assert runner.calls == [(("claude", "--resume", "aaa111"), thread["project"])]
    assert cwd_file.read_text() == "someone else's"


def test_a_shell_file_that_turns_bad_before_launch_warns_and_still_launches(
    tmp_path, here, monkeypatch, capsys
):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    cwd_file = tmp_path / "rl-cwd.x"
    cwd_file.write_text("")
    monkeypatch.setenv("RINGLEADER_CWD_FILE", str(cwd_file))

    def refuse(target, directory):
        raise OSError("not an empty file the rl shell function created")

    monkeypatch.setattr(resume_cmd.shell, "record_launch_dir", refuse)
    runner = Runner()

    choice = Choice(thread, "claude-code", placement="follow")
    assert _placed(["--registry", reg], choice, runner=runner) == 0
    assert runner.calls == [(("claude", "--resume", "aaa111"), thread["project"])]
    assert "your shell will stay where it is: not an empty file" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("source", "target", "action", "message"),
    [
        ("claude-code", "codex", "resume", "stays in its own agent"),
        ("cursor", "cursor", "fork", "cannot be forked into another directory"),
        ("claude-code", "claude-code", "worktree", "cannot be placed in the current directory"),
    ],
)
def test_a_session_placed_here_refuses_what_it_cannot_do(tmp_path, source, target, action, message):
    thread = {"sessionId": "c1", "source": source, "project": str(tmp_path)}
    pick = resume_cmd._Pick(thread, [thread], target, action=action, placement="here")
    with pytest.raises(resume_cmd._Abort, match=message):
        resume_cmd._plan(pick, target, str(tmp_path))


def test_declining_to_fork_a_running_session_here_forks_nothing(
    tmp_path, here, monkeypatch, capsys
):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    monkeypatch.setattr(resume_cmd, "_ask", lambda question: False)
    fork = Native(_forked(here))
    choice = Choice(thread, "claude-code", action="fork", placement="here")

    rc = _placed(
        ["--registry", reg],
        choice,
        native_fork=fork,
        presence=lambda: frozenset({("claude", "aaa111")}),
    )

    assert (rc, fork.calls) == (0, [])
    assert "not forked" in capsys.readouterr().err


def test_a_fork_here_that_fails_to_convert_says_why(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    fork = Native(error=ConversionFailure("native conversion to claude failed: disk full"))
    choice = Choice(thread, "claude-code", action="fork", placement="here")

    assert _placed(["--registry", reg], choice, native_fork=fork) == 1
    assert "rl-resume: native conversion to claude failed: disk full" in capsys.readouterr().err


def test_a_fork_here_that_cannot_launch_names_the_fork_it_kept(tmp_path, here, capsys):
    thread = _session(tmp_path, "aaa111")
    reg = _registry(tmp_path, thread)
    outcome = replace(_forked(here), warnings=("1 skipped record",))

    def broken(request):
        raise OSError("claude vanished")

    choice = Choice(thread, "claude-code", action="fork", placement="here")
    assert _placed(["--registry", reg], choice, native_fork=Native(outcome), launch=broken) == 1

    err = capsys.readouterr().err
    assert "rl-resume: 1 skipped record" in err
    assert "claude vanished; fork retained: claude:fff999. Resume with: rl resume" in err


# --- starting fresh from a compacted session's digest --------------------------


def _compacted(tmp_path: Path, sid: str = "zzz999", **fields) -> tuple[dict, Path]:
    from ringleader.compaction.apply import DIGEST_SUFFIX

    project = tmp_path / "work" / "api"
    project.mkdir(parents=True, exist_ok=True)
    folder = paths.archive_root() / "proj"
    folder.mkdir(parents=True, exist_ok=True)
    digest = folder / f"{sid}{DIGEST_SUFFIX}"
    digest.write_text("# digest\n", encoding="utf-8")
    record = {
        "sessionId": sid,
        "source": "claude-code",
        "thread": {"sessionId": sid, "source": "claude-code", "project": str(project)},
        "archivePath": str(folder / f"{sid}.jsonl"),
        "compactedAt": "2026-09-01T00:00:00+00:00",
        "originalsRemovedAt": "2026-09-08T00:00:00+00:00",
    }
    record.update(fields)
    return record, digest


def test_a_dry_run_of_a_compacted_session_prints_the_digest_seeded_argv(tmp_path, capsys):
    record, digest = _compacted(tmp_path)
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--dry-run", "--registry", reg], runner=runner) == 0
    out = capsys.readouterr().out
    assert f"directory: {tmp_path / 'work' / 'api'}" in out
    assert "argv: claude" in out
    assert f"Read {digest}" in out
    assert "would write" not in out
    assert runner.calls == []


def test_a_compacted_session_launches_a_fresh_agent_in_its_directory(tmp_path):
    record, digest = _compacted(tmp_path)
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 0
    assert runner.argv[0] == "claude"
    assert "--resume" not in runner.argv
    assert f"Read {digest}" in runner.argv[-1]
    assert runner.cwd == str(tmp_path / "work" / "api")
    assert _handoffs() == []


def test_to_picks_the_agent_that_starts_from_the_digest(tmp_path):
    record, digest = _compacted(tmp_path)
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--to", "codex", "--registry", reg], runner=runner) == 0
    assert runner.argv[0] == "codex"
    assert f"Read {digest}" in runner.argv[-1]


def test_a_named_digest_resumed_in_another_agent_appends_the_target_agent_name(tmp_path):
    record, digest = _compacted(tmp_path)
    record["thread"]["title"] = "foo-bar"
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--to", "pi", "--registry", reg], runner=runner) == 0
    assert runner.argv[:4] == ("pi", "--name", "foo-bar-pi", "--")
    assert f"Read {digest}" in runner.argv[-1]


def test_a_named_digest_resumed_in_its_own_agent_omits_the_agent_suffix(tmp_path):
    record, digest = _compacted(tmp_path)
    record["thread"]["title"] = "foo-bar"
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 0
    assert runner.argv[0] == "claude"
    assert len(runner.argv) == 2
    assert f"Read {digest}" in runner.argv[-1]


def test_a_compacted_session_without_a_thread_starts_in_the_current_directory(
    tmp_path, monkeypatch, capsys
):
    record, _ = _compacted(tmp_path)
    del record["thread"]
    reg = _registry(tmp_path, archived=[record])
    monkeypatch.chdir(tmp_path)
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 0
    assert runner.cwd == str(tmp_path)
    assert "(unrecorded)" in capsys.readouterr().err


def test_a_compacted_session_whose_directory_is_gone_falls_back_with_a_notice(
    tmp_path, monkeypatch, capsys
):
    record, _ = _compacted(tmp_path)
    record["thread"]["project"] = str(tmp_path / "gone")
    reg = _registry(tmp_path, archived=[record])
    monkeypatch.chdir(tmp_path)
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 0
    assert runner.cwd == str(tmp_path)
    err = capsys.readouterr().err
    assert f"{tmp_path / 'gone'} is not available" in err


def test_a_target_that_rl_cannot_launch_is_refused_for_a_digest(tmp_path, capsys):
    record, _ = _compacted(tmp_path, source="mystery")
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 1
    err = capsys.readouterr().err
    assert "mystery" in err
    assert "--to <agent>" in err
    assert runner.calls == []


def test_a_compacted_session_still_in_grace_keeps_the_unarchive_abort(tmp_path, capsys):
    record, _ = _compacted(tmp_path)
    del record["originalsRemovedAt"]
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 1
    assert "rl session unarchive zzz999" in capsys.readouterr().err
    assert runner.calls == []


def test_an_uncompacted_archived_session_keeps_the_unarchive_abort(tmp_path, capsys):
    record, _ = _compacted(tmp_path)
    del record["compactedAt"], record["originalsRemovedAt"]
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 1
    assert "rl session unarchive zzz999" in capsys.readouterr().err
    assert runner.calls == []


def test_a_digest_launch_never_opens_the_archive_path(tmp_path, monkeypatch):
    import builtins

    record, _ = _compacted(tmp_path)
    Path(record["archivePath"]).write_text("{}\n", encoding="utf-8")
    reg = _registry(tmp_path, archived=[record])
    target = str(Path(record["archivePath"]).resolve())
    opened: list[str] = []
    real_builtin, real_path = builtins.open, Path.open

    def spy_builtin(file, *args, **kwargs):
        opened.append(str(Path(str(file)).resolve()))
        return real_builtin(file, *args, **kwargs)

    def spy_path(self, *args, **kwargs):
        opened.append(str(self.resolve()))
        return real_path(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_builtin)
    monkeypatch.setattr(Path, "open", spy_path)

    assert _run(["zzz999", "--registry", reg]) == 0
    assert opened
    assert target not in opened


def test_an_active_session_wins_over_a_compacted_archived_prefix(tmp_path):
    record, _ = _compacted(tmp_path, sid="zzz999-old")
    reg = _registry(tmp_path, _session(tmp_path, "zzz999"), archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 0
    assert runner.argv[-1] == "zzz999"
    assert "--resume" in runner.argv


def test_fork_and_worktree_are_refused_for_a_compacted_session(tmp_path, capsys):
    record, _ = _compacted(tmp_path)
    reg = _registry(tmp_path, archived=[record])
    for flag in ("--fork", "--worktree"):
        runner = Runner()
        assert _run(["zzz999", flag, "--registry", reg], runner=runner) == 1
        assert "starts fresh from its digest" in capsys.readouterr().err
        assert runner.calls == []


def test_markdown_is_refused_for_a_compacted_session(tmp_path, capsys):
    record, _ = _compacted(tmp_path)
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--markdown", "--registry", reg], runner=runner) == 1
    assert "no transcript to render" in capsys.readouterr().err
    assert runner.calls == []


def test_a_compacted_session_whose_digest_is_missing_aborts(tmp_path, capsys):
    record, digest = _compacted(tmp_path)
    digest.unlink()
    reg = _registry(tmp_path, archived=[record])
    runner = Runner()

    assert _run(["zzz999", "--registry", reg], runner=runner) == 1
    assert "digest cannot be found" in capsys.readouterr().err
    assert runner.calls == []


def test_a_qualified_and_a_prefix_query_reach_the_digest(tmp_path):
    record, digest = _compacted(tmp_path)
    reg = _registry(tmp_path, archived=[record])
    for query in ("claude-code:zzz999", "zzz9"):
        runner = Runner()
        assert _run([query, "--registry", reg], runner=runner) == 0
        assert f"Read {digest}: a digest of an earlier" in runner.argv[-1]


# --- configured launchers ------------------------------------------------------

PIX_ARGS = ("--provider", "openai", "--model", "gpt-6.2-sol:max")
PIX = Launcher("pix", "pi", PIX_ARGS)


@pytest.fixture
def pix():
    save_config(Config(launchers={"pix": {"agent": "pi", "args": list(PIX_ARGS)}}))


def test_to_a_launcher_resumes_its_agents_session_with_the_extra_args(tmp_path, pix):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source="pi"))
    runner = Runner()

    assert _run(["aaa111", "--to", "pix", "--registry", reg], runner=runner) == 0
    assert runner.argv == ("pi", "--session", "aaa111", *PIX_ARGS)


def test_a_markdown_handoff_to_a_launcher_keeps_the_prompt_last(tmp_path, pix):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--to", "pix", "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[:8] == ("pi", *PIX_ARGS, "--name", "session aaa111-pi", "--")
    assert str(_handoffs()[0]) in runner.argv[-1]


def test_a_native_conversion_to_a_launcher_launches_with_the_extra_args(tmp_path, pix, no_tty):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    request = RunRequest(("pi", "--session", "t-1"), tmp_path, ())
    native = Native(_outcome(tmp_path, "converted", target=Identity("pi", "t-1"), launch=request))
    launches = Launches()

    assert _convert(["aaa111", "--to", "pix", "--registry", reg], native, launch=launches) == 0
    assert native.calls[0]["target"] == "pi"
    assert [item.argv for item in launches.requests] == [("pi", "--session", "t-1", *PIX_ARGS)]


def test_a_native_dry_run_to_a_launcher_prints_the_extra_args(tmp_path, pix, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    request = RunRequest(("pi", "--session", "t-1"), tmp_path, ())
    native = Native(_outcome(tmp_path, "reused", target=Identity("pi", "t-1"), launch=request))

    assert _convert(["aaa111", "--to", "pix", "--dry-run", "--registry", reg], native) == 0
    assert (
        "argv: pi --session t-1 --provider openai --model gpt-6.2-sol:max"
        in capsys.readouterr().out
    )


def test_a_launcher_picked_in_the_menu_adds_its_args(tmp_path, pix):
    thread = _session(tmp_path, "aaa111", source="pi")
    reg = _registry(tmp_path, thread)
    picker = Picker(Choice(thread=thread, target="pi", launcher=PIX))
    runner = Runner()

    assert _run(["--all", "--registry", reg], runner=runner, picker=picker) == 0
    assert runner.argv == ("pi", "--session", "aaa111", *PIX_ARGS)


def test_an_unknown_to_lists_the_configured_launchers_too(tmp_path, pix, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))

    assert _run(["aaa111", "--to", "emacs", "--registry", reg]) == 1
    assert capsys.readouterr().err.rstrip().endswith("; launchers: pix")


def test_an_invalid_launcher_config_is_reported_and_plain_resume_still_works(tmp_path, capsys):
    save_config(Config(launchers={"pix": {"agent": "emacs"}}))
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    runner = Runner()

    assert _run(["aaa111", "--registry", reg], runner=runner) == 0
    assert runner.argv == ("claude", "--resume", "aaa111")
    assert "ignoring launcher 'pix': unknown agent 'emacs'" in capsys.readouterr().err


def test_a_new_native_conversion_dry_run_names_the_launcher_args(tmp_path, pix, capsys):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native = Native(_outcome(tmp_path, "would-convert", target=None, launch=None))

    assert _convert(["aaa111", "--to", "pix", "--dry-run", "--registry", reg], native) == 0
    assert "launcher args: --provider openai --model gpt-6.2-sol:max" in capsys.readouterr().out


def test_a_terminal_resume_lets_a_failed_self_verification_be_overridden(tmp_path, tty):
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native = Native(_outcome(tmp_path, "converted"))

    assert _convert(["aaa111", "--to", "codex", "--registry", reg], native) == 0
    assert native.calls[0]["confirm_unverified"] is resume_cmd._confirm_unverified


@pytest.mark.parametrize("inside_agent", [False, True])
def test_no_override_is_offered_off_a_terminal_or_inside_an_agent(
    tmp_path, monkeypatch, inside_agent
):
    monkeypatch.setattr(resume_cmd, "_interactive", lambda: inside_agent)
    if inside_agent:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    reg = _registry(tmp_path, _session(tmp_path, "aaa111"))
    native = Native(_outcome(tmp_path, "converted"))

    assert _convert(["aaa111", "--to", "codex", "--registry", reg], native) == 0
    assert native.calls[0]["confirm_unverified"] is None


def test_a_markdown_handoff_to_a_claude_launcher_keeps_the_prompt_last(tmp_path):
    save_config(Config(launchers={"cl-opus": {"agent": "claude", "args": ["--model", "opus"]}}))
    reg = _registry(tmp_path, _session(tmp_path, "aaa111", source="pi"))
    runner = Runner()

    assert _run(["aaa111", "--to", "cl-opus", "--markdown", "--registry", reg], runner=runner) == 0
    assert runner.argv[:5] == ("claude", "--model", "opus", "--name", "session aaa111-claude")
    assert str(_handoffs()[0]) in runner.argv[5]
