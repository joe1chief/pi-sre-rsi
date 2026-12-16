import json
from pathlib import Path

import pytest

from benchmarks import aiopslab

pytestmark = pytest.mark.skipif(
    not aiopslab.DEFAULT.is_dir(), reason="External AIOpsLab source unavailable"
)


def test_catalog_has_stable_native_identities() -> None:
    rows = aiopslab.cases()
    assert len(rows) == 89
    assert len({row["id"] for row in rows}) == 89
    assert sum(row["deployment"] == "k8s" for row in rows) == 87
    assert sum(row["deployment"] == "docker" for row in rows) == 2
    assert all(Path(row["source"]).is_absolute() for row in rows)


def test_flower_and_forged_case_rejected_before_launch(tmp_path: Path) -> None:
    flower = next(row for row in aiopslab.cases() if row["deployment"] == "docker")
    with pytest.raises(ValueError, match="Flower"):
        aiopslab.run(flower, tmp_path, "unused", lambda **_kwargs: [])
    forged = {**aiopslab.cases()[0], "stage": "mitigation"}
    with pytest.raises(ValueError, match="not in native catalog"):
        aiopslab.run(forged, tmp_path, "unused", lambda **_kwargs: [])
    assert not (tmp_path / "native").exists()


def test_native_receipt_requires_independent_closed_cleanup(tmp_path: Path) -> None:
    task = aiopslab.cases()[0]
    receipt = tmp_path / "attempts" / "attempt-1" / "resource.json"
    receipt.parent.mkdir(parents=True)
    state = {
        "case_id": task["id"],
        "attempt_id": "attempt-1",
        "state": "closed",
        "cluster_cleanup_status": "closed",
    }
    receipt.write_text(json.dumps(state))
    result = {
        "metadata": {
            "case_id": task["id"],
            "attempt_id": "attempt-1",
            "resource_receipt": "attempts/attempt-1/resource.json",
            "execution_status": "completed",
            "cleanup_status": "closed",
            "submitted": True,
            "score_origin": "aiopslab",
            "task_outcome": "fail",
            "native_score": {"Detection Accuracy": "Incorrect"},
        }
    }
    accepted = aiopslab._receipt(tmp_path, result, task, False)
    assert accepted["scores"] == {"detection": False}
    assert accepted["cleanup"] is True
    assert accepted["verified"] is None
    state["cluster_cleanup_status"] = "unknown"
    receipt.write_text(json.dumps(state))
    with pytest.raises(RuntimeError, match="KIND cleanup unresolved"):
        aiopslab._receipt(tmp_path, result, task, False)


def test_missing_or_conflicting_score_is_not_negative(tmp_path: Path) -> None:
    task = aiopslab.cases()[0]
    receipt = tmp_path / "resource.json"
    receipt.write_text(
        json.dumps(
            {
                "case_id": task["id"],
                "attempt_id": "a",
                "state": "closed",
                "cluster_cleanup_status": "closed",
            }
        )
    )
    result = {
        "metadata": {
            "case_id": task["id"],
            "attempt_id": "a",
            "resource_receipt": "resource.json",
            "execution_status": "completed",
            "cleanup_status": "closed",
            "submitted": True,
            "score_origin": "aiopslab",
            "task_outcome": "fail",
            "native_score": {},
        }
    }
    with pytest.raises(ValueError, match="detection score missing"):
        aiopslab._receipt(tmp_path, result, task, False)
    result["metadata"]["native_score"] = {"Detection Accuracy": "Correct"}
    with pytest.raises(ValueError, match="score and outcome disagree"):
        aiopslab._receipt(tmp_path, result, task, False)
