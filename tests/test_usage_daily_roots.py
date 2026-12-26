import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("harness", ["claude", "pi"])
@pytest.mark.parametrize("wrong", [False, True])
def test_daily_reports_wrong_and_empty_roots(tmp_path: Path, harness: str, wrong: bool) -> None:
    root = tmp_path.resolve() / "root"
    root.mkdir()
    if wrong:
        (root / "unrelated.txt").write_text("unrelated", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ringleader",
            "usage",
            "daily",
            "--source",
            harness,
            "exclusive",
            str(root),
            "--day",
            "2026-07-02",
            "--zone",
            "UTC",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == (1 if wrong else 0), result.stderr
    doc = json.loads(result.stdout)
    assert doc["day_complete"] is (not wrong)
    assert doc["coverage"][0]["day_complete"] is (not wrong)
    assert [d["code"] for d in doc["coverage"][0]["diagnostics"]] == (
        ["source_unavailable"] if wrong else []
    )
