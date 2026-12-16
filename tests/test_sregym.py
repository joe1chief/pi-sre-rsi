import csv
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks import sregym
from benchmarks.base import SOURCES

key, default = SOURCES["sregym-lite"]
SOURCE = Path(os.getenv(key, default))
pytestmark = pytest.mark.skipif(
    not SOURCE.is_dir(), reason="External sregym-lite source unavailable"
)


CASE = "service_wrong_pod_selection_hotel_reservation"


def task(case_id=CASE):
    return {
        "id": case_id,
        "suite": "sregym-lite",
        "mode": "native",
        "source": str(SOURCE),
        "stage": "staged",
        "deployment": "dind",
    }


def test_catalog_exclusion_and_real_native_score_parser(tmp_path):
    native = sregym._load_module(SOURCE)
    assert len(native.select_cases(None)) == 16
    assert CASE in native.select_cases([CASE])
    with pytest.raises(ValueError, match="outside the executable profile"):
        native.select_cases(["edge_request_filter_cpu_saturation"])
    native_root = tmp_path / "native" / "run" / "dsh" / CASE
    native_root.mkdir(parents=True)
    with (native_root / f"{CASE}_dsh_results.csv").open("w", newline="") as fp:
        writer = csv.DictWriter(
            fp,
            fieldnames=[
                "problem_id",
                "attempt",
                "run_status",
                "Diagnosis.success",
                "Diagnosis.error",
                "Mitigation.success",
                "Mitigation.error",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "problem_id": CASE,
                "attempt": "1",
                "run_status": "complete",
                "Diagnosis.success": "True",
                "Mitigation.success": "False",
            }
        )
    phases = (
        "inject_fault",
        "stage:diagnosis",
        "evaluate:diagnosis",
        "stage:mitigation",
        "evaluate:mitigation",
        "cleanup",
    )
    rows = [
        {"problem_id": CASE, "attempt": 1, "phase": name, "event": "end", "outcome": "ok"}
        for name in phases
    ]
    with (native_root / "phases_attempt1.jsonl").open("w") as fp:
        for row in rows:
            fp.write(json.dumps(row) + "\n")
    assert native.native_scores(tmp_path / "native", CASE) == {
        "diagnosis": True,
        "mitigation": False,
    }
    episode = tmp_path / "episode"
    (episode / "native").mkdir(parents=True)
    (episode / "agent").mkdir()
    (episode / "native" / "run").symlink_to(tmp_path / "native" / "run")
    (episode / "native/fault-state.json").write_text(
        json.dumps(
            {
                "case_id": CASE,
                "injected_at": "2026-12-12T01:00:00Z",
                "observed_resources": "pod failed",
            }
        )
    )
    (episode / "agent/trajectory.json").write_text(
        json.dumps(
            {
                "model": "provider/model",
                "executor": "pi",
                "trajectory": [
                    {
                        "name": "mcp__sregym__submit_stage",
                        "arguments": {
                            "stage": stage,
                            "solution": "cause" if stage == "diagnosis" else "",
                        },
                        "is_error": False,
                        "result": "accepted",
                    }
                    for stage in ("diagnosis", "mitigation")
                ],
            }
        )
    )
    assert native.agent_receipt(episode, CASE, "provider/model")["submitted"] == [
        "diagnosis",
        "mitigation",
    ]
    rows[-1]["outcome"] = "error"
    (native_root / "phases_attempt1.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    with pytest.raises(ValueError, match="native attempt incomplete"):
        native.native_scores(tmp_path / "native", CASE)


def test_adapter_reuses_native_run_and_host_pi(monkeypatch, tmp_path):
    suite = json.loads((SOURCE / "suite.json").read_text())
    seen = {}

    def fake_freeze(source, dest):
        assert source == SOURCE
        dest.mkdir(parents=True)
        return {"run.py": "fixed"}

    fake = SimpleNamespace(
        SUITE=suite,
        REV=suite["upstream"],
        IMAGE="fixture-image",
        REV_LABEL="org.opencontainers.image.revision",
        select_cases=lambda cases: [cases[0]],
        docker=lambda *args: json.dumps(
            [
                {
                    "Id": "sha256:fixture",
                    "Config": {"Labels": {"org.opencontainers.image.revision": suite["upstream"]}},
                }
            ]
        ),
        freeze_adapter=fake_freeze,
        save=lambda path, value: path.write_text(json.dumps(value)),
        LOCAL_HTTP=None,
        native_scores=lambda root, case_id: {"diagnosis": True, "mitigation": False},
    )

    def fake_run_case(case_id, root, image_id, args, module_dir):
        seen["native_alias"] = args.model
        seen["image"] = image_id
        root.mkdir()
        (root / "native").mkdir()
        fake.wait_agent(
            "container", root, args, {"SREGYM_CASE_TOKEN": "opaque"}, 999999999, module_dir
        )
        fake.save(
            root / "receipt.json",
            {
                "status": "complete",
                "exit_code": 0,
                "cleanup": {"container_removed": True, "network_removed": True},
            },
        )

    fake.run_case = fake_run_case
    monkeypatch.setattr(sregym, "_load_module", lambda _: fake)
    monkeypatch.setattr(sregym, "_wait_ready", lambda *args: "http://127.0.0.1:8989/mcp")
    monkeypatch.setenv("SRE_SREGYM_JUDGE_MODEL", "fixture-judge")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-token")

    def play(**kwargs):
        seen["play"] = kwargs
        return [
            {
                "name": "submit_stage",
                "arguments": {"stage": stage, "solution": "cause" if stage == "diagnosis" else ""},
                "is_error": False,
                "result": "accepted",
            }
            for stage in ("diagnosis", "mitigation")
        ]

    result = sregym.run(task(), tmp_path, "provider/model", play)
    assert result["scores"] == {"diagnosis": True, "mitigation": False}
    assert result["submitted"] == ["diagnosis", "mitigation"]
    assert result["executor"] == "pi"
    assert result["native_agent_registry_alias"] == "dsh"
    assert result["cleanup"] is True and result["verified"] is None
    assert seen["play"]["tools"] == list(sregym.TOOLS)
    assert seen["play"]["token"] == "opaque"
    assert seen["native_alias"] == "provider/model"
    assert seen["image"] == "sha256:fixture"
    trajectory = json.loads((tmp_path / "native/case/agent/trajectory.json").read_text())
    assert trajectory["executor"] == "pi"
    assert [call["name"] for call in trajectory["trajectory"]] == [
        "mcp__sregym__submit_stage",
        "mcp__sregym__submit_stage",
    ]
    original = fake.run_case

    def incomplete(*args):
        original(*args)
        receipt = tmp_path / "second/native/case/receipt.json"
        record = json.loads(receipt.read_text())
        record["cleanup"]["network_removed"] = False
        receipt.write_text(json.dumps(record))

    fake.run_case = incomplete
    (tmp_path / "second").mkdir()
    with pytest.raises(RuntimeError, match="cleanup incomplete"):
        sregym.run(task(), tmp_path / "second", "provider/model", play)


def test_excluded_case_and_cleanup_failure(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="outside pinned"):
        sregym.run(task("edge_request_filter_cpu_saturation"), tmp_path, "model", lambda **_: [])
    with pytest.raises(ValueError, match="invalid SREGym-Lite source"):
        sregym.run({**task(), "source": "relative"}, tmp_path, "model", lambda **_: [])
    monkeypatch.setenv("SRE_SREGYM_JUDGE_MODEL", "judge")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        sregym._configuration()
    with pytest.raises(ValueError, match="pi tool trajectory"):
        sregym._trajectory([{"name": "unknown", "arguments": {}, "is_error": False, "result": ""}])
