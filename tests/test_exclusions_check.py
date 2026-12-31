import json
from pathlib import Path

import pytest
from ringleader import paths, registry

import cleanup_world as world
from cleanup_world import add, rl, rl_json, session_id


def _check_json(capsys, *argv):
    return rl_json(capsys, "data", "exclusions", "--check", *argv)


def _check_text(capsys, *argv):
    return rl(capsys, "data", "exclusions", "--check", *argv)


def test_listed_by_id_and_claude_aliases(tmp_path, capsys):
    claude_id = session_id("claude-code", "secret")
    codex_id = session_id("codex", "secret")
    anti_id = session_id("antigravity", "secret")
    world.exclude(
        tmp_path,
        sessions=[
            ("claude-code", claude_id),
            ("codex", codex_id),
            ("antigravity", anti_id),
            ("opencode", "ses_hidden"),
            ("devin", "org/shy-lynx"),
        ],
    )

    for arg, expected_session in (
        (f"claude:{claude_id}", f"claude-code:{claude_id}"),
        (f"claude-code:{claude_id}", f"claude-code:{claude_id}"),
        (f"claude:{claude_id.upper()}", f"claude-code:{claude_id.upper()}"),
        (f"codex:{codex_id}", f"codex:{codex_id}"),
        (f"antigravity:{anti_id}", f"antigravity:{anti_id}"),
        ("opencode:ses_hidden", "opencode:ses_hidden"),
        ("devin:org/shy-lynx", "devin:org/shy-lynx"),
    ):
        code, doc = _check_json(capsys, arg)
        assert (code, doc) == (
            0,
            {
                "version": 1,
                "kind": "session_exclusion_check",
                "session": expected_session,
                "excluded": True,
            },
        )


def test_listed_by_path_with_and_without_path_flag(tmp_path, capsys):
    sid = session_id("codex", "in-folder")
    other_sid = session_id("codex", "by-file-name")
    folder = tmp_path / "private"
    named_file = tmp_path / "single" / f"rollout-2026-09-01T10-00-00-{other_sid}.jsonl"
    world.exclude(tmp_path, folders=[folder, named_file])

    missing_transcript = folder / "never-created.jsonl"
    assert not missing_transcript.exists()

    code, doc = _check_json(capsys, f"codex:{sid}", "--path", str(missing_transcript))
    assert (code, doc["excluded"]) == (0, True)

    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["excluded"]) == (0, False)

    code, doc = _check_json(capsys, f"codex:{other_sid}")
    assert (code, doc["excluded"]) == (0, True)


def test_path_spellings_relative_symlinks_dotdot_and_different_sessions(
    tmp_path, capsys, monkeypatch
):
    excluded_id = session_id("codex", "listed-id")
    other_id = session_id("codex", "other-id")
    real_dir = tmp_path / "real" / "private"
    sub_dir = real_dir / "sub"
    sub_dir.mkdir(parents=True)
    link_dir = tmp_path / "link-private"
    link_dir.symlink_to(real_dir)
    holder = tmp_path / "holder"
    holder.mkdir()
    sub_link = holder / "via-sub"
    sub_link.symlink_to(sub_dir)

    world.exclude(tmp_path, sessions=[("codex", excluded_id)], folders=[real_dir])
    monkeypatch.chdir(tmp_path)

    for path_arg in (
        "real/private/missing.jsonl",
        f"{real_dir}/sub/..",
        f"{real_dir}/sub/../missing.jsonl",
        f"{link_dir}/missing.jsonl",
        f"{sub_link}/../missing.jsonl",
    ):
        code, doc = _check_json(capsys, f"codex:{other_id}", "--path", path_arg)
        assert (path_arg, code, doc["excluded"]) == (path_arg, 0, True)

    code, doc = _check_json(
        capsys, f"codex:{excluded_id}", "--path", str(tmp_path / "unlisted" / "other.jsonl")
    )
    assert (code, doc["excluded"]) == (0, True)

    if Path("/tmp").is_symlink() and Path("/tmp").resolve() == Path("/private/tmp"):
        marker = f"rl-excl-check-{excluded_id}"
        world.exclude(tmp_path, folders=[f"/private/tmp/{marker}"])
        code, doc = _check_json(
            capsys, f"codex:{other_id}", "--path", f"/tmp/{marker}/session.jsonl"
        )
        assert (code, doc["excluded"]) == (0, True)

        world.exclude(tmp_path, folders=[f"/tmp/{marker}"])
        code, doc = _check_json(
            capsys, f"codex:{other_id}", "--path", f"/private/tmp/{marker}/session.jsonl"
        )
        assert (code, doc["excluded"]) == (0, True)


