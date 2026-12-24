import ast
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ringleader import cli, enrichment, errorlog, paths, registry
from ringleader.commands import resume as resume_command
from ringleader.config import Config, save_config
from ringleader.decisions import ArchiveOp
from ringleader.home.app import InboxApp
from ringleader.home.scan import ScanService
from ringleader.picker.app import PickerApp
from ringleader.presence import PresenceUnavailable
from ringleader.tui.background import start_daemon
from textual.worker import WorkerFailed

from test_writer import Harness, _seen

PACKAGE = Path(__file__).resolve().parent.parent / "ringleader"
NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)

PASSED_ON = {
    ("decisions.py", "_contained"): "the writer logs the returned error",
    ("models/watched.py", "watched_completion.run"): "re-raised on the calling thread",
    ("home/writer.py", "Writer._run"): "Writer._log records the trace",
    ("home/writer.py", "Writer._deliver_quietly"): "Writer._log records the trace",
    ("home/writer.py", "Writer._results"): "Writer._log records the trace",
    ("portability/checkpoint.py", "hiding_content"): "refuses; the error may quote a session",
    ("errorlog.py", "record"): "the log itself, which must never raise",
    ("errorlog.py", "record_trace"): "the log itself, which must never raise",
}


@pytest.fixture
def debug_on():
    save_config(Config(debug=True))
    return paths.error_log_path()


def _raised(error):
    with pytest.raises(type(error)) as raised:
        raise error
    return raised.value


@pytest.mark.parametrize("saved", [False, None])
def test_nothing_is_written_while_debug_is_off(saved):
    if saved is not None:
        save_config(Config(debug=saved))

    errorlog.record("somewhere", _raised(ValueError("boom")))
    errorlog.record_trace("somewhere", "trace\n")

    assert not paths.error_log_path().exists()


def test_an_entry_carries_the_context_command_line_and_full_traceback(debug_on):
    error = _raised(AttributeError("'list' object has no attribute 'get'"))
    error.add_note("while parsing codex session /x/rollout.jsonl")

    errorlog.record("picker: full scan", error)

    text = debug_on.read_text()
    assert "[picker: full scan]" in text
    assert "\nargv: " in text
    assert "Traceback (most recent call last):" in text
    assert "AttributeError: 'list' object has no attribute 'get'" in text
    assert "while parsing codex session /x/rollout.jsonl" in text


def test_entries_accumulate_in_an_owner_only_file(debug_on):
    errorlog.record("first", _raised(ValueError("one")))
    errorlog.record_trace("second", "already formatted\n")

    text = debug_on.read_text()
    assert text.index("[first]") < text.index("[second]") < text.index("already formatted")
    assert stat.S_IMODE(debug_on.stat().st_mode) == 0o600


def test_an_existing_readable_log_is_made_owner_only(debug_on):
    debug_on.parent.mkdir(parents=True, exist_ok=True)
    debug_on.write_text("")
    debug_on.chmod(0o644)

    errorlog.record_trace("context", "trace\n")

    assert stat.S_IMODE(debug_on.stat().st_mode) == 0o600


def test_a_symlinked_log_is_not_followed(debug_on, tmp_path):
    target = tmp_path / "elsewhere.txt"
    target.write_text("untouched\n")
    debug_on.parent.mkdir(parents=True, exist_ok=True)
    debug_on.symlink_to(target)

    errorlog.record_trace("context", "trace\n")

    assert target.read_text() == "untouched\n"


def test_format_entry_writes_one_quoted_block_per_error():
    assert errorlog.format_entry(
        "rl usage",
        "Traceback\nValueError: x",
        now=NOW,
        pid=7,
        version="1.2.3",
        argv=["rl", "session", "search", "two words"],
    ) == (
        "2026-12-10T12:00:00+00:00 pid 7 rl 1.2.3 [rl usage]\n"
        "argv: rl session search 'two words'\n"
        "Traceback\nValueError: x\n\n"
    )


def test_format_entry_redacts_secrets_from_the_command_line_and_trace():
    text = errorlog.format_entry(
        "rl x",
        "RuntimeError: rejected --api-key sk1234567890abcdef\n",
        now=NOW,
        pid=1,
        version="1",
        argv=["rl", "x", "--token", "abc123secretvalue"],
    )

    assert "argv: rl x --token [REDACTED:secret_flag]" in text
    assert "rejected --api-key [REDACTED:secret_flag]" in text


