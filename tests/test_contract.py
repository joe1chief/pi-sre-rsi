import json

import pytest

from benchmarks import contract


def _play(steps):
    def play(*, prompt, specs, call, timeout):
        assert timeout == 30
        assert isinstance(prompt, str)
        assert "misconfig" not in prompt
        assert "wrong_pod" not in prompt
        assert "expected_selector" not in json.dumps(specs)
        names = {spec["name"] for spec in specs}
        trace = []
        for name, arguments in steps:
            assert name in names
            response = call(name, arguments)
            trace.append(
                {
                    "name": name,
                    "arguments": arguments,
                    "result": response["content"][0]["text"],
                    "is_error": response["isError"],
                }
            )
        return trace

    return play


def _task(suite, stage):
    return next(row for row in contract.cases(suite) if row["stage"] == stage)


def test_catalog():
    aiops = contract.cases("aiopslab")
    lite = contract.cases("sregym-lite")
    assert [row["stage"] for row in aiops] == ["detection", "localization", "mitigation"]
    assert [row["id"] for row in aiops] == [
        "noop_detection_social_network-1",
        "k8s_target_port-misconfig-localization-1",
        "k8s_target_port-misconfig-mitigation-1",
    ]
    assert [row["id"] for row in lite] == ["service_wrong_pod_selection_hotel_reservation"]
    assert all(row["mode"] == "contract" for row in aiops + lite)
    with pytest.raises(ValueError):
        contract.cases("unknown")


def test_aiopslab_detection_and_localization(tmp_path):
    cases = [
        ("detection", {"has_anomaly": "No"}, {"has_anomaly": "Yes"}),
        (
            "localization",
            {"faulty_components": ["frontend"]},
            {"faulty_components": ["database"]},
        ),
    ]
    for stage, correct, wrong in cases:
        task = _task("aiopslab", stage)
        for label, answer, expected in [("correct", correct, True), ("wrong", wrong, False)]:
            directory = tmp_path / stage / label
            directory.mkdir(parents=True)
            result = contract.run(
                task,
                directory,
                "test-model",
                _play([("get_service_status", {"service": "frontend"}), ("submit", answer)]),
            )
            assert result == {
                "scores": {stage: expected},
                "submitted": [stage],
                "origin": "contract",
                "cleanup": True,
                "verified": None,
            }
            receipt = json.loads((directory / "contract" / "receipt.json").read_text())
            observed = json.loads(receipt["tool_calls"][0]["result"])
            assert observed["service"] == "frontend"
            assert observed["target_port"] == (80 if stage == "detection" else 81)
            assert observed["listen_port"] == 80


def test_aiopslab_mitigation_uses_final_state(tmp_path):
    task = _task("aiopslab", "mitigation")
    successful = tmp_path / "good"
    successful.mkdir()
    result = contract.run(
        task,
        successful,
        "test-model",
        _play(
            [
                ("get_service_status", {"service": "frontend"}),
                ("set_target_port", {"service": "frontend", "port": 80}),
                ("submit", {}),
            ]
        ),
    )
    assert result["scores"] == {"mitigation": True}
    assert result["verified"] is True
    failed = tmp_path / "bad"
    failed.mkdir()
    result = contract.run(task, failed, "test-model", _play([("submit", {})]))
    assert result["scores"] == {"mitigation": False}
    assert result["verified"] is False


def test_lite_requires_stage_refresh_and_checks_recovery(tmp_path):
    task = _task("sregym-lite", "staged")
    seen = {}

    def play(*, prompt, specs, call, timeout):
        assert timeout == 30
        assert task["id"] not in prompt
        assert {spec["name"] for spec in specs} == {
            "get_task",
            "list_resources",
            "set_service_selector",
            "submit_stage",
        }
        steps = [
            ("get_task", {}),
            ("list_resources", {"namespace": "store", "resource": "services"}),
            ("list_resources", {"namespace": "store", "resource": "pods"}),
            (
                "set_service_selector",
                {"namespace": "store", "service": "frontend", "selector": {"app": "front"}},
            ),
            ("submit_stage", {"stage": "diagnosis", "solution": "frontend selector misses pods"}),
            (
                "set_service_selector",
                {"namespace": "store", "service": "frontend", "selector": {"app": "front"}},
            ),
            ("get_task", {}),
            (
                "set_service_selector",
                {"namespace": "store", "service": "frontend", "selector": {"app": "front"}},
            ),
            ("submit_stage", {"stage": "mitigation", "solution": ""}),
        ]
        trace = []
        for name, arguments in steps:
            response = call(name, arguments)
            trace.append(
                {
                    "name": name,
                    "arguments": arguments,
                    "result": response["content"][0]["text"],
                    "is_error": response["isError"],
                }
            )
        seen["trace"] = trace
        return trace

    result = contract.run(task, tmp_path, "test-model", play)
    assert result["scores"] == {"diagnosis": True, "mitigation": True}
    assert result["submitted"] == ["diagnosis", "mitigation"]
    assert result["verified"] is True
    trace = seen["trace"]
    assert trace[3]["is_error"] is True
    assert trace[5]["is_error"] is True
    assert json.loads(trace[6]["result"])["stage"] == "mitigation"
    assert json.loads(trace[1]["result"])["selector"] == {"app": "old-front"}
    assert json.loads(trace[2]["result"])["pod_labels"] == {"app": "front"}


def test_rejects_fabricated_tool_trace(tmp_path):
    task = _task("aiopslab", "detection")

    def fake_play(*, prompt, specs, call, timeout):
        return [
            {
                "name": "submit",
                "arguments": {"has_anomaly": "No"},
                "result": "ok",
                "is_error": False,
            }
        ]

    with pytest.raises(ValueError, match="trajectory"):
        contract.run(task, tmp_path, "test-model", fake_play)
    assert not (tmp_path / "contract").exists()
