import json
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from benchmarks.episode import Episode
from native import runner

from . import pi
from .assets import ROOT, save

MAX_STEPS = 12


def native_tasks() -> list[dict]:
    families = json.loads((ROOT / "benchmarks/families.json").read_text())
    return [
        {
            "id": case,
            "family": families[case],
            "slot": slot,
            "suite": "aiopslab",
            "mode": "native",
            "stage": "detection",
        }
        for case, (slot, _) in runner.CASES.items()
    ]


def check_native_task(task: dict) -> None:
    expected = next((t for t in native_tasks() if t["id"] == task.get("id")), None)
    if not expected or any(
        task.get(key) != expected[key] for key in ("slot", "suite", "mode", "stage")
    ):
        raise ValueError("unsupported native case or mismatched environment")
    if task.get("family") != expected["family"] and not (
        expected["family"] == "port_configuration" and task.get("family") == "target_port"
    ):
        raise ValueError("unregistered native fault family")


def _receive(stream: BinaryIO, expected: str) -> dict:
    line = stream.readline(131073)
    if len(line) > 131072 or not line.endswith(b"\n"):
        raise RuntimeError("incomplete or oversized native worker message")
    packet = json.loads(line)
    if not isinstance(packet, dict) or packet.get("type") != expected:
        raise RuntimeError(f"native worker did not return {expected}; inspect resource.json")
    return packet


def _verify_native(directory: Path, task: dict, receipt: dict, steps: int) -> dict:
    if receipt != json.loads((directory / "native-receipt.json").read_text()):
        raise ValueError("native receipt mismatch")
    state = json.loads((directory / "resource.json").read_text())
    expected = {
        "case_id": task["id"],
        "attempt_id": task["attempt_id"],
        "origin": "aiopslab",
        "executor": "pi",
        "worker_steps": steps,
        "cleanup": True,
        "submitted": ["detection"],
    }
    if any(receipt.get(key) != value or state.get(key) != value for key, value in expected.items()):
        raise ValueError("native receipt and attempt disagree")
    if (
        state["phase"] != "done"
        or not state["cluster_uid"]
        or state["namespace"] != runner.CASES[task["id"]][1]
        or state["context"] != "kind-rsi-smk-" + task["slot"]
        or state["workload"]["requests"] <= 0
        or state["workload"]["status"] != "Complete"
        or state["resources_removed"] is not True
        or state["cleanup_errors"]
        or state["before"] != state["recovered"]
    ):
        raise ValueError("native execution or cleanup incomplete")
    if any(
        receipt[k] != state[k] for k in ("native_score", "scores", "session_path", "session_id")
    ):
        raise ValueError("native record mismatch")
    result = receipt["native_score"]["Detection Accuracy"]
    if result not in {"Correct", "Incorrect"} or receipt["scores"]["detection"] is not (
        result == "Correct"
    ):
        raise ValueError("native detection score mismatch")
    path = directory / receipt["session_path"]
    if path.resolve(strict=True).parent != directory / "native-session":
        raise ValueError("invalid native session location")
    session = json.loads(path.read_text())
    if (
        session["session_id"] != receipt["session_id"]
        or session["problem_id"] != task["id"]
        or session["status"] != "completed"
        or session["agent"] != "pi"
        or session["results"] != receipt["native_score"]
    ):
        raise ValueError("native session mismatch")
    return state


def run_native(
    task: dict,
    directory: Path,
    model: str,
    config: dict,
    files: dict,
    barrier: threading.Barrier,
) -> tuple[list[dict], dict, dict]:
    try:
        check_native_task(task)
        if model == pi.FIXTURE:
            raise ValueError("native tasks require a real model")
        if (
            directory.resolve() != directory
            or not directory.is_relative_to(ROOT)
            or directory.name != task["attempt_id"]
            or directory.name not in {str(UUID(directory.name)), UUID(directory.name).hex}
        ):
            raise ValueError("invalid native attempt directory")
        directory.mkdir(mode=0o700, parents=True)
        return _run(task, directory, model, config, files, barrier)
    except BaseException:
        barrier.abort()
        raise