def test_format_entry_keeps_both_ends_of_an_oversized_trace(monkeypatch):
    monkeypatch.setattr(errorlog, "ENTRY_LIMIT", 20)

    text = errorlog.format_entry(
        "c", "Traceback HEAD" + "x" * 100 + "ValueError: TAIL", now=NOW, pid=1, version="1", argv=[]
    )

    assert "Traceback " in text
    assert "[111 characters omitted]" in text
    assert text.endswith("ror: TAIL\n\n")


def test_a_full_log_rotates_to_a_single_backup(debug_on, monkeypatch):
    monkeypatch.setattr(errorlog, "LOG_LIMIT", 10)

    errorlog.record_trace("first overflow", "x" * 20)
    errorlog.record_trace("second overflow", "y" * 20)
    errorlog.record_trace("current", "trace\n")

    assert "[second overflow]" in debug_on.with_name("errors.log.1").read_text()
    assert "[current]" in debug_on.read_text()
    assert sorted(p.name for p in debug_on.parent.glob("errors.log*")) == [
        "errors.log",
        "errors.log.1",
    ]


def test_an_unwritable_log_never_raises(debug_on):
    debug_on.parent.mkdir(parents=True, exist_ok=True)
    debug_on.mkdir()

    errorlog.record("context", _raised(ValueError("kept")))
    debug_on.rmdir()
    errorlog.record("later", _raised(ValueError("written")))

    assert "[later]" in debug_on.read_text()


def test_a_failure_inside_the_log_never_replaces_the_recorded_error(debug_on, monkeypatch):
    real = errorlog.format_entry
    calls = []

    def broken_twice(*args, **kwargs):
        calls.append(args[0])
        if len(calls) <= 2:
            raise RuntimeError("formatter broke")
        return real(*args, **kwargs)

    monkeypatch.setattr(errorlog, "format_entry", broken_twice)

    errorlog.record("first", _raised(ValueError("kept")))
    errorlog.record_trace("second", "trace\n")
    errorlog.record_trace("third", "trace\n")

    assert calls == ["first", "second", "third"]
    assert "[third]" in debug_on.read_text()


@pytest.mark.parametrize("document", ["[1, 2]", "{not json", '{"debug": "yes"}', "[" * 100_000])
def test_a_malformed_or_non_boolean_setting_means_off(document):
    paths.config_path().parent.mkdir(parents=True, exist_ok=True)
    paths.config_path().write_text(document)

    assert errorlog.debug_enabled() is False


def test_a_crashing_command_is_logged_and_still_raises(debug_on, monkeypatch):
    def boom(argv):
        raise RuntimeError("command blew up")

    monkeypatch.setitem(cli.TABLE, "boom", boom)

    with pytest.raises(RuntimeError, match="command blew up"):
        cli.main(["boom"])

    text = debug_on.read_text()
    assert "[rl boom]" in text
    assert "RuntimeError: command blew up" in text


def test_a_crashing_thread_is_logged_before_the_previous_hook_runs(debug_on):
    seen = []
    hook = errorlog.ThreadCrashLog(lambda args: seen.append(debug_on.read_text()))
    error = _raised(RuntimeError("thread blew up"))

    hook(threading.ExceptHookArgs([RuntimeError, error, error.__traceback__, None]))
    hook(threading.ExceptHookArgs([RuntimeError, error, None, threading.Thread(name="probe")]))

    assert "[thread: unknown]" in seen[0]
    assert "[thread: probe]" in seen[1]


def test_a_command_runs_under_the_thread_hook_and_restores_the_previous_one(monkeypatch):
    def previous(args):
        return None

    during = []
    monkeypatch.setattr(threading, "excepthook", previous)
    monkeypatch.setitem(cli.TABLE, "probe", lambda argv: during.append(threading.excepthook) or 0)

    assert cli.main(["probe"]) == 0
    assert cli.main(["probe"]) == 0

    assert [type(hook) for hook in during] == [errorlog.ThreadCrashLog] * 2
    assert threading.excepthook is previous


def test_a_failed_inbox_scan_is_logged(debug_on, tmp_path):
    def refresher(path, now_iso):
        raise AttributeError("'list' object has no attribute 'get'")

    service = ScanService(
        str(tmp_path / "registry.json"),
        refresher=refresher,
        presence=frozenset,
        models=lambda task: None,
        clock=lambda: NOW,
        generation=lambda: 0,
        deliver=lambda landed: None,
    )
    service.request()
    assert service.wait(5) is not None

    text = debug_on.read_text()
    assert "[inbox: session scan]" in text
    assert "AttributeError: 'list' object has no attribute 'get'" in text


