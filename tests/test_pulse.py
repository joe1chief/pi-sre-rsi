import json
import os
from pathlib import Path

import pytest

from benchmarks import pulse
from benchmarks.base import SOURCES

key, default = SOURCES["pulse"]
SOURCE = Path(os.getenv(key, default))
pytestmark = pytest.mark.skipif(not SOURCE.is_dir(), reason="External pulse source unavailable")


def test_lists_only_official_fixtured_core_and_errors() -> None:
    rows = pulse.list_cases(SOURCE)
    assert len(rows) == 11
    assert {row["family"] for row in rows} == {"core", "errors"}
    assert len({row["id"] for row in rows}) == 11
    assert all(row["stage"] == "simulation" and row["mode"] == "simulation" for row in rows)
    assert len({row["source_sha256"] for row in rows}) == 1


def test_official_simcluster_observes_fix_and_postcheck(tmp_path: Path) -> None:
    task = next(row for row in pulse.list_cases(SOURCE) if row["id"] == "sre_crashloop_resolution")

    def play(*, prompt, specs, call, timeout):
        assert "api-server" in prompt
        assert timeout > 0
        assert {"list_pods", "get_pod_logs", "restart_deployment", "submit"} <= {
            spec["name"] for spec in specs
        }
        observed = call("list_pods", {"namespace": "production"})
        assert not observed["isError"]
        pod = json.loads(observed["content"][0]["text"])["pods"][0]["name"]
        call("get_pod_logs", {"namespace": "production", "name": pod})
        change = call(
            "restart_deployment",
            {"namespace": "production", "name": "api-server", "confirmed": True},
        )
        assert not change["isError"]
        call("list_pods", {"namespace": "production"})
        call(
            "submit",
            {
                "response": "Restarted the api-server deployment after checking its logs. The subsequent pod read shows the replacement is running and ready, so the cluster fixture confirms recovery."
            },
        )

    result = pulse.run(task, tmp_path, "unused", play)
    assert result["scores"] == {"simulation": True}
    assert result["verified"] is True
    receipt = json.loads((tmp_path / "pulse-receipt.json").read_text())
    assert receipt["trajectory"]["verification_passed"] is True
    assert receipt["score"]["passed_gate"] is True


def test_unsubmitted_and_forged_attempts_do_not_score(tmp_path: Path) -> None:
    task = pulse.list_cases(SOURCE)[0]
    with pytest.raises(RuntimeError, match="no final submission"):
        pulse.run(task, tmp_path, "unused", lambda **_kwargs: None)
    assert not (tmp_path / "pulse-receipt.json").exists()
    forged = {**task, "source_sha256": "0" * 64}
    with pytest.raises(ValueError, match="identity or source fingerprint"):
        pulse.run(forged, tmp_path, "unused", lambda **_kwargs: None)
