import json
import os
import signal
from datetime import UTC, datetime, timedelta

import pytest
from ringleader.usage.claude_limits import (
    CaptureError,
    read_capture,
    read_windows,
    read_windows_report,
)

NOW = datetime(2026, 8, 22, 12, 0, 0, tzinfo=UTC)
CAPTURED = int(NOW.timestamp()) - 60  # one minute old: fresh
RESETS_5H = int(NOW.timestamp()) + 3600  # an hour out: current
RESETS_7D = int(NOW.timestamp()) + 86400


def _write(tmp_path, body):
    p = tmp_path / "claude-limits.json"
    p.write_text(json.dumps(body), encoding="utf-8")
    return p


def _capture(five=23.5, seven=41.2, captured_at=CAPTURED):
    return {
        "captured_at": captured_at,
        "rate_limits": {
            "five_hour": {"used_percentage": five, "resets_at": RESETS_5H},
            "seven_day": {"used_percentage": seven, "resets_at": RESETS_7D},
        },
    }


def test_reads_both_windows(tmp_path):
    got = read_windows(_write(tmp_path, _capture()), NOW)

    by = {w.window: w for w in got}
    assert sorted(by) == ["5h", "weekly"]
    assert by["5h"].used_percent == 23.5
    assert by["5h"].window_minutes == 300
    assert by["5h"].source == "claude"
    assert by["weekly"].used_percent == 41.2
    assert by["weekly"].window_minutes == 10080
    assert by["5h"].resets_at.startswith("2026-")


def test_epoch_shaped_percentage_is_dropped(tmp_path):
    # claude-code#52326: used_percentage can carry the resets_at epoch
    got = read_windows(_write(tmp_path, _capture(five=RESETS_5H)), NOW)

    assert [w.window for w in got] == ["weekly"]


def test_rounding_overshoot_is_clamped(tmp_path):
    got = read_windows(_write(tmp_path, _capture(five=100.4)), NOW)

    assert next(w for w in got if w.window == "5h").used_percent == 100.0


def test_non_finite_and_bool_are_rejected(tmp_path):
    for bad in ("NaN", "Infinity", "true"):
        p = tmp_path / "claude-limits.json"
        p.write_text(
            f'{{"captured_at": {CAPTURED}, "rate_limits": {{"five_hour": '
            f'{{"used_percentage": {bad}, "resets_at": {RESETS_5H}}}}}}}',
            encoding="utf-8",
        )
        assert read_windows(p, NOW) == [], bad


def test_stale_capture_yields_nothing(tmp_path):
    old = int(NOW.timestamp()) - 601
    assert read_windows(_write(tmp_path, _capture(captured_at=old)), NOW) == []


def test_expired_window_is_still_returned_for_the_caller_to_judge(tmp_path):
    body = _capture()
    body["rate_limits"]["five_hour"]["resets_at"] = int(NOW.timestamp()) - 10
    got = read_windows(_write(tmp_path, body), NOW)

    # read_windows reports what was captured; window_is_current decides currency
    assert {w.window for w in got} == {"5h", "weekly"}


def test_missing_file_and_null_rate_limits_and_garbage(tmp_path):
    assert read_windows(tmp_path / "nope.json", NOW) == []
    assert read_windows(_write(tmp_path, {"captured_at": CAPTURED, "rate_limits": None}), NOW) == []
    p = tmp_path / "claude-limits.json"
    p.write_text("{not json", encoding="utf-8")
    assert read_windows(p, NOW) == []


def test_one_window_absent(tmp_path):
    body = {
        "captured_at": CAPTURED,
        "rate_limits": {"seven_day": {"used_percentage": 5.0, "resets_at": RESETS_7D}},
    }
    assert [w.window for w in read_windows(_write(tmp_path, body), NOW)] == ["weekly"]


def test_millisecond_scale_resets_at_drops_window(tmp_path):
    body = _capture()
    body["rate_limits"]["five_hour"]["resets_at"] = 999999999999999
    got = read_windows(_write(tmp_path, body), NOW)

    assert [w.window for w in got] == ["weekly"]


def test_captured_at_out_of_range_yields_nothing(tmp_path):
    assert read_windows(_write(tmp_path, _capture(captured_at=999999999999999)), NOW) == []


def test_huge_resets_at_drops_window(tmp_path):
    body = _capture()
    body["rate_limits"]["five_hour"]["resets_at"] = 10**400
    got = read_windows(_write(tmp_path, body), NOW)

    assert [w.window for w in got] == ["weekly"]


def test_huge_captured_at_yields_nothing(tmp_path):
    assert read_windows(_write(tmp_path, _capture(captured_at=10**400)), NOW) == []


def test_huge_used_percentage_drops_window(tmp_path):
    body = _capture()
    body["rate_limits"]["five_hour"]["used_percentage"] = 10**400
    got = read_windows(_write(tmp_path, body), NOW)

    assert [w.window for w in got] == ["weekly"]


def test_5000_digit_captured_at_is_invalid_not_a_crash(tmp_path):
    p = tmp_path / "claude-limits.json"
    p.write_text(f'{{"captured_at": {"9" * 5000}, "rate_limits": {{}}}}', encoding="utf-8")
    assert read_windows(p, NOW) == []
    with pytest.raises(CaptureError):
        read_capture(p, NOW)
    windows, error = read_windows_report(p, NOW)
    assert windows == []
    assert error is not None


