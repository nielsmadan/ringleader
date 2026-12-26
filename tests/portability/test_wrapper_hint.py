from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from ringleader.commands import doctor, fork_checkpoint
from ringleader.portability import claude, claude_checkpoint, codex_checkpoint, pi, pi_checkpoint
from ringleader.portability.capabilities import (
    Adapter,
    AdapterRegistry,
    NativeRoots,
    RunRequest,
    RunResult,
    Verifier,
)
from ringleader.portability.checkpoint import CheckpointRefusal, CheckpointRequest
from ringleader.portability.claude import ClaudeAdapter
from ringleader.portability.codex import CodexAdapter
from ringleader.portability.pi import PiAdapter
from ringleader.portability.verify.common import HarnessResult, VerificationFailed
from ringleader.portability.verify.workflow import HarnessFailed, verify_and_record
from ringleader.portability.verify.wrapper import is_possible_wrapper, wrapper_hint

SECRET_BODY = "TOP_SECRET_WRAPPER_BODY_DO_NOT_LEAK"


def _make_executable(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_wrapper(directory: Path, name: str) -> Path:
    return _make_executable(
        directory / name,
        f"#!/bin/sh\n# {SECRET_BODY}\nexit 1\n".encode(),
    )


def _make_native_binary(directory: Path, name: str) -> Path:
    return _make_executable(directory / name, b"\xcf\xfa\xed\xfe\x00\x00\x00\x00")


def _make_npm_symlink(tmp_path: Path, name: str, package: str, rel_entry: str) -> Path:
    entry = _make_executable(
        tmp_path / "lib" / "node_modules" / package / rel_entry,
        b"#!/usr/bin/env node\nconsole.log('stub');\n",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / name
    link.symlink_to(entry)
    return link


class _StubRunner:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode

    def run(self, request: RunRequest) -> RunResult:
        return RunResult(self.returncode, self.stdout, b"")


def _roots(tmp_path: Path) -> NativeRoots:
    return NativeRoots(
        tmp_path / "home",
        tmp_path / "store",
        tmp_path / "cwd",
        tmp_path / "config",
        tmp_path / "cache",
    )


def _checkpoint_request(tmp_path: Path, source_agent: str) -> CheckpointRequest:
    for name in ("src", "dst", "cwd", "ops"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return CheckpointRequest(
        source_home=tmp_path / "src",
        source_file="session.jsonl",
        source_agent=source_agent,
        source_id="00000000-0000-0000-0000-000000000001",
        source_sha256="0" * 64,
        destination_home=tmp_path / "dst",
        destination_cwd=tmp_path / "cwd",
        destination_provider="anthropic",
        destination_model="claude-sonnet-4-5",
        verified=tmp_path / "verified.json",
        operations=tmp_path / "ops",
        operation_id="op-1",
    )


@pytest.mark.parametrize(
    ("agent", "cli_name", "package", "rel_entry"),
    [
        ("claude-code", "claude", "@anthropic-ai/claude-code", "cli.js"),
        ("codex", "codex", "@openai/codex", "bin/codex.js"),
        ("pi", "pi", "@earendil-works/pi-coding-agent", "dist/cli.js"),
    ],
)
def test_wrapper_detection_for_normal_installations(
    tmp_path: Path, agent: str, cli_name: str, package: str, rel_entry: str
) -> None:
    wrapper = _make_wrapper(tmp_path / "wrappers", cli_name)
    assert is_possible_wrapper(agent, str(wrapper)) == str(wrapper)
    hint = wrapper_hint(agent, str(wrapper))
    assert hint is not None
    assert str(wrapper) in hint
    assert "may be a wrapper script" in hint
    assert f"rl doctor --verify-conversion {cli_name}" in hint
    assert SECRET_BODY not in hint

    binary = _make_native_binary(tmp_path / "native", cli_name)
    assert is_possible_wrapper(agent, str(binary)) is None
    assert wrapper_hint(agent, str(binary)) is None

    npm_link = _make_npm_symlink(tmp_path / "npm", cli_name, package, rel_entry)
    assert is_possible_wrapper(agent, str(npm_link)) is None
    assert wrapper_hint(agent, str(npm_link)) is None


@pytest.mark.parametrize(
    ("agent", "cli_name", "package", "rel_entry"),
    [
        ("claude-code", "claude", "@anthropic-ai/claude-code", "cli.js"),
        ("codex", "codex", "@openai/codex", "bin/codex.js"),
        ("pi", "pi", "@earendil-works/pi-coding-agent", "dist/cli.js"),
    ],
)
def test_verify_conversion_hint_on_wrapper_failure_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    cli_name: str,
    package: str,
    rel_entry: str,
) -> None:
    def failing_harness(executable: str, workdir: Path) -> HarnessResult:
        raise VerificationFailed(f"self-verification failed for {executable}")

    def passing_harness(executable: str, workdir: Path) -> HarnessResult:
        return HarnessResult("1.0.0", "PASS")

    def registry_with(harness: object) -> AdapterRegistry:
        registry = AdapterRegistry()
        registry.register(Adapter(agent, verifier=Verifier(cli_name, harness)))  # type: ignore[arg-type]
        return registry

    # 1. Wrapper script + failure -> hint
    wrapper = _make_wrapper(tmp_path / "wrap", cli_name)
    monkeypatch.setenv("PATH", str(wrapper.parent))
    lines: list[str] = []
    with pytest.raises(HarnessFailed) as exc_info:
        verify_and_record(registry_with(failing_harness), agent, tmp_path / "v1.json", lines.append)
    assert str(wrapper) in str(exc_info.value)
    assert "may be a wrapper script" in str(exc_info.value)
    assert f"rl doctor --verify-conversion {cli_name}" in str(exc_info.value)
    assert SECRET_BODY not in str(exc_info.value)
    assert any("may be a wrapper script" in line for line in lines)

    # 2. Wrapper script + success -> no hint
    lines.clear()
    verify_and_record(registry_with(passing_harness), agent, tmp_path / "v2.json", lines.append)
    assert all("wrapper script" not in line for line in lines)

    # 3. Agent's own binary/npm script + failure -> no hint
    own = (
        _make_npm_symlink(tmp_path / "own-npm", cli_name, package, rel_entry)
        if agent == "pi"
        else _make_native_binary(tmp_path / "own-bin", cli_name)
    )
    monkeypatch.setenv("PATH", str(own.parent))
    lines.clear()
    with pytest.raises(HarnessFailed) as exc_info:
        verify_and_record(registry_with(failing_harness), agent, tmp_path / "v3.json", lines.append)
    assert "wrapper script" not in str(exc_info.value)
    assert all("wrapper script" not in line for line in lines)


@pytest.mark.parametrize(
    ("agent", "cli_name", "adapter_cls", "good_version"),
    [
        ("claude-code", "claude", ClaudeAdapter, f"{claude.PINNED[0]} (Claude Code)\n".encode()),
        ("codex", "codex", CodexAdapter, b"codex-cli 0.118.0\n"),
        ("pi", "pi", PiAdapter, f"{pi.PINNED[0]}\n".encode()),
    ],
)
def test_conversion_compatibility_hint_on_wrapper_failure_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    cli_name: str,
    adapter_cls: type[ClaudeAdapter | CodexAdapter | PiAdapter],
    good_version: bytes,
) -> None:
    roots = _roots(tmp_path)

    # Wrapper + failure -> hint
    wrapper = _make_wrapper(tmp_path / "wrap", cli_name)
    monkeypatch.setenv("PATH", str(wrapper.parent))
    failed = adapter_cls(cli_name).inspect_target(roots, _StubRunner(b"", returncode=1))
    assert not failed.supported
    assert any(
        str(wrapper) in msg and "may be a wrapper script" in msg and SECRET_BODY not in msg
        for msg in failed.diagnostics
    )

    # Own binary/npm script + failure -> no hint
    own = (
        _make_npm_symlink(
            tmp_path / "own-npm", cli_name, "@earendil-works/pi-coding-agent", "dist/cli.js"
        )
        if agent == "pi"
        else _make_native_binary(tmp_path / "own-bin", cli_name)
    )
    monkeypatch.setenv("PATH", str(own.parent))
    own_failed = adapter_cls(cli_name).inspect_target(roots, _StubRunner(b"", returncode=1))
    assert not own_failed.supported
    assert all("wrapper script" not in msg for msg in own_failed.diagnostics)

    # Wrapper + success -> no hint
    monkeypatch.setenv("PATH", str(wrapper.parent))
    if agent != "codex":
        passed = adapter_cls(cli_name).inspect_target(roots, _StubRunner(good_version, 0))
        assert passed.supported
        assert all("wrapper script" not in msg for msg in passed.diagnostics)
        assert all("wrapper script" not in msg for msg in passed.warnings)


@pytest.mark.parametrize(
    ("source_agent", "cli_name", "adapter_fn"),
    [
        ("claude", "claude", claude_checkpoint._adapter),
        ("codex", "codex", codex_checkpoint._adapter),
        ("pi", "pi", pi_checkpoint._adapter),
    ],
)
def test_checkpoint_refusal_wrapper_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source_agent: str,
    cli_name: str,
    adapter_fn: object,
) -> None:
    request = _checkpoint_request(tmp_path, source_agent)

    # Wrapper + refusal -> hint in CheckpointRefusal and JSON refusal output
    wrapper = _make_wrapper(tmp_path / "wrap", cli_name)
    monkeypatch.setenv("PATH", str(wrapper.parent))
    with pytest.raises(CheckpointRefusal) as exc_info:
        adapter_fn(request, None)  # type: ignore[operator]
    message = str(exc_info.value)
    assert str(wrapper) in message
    assert "may be a wrapper script" in message
    assert f"rl doctor --verify-conversion {cli_name}" in message
    assert SECRET_BODY not in message

    assert fork_checkpoint._refuse(exc_info.value.code, message) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "refused"
    assert str(wrapper) in payload["error"]["message"]
    assert "may be a wrapper script" in payload["error"]["message"]
    assert SECRET_BODY not in payload["error"]["message"]

    # Agent's own binary/npm script + refusal -> no hint
    own = (
        _make_npm_symlink(
            tmp_path / "own-npm", cli_name, "@earendil-works/pi-coding-agent", "dist/cli.js"
        )
        if source_agent == "pi"
        else _make_native_binary(tmp_path / "own-bin", cli_name)
    )
    monkeypatch.setenv("PATH", str(own.parent))
    with pytest.raises(CheckpointRefusal) as own_exc:
        adapter_fn(request, None)  # type: ignore[operator]
    assert "wrapper script" not in str(own_exc.value)

    # rl doctor --verify-conversion with wrapper -> hint on stdout
    monkeypatch.setenv("PATH", str(wrapper.parent))
    code = doctor.verify_conversion(cli_name, tmp_path / "verified.json")
    assert code == 1
    out = capsys.readouterr().out
    assert str(wrapper) in out
    assert "may be a wrapper script" in out
    assert SECRET_BODY not in out