def test_file_moved_since_it_was_listed(tmp_path, capsys):
    original = add("codex", "moved", cwd="/work/hidden")
    sid = session_id("codex", "moved")
    rl(capsys, "session", "refresh")
    assert rl(capsys, "session", "archive", f"codex:{sid}")[0] == 0
    [row] = registry.load_registry(paths.default_registry())["archived"]
    archive_path = Path(row["archivePath"])
    assert archive_path.exists()
    assert not original.exists()

    world.exclude(tmp_path, folders=[original.parent])

    code, doc = _check_json(capsys, f"codex:{sid}", "--path", str(archive_path))
    assert (code, doc["excluded"]) == (0, True)

    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["excluded"]) == (0, True)

    unrelated_sid = session_id("codex", "unrelated")
    code, doc = _check_json(capsys, f"codex:{unrelated_sid}", "--path", str(archive_path))
    assert (code, doc["excluded"]) == (0, True)


def test_fork_of_listed_session_known_only_from_registry(tmp_path, capsys):
    origin_id = session_id("claude-code", "origin")
    fork_id = session_id("codex", "fork-1")
    grandchild_id = session_id("pi", "fork-2")
    world.exclude(tmp_path, sessions=[("claude-code", origin_id)])

    extra_reg = tmp_path / "other-registry.json"
    reg_data = {
        **registry.empty_registry(),
        "conversionLineage": {
            f"codex:{fork_id}": {
                "source": {"agent": "claude-code", "nativeId": origin_id},
                "target": {"agent": "codex", "nativeId": fork_id},
            },
            f"pi:{grandchild_id}": {
                "source": {"agent": "codex", "nativeId": fork_id},
                "target": {"agent": "pi", "nativeId": grandchild_id},
            },
        },
    }
    extra_reg.write_text(json.dumps(reg_data))

    assert _check_json(capsys, f"codex:{fork_id}")[1]["excluded"] is False
    assert _check_json(capsys, f"pi:{grandchild_id}")[1]["excluded"] is False

    code, doc = _check_json(capsys, f"codex:{fork_id}", "--registry", str(extra_reg))
    assert (code, doc["excluded"]) == (0, True)

    code, doc = _check_json(capsys, f"pi:{grandchild_id}", "--registry", str(extra_reg))
    assert (code, doc["excluded"]) == (0, True)


def test_not_listed_no_list_and_empty_list(tmp_path, capsys):
    open_id = session_id("claude-code", "open")
    other_id = session_id("claude-code", "other")

    code, doc = _check_json(capsys, f"claude:{open_id}")
    assert (code, doc) == (
        0,
        {
            "version": 1,
            "kind": "session_exclusion_check",
            "session": f"claude-code:{open_id}",
            "excluded": False,
        },
    )

    world.exclude(tmp_path)
    code, doc = _check_json(capsys, f"claude:{open_id}")
    assert (code, doc["excluded"]) == (0, False)

    world.exclude(tmp_path, sessions=[("claude-code", other_id)])
    code, doc = _check_json(capsys, f"claude:{open_id}")
    assert (code, doc["excluded"]) == (0, False)


def test_plain_text_output_is_one_line(tmp_path, capsys):
    listed_id = session_id("codex", "listed")
    open_id = session_id("codex", "open")
    world.exclude(tmp_path, sessions=[("codex", listed_id)])

    code, out, err = _check_text(capsys, f"codex:{listed_id}")
    assert (code, err) == (0, "")
    assert out.splitlines() == [f"codex:{listed_id}: excluded"]

    code, out, err = _check_text(capsys, f"codex:{open_id}")
    assert (code, err) == (0, "")
    assert out.splitlines() == [f"codex:{open_id}: not excluded"]


def test_malformed_list_missing_list_and_unreadable_registry_refuse(tmp_path, capsys):
    sid = session_id("codex", "any")

    bad_list = tmp_path / "bad.json"
    bad_list.write_text("{ malformed")
    world.set_config(exclude_file=str(bad_list))

    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc

    code, out, err = _check_text(capsys, f"codex:{sid}")
    assert (code, out) == (1, "")
    assert "cannot use the exclusion list" in err

    bad_list.unlink()
    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc

    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "other"))])
    default_reg = paths.default_registry()
    default_reg.parent.mkdir(parents=True, exist_ok=True)
    default_reg.write_text("{ corrupt registry")

    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc

    default_reg.unlink()
    unreadable_reg = tmp_path / "unreadable.json"
    unreadable_reg.write_text("{}")
    unreadable_reg.chmod(0o000)
    try:
        code, doc = _check_json(capsys, f"codex:{sid}", "--registry", str(unreadable_reg))
        assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
        assert "excluded" not in doc
    finally:
        unreadable_reg.chmod(0o600)

    broken_reg = tmp_path / "broken-registry.json"
    broken_reg.symlink_to(tmp_path / "does-not-exist.json")
    code, doc = _check_json(capsys, f"codex:{sid}", "--registry", str(broken_reg))
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc

    unreadable_list = world.exclude(tmp_path, sessions=[("codex", session_id("codex", "other"))])
    unreadable_list.chmod(0o000)
    try:
        code, doc = _check_json(capsys, f"codex:{sid}")
        assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
        assert "excluded" not in doc
    finally:
        unreadable_list.chmod(0o600)

    paths.config_path().write_bytes(b"\xff\xfe")
    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc
    code, out, err = _check_text(capsys, f"codex:{sid}")
    assert (code, out) == (1, "")
    assert "cannot read" in err

    paths.config_path().write_text(
        f'{{"exclude_file": "{unreadable_list}", "exclude_file": "{unreadable_list}"}}'
    )
    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc

    with pytest.raises(SystemExit) as raised:
        rl(capsys, "data", "exclusions", "--path", "/tmp/some.jsonl")
    assert raised.value.code == 2


