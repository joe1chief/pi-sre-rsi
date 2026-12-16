import os
from pathlib import Path

import pytest

from benchmarks.base import SOURCES
from benchmarks.cloudops import list_cases, run

key, default = SOURCES["cloud-opsbench"]
SOURCE = Path(os.getenv(key, default))
pytestmark = pytest.mark.skipif(
    not SOURCE.is_dir(), reason="External cloud-opsbench source unavailable"
)


def test_real_case_offline_replay(tmp_path):
    cases = list_cases(SOURCE)
    assert len(cases) == 754
    task = next(case for case in cases if case["case_id"] == "boutique/startup/25")
    assert task["id"] == "boutique__startup__25"
    assert task["family"] == "boutique/startup"
    assert task["mode"] == "replay"

    def play(*, prompt, specs, call, timeout):
        assert "boutique" in prompt
        assert "milestone" not in prompt.lower()
        assert "ground truth" not in prompt.lower()
        assert timeout == 120
        assert {"GetAlerts", "submit"} <= {spec["name"] for spec in specs}
        assert call("GetSourceCode", {"app_name": "../../private", "file_path": "/etc/passwd"})[
            "isError"
        ]
        assert call("GetSourceCode", {"app_name": "adservice", "file_path": "/etc/passwd"})[
            "isError"
        ]
        alerts = call("GetAlerts", {})
        assert not alerts["isError"]
        submit = call("submit", {"diagnosis": "Undetermined after one tool call"})
        assert not submit["isError"]
        return [
            {"name": "GetSourceCode", "arguments": {}, "result": "", "is_error": True},
            {"name": "GetSourceCode", "arguments": {}, "result": "", "is_error": True},
            {
                "name": "GetAlerts",
                "arguments": {},
                "result": alerts["content"][0]["text"],
                "is_error": False,
            },
            {
                "name": "submit",
                "arguments": {"diagnosis": "Undetermined after one tool call"},
                "result": submit["content"][0]["text"],
                "is_error": False,
            },
        ]

    result = run(task, tmp_path, "fixture", play)
    assert result["origin"] == "cloud-opsbench-replay"
    assert result["scores"]["analysis"] is False
    assert result["submitted"] == ["analysis"]
    assert result["verified"] is None
    assert result["scoring_scope"] == "official-process-milestones-only"


def test_rejects_changed_task_and_missing_submit(tmp_path):
    task = next(case for case in list_cases(SOURCE) if case["case_id"] == "boutique/startup/25")
    with pytest.raises(ValueError, match="fingerprint"):
        run({**task, "metadata_sha256": "0" * 64}, tmp_path, "fixture", lambda **_: [])

    def no_submit(*, prompt, specs, call, timeout):
        result = call("GetAlerts", {})
        return [
            {
                "name": "GetAlerts",
                "arguments": {},
                "result": result["content"][0]["text"],
                "is_error": False,
            }
        ]

    with pytest.raises(ValueError, match="submit"):
        run(task, tmp_path, "fixture", no_submit)