def test_a_failed_background_job_is_logged(debug_on):
    finished = threading.Event()

    def job(token, report):
        raise ValueError("job failed")

    start_daemon(job, on_progress=lambda p: None, on_result=lambda r: finished.set(), name="probe")
    assert finished.wait(5)

    text = debug_on.read_text()
    assert "[background job: probe]" in text
    assert "ValueError: job failed" in text


def test_a_failed_writer_op_lands_in_both_logs(debug_on, tmp_path):
    h = Harness(tmp_path)
    boom = ArchiveOp(_seen("a"))
    h.raises[boom] = ValueError("writer boom")
    h.writer.submit([boom], label="archive a")
    h.drained()

    debug_log = debug_on.read_text()
    assert "[inbox: writer ArchiveOp (archive a)]" in debug_log
    assert "ValueError: writer boom" in debug_log
    assert "ValueError: writer boom" in (tmp_path / "inbox-errors.log").read_text()


def test_unavailable_presence_is_a_state_and_stays_out_of_the_log(debug_on):
    def unavailable():
        raise PresenceUnavailable("hooklinesinker is not installed")

    assert resume_command._live("claude-code", "s1", unavailable) is False

    assert not debug_on.exists()


def test_a_broken_presence_probe_is_logged(debug_on):
    def broken():
        raise RuntimeError("probe exploded")

    assert resume_command._live("claude-code", "s1", broken) is False

    assert "[resume: presence check]" in debug_on.read_text()


def test_enrich_logs_a_failed_session_but_not_a_cancelled_one(debug_on):
    def tail_for(thread):
        raise ValueError("tail unreadable")

    def attempt(stopped):
        return enrichment._attempt(
            None, lambda: stopped, tail_for, enrichment.Breaker(), ("claude-code", "s1"), {}
        )

    assert isinstance(attempt(stopped=True), enrichment._Interrupted)
    assert not debug_on.exists()
    assert isinstance(attempt(stopped=False), ValueError)
    assert "[enrich: session s1]" in debug_on.read_text()


class _CrashingPicker(PickerApp):
    def on_mount(self):
        raise RuntimeError("picker mount failed")


class _CrashingInbox(InboxApp):
    def on_mount(self):
        raise RuntimeError("inbox mount failed")


async def test_a_picker_crash_is_logged(debug_on, tmp_path):
    reg_path = tmp_path / "registry.json"
    registry.save_registry(reg_path, registry.empty_registry())
    app = _CrashingPicker(
        str(reg_path),
        tmp_path,
        refresher=lambda path, now_iso: (registry.load_registry(path), None),
    )

    with pytest.raises(RuntimeError, match="picker mount failed"):
        async with app.run_test():
            pass

    text = debug_on.read_text()
    assert "[picker: crashed]" in text
    assert "RuntimeError: picker mount failed" in text


class _FailingWorkerPicker(PickerApp):
    def on_mount(self):
        self.run_worker(self.explode, thread=True)

    def explode(self):
        raise RuntimeError("worker exploded")


async def test_a_failed_worker_logs_its_own_traceback(debug_on, tmp_path):
    reg_path = tmp_path / "registry.json"
    registry.save_registry(reg_path, registry.empty_registry())
    app = _FailingWorkerPicker(
        str(reg_path),
        tmp_path,
        refresher=lambda path, now_iso: (registry.load_registry(path), None),
    )

    with pytest.raises(WorkerFailed):
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

    text = debug_on.read_text()
    assert "[picker: crashed]" in text
    assert ", in explode\n" in text
    assert "RuntimeError: worker exploded" in text


async def test_an_inbox_crash_is_logged(debug_on, tmp_path):
    reg_path = tmp_path / "registry.json"
    registry.save_registry(reg_path, registry.empty_registry())
    app = _CrashingInbox(
        reg_path,
        refresher=lambda path, now_iso: (registry.load_registry(path), None),
        presence=frozenset,
        now=lambda: NOW,
        models=lambda task: None,
        cwd=tmp_path,
    )

    with pytest.raises(RuntimeError, match="inbox mount failed"):
        async with app.run_test():
            pass

    text = debug_on.read_text()
    assert "[inbox: crashed]" in text
    assert "RuntimeError: inbox mount failed" in text