def _run(task, directory, model, config, files, barrier):
    slot, namespace = runner.CASES[task["id"]]
    home = ROOT / "infra" / slot
    env = {
        "HOME": str(home / "home"),
        "KUBECONFIG": str(home / "kubeconfig"),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONHASHSEED": "0",
    }
    cmd = [
        str(runner.SOURCE / ".venv/bin/python"),
        "-B",
        str(ROOT / "native/runner.py"),
        "--case",
        task["id"],
        "--directory",
        str(directory),
    ]
    window = {"started": time.time_ns()}

    def invoke(dest, selected, system, prompt, payload, timeout, handler):
        def dispatch(request):
            if len(episode.history) == MAX_STEPS - 1 and request["name"] != "submit":
                raise ValueError("final native step is reserved for submit")
            return handler(request)

        window["pi_start"] = time.time_ns()
        events = pi.invoke(
            dest, selected, system, prompt, {**payload, "stepLimit": MAX_STEPS}, timeout, dispatch
        )
        window["pi_end"] = time.time_ns()
        (session,) = (directory / "session").glob("*.jsonl")
        session.rename(directory / "session/pi.jsonl")
        return events

    episode = Episode(task, directory, model, config, files, invoke=invoke, max_steps=MAX_STEPS)

    def call(name, arguments):
        packet = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False).encode()
        if len(packet) >= 65535:
            raise ValueError("oversized native tool request")
        worker.stdin.write(packet + b"\n")
        worker.stdin.flush()
        reply = _receive(worker.stdout, "accepted" if name == "submit" else "result")
        text = reply["result"]
        if name != "submit":
            remaining = MAX_STEPS - len(episode.history) - 1
            notice = (
                "Submit now. Do not request further observations."
                if remaining <= 4
                else "Reserve the final call for submit."
            )
            text += f"\n[Tool budget: {remaining} calls left including submit. {notice}]"
        return {
            "content": [{"type": "text", "text": text}],
            "isError": reply.get("is_error", False),
        }

    with subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=directory,
    ) as worker:
        try:
            ready = _receive(worker.stdout, "ready")
            if ready["namespace"] != namespace or ready["tools"] != runner.tools(namespace):
                raise ValueError("unexpected native tools or namespace")
            save(directory / "tools.json", ready["tools"])
            window["ready"] = time.time_ns()
            prompt = (
                "Detection task\n"
                + ready["prompt"]
                + "\nUse only the registered read-only tools in "
                + namespace
                + ". Inspect the latest workload and current service state. Choose a few independent observations, then submit your best supported decision promptly. Aim for 3 to 5 calls. Do not enumerate every service. One tool call per turn. Use at most 12 calls including submit. Give the final decision through submit with named field has_anomaly. Stop after submission."
            )
            if task["id"] in prompt:
                raise ValueError("private case ID in native prompt")
            barrier.wait(timeout=480)
            episode.play(prompt=prompt, specs=ready["tools"], call=call, timeout=600)
            if not episode.terminal:
                raise ValueError("missing native submission")
            receipt = _receive(worker.stdout, "done")["receipt"]
        finally:
            if "pi_start" not in window:
                barrier.abort()
            with suppress(BrokenPipeError):
                worker.stdin.close()
            try:
                worker.wait(timeout=360)
            except subprocess.TimeoutExpired:
                worker.terminate()
                worker.wait(timeout=360)
    if worker.returncode:
        raise RuntimeError(f"native worker exited with status {worker.returncode}")
    steps = sum(not item["blocked"] for item in episode.history)
    resource = _verify_native(directory, task, receipt, steps)
    events, row, ledger = episode.score(receipt)
    window["ended"] = time.time_ns()
    row.update(
        family=next(t["family"] for t in native_tasks() if t["id"] == task["id"]),
        slot=slot,
        attempt_id=task["attempt_id"],
        session=events[0]["id"],
        cluster_uid=resource["cluster_uid"],
        window=window,
    )
    if "revision" in task:
        row["revision"] = task["revision"]
    return events, row, ledger
