import pytest
from ringleader.launchers import Launcher, LauncherError, document, launcher, parse, with_args

AGENTS = {
    "claude-code": {"--resume", "--fork-session", "-r", "-c", "--continue"},
    "codex": {"--profile", "-p", "--oss"},
    "pi": {"--session", "--fork", "--session-dir", "-c"},
    "opencode": {"--session", "--fork"},
}
PIX = {"agent": "pi", "args": ["--provider", "openai", "--model", "gpt-6.2-sol:max"]}


def test_a_configured_launcher_names_its_agent_and_extra_args():
    assert parse({"pix": PIX}, AGENTS) == (
        (Launcher("pix", "pi", ("--provider", "openai", "--model", "gpt-6.2-sol:max")),),
        (),
    )


def test_a_launcher_for_claude_is_stored_under_the_canonical_agent_and_shown_as_claude():
    item = launcher("cl-opus", "claude", ("--model", "opus"), AGENTS)
    assert (item.agent, document(item)) == (
        "claude-code",
        {"agent": "claude", "args": ["--model", "opus"]},
    )


def test_one_invalid_entry_keeps_the_valid_ones():
    found, problems = parse({"pix": PIX, "bad": {"agent": "emacs"}}, AGENTS)
    assert [item.name for item in found] == ["pix"]
    assert problems == (
        "launcher 'bad': unknown agent 'emacs' — pick one of claude, codex, opencode, pi",
    )


def test_launchers_that_are_not_an_object_are_one_problem():
    assert parse([], AGENTS) == (
        (),
        ('all launchers: "launchers" must be an object mapping a name to {agent, args}',),
    )


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"pix": "pi"}, 'needs an "agent" string'),
        ({"pix": {"agent": "pi", "args": "--model x"}}, "must be a list of strings"),
        ({"pix": {"agent": "pi", "args": [1]}}, "must be a list of strings"),
        ({"pix": {"agent": "pi", "args": ["a\0b"]}}, "must not contain NUL bytes"),
        ({"pix": {"agent": "emacs"}}, "unknown agent 'emacs'"),
        ({"pi": {"agent": "pi"}}, "is already an agent"),
        ({"claude": {"agent": "pi"}}, "is already an agent"),
        ({"claude-code": {"agent": "codex"}}, "is already an agent"),
        ({"Pix X": {"agent": "pi"}}, "must be lowercase"),
    ],
)
def test_invalid_launcher_config_names_the_problem(raw, message):
    found, problems = parse(raw, AGENTS)
    assert found == ()
    assert len(problems) == 1
    assert message in problems[0]


@pytest.mark.parametrize(
    ("agent", "args", "flag"),
    [
        ("pi", ("--session-dir", "/tmp/x"), "--session-dir"),
        ("pi", ("--session=abc",), "--session=abc"),
        ("claude", ("-c",), "-c"),
        ("codex", ("--profile", "local"), "--profile"),
        ("codex", ("-c", "model_provider=ollama"), "model_provider=ollama"),
        ("codex", ("--config=profile=local",), "profile=local"),
        ("codex", ("-pwork",), "-pwork"),
        ("codex", ("-cmodel_provider=oss",), "model_provider=oss"),
        ("codex", ("-c", "model_providers.openai.base_url=x"), "model_providers.openai.base_url=x"),
        ("claude", ("-rabc",), "-rabc"),
        ("opencode", ("--fork",), "--fork"),
    ],
)
def test_flags_that_pick_the_session_store_or_provider_are_refused(agent, args, flag):
    with pytest.raises(LauncherError, match=f"'{flag}' picks the session"):
        launcher("x", agent, args, AGENTS)


def test_codex_config_overrides_other_than_the_provider_are_allowed():
    item = launcher("cx-fast", "codex", ("-c", "model_reasoning_effort=low"), AGENTS)
    assert item.args == ("-c", "model_reasoning_effort=low")


def test_extra_args_follow_the_agents_own_arguments():
    assert with_args(("pi", "--session", "s1"), ("--model", "x")) == (
        "pi",
        "--session",
        "s1",
        "--model",
        "x",
    )


def test_extra_args_stay_before_the_end_of_options_marker():
    assert with_args(("pi", "--", "read the handoff"), ("--model", "x")) == (
        "pi",
        "--model",
        "x",
        "--",
        "read the handoff",
    )


@pytest.mark.parametrize(
    "argv",
    [("claude", "read it"), ("opencode", "--prompt", "read it"), ("pi", "--", "read it")],
)
def test_extra_args_go_before_a_prompt_whatever_its_shape(argv):
    assert with_args(argv, ("--model", "x"), prompted=True) == (
        argv[0],
        "--model",
        "x",
        *argv[1:],
    )


def test_every_launchable_agents_own_session_flags_are_refused():
    from ringleader import resume, scanner

    agents = resume.launcher_agents()
    for name in agents:
        source = scanner.source_by_name(name)
        for flag in (arg for arg in source.resume_argv("x")[1:] if arg.startswith("-")):
            with pytest.raises(LauncherError, match="picks the session"):
                launcher("x", name, (flag, "other"), agents)