def test_missing_explicit_registry_refuses_when_list_is_active(tmp_path, capsys):
    sid = session_id("codex", "any")
    missing_reg = tmp_path / "missing-registry.json"
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "other"))])
    assert not paths.default_registry().exists()

    code, doc = _check_json(capsys, f"codex:{sid}")
    assert (code, doc["excluded"]) == (0, False)

    code, doc = _check_json(capsys, f"codex:{sid}", "--registry", str(missing_reg))
    assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
    assert "excluded" not in doc
    code, out, err = _check_text(capsys, f"codex:{sid}", "--registry", str(missing_reg))
    assert (code, out) == (1, "")
    assert "registry file not found" in err

    world.set_config(exclude_file=None)
    code, doc = _check_json(capsys, f"codex:{sid}", "--registry", str(missing_reg))
    assert (code, doc["excluded"]) == (0, False)


@pytest.mark.parametrize(
    "argv",
    [
        ("--check", f"codex:{session_id('codex', 'x')}", "--forget"),
        ("--check", f"codex:{session_id('codex', 'x')}", "--index", "/tmp"),
        ("--path", "/tmp/some.jsonl"),
        ("--check", f"codex:{session_id('codex', 'x')}", "--path", ""),
        ("--check", f"codex:{session_id('codex', 'x')}", "--path", "/tmp/bad\0path"),
        ("--check", session_id("codex", "x")),
        ("--check", f":{session_id('codex', 'x')}"),
        ("--check", "codex:"),
        ("--check", f"unknown:{session_id('codex', 'x')}"),
        ("--check", f"CLAUDE:{session_id('claude-code', 'x')}"),
        ("--check", f"codex:{session_id('codex', 'x')[:8]}"),
        ("--check", f"claude:{session_id('claude-code', 'x')[:12]}"),
        ("--check", f"pi:{session_id('pi', 'x')[:18]}"),
        ("--check", "antigravity:short-id"),
        ("--check", f"codex:{session_id('codex', 'x')}.jsonl"),
        ("--check", "devin:a/b/c"),
        ("--check", "opencode:ses/bad"),
    ],
)
def test_usage_errors_exit_two_and_never_return_false(argv, tmp_path, capsys):
    listed_id = session_id("codex", "x")
    world.exclude(
        tmp_path,
        sessions=[
            ("codex", listed_id),
            ("claude-code", session_id("claude-code", "x")),
            ("pi", session_id("pi", "x")),
        ],
    )

    for extra in ((), ("--json",)):
        with pytest.raises(SystemExit) as raised:
            rl(capsys, "data", "exclusions", *argv, *extra)
        out = capsys.readouterr()
        assert raised.value.code == 2
        assert out.out == ""
        assert out.err


def test_transcript_is_not_opened_and_nothing_is_written_or_indexed(tmp_path, capsys):
    excluded_path = add("claude-code", "secret")
    open_path = add("claude-code", "open")
    excluded_id = session_id("claude-code", "secret")
    open_id = session_id("claude-code", "open")
    world.exclude(tmp_path, sessions=[("claude-code", excluded_id)])

    bad_index = paths.analysis_dir() / "index-v99.sqlite"
    bad_index.parent.mkdir(parents=True, exist_ok=True)
    bad_index.write_text("not a sqlite database")

    before_state = world.snapshot(paths.state_dir())

    with world.opened_files() as opened:
        code_a, doc_a = _check_json(capsys, f"claude:{excluded_id}", "--path", str(excluded_path))
        code_b, doc_b = _check_json(capsys, f"claude:{open_id}", "--path", str(open_path))

    assert (code_a, doc_a["excluded"]) == (0, True)
    assert (code_b, doc_b["excluded"]) == (0, False)
    assert str(excluded_path) not in opened
    assert str(open_path) not in opened
    assert str(bad_index) not in opened
    assert world.snapshot(paths.state_dir()) == before_state

    with world.opened_files() as control_opened:
        open_path.read_text(encoding="utf-8")
    assert str(open_path) in control_opened
