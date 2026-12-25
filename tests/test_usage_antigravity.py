import json
from datetime import UTC, datetime, timedelta

import pytest
from ringleader.cli import main
from ringleader.paths import state_dir
from ringleader.usage import remote_cache
from ringleader.usage.accounts import detected_id
from ringleader.usage.antigravity_limits import (
    MAX_BUCKETS,
    MAX_CAPTURE_BYTES,
    CaptureError,
    read_capture,
)
from ringleader.usage.remote_types import QuotaWindow

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
RESET = NOW + timedelta(days=5)
ACCOUNT = detected_id("antigravity", "statusline")


def capture_body(*, age=timedelta(seconds=30), quota=None):
    return {
        "version": 1,
        "captured_at": int((NOW - age).timestamp()),
        "quota": {
            "gemini-weekly": {"remaining_fraction": 0.6, "reset_time": RESET.isoformat()},
            "3p-weekly": {"remaining_fraction": 0.9, "reset_time": RESET.isoformat()},
        }
        if quota is None
        else quota,
    }


def write_capture(body=None):
    state_dir().mkdir(parents=True, exist_ok=True)
    path = state_dir() / "antigravity-limits.json"
    path.write_text(json.dumps(capture_body() if body is None else body))
    return path


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)


def _usage(capsys, *argv):
    assert main(["usage", *argv]) == 0
    return json.loads(capsys.readouterr().out)


def _report(capsys, mode="--cached"):
    document = _usage(capsys, "subscription", "--json", f"--account={ACCOUNT}", mode)
    [result] = document["results"]
    return result


def test_two_buckets_become_two_windows():
    captured, windows = read_capture(write_capture(), NOW)
    assert captured == (NOW - timedelta(seconds=30)).isoformat()
    assert windows == (
        QuotaWindow("3p-weekly", "Third-party weekly", 10.0, 10080, RESET.isoformat()),
        QuotaWindow("gemini-weekly", "Gemini weekly", 40.0, 10080, RESET.isoformat()),
    )


def test_a_reset_time_with_nanoseconds_is_read():
    bucket = {"remaining_fraction": 0.5, "reset_time": "2026-12-29T12:00:00.123456789Z"}
    _, [window] = read_capture(write_capture(capture_body(quota={"3p-weekly": bucket})), NOW)
    assert window.resets_at == "2026-12-29T12:00:00.123456+00:00"


def test_an_unknown_bucket_keeps_its_name():
    quota = {"image-daily": {"remaining_fraction": 0.25, "reset_time": "2026-11-29T00:00:00Z"}}
    _, windows = read_capture(write_capture(capture_body(quota=quota)), NOW)
    assert windows == (
        QuotaWindow("image-daily", "image-daily", 75.0, None, "2026-11-29T00:00:00+00:00"),
    )


def test_a_bucket_name_outside_the_contract_is_left_out():
    quota = {"Someone@Example": {"remaining_fraction": 0.5}, "3p-weekly": {}}
    _, windows = read_capture(write_capture(capture_body(quota=quota)), NOW)
    assert [window.key for window in windows] == ["3p-weekly"]


@pytest.mark.parametrize(
    "bucket",
    [
        {},
        {"remaining_fraction": None},
        {"remaining_fraction": "0.5"},
        {"remaining_fraction": True},
        {"remaining_fraction": -0.1},
        {"remaining_fraction": 1.5},
        {"remaining_fraction": float("nan")},
        {"remaining_fraction": float("inf")},
        "full",
    ],
)
def test_an_unusable_fraction_is_unknown(bucket):
    _, [window] = read_capture(write_capture(capture_body(quota={"3p-weekly": bucket})), NOW)
    assert window.used_percent is None


@pytest.mark.parametrize("flag", [True, "no", 0])
def test_a_disabled_bucket_reports_no_figures(flag):
    bucket = {"disabled": flag, "remaining_fraction": 0.5, "reset_time": RESET.isoformat()}
    _, [window] = read_capture(write_capture(capture_body(quota={"3p-weekly": bucket})), NOW)
    assert (window.used_percent, window.resets_at) == (None, None)


def test_a_bucket_marked_not_disabled_reports_its_figures():
    bucket = {"disabled": False, "remaining_fraction": 0.5}
    _, [window] = read_capture(write_capture(capture_body(quota={"3p-weekly": bucket})), NOW)
    assert window.used_percent == 50.0


@pytest.mark.parametrize(
    "reset",
    ["soon", "2026-12-01", "2026-12-01T00:00:00", "0001-01-01T00:00:00+23:00", 1795000000, None],
)
def test_an_unusable_reset_time_is_unknown(reset):
    bucket = {"remaining_fraction": 0.5, "reset_time": reset}
    _, [window] = read_capture(write_capture(capture_body(quota={"3p-weekly": bucket})), NOW)
    assert (window.used_percent, window.resets_at) == (50.0, None)


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        "[" * 30000,
        '{"version": 1, "captured_at": ' + "9" * 5000 + ', "quota": {}}',
        " " * (MAX_CAPTURE_BYTES + 1),
    ],
    ids=["not-json", "not-an-object", "deep-nesting", "huge-number", "too-large"],
)
def test_unparseable_captures_are_invalid(text):
    path = write_capture()
    path.write_text(text)
    with pytest.raises(CaptureError):
        read_capture(path, NOW)


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"version": True},
        {"captured_at": None},
        {"captured_at": 1.5},
        {"captured_at": 0},
        {"captured_at": 10**30},
        {"captured_at": int((NOW + timedelta(minutes=5)).timestamp())},
        {"quota": None},
        {"quota": []},
        {"quota": {f"bucket-{index}": {} for index in range(MAX_BUCKETS + 1)}},
    ],
)
def test_captures_outside_the_contract_are_invalid(change):
    path = write_capture({**capture_body(), **change})
    with pytest.raises(CaptureError):
        read_capture(path, NOW)