@pytest.mark.parametrize("cli_name", ["claude", "codex", "pi"])
def test_verify_conversion_with_version_echo_wrapper_has_no_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_name: str,
) -> None:
    wrapper = _make_executable(
        tmp_path / "wrap" / cli_name,
        f"#!/bin/zsh\n# {SECRET_BODY}\necho 0.0.1\n".encode(),
    )
    monkeypatch.setenv("PATH", str(wrapper.parent))
    code = doctor.verify_conversion(cli_name, tmp_path / "verified.json")
    captured = capsys.readouterr()
    assert code == 1
    assert f"✖ {cli_name}:" in captured.out
    assert str(wrapper) in captured.out
    assert "may be a wrapper script" in captured.out
    assert SECRET_BODY not in captured.out
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("#!/bin/sh\necho 0.0.1\n", "invalid JSON"),
        ("#!/bin/sh\necho 123\n", "non-object JSON"),
        ("#!/bin/sh\necho early-failure >&2\nexit 7\n", "exit=7, stderr tail: 'early-failure'"),
        (
            "#!/bin/sh\nprintf '\\377\\376\\n'\n",
            "pipe error",
        ),
    ],
)
def test_codex_rpc_client_turns_bad_wrapper_output_into_verification_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str,
    expected: str,
) -> None:
    from ringleader.portability.verify.codex_client import Client

    original_send = Client._send

    def send_after_exit(self, value):
        self.process.wait(timeout=5)
        original_send(self, value)

    monkeypatch.setattr(Client, "_send", send_after_exit)
    version = 'if [ "$1" = "--version" ]; then echo "codex-cli 0.118.0"; exit 0; fi\n'
    body = body.replace("#!/bin/sh\n", "#!/bin/sh\n" + version, 1)
    wrapper = _make_executable(tmp_path / "wrap" / "codex", body.encode())
    monkeypatch.setenv("PATH", str(wrapper.parent))
    code = doctor.verify_conversion("codex", tmp_path / "verified.json")
    captured = capsys.readouterr()
    assert code == 1
    assert "✖ codex:" in captured.out
    assert expected in captured.out, f"stdout:\n{captured.out}\nstderr:\n{captured.err}"
    assert str(wrapper) in captured.out
    assert "may be a wrapper script" in captured.out
    assert "Traceback" not in captured.err