_CATCH_ALL = frozenset({"Exception", "BaseException"})
_RECORDERS = frozenset({"record", "record_trace"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _type_names(node):
    if node is None:
        return {"BaseException"}
    elements = node.elts if isinstance(node, ast.Tuple) else [node]
    return {e.id if isinstance(e, ast.Name) else getattr(e, "attr", "") for e in elements}


def _own_nodes(body):
    pending = [node for node in body if not isinstance(node, _SCOPES)]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(c for c in ast.iter_child_nodes(node) if not isinstance(c, _SCOPES))


def _records(node, caught):
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "errorlog"
        and node.func.attr in _RECORDERS
    ):
        return False
    return any(isinstance(arg, ast.Name) and arg.id == caught for arg in node.args[1:])


def _formats_the_trace(node, caught):
    return (isinstance(node, ast.Name) and node.id == caught) or (
        isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "format_exc"
    )


def _reraises(node, caught):
    if not isinstance(node, ast.Raise):
        return False
    return node.exc is None or any(
        isinstance(named, ast.Name) and named.id == caught for named in (node.exc, node.cause)
    )


def _reports(handler):
    nodes = list(_own_nodes(handler.body))
    traced = any(_formats_the_trace(node, handler.name) for node in nodes)
    return any(
        _records(node, handler.name)
        or (traced and _records_a_trace(node))
        or _reraises(node, handler.name)
        for node in nodes
    )


def _records_a_trace(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "errorlog"
        and node.func.attr == "record_trace"
    )


def _suppresses_everything(node):
    return (
        isinstance(node, ast.Call)
        and getattr(node.func, "attr", getattr(node.func, "id", None)) == "suppress"
        and any(_type_names(arg) & _CATCH_ALL for arg in node.args)
    )


class _CatchAlls(ast.NodeVisitor):
    def __init__(self, relative):
        self.relative = relative
        self.scope = []
        self.silent = []
        self.reporting = 0

    def _enter(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter
    visit_ClassDef = _enter

    def _flag(self, reported):
        if reported:
            self.reporting += 1
        else:
            self.silent.append((self.relative, ".".join(self.scope) or "<module>"))

    def visit_ExceptHandler(self, node):
        if _type_names(node.type) & _CATCH_ALL:
            self._flag(_reports(node))
        self.generic_visit(node)

    def visit_Call(self, node):
        if _suppresses_everything(node):
            self._flag(reported=False)
        self.generic_visit(node)


def _catch_alls(root):
    silent, reporting = [], 0
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative.startswith("_vendor/"):
            continue
        visitor = _CatchAlls(relative)
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        silent.extend(visitor.silent)
        reporting += visitor.reporting
    return silent, reporting


def test_every_catch_all_logs_its_error_or_raises():
    silent, reporting = _catch_alls(PACKAGE)

    assert sorted(silent) == sorted(PASSED_ON)
    assert reporting > 0


@pytest.mark.parametrize(
    ("handler", "silent"),
    [
        ("except Exception as error:\n    errorlog.record('x', error)", []),
        ("except Exception:\n    raise", []),
        ("except Exception as error:\n    raise ValueError() from error", []),
        ("except Exception as error:\n    raise error", []),
        ("except Exception:\n    errorlog.record_trace('x', traceback.format_exc())", []),
        ("except Exception:\n    errorlog.record_trace('x', 'unrelated')", [("m.py", "f")]),
        ("except (ValueError, Exception):\n    pass", [("m.py", "f")]),
        ("except ValueError:\n    pass", []),
        ("except Exception as error:\n    errorlog.format_entry('x', 'y')", [("m.py", "f")]),
        ("except Exception as error:\n    errorlog.record('x', other)", [("m.py", "f")]),
        ("except Exception:\n    def later():\n        raise", [("m.py", "f")]),
        ("except:\n    pass", [("m.py", "f")]),
        ("except builtins.Exception:\n    pass", [("m.py", "f")]),
    ],
)
def test_the_gate_only_accepts_handlers_that_record_the_caught_error(tmp_path, handler, silent):
    body = "\n".join(f"    {line}" for line in handler.splitlines())
    (tmp_path / "m.py").write_text(f"def f():\n    try:\n        pass\n{body}\n")

    assert _catch_alls(tmp_path)[0] == silent


@pytest.mark.parametrize(
    ("suppressed", "silent"),
    [
        ("contextlib.suppress(Exception)", [("m.py", "f")]),
        ("suppress(BaseException)", [("m.py", "f")]),
        ("contextlib.suppress(OSError)", []),
    ],
)
def test_the_gate_flags_a_suppress_of_everything(tmp_path, suppressed, silent):
    (tmp_path / "m.py").write_text(f"def f():\n    with {suppressed}:\n        pass\n")

    assert _catch_alls(tmp_path)[0] == silent
