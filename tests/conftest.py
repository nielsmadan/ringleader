import difflib
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NoReturn

import pytest
from ringleader.devtools.isolation import agent_store_env
from ringleader.gitinfo import GIT_LOCATION_ENV, clean_git_env
from ringleader.portability import claude
from ringleader.tui.snapshot import normalize_text

from tui_helpers import press_keys_quickly

SKILLS_ROOT = Path(__file__).resolve().parent.parent / "skills"
GOLDENS_ROOT = Path(__file__).resolve().parent / "goldens"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--update-goldens",
        action="store_true",
        default=False,
        help="rewrite tests/goldens from the current output",
    )


def _replaced(text: str, replace: Mapping[str, str]) -> str:
    for old in sorted(replace, key=len, reverse=True):
        text = text.replace(old, replace[old])
    return text


def golden_checker(
    request: pytest.FixtureRequest, root: Path = GOLDENS_ROOT
) -> Callable[..., None]:
    def check(name: str, text: str, *, replace: Mapping[str, str] | None = None) -> None:
        path = root / f"{name}.txt"
        actual = normalize_text(_replaced(text, replace or {}))
        if request.config.getoption("--update-goldens"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(actual, encoding="utf-8")
            return
        if not path.exists():
            pytest.fail(
                f"no golden at {path}: run uv run pytest {request.node.nodeid} --update-goldens"
            )
        expected = path.read_text(encoding="utf-8")
        if actual != expected:
            diff = difflib.unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=f"{name}.txt (golden)",
                tofile=f"{name}.txt (actual)",
            )
            pytest.fail("golden mismatch:\n" + "".join(diff), pytrace=False)

    return check


@pytest.fixture
def golden(request: pytest.FixtureRequest) -> Callable[..., None]:
    return golden_checker(request)


@pytest.fixture
def quick_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    press_keys_quickly(monkeypatch)


@pytest.fixture(autouse=True)
def _no_real_antigravity_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # `rl install statusline` acts on every agent it finds, so none may be the machine's own
    absent = tmp_path / "no-antigravity" / "settings.json"
    monkeypatch.setenv("RINGLEADER_ANTIGRAVITY_SETTINGS", str(absent))


@pytest.fixture(autouse=True)
def _no_real_model_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: Sequence[str], **_: object) -> NoReturn:
        raise AssertionError(f"a test reached a real model CLI: {argv[0]}")

    monkeypatch.setattr("ringleader.models.proc.run_model_process", refuse)


@pytest.fixture(autouse=True)
def _no_native_usage_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> NoReturn:
        raise AssertionError("a test reached the native Claude Keychain adapter")

    monkeypatch.setattr("ringleader.usage.claude_keychain.read_credentials", refuse)
    monkeypatch.setattr("ringleader.usage.claude_keychain._load_frameworks", refuse)


@pytest.fixture(autouse=True)
def _no_real_security_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(
        argv: Sequence[str],
        stdin: bytes,
        *,
        deadline: float | None = None,
        cancel: object = None,
    ) -> NoReturn:
        raise AssertionError("a test reached the real /usr/bin/security")

    monkeypatch.setattr("ringleader.usage.secret_store.run_security", refuse)


@pytest.fixture(scope="session")
def skill_dirs():
    """The bundled skills, discovered once. Shared so the files that check them cannot
    disagree about what counts as a skill."""
    return sorted(p for p in SKILLS_ROOT.glob("ringleader-*") if (p / "SKILL.md").is_file())


_BUNDLED_TOOLS = frozenset({"hooklinesinker", "slimetrail"})


def _strip_bundled_tools(raw_path: str, tmp_path_factory: pytest.TempPathFactory) -> str:
    folders = []
    for index, folder in enumerate(raw_path.split(os.pathsep)):
        if not folder or not any((Path(folder) / tool).exists() for tool in _BUNDLED_TOOLS):
            folders.append(folder)
            continue
        try:
            entries = [
                entry for entry in Path(folder).iterdir() if entry.name not in _BUNDLED_TOOLS
            ]
        except OSError:
            continue
        mirror = tmp_path_factory.mktemp(f"path-{index}")
        for entry in entries:
            (mirror / entry.name).symlink_to(entry)
        folders.append(str(mirror))
    return os.pathsep.join(folders)


