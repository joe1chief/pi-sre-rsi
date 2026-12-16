import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest

from native import runner
from sre_evo import assets, pi
from sre_evo import native_episode as native


@pytest.fixture
def cases(tmp_path, monkeypatch):
    tasks = [{**t, "attempt_id": uuid4().hex} for t in native.native_tasks()]
    (tmp_path / "benchmarks").mkdir()
    assets.save(tmp_path / "benchmarks/families.json", {t["id"]: t["family"] for t in tasks})
    monkeypatch.setattr(native, "ROOT", tmp_path)
    return tasks


@pytest.fixture
def simulate(cases, monkeypatch):
    controls = {"observations": 1, "bad_tools": False, "tamper": False, "extra_read": False}

    def launch(cmd, *, env, cwd, **kwargs):
        case = cmd[cmd.index("--case") + 1]
        slot, ns = runner.CASES[case]
        assert cmd[-1] == str(cwd)
        assert env["KUBECONFIG"] == str(native.ROOT / "infra" / slot / "kubeconfig")
        assert env["HOME"] == str(native.ROOT / "infra" / slot / "home")
        assert set(env) == {"PATH", "HOME", "KUBECONFIG", "LANG", "PYTHONHASHSEED"}
        specs = runner.tools(ns)
        if controls["bad_tools"]:
            specs[0]["name"] = "exec_shell"
        count = controls["observations"]
        passed = slot == "b"
        score = {"Detection Accuracy": "Correct" if passed else "Incorrect"}
        receipt = {
            "case_id": case,
            "attempt_id": cwd.name,
            "session_id": str(uuid4()),
            "session_path": "native-session/demo.json",
            "submitted": ["detection"],
            "scores": {"detection": passed},
            "origin": "aiopslab",
            "cleanup": True,
            "verified": None,
            "executor": "pi",
            "worker_steps": count + 1,
            "native_score": score,
        }
        resource = {
            **receipt,
            "context": "kind-rsi-smk-" + slot,
            "namespace": ns,
            "cluster_uid": slot,
            "phase": "done",
            "workload": {"status": "Complete", "requests": 1},
            "resources_removed": not controls["tamper"],
            "before": {},
            "recovered": {},
            "cleanup_errors": [],
        }
        assets.save(cwd / "resource.json", resource)
        assets.save(cwd / "native-receipt.json", receipt)
        (cwd / "native-session").mkdir()
        assets.save(
            cwd / receipt["session_path"],
            {
                "session_id": receipt["session_id"],
                "agent": "pi",
                "results": score,
                "problem_id": case,
                "status": "completed",
            },
        )
        responses = [
            {
                "type": "ready",
                "namespace": ns,
                "tools": specs,
                "prompt": "Decide if the application has an anomaly.",
            },
            *[{"type": "result", "result": "sample", "is_error": False} for _ in range(count)],
            {"type": "accepted", "result": "submitted"},
            {"type": "done", "receipt": receipt},
        ]
        stdout = io.BytesIO("".join(json.dumps(r) + "\n" for r in responses).encode())
        worker = SimpleNamespace(
            stdin=io.BytesIO(), stdout=stdout, wait=lambda timeout: 0, returncode=0
        )
        return nullcontext(worker)

    def invoke(dest, model, system, prompt, payload, timeout, handler):
        assert model == "offline/test"
        assert payload["stepLimit"] == 12
        assert all(t["id"] not in prompt for t in cases)
        assert timeout == 600
        ns = payload["specs"][0]["inputSchema"]["properties"]["namespace"]["enum"][0]
        events = [{"type": "session", "id": dest.name}]
        count = controls["observations"]
        for i in range(count + 1):
            if i == count and not controls["extra_read"]:
                name, args = "submit", {"has_anomaly": "Yes"}
            else:
                name, args = "list_resources", {"namespace": ns, "resource": "services"}
            start = {"toolCallId": str(i), "toolName": name}
            events.append({**start, "type": "tool_execution_start", "args": args})
            answer = handler({"id": str(i), "name": name, "args": args})
            if i < count:
                assert f"{11 - i} calls left including submit" in answer["text"]
            else:
                assert answer["terminal"] and answer["text"] == "submitted"
            events.append(
                {
                    **start,
                    "type": "tool_execution_end",
                    "isError": answer["error"],
                    "result": {"content": [{"type": "text", "text": answer["text"]}]},
                }
            )
        events.extend(
            [
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "model": "test",
                        "provider": "offline",
                        "stopReason": "stop",
                        "usage": {"totalTokens": 320},
                    },
                },
                {"type": "agent_settled", "aborted": False},
            ]
        )
        (dest / "session").mkdir()
        assets.save(dest / "session" / "example.jsonl", events[0])
        return events

    monkeypatch.setattr(native.subprocess, "Popen", launch)
    monkeypatch.setattr(pi, "invoke", invoke)
    return controls