def test_fifo_capture_does_not_block(tmp_path):
    p = tmp_path / "claude-limits.json"
    os.mkfifo(p)
    previous = signal.signal(signal.SIGALRM, lambda *_: pytest.fail("claude capture read blocked"))
    signal.alarm(5)
    try:
        assert read_windows(p, NOW) == []
        with pytest.raises(CaptureError):
            read_capture(p, NOW)
        windows, error = read_windows_report(p, NOW)
        assert windows == []
        assert error is not None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_future_captured_at_is_invalid_beyond_tolerance(tmp_path):
    future = int((NOW + timedelta(minutes=5)).timestamp())
    p = _write(tmp_path, _capture(captured_at=future))
    assert read_windows(p, NOW) == []
    with pytest.raises(CaptureError):
        read_capture(p, NOW)
    windows, error = read_windows_report(p, NOW)
    assert windows == []
    assert error is not None and "future" in error.lower()


def test_slight_future_captured_at_within_tolerance_is_clamped_to_now(tmp_path):
    slight_future = int((NOW + timedelta(seconds=30)).timestamp())
    p = _write(tmp_path, _capture(captured_at=slight_future))
    captured, windows = read_capture(p, NOW)
    assert captured == NOW.isoformat()
    assert len(windows) == 2
    assert len(read_windows(p, NOW)) == 2


def test_negative_percentage_is_dropped_without_losing_good_window(tmp_path):
    p = _write(tmp_path, _capture(five=-5.0, seven=41.2))
    got = read_windows(p, NOW)
    assert [(w.window, w.used_percent) for w in got] == [("weekly", 41.2)]
    _, windows = read_capture(p, NOW)
    by_key = {w.key: w for w in windows}
    assert by_key["five_hour"].used_percent is None
    assert by_key["seven_day"].used_percent == 41.2


def test_above_100_percentage_is_clamped_not_rejected(tmp_path):
    p = _write(tmp_path, _capture(five=125.0, seven=41.2))
    got = read_windows(p, NOW)
    assert [(w.window, w.used_percent) for w in got] == [("5h", 100.0), ("weekly", 41.2)]
    _, windows = read_capture(p, NOW)
    by_key = {w.key: w for w in windows}
    assert by_key["five_hour"].used_percent == 100.0


def test_empty_directory_unreadable_and_nan_captures(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(CaptureError):
        read_capture(empty, NOW)
    assert read_windows(empty, NOW) == []

    folder = tmp_path / "dir.json"
    folder.mkdir()
    with pytest.raises(CaptureError):
        read_capture(folder, NOW)
    assert read_windows(folder, NOW) == []

    unreadable = tmp_path / "locked.json"
    unreadable.write_text(json.dumps(_capture()), encoding="utf-8")
    unreadable.chmod(0)
    try:
        with pytest.raises(CaptureError):
            read_capture(unreadable, NOW)
        assert read_windows(unreadable, NOW) == []
    finally:
        unreadable.chmod(0o600)

    nan_cap = tmp_path / "nan.json"
    nan_cap.write_text(
        f'{{"captured_at": NaN, "rate_limits": {{"five_hour": {{"used_percentage": 10, "resets_at": {RESETS_5H}}}}}}}',
        encoding="utf-8",
    )
    with pytest.raises(CaptureError):
        read_capture(nan_cap, NOW)
    assert read_windows(nan_cap, NOW) == []


def test_symlink_to_regular_claude_capture_still_works(tmp_path):
    target = tmp_path / "real.json"
    target.write_text(json.dumps(_capture()), encoding="utf-8")
    link = tmp_path / "claude-limits.json"
    link.symlink_to(target)
    captured, windows = read_capture(link, NOW)
    assert captured == datetime.fromtimestamp(CAPTURED, UTC).isoformat()
    assert len(windows) == 2
    assert len(read_windows(link, NOW)) == 2


def test_invalid_utf8_in_claude_capture_is_tolerated(tmp_path):
    p = tmp_path / "claude-limits.json"
    payload = json.dumps({**_capture(), "note": "PLACEHOLDER"}).encode("utf-8")
    p.write_bytes(payload.replace(b"PLACEHOLDER", b"\xff\xfe"))
    captured, windows = read_capture(p, NOW)
    assert captured == datetime.fromtimestamp(CAPTURED, UTC).isoformat()
    assert len(windows) == 2


def test_all_damaged_windows_in_readable_capture_report_error(tmp_path):
    p = _write(tmp_path, _capture(five=-5.0, seven=float("nan")))
    windows, error = read_windows_report(p, NOW)
    assert windows == []
    assert error is not None and "5-hour" in error and "Weekly" in error and "percentage" in error


def test_absent_or_null_claude_window_fields_are_quiet(tmp_path):
    p = _write(
        tmp_path,
        {
            "captured_at": CAPTURED,
            "rate_limits": {
                "five_hour": {"used_percentage": None, "resets_at": None},
                "seven_day": {"used_percentage": 20.0},
            },
        },
    )
    windows, error = read_windows_report(p, NOW)
    assert windows == []
    assert error is None