def test_a_slightly_future_capture_counts_as_taken_now():
    captured, _ = read_capture(write_capture(capture_body(age=timedelta(seconds=-30))), NOW)
    assert captured == NOW.isoformat()


def test_a_missing_capture_is_no_report(tmp_path):
    assert read_capture(tmp_path / "absent.json", NOW) is None


def test_a_symlinked_capture_is_not_followed(tmp_path):
    target = write_capture()
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(CaptureError):
        read_capture(link, NOW)


def test_a_directory_is_not_a_capture(tmp_path):
    with pytest.raises(CaptureError):
        read_capture(tmp_path, NOW)


def test_the_account_appears_with_its_capture(capsys):
    assert _usage(capsys, "account", "list", "--json")["accounts"] == []
    write_capture()
    assert _usage(capsys, "account", "list", "--json")["accounts"] == [
        {
            "id": ACCOUNT,
            "label": "Antigravity",
            "provider": "antigravity",
            "origin": "detected",
            "scope": "subscription",
            "credential": "antigravity_capture",
            "signed_in": None,
            "hidden": False,
            "created_at": None,
        }
    ]


@pytest.mark.parametrize("mode", ["--cached", "--refresh"])
def test_the_account_reports_its_capture(capsys, mode):
    write_capture()
    result = _report(capsys, mode)
    assert result["account"] == {
        "id": ACCOUNT,
        "label": "Antigravity",
        "provider": "antigravity",
        "origin": "detected",
    }
    assert (result["provider"], result["status"], result["cached"], result["stale"]) == (
        "antigravity",
        "ok",
        True,
        False,
    )
    assert result["fetched_at"] == (NOW - timedelta(seconds=30)).isoformat()
    assert [(w["key"], w["used_percent"], w["resets_at"]) for w in result["data"]["windows"]] == [
        ("3p-weekly", 10.0, RESET.isoformat()),
        ("gemini-weekly", 40.0, RESET.isoformat()),
    ]


def test_an_old_capture_is_stale(capsys):
    write_capture(capture_body(age=timedelta(minutes=11)))
    result = _report(capsys)
    assert (result["status"], result["stale"]) == ("ok", True)


def test_an_elapsed_window_reads_as_expired(capsys):
    past = (NOW - timedelta(hours=1)).isoformat()
    quota = {"gemini-weekly": {"remaining_fraction": 1, "reset_time": past}}
    write_capture(capture_body(quota=quota))
    assert main(["usage", "subscription", f"--account={ACCOUNT}", "--cached"]) == 0
    assert f"  Gemini weekly (10,080 min)   expired at {past}\n" in capsys.readouterr().out


def test_an_invalid_capture_is_an_error(capsys):
    write_capture({"version": 9})
    result = _report(capsys)
    assert (result["status"], result["data"], result["diagnostic"]["code"]) == (
        "error",
        None,
        "capture_invalid",
    )


def test_empty_unreadable_fifo_and_nan_antigravity_captures(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(CaptureError):
        read_capture(empty, NOW)

    unreadable = tmp_path / "locked.json"
    unreadable.write_text(json.dumps(capture_body()), encoding="utf-8")
    unreadable.chmod(0)
    try:
        with pytest.raises(CaptureError):
            read_capture(unreadable, NOW)
    finally:
        unreadable.chmod(0o600)

    fifo = tmp_path / "fifo.json"
    import os
    import signal

    os.mkfifo(fifo)
    previous = signal.signal(
        signal.SIGALRM, lambda *_: pytest.fail("antigravity capture read blocked")
    )
    signal.alarm(5)
    try:
        with pytest.raises(CaptureError):
            read_capture(fifo, NOW)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    nan_cap = tmp_path / "nan.json"
    nan_cap.write_text('{"version": 1, "captured_at": NaN, "quota": {}}', encoding="utf-8")
    with pytest.raises(CaptureError):
        read_capture(nan_cap, NOW)


def test_antigravity_damaged_window_keeps_sibling_window():
    quota = {
        "gemini-weekly": {"remaining_fraction": float("nan"), "reset_time": RESET.isoformat()},
        "3p-weekly": {"remaining_fraction": 0.9, "reset_time": RESET.isoformat()},
    }
    _, windows = read_capture(write_capture(capture_body(quota=quota)), NOW)
    by_key = {w.key: w for w in windows}
    assert by_key["gemini-weekly"].used_percent is None
    assert by_key["3p-weekly"].used_percent == 10.0


def test_invalid_utf8_in_antigravity_capture_is_tolerated(tmp_path):
    p = tmp_path / "antigravity-limits.json"
    payload = json.dumps({**capture_body(), "note": "PLACEHOLDER"}).encode("utf-8")
    p.write_bytes(payload.replace(b"PLACEHOLDER", b"\xff\xfe"))
    captured, windows = read_capture(p, NOW)
    assert captured == (NOW - timedelta(seconds=30)).isoformat()
    assert len(windows) == 2
