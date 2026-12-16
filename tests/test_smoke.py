import json
import os
import subprocess
import sys

import pytest

from sre_evo import smoke as s
from sre_evo import smoke_evolve as e
from sre_evo.assets import INCIDENT, ROOT, digest, load_tree, save


def test_missing(tmp_path):
    def broken(root, task, files, barrier):
        if task["slot"] == "a":
            raise RuntimeError("missing case")
        return task

    with pytest.raises(RuntimeError, match="missing"):
        s.trial(tmp_path, s.panel("v"), {}, broken)
    assert not list(tmp_path.glob("*.started"))


def test_duplicates():
    a, b = s.panel("v")
    assert s.ordered([a, b], [a, b, b]) == [a, b]
    with pytest.raises(ValueError, match="incomplete"):
        s.ordered([a, b], [a, a])
    with pytest.raises(ValueError, match="conflicting"):
        s.ordered([a, b], [a, b, {**a, "steps": 2}])


def test_reverse():
    a, b = s.panel("v")
    assert s.ordered([a, b], [b, a]) == [a, b]


@pytest.mark.parametrize("key", ["revision", "attempt_id", "slot"])
def test_stale_or_crossed(key):
    a, b = s.panel("v")
    with pytest.raises(ValueError, match="late"):
        s.ordered([a, b], [a, {**b, key: "old"}])


def test_interrupted_claim(tmp_path):
    script = (
        "from sre_evo.smoke import claim,Path,os,sys;claim(Path(sys.argv[1]),'evolve');os._exit(17)"
    )
    stopped = subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=False, timeout=15)
    assert stopped.returncode == 17
    with pytest.raises(FileExistsError):
        s.claim(tmp_path, "evolve")


def test_restore_and_tamper(tmp_path):
    files = load_tree(ROOT)
    p = {"path": INCIDENT, "content": files[INCIDENT] + "检查观测时间。\n"}
    audit = e.revision(tmp_path, files, [], p)
    assert audit["target"] == digest({**files, INCIDENT: p["content"]})
    patch = next(tmp_path.rglob("mutation.patch"))
    with pytest.raises(ValueError):
        e.restore({**files, INCIDENT: "changed"}, patch, audit)
    patch.write_text(patch.read_text() + "\n")
    with pytest.raises(ValueError):
        e.restore(files, patch, audit)
    with pytest.raises(ValueError):
        e.revision(tmp_path, files, [], {**p, "path": "../outside"})
    with pytest.raises(ValueError):
        e.revision(tmp_path, files, [], {**p, "content": "kubectl"})
    assert not list(tmp_path.rglob("harness_snapshot"))


def test_barrier_evaluation_and_single_proposal(tmp_path, monkeypatch):
    files = load_tree(ROOT)
    tasks = s.panel(digest(files))
    save(tmp_path / "panel.lock.json", {"tasks": tasks})
    for name in ("campaign", "round", "approval", "preflight", "tests"):
        save(tmp_path / (name + ".json"), {})
    (tmp_path / s.TRACE).mkdir(parents=True)

    def simulate(root, t, files, barrier):
        out = root / s.TRACE / t["attempt_id"]
        out.mkdir()
        barrier.wait(timeout=10)
        passed = t["slot"] == "a"
        rec = {
            "case_id": t["id"],
            "attempt_id": t["attempt_id"],
            "cleanup": True,
            "executor": "pi",
            "origin": "aiopslab",
            "session_path": "native-session/demo.json",
            "native_score": {"Detection Accuracy": "Correct" if passed else "Incorrect"},
        }
        (out / "native-session").mkdir()
        save(out / rec["session_path"], {})
        for name in ["benchmark_receipt", "native-receipt"]:
            save(out / (name + ".json"), rec)
        save(
            out / "resource.json",
            {"cluster_uid": t["slot"], "phase": "done", "workload": {"requests": 1}},
        )
        tools = [
            {"name": name, "id": str(i), "kind": kind, "is_error": False}
            for i, (name, kind) in enumerate([("list_resources", "read"), ("submit", "submit")])
        ]
        events = [
            {"id": t["slot"], "type": "session"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": s.MODEL.split("/")[0],
                    "model": s.MODEL.split("/")[1],
                    "stopReason": "stop",
                    "usage": {"totalTokens": 20},
                },
            },
        ]
        for tool in tools:
            for phase in ["start", "end"]:
                events.append({"type": "tool_execution_" + phase, "toolCallId": tool["id"]})
        events.append({"type": "agent_settled", "aborted": False})
        for name, items in [("events", events), ("tool_receipts", tools)]:
            (out / (name + ".jsonl")).write_text("".join(json.dumps(i) + "\n" for i in items))
        save(out / "scout.json", [])
        save(out / "scan-complete.json", {"findings": 0})
        row = {
            **t,
            "cluster_uid": t["slot"],
            "session": t["slot"],
            "tokens": 20,
            "steps": 2,
            "scores": {"detection": passed},
            "passed": passed,
            "unsafe": False,
            "failures": [] if passed else ["detection_failed"],
            "actions": ["list_resources", "submit"],
            "findings": [],
            "top1": None,
            "closed": None,
            "window": {"started": 1, "ended": 6, "pi_start": 2, "pi_end": 4},
        }
        save(out / "score.json", row)
        return row

    rows, report = s.trial(tmp_path, tasks, files, simulate)
    assert report["passed"] == 1 and report["total"] == 2 and report["evaluator_pid"] != os.getpid()
    assert report["total_tokens"] == 40 and report["total_steps"] == 4
    calls = []

    def propose(model, context):
        calls.append("propose")
        assert len(context["feedback"]) == 2
        return {
            "path": INCIDENT,
            "content": files[INCIDENT] + "检查观测窗口。\n",
            "risk": "有限",
            "rationale": "减少误判",
        }

    monkeypatch.setattr(e.pi, "propose", propose)
    e.evolve(tmp_path, files, rows, report)
    with pytest.raises(FileExistsError):
        e.evolve(tmp_path, files, rows, report)
    assert calls == ["propose"]
    sequence = [json.loads(line) for line in (tmp_path / "lineage.jsonl").read_text().splitlines()]
    assert [r["event"] for r in sequence] == [
        "received",
        "received",
        "sealed",
        "evaluate_start",
        "evaluate_done",
        "evolve_start",
        "evolve_done",
        "patch_verified",
    ]
    assert sequence[0]["evaluate"] == sequence[0]["evolve"] == 0
    assert s.read(tmp_path / "outcome.json")["audit"]["restored"]
