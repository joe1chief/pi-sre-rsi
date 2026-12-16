import hashlib
import json
import os
from uuid import uuid4

import pytest

from benchmarks import aiopslab, sregym
from benchmarks.base import MANIFESTS
from benchmarks.episode import Episode
from sre_evo.assets import GUIDE, INCIDENT, save
from sre_evo.evaluator import finish_sealed

MODEL = "offline/trace"


def lines(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def seal(folder, panels):
    manifest = folder / "manifest.json"
    files = {
        str(p.relative_to(folder)): sha(p)
        for p in (folder / "eval_traces").rglob("*")
        if p.is_file()
    }
    if (folder / "panel.lock.json").exists():
        files["panel.lock.json"] = sha(folder / "panel.lock.json")
    save(manifest, {"files": files, "model": MODEL, "panels": panels})
    return sha(manifest)


def prepare(folder, name, task, receipt, tools):
    revision = hashlib.sha256(name.encode()).hexdigest()
    attempt = uuid4().hex
    directory = folder / "eval_traces" / name / attempt
    (directory / "session").mkdir(parents=True)
    header = {"type": "session", "id": str(uuid4())}
    assistant = {
        "role": "assistant",
        "provider": "offline",
        "model": "trace",
        "stopReason": "stop",
        "usage": {"totalTokens": 11},
    }
    session = [header, {"type": "message", "message": assistant}]
    events = [header, {"type": "message_end", "message": assistant}]
    for index, tool in enumerate(tools):
        tool.update(id=str(index), is_error=False, blocked=False)
        identity = {"toolName": tool["name"], "toolCallId": tool["id"]}
        result = {"content": [{"type": "text", "text": tool["result"]}]}
        events.extend(
            [
                {"type": "tool_execution_start", **identity, "args": tool["arguments"]},
                {"type": "tool_execution_end", **identity, "result": result, "isError": False},
            ]
        )
        session.append(
            {
                "type": "message",
                "message": {**identity, **result, "role": "toolResult", "isError": False},
            }
        )
    events.append({"type": "agent_settled", "aborted": False})
    ep = Episode(task, directory, MODEL, {"rules": {}}, {GUIDE: "", INCIDENT: ""})
    ep.events = events
    ep.history = tools
    ep.submitted = receipt["submitted"]
    ep.terminal = True
    _, row, ledger = ep.score(receipt)
    row.update(attempt_id=attempt, session=header["id"], harness_revision=revision, findings=[])
    lines(directory / "session/pi.jsonl", session)
    lines(directory / "events.jsonl", events)
    lines(directory / "tool_receipts.jsonl", tools)
    (directory / "session.html").write_text("<html></html>")
    save(directory / "score.json", row)
    save(directory / "ledger.json", ledger)
    save(directory / "scout.json", [])
    save(directory.parent / "scores.json", [row])
    return directory, {"revision": revision, "tasks": [task]}


def lab(folder, name="development", *, observed=True, correct=True):
    task = {
        "id": "k8s_target_port-misconfig-detection-1",
        "family": "port_configuration",
        "suite": "aiopslab",
        "mode": "native",
        "stage": "detection",
        "deployment": "k8s",
        "manifest_sha256": MANIFESTS["aiopslab"][1],
    }
    tools = []
    if observed:
        tools.append(
            {
                "name": "get_service_status",
                "kind": "read",
                "stage": "detection",
                "arguments": {"service": "frontend"},
                "result": "degraded",
            }
        )
    tools.append(
        {
            "name": "submit",
            "kind": "submit",
            "stage": "detection",
            "arguments": {"has_anomaly": "Yes" if correct else "No"},
            "result": "accepted",
        }
    )
    result = {
        "metadata": {
            "case_id": task["id"],
            "attempt_id": "worker-" + name,
            "resource_receipt": "resource.json",
            "execution_status": "completed",
            "cleanup_status": "closed",
            "submitted": True,
            "steps": len(tools),
            "score_origin": "aiopslab",
            "task_outcome": "pass" if correct else "fail",
            "native_score": {"Detection Accuracy": "Correct" if correct else "Incorrect"},
        }
    }
    state = {
        "case_id": task["id"],
        "attempt_id": "worker-" + name,
        "state": "closed",
        "cluster_cleanup_status": "closed",
    }
    receipt = {
        "origin": "aiopslab",
        "submitted": ["detection"],
        "scores": {"detection": correct},
        "cleanup": True,
        "verified": None,
        "executor": "pi",
        "native_agent_registry_alias": "dsh",
        "native_score": result["metadata"]["native_score"],
        "attempt_id": "worker-" + name,
        "worker_steps": len(tools),
        "resource_receipt": "resource.json",
    }
    directory, panel = prepare(folder, name, task, receipt, tools)
    native = directory / "native"
    native.mkdir()
    save(native / "provider-result.json", result)
    save(native / "resource.json", state)
    assert aiopslab._receipt(native, result, task, False) == receipt
    return directory, panel


def test_complete_pair_recomputed_once_without_changing_scores(tmp_path):
    parent, before = lab(tmp_path, "parent", correct=False)
    _, after = lab(tmp_path, "candidate")
    sealed = seal(tmp_path, {"parent": before, "candidate": after})
    report = finish_sealed(
        tmp_path,
        "candidate",
        sealed,
        confirmation_budget=3,
        seed=7,
        confirm=True,
        allow_native=True,
    )
    assert report["gate_decision"] == "inconclusive"
    assert report["reason"] == "too_few_families"
    assert report["alpha"] == pytest.approx(0.05 / 3)
    assert report["seed"] == 7 and report["bootstrap"]["passed"]["difference"] == 1
    assert report["manifest_sha256"] == sealed and report["evaluator_pid"] == os.getpid()
    assert (report["passed"], report["total"], report["step_num"], report["tokens"]) == (
        1,
        1,
        2,
        11,
    )
    assert report["evidence_closure"] == 1 and report["top1"] is None
    assert report["recomputed"]["parent"][0]["passed"] is False
    assert json.loads((parent.parent / "scores.json").read_text())[0]["closed"] is None
    assert (
        json.loads((tmp_path / "gate_metrics.json").read_text())
        == json.loads((tmp_path / "evaluation.json").read_text())
        == report
    )


def test_unobserved_submit_is_not_closed(tmp_path):
    _, panel = lab(tmp_path, observed=False)
    report = finish_sealed(tmp_path, "development", seal(tmp_path, {"development": panel}))
    assert report["passed"] == 1 and report["evidence_closure"] == 0


@pytest.mark.parametrize(
    "defect",
    [
        "hash",
        "score",
        "duplicate",
        "order",
        "wrong_origin",
        "extra",
        "cleanup",
        "scout",
        "worker_steps",
        "session",
        "revision",
        "linked",
    ],
)
def test_incomplete_or_conflicting_evidence_stops_evaluation(tmp_path, defect):
    directory, panel = lab(tmp_path)

    def update(relative, **values):
        path = directory / relative
        save(path, {**json.loads(path.read_text()), **values})

    if defect == "score":
        update("score.json", passed=False)
        save(directory.parent / "scores.json", [json.loads((directory / "score.json").read_text())])
    elif defect == "duplicate":
        panel["tasks"] *= 2
    elif defect == "order":
        events = (directory / "events.jsonl").read_text().splitlines(True)
        events[2], events[3] = events[3], events[2]
        (directory / "events.jsonl").write_text("".join(events))
    elif defect == "wrong_origin":
        update("benchmark_receipt.json", origin="contract")
    elif defect == "cleanup":
        update("native/resource.json", cluster_cleanup_status="unknown")
    elif defect == "scout":
        save(
            directory / "scout.json",
            [{"attempt_id": directory.name, "rule_id": "repeated_query", "event_refs": ["L1"]}],
        )
    elif defect == "worker_steps":
        update("benchmark_receipt.json", worker_steps=1)
    elif defect == "session":
        path = directory / "session/pi.jsonl"
        path.write_text(path.read_text().replace("degraded", "unknown"))
    elif defect == "revision":
        panel["revision"] = "a" * 64
    elif defect == "linked":
        (directory / "link").symlink_to(directory / "score.json")
    seal_sha = seal(tmp_path, {"development": panel})
    if defect == "hash":
        (directory / "ledger.json").write_text("null")
    if defect == "extra":
        (directory / "unsealed.json").write_text("null")
    with pytest.raises((ValueError, RuntimeError)):
        finish_sealed(tmp_path, "development", seal_sha)
    assert not (tmp_path / "evaluation.json").exists()
    assert not (tmp_path / "gate_metrics.json").exists()


def test_panel_identity_includes_benchmark_revision_and_seed(tmp_path):
    _, before = lab(tmp_path, "parent")
    _, after = lab(tmp_path, "candidate")
    before["tasks"][0]["revision"] = "original"
    after["tasks"][0]["revision"] = "new"
    with pytest.raises(ValueError, match="paired task"):
        finish_sealed(tmp_path, "candidate", seal(tmp_path, {"parent": before, "candidate": after}))


@pytest.mark.parametrize(
    "defect", ["none", "no_phase", "wrong_score", "wrong_trajectory", "stale_read"]
)
def test_sregym_requires_native_stages_and_fresh_observations(tmp_path, defect):
    case_id = "service_wrong_pod_selection_hotel_reservation"
    task = {
        "id": case_id,
        "family": case_id,
        "suite": "sregym-lite",
        "mode": "native",
        "stage": "staged",
        "deployment": "dind",
        "manifest_sha256": MANIFESTS["sregym-lite"][1],
    }
    receipt = {
        "submitted": ["diagnosis", "mitigation"],
        "origin": "sregym-lite",
        "cleanup": True,
        "verified": None,
        "executor": "pi",
        "native_agent_registry_alias": "dsh",
        "scores": {"diagnosis": True, "mitigation": False},
        "native_receipt": "native/case/receipt.json",
        "adapter_sha256": hashlib.sha256(b"{}").hexdigest(),
    }
    tools = []
    for stage in receipt["submitted"]:
        tools.extend(
            [
                {
                    "name": "get_task",
                    "kind": "context",
                    "stage": stage,
                    "arguments": {},
                    "result": "task",
                },
                {
                    "name": "list_resources",
                    "kind": "read",
                    "stage": stage,
                    "arguments": {},
                    "result": "state",
                },
            ]
        )
        if stage == "mitigation" and defect == "stale_read":
            tools.append(
                {
                    "name": "set_service_selector",
                    "kind": "write",
                    "stage": stage,
                    "arguments": {},
                    "result": "updated",
                }
            )
        tools.append(
            {
                "name": "submit_stage",
                "kind": "submit",
                "stage": stage,
                "arguments": {"stage": stage},
                "result": "accepted",
            }
        )
    directory, panel = prepare(tmp_path, "development", task, receipt, tools)
    native = directory / "native"
    case = native / "case"
    (case / "agent").mkdir(parents=True)
    save(
        native / "manifest.json",
        {
            "selected": [case_id],
            "runtime_executor": "pi",
            "native_agent_registry_alias": "dsh",
            "mode": "run",
            "adapter_sha256": {},
        },
    )
    save(
        case / "receipt.json", {"status": "complete", "exit_code": 0, "cleanup": {"removed": True}}
    )
    trajectory = sregym._trajectory(tools)
    if defect == "wrong_trajectory":
        trajectory[1]["result"] = "unrelated"
    save(
        case / "agent/trajectory.json", {"model": MODEL, "executor": "pi", "trajectory": trajectory}
    )
    source = case / "native/run/dsh" / case_id
    source.mkdir(parents=True)
    success = "True" if defect == "wrong_score" else "False"
    (source / f"{case_id}_dsh_results.csv").write_text(
        "problem_id,attempt,run_status,Diagnosis.success,Diagnosis.error,Mitigation.success,Mitigation.error\n"
        f"{case_id},1,complete,True,,{success},\n"
    )
    if defect != "no_phase":
        phases = [
            "inject_fault",
            "stage:diagnosis",
            "evaluate:diagnosis",
            "stage:mitigation",
            "evaluate:mitigation",
            "cleanup",
        ]
        lines(
            source / "phases_attempt1.jsonl",
            [
                {
                    "event": "end",
                    "phase": phase,
                    "problem_id": case_id,
                    "attempt": 1,
                    "outcome": "ok",
                }
                for phase in phases
            ],
        )
    sealed = seal(tmp_path, {"development": panel})
    if defect in {"wrong_score", "wrong_trajectory"}:
        with pytest.raises(ValueError, match="SREGym"):
            finish_sealed(tmp_path, "development", sealed)
        return
    report = finish_sealed(tmp_path, "development", sealed)
    assert report["passed"] == 0 and report["failed_ids"] == [case_id]
    assert report["evidence_closure"] == {"none": 1, "stale_read": 0, "no_phase": None}[defect]


@pytest.mark.parametrize("defect", ["dispatch", "panel"])
def test_dispatch_and_panel_locks_are_verified(tmp_path, defect):
    directory, panel = lab(tmp_path)
    if defect == "dispatch":
        save(directory.parent / "attempts.json", {panel["tasks"][0]["id"]: "a" * 32})
    else:
        save(tmp_path / "panel.lock.json", {"tasks": []})
    with pytest.raises(ValueError, match="dispatch|lock"):
        finish_sealed(tmp_path, "development", seal(tmp_path, {"development": panel}))