@pytest.fixture(scope="session")
def path_without_bundled_tools(tmp_path_factory):
    """PATH with each folder holding a bundled tool replaced by a mirror of its other
    entries, so the real agent CLIs stay reachable."""
    return [_strip_bundled_tools(os.environ.get("PATH", ""), tmp_path_factory)]


def _isolate_git_env(patch: pytest.MonkeyPatch) -> None:
    for name in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", *GIT_LOCATION_ENV):
        patch.delenv(name, raising=False)
    patch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    patch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def isolate_agent_environment(monkeypatch, tmp_path, tmp_path_factory, path_without_bundled_tools):
    for name, value in agent_store_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    # keeps `rl doctor` from finding — and running — the machine's real hooklinesinker or slimetrail
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "_data"))
    monkeypatch.delenv("RINGLEADER_HOOKLINESINKER", raising=False)
    if any(
        shutil.which(tool, path=path_without_bundled_tools[0]) is not None
        for tool in _BUNDLED_TOOLS
    ):
        path_without_bundled_tools[0] = _strip_bundled_tools(
            path_without_bundled_tools[0], tmp_path_factory
        )
    monkeypatch.setenv("PATH", path_without_bundled_tools[0])
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "_state"))
    monkeypatch.setenv("HOME", str(tmp_path / "_home"))
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(tmp_path / "_claude-secure"))
    for name in (
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "PI_SESSION_ID",
        "OPENCODE_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "OPENCODE_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "PI_CODING_AGENT_DIR",
        "QWEN_HOME",
        "KIMI_CODE_HOME",
        "ANTHROPIC_MODEL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MANAGEMENT_KEY",
        "FACTORY_API_KEY",
        "OPENCODE_API_KEY",
        "AI_GATEWAY_API_KEY",
        "CODEX_HOME",
        "OPENCODE_DB",
        "RINGLEADER_USAGE_SECRET_FILE",
        "SLIMETRAIL_CONFIG",
        "DEVIN_SESSIONS_DIR",
        "ANTIGRAVITY_DATA_DIR",
        "PI_CODING_AGENT_SESSION_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    _isolate_git_env(monkeypatch)
    monkeypatch.setattr(claude, "MANAGED_SETTINGS", {})


_GUARDED_GIT_CONFIG = (
    r"^(core\.(worktree|bare|hookspath)|user\.|commit\.|gpg\.|tag\.|remote\..*\.url$)"
)


def _guarded_git_config(config: Path) -> str | None:
    result = subprocess.run(
        ["git", "config", "--file", str(config), "--get-regexp", _GUARDED_GIT_CONFIG],
        capture_output=True,
        text=True,
        check=False,
        env=clean_git_env({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}),
    )
    return result.stdout if result.returncode in (0, 1) else None


def _shared_git_config() -> tuple[Path, str] | None:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(SKILLS_ROOT.parent),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=clean_git_env(),
    )
    if result.returncode != 0:
        return None
    config = Path(result.stdout.strip()) / "config"
    if not config.is_file():
        return None
    guarded = _guarded_git_config(config)
    return (config, guarded) if guarded is not None else None


@pytest.fixture(autouse=True, scope="session")
def guard_live_state(tmp_path_factory):
    """Every rl command defaults `--registry` to the user's real registry, so one missing
    `--registry` in a test would read and overwrite live session state. Point the whole
    state dir at a throwaway path for the session.

    `XDG_DATA_HOME` is the one lever that works: `paths.state_dir()` reads it on every
    call, so every helper built on it moves together — registry, archive root, config,
    publish receipts — whereas patching `default_registry` would miss the copy each
    command module bound at import time.

    Prevention rather than the snapshot-and-restore this used to attempt: `rl data
    migrate` moved the live file under `~/.local/share`, where the user's own session-end
    hooks write it while the suite runs, so restoring a snapshot would sooner or later
    revert one of their writes."""
    shared_config = _shared_git_config()
    patch = pytest.MonkeyPatch()
    patch.setenv("XDG_DATA_HOME", str(tmp_path_factory.mktemp("xdg-data")))
    _isolate_git_env(patch)
    yield
    patch.undo()
    if shared_config is not None:
        config_path, before = shared_config
        if config_path.is_file():
            after = _guarded_git_config(config_path)
            if after is not None and after != before:
                pytest.fail(f"test run modified shared git config: {config_path}")