def play(task, barrier, model="offline/test"):
    files = assets.load_tree(assets.ROOT)
    return native.run_native(
        task,
        native.ROOT / task["attempt_id"],
        model,
        assets.validate(files, [task]),
        files,
        barrier,
    )


def test_parallel_native_protocol_preserves_incorrect_score(cases, simulate):
    barrier = threading.Barrier(2, timeout=4)
    a, b = cases
    assert a["family"] == "noop" and b["family"] == "port_configuration"
    b["family"] = "target_port"
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(play, t, barrier) for t in cases]
        outcomes = [job.result(timeout=6) for job in jobs]
    assert [row["passed"] for events, row, ledger in outcomes] == [False, True]
    assert outcomes[1][1]["family"] == "port_configuration"
    for task, (events, row, ledger) in zip(cases, outcomes, strict=True):
        assert row["cluster_uid"] == task["slot"]
        assert row["tokens"] == 320
        assert len(ledger["receipts"]) == row["steps"] == 2
        assert row["session"] == events[0]["id"] == task["attempt_id"]
        assert (native.ROOT / task["attempt_id"] / "session/pi.jsonl").is_file()
    assert max(o[1]["window"]["ready"] for o in outcomes) <= min(
        o[1]["window"]["pi_start"] for o in outcomes
    )


def test_unknown_case_breaks_barrier_before_launch(cases, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("launched invalid task")

    monkeypatch.setattr(native.subprocess, "Popen", forbidden)
    for update in [
        {"slot": "b"},
        {"id": "unknown"},
        {"mode": "worker"},
        {"family": "spoof"},
        {"stage": "mitigation"},
    ]:
        barrier = threading.Barrier(2)
        with pytest.raises(ValueError):
            play({**cases[0], **update}, barrier)
        assert barrier.broken
    with pytest.raises(ValueError, match="real model"):
        play(cases[0], threading.Barrier(1), pi.FIXTURE)


def test_native_attempt_binds_identity(cases, simulate):
    task = cases[0]
    with pytest.raises(ValueError, match="attempt directory"):
        play({**task, "attempt_id": "../outside"}, threading.Barrier(1))
    play(task, threading.Barrier(1))
    with pytest.raises(FileExistsError):
        play(task, threading.Barrier(1))


def test_reserved_submission_last_slot(cases, simulate):
    simulate.update(observations=11)
    _, row, _ = play(cases[0], threading.Barrier(1))
    assert row["steps"] == 12
    simulate.update(extra_read=True)
    with pytest.raises(ValueError, match="reserved"):
        play(cases[1], threading.Barrier(1))


def test_native_tool_drift_rejected_before_pi(cases, simulate, monkeypatch):
    simulate.update(bad_tools=True)
    monkeypatch.setattr(pi, "invoke", lambda *args: pytest.fail("pi ran before tool check"))
    with pytest.raises(ValueError, match="tools"):
        play(cases[0], threading.Barrier(1))


def test_native_cleanup_evidence_required(cases, simulate):
    simulate.update(tamper=True)
    with pytest.raises(ValueError, match="cleanup"):
        play(cases[1], threading.Barrier(1))
