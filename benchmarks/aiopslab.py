import json
import os
import re
import select
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .base import SOURCES

ROOT = Path(__file__).resolve().parent
DEFAULT = Path(os.getenv("SRE_AIOPSLAB_SOURCE", SOURCES["aiopslab"][1]))
CASE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,160}$")
STAGES = {"detection", "localization", "analysis", "mitigation"}


def source_dir(task: dict) -> Path:
    raw = task.get("source") or os.getenv("SRE_AIOPSLAB_SOURCE") or str(DEFAULT)
    source = Path(raw)
    if not source.is_absolute() or not source.is_dir():
        raise ValueError("AIOpsLab source must be an existing absolute directory")
    for name in ("worker.py", "suite-cases.json", "vendor/AIOpsLab", ".venv/bin/python"):
        if not (source / name).exists():
            raise ValueError(f"AIOpsLab source missing {name}")
    if not (source.parent.parent / "adapters/aiopslab-provider.cjs").is_file():
        raise ValueError("AIOpsLab provider missing")
    return source


def cases(source: Path = DEFAULT) -> list[dict]:
    manifest = json.loads((source / "suite-cases.json").read_text())
    rows = manifest["cases"]
    if not isinstance(rows, list) or len({r["case_id"] for r in rows}) != len(rows):
        raise ValueError("AIOpsLab catalog duplicates")
    return [
        {
            "id": r["case_id"],
            "family": r["case_id"]
            .split("-detection")[0]
            .split("-localization")[0]
            .split("-analysis")[0]
            .split("-mitigation")[0],
            "stage": r["task_type"],
            "deployment": r["deployment"],
            "suite": "aiopslab",
            "mode": "native",
            "source": str(source),
        }
        for r in rows
    ]


def _validate(task: dict, source: Path) -> bool:
    if task.get("suite") != "aiopslab" or not CASE_ID.fullmatch(task.get("id", "")):
        raise ValueError("invalid AIOpsLab task identity")
    if task.get("stage") not in STAGES:
        raise ValueError("invalid AIOpsLab stage")
    synthetic = task.get("mode") == "worker"
    if task.get("mode") not in {"worker", "native"}:
        raise ValueError("invalid AIOpsLab mode")
    if task.get("deployment") != "k8s":
        raise ValueError("Flower Docker cases are outside this adapter")
    if synthetic:
        if task["id"] != "synthetic-detection" or task["stage"] != "detection":
            raise ValueError("synthetic worker only supports detection")
    else:
        found = [r for r in cases(source) if r["id"] == task["id"]]
        if (
            len(found) != 1
            or found[0]["stage"] != task["stage"]
            or found[0]["deployment"] != task["deployment"]
        ):
            raise ValueError("AIOpsLab task not in native catalog")
    return synthetic


def _reply(process: subprocess.Popen, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        readable, _, _ = select.select(
            [process.stdout], [], [], min(1.0, deadline - time.monotonic())
        )
        if readable:
            line = process.stdout.readline()
            if not line:
                break
            return json.loads(line)
        if process.poll() is not None:
            break
    raise TimeoutError("AIOpsLab host response deadline or exit")


def _send(process: subprocess.Popen, message: dict) -> None:
    process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
    process.stdin.flush()


def _receipt(path: Path, result: dict, task: dict, synthetic: bool) -> dict:
    metadata = result.get("metadata") or {}
    if metadata.get("case_id") != task["id"]:
        raise ValueError("AIOpsLab score identity mismatch")
    resource = path / metadata.get("resource_receipt", "missing")
    if not resource.is_file() or not resource.resolve().is_relative_to(path.resolve()):
        raise ValueError("missing AIOpsLab resource receipt")
    state = json.loads(resource.read_text())
    if state.get("case_id") != task["id"] or state.get("attempt_id") != metadata.get("attempt_id"):
        raise ValueError("AIOpsLab resource identity mismatch")
    if result.get("error") or metadata.get("execution_status") != "completed":
        raise RuntimeError("AIOpsLab execution or native grading failed")
    if metadata.get("cleanup_status") != "closed" or state.get("state") != "closed":
        raise RuntimeError("AIOpsLab cleanup unresolved")
    if not synthetic and state.get("cluster_cleanup_status") != "closed":
        raise RuntimeError("AIOpsLab KIND cleanup unresolved")
    if not metadata.get("submitted") or metadata.get("score_origin") != (
        "synthetic" if synthetic else "aiopslab"
    ):
        raise ValueError("AIOpsLab native score or submission missing")
    outcome = metadata.get("task_outcome")
    if outcome not in {"pass", "fail"}:
        raise ValueError("AIOpsLab native outcome unknown")
    native = metadata.get("native_score")
    if not isinstance(native, dict):
        raise TypeError("AIOpsLab native score missing")
    phase = task["stage"]
    if phase == "detection" and native.get("Detection Accuracy") not in {
        "Correct",
        "Incorrect",
    }:
        raise ValueError("AIOpsLab detection score missing")
    if not synthetic and phase != "detection" and type(native.get("success")) is not bool:
        raise ValueError("AIOpsLab native success missing")
    if (outcome == "pass") != (
        native.get("Detection Accuracy") == "Correct"
        if phase == "detection"
        else native.get("success")
    ):
        raise ValueError("native score and outcome disagree")
    return {
        "scores": {phase: outcome == "pass"},
        "submitted": [phase],
        "origin": "synthetic" if synthetic else "aiopslab",
        "cleanup": True,
        "verified": None,
        "executor": "pi",
        "native_agent_registry_alias": "dsh",
        "native_score": native,
        "attempt_id": metadata["attempt_id"],
        "worker_steps": metadata.get("steps"),
        "resource_receipt": str(resource.relative_to(path)),
    }


def run(task: dict, directory: Path, model: str, play: Callable) -> dict:
    source = source_dir(task)
    synthetic = _validate(task, source)
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("AIOpsLab attempt directory must already exist")
    native = directory / "native"
    native.mkdir(mode=0o700)
    runtime_lock = Path(
        os.getenv("SRE_AIOPSLAB_RUNTIME_LOCK", source / "runtime/runtime-lock.json")
    )
    kind_config = Path(os.getenv("SRE_AIOPSLAB_KIND_CONFIG", source / "kind-arm64.yaml"))
    if not synthetic:
        if not runtime_lock.is_absolute() or not runtime_lock.is_file():
            raise ValueError("AIOpsLab runtime lock missing")
        if not kind_config.is_absolute() or not kind_config.is_file():
            raise ValueError("AIOpsLab KIND config missing")
    images = json.loads(os.getenv("SRE_AIOPSLAB_LOAD_IMAGES", "[]"))
    if not isinstance(images, list) or any(not isinstance(value, str) for value in images):
        raise ValueError("AIOpsLab image list invalid")
    timeout_ms = int(os.getenv("SRE_AIOPSLAB_TIMEOUT_MS", "600000"))
    max_steps = int(os.getenv("SRE_AIOPSLAB_MAX_STEPS", "12"))
    if not 1 <= timeout_ms <= 3_600_000 or not 1 <= max_steps <= 64:
        raise ValueError("AIOpsLab budget out of range")
    host_log = native / "host.stderr.log"
    command = ["node", str(ROOT / "aiopslab_host.cjs")]
    process = None
    error = None
    try:
        with host_log.open("xb") as stderr:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                cwd=source,
                env={
                    key: value
                    for key, value in os.environ.items()
                    if key
                    in {
                        "PATH",
                        "HOME",
                        "TMPDIR",
                        "LANG",
                        "LC_ALL",
                        "DOCKER_CONFIG",
                        "XDG_CACHE_HOME",
                    }
                }
                | {"PYTHONDONTWRITEBYTECODE": "1"},
                start_new_session=True,
            )
            _send(
                process,
                {
                    "task": task,
                    "directory": str(native),
                    "timeoutMs": timeout_ms,
                    "maxSteps": max_steps,
                    "runtimeLock": str(runtime_lock) if not synthetic else None,
                    "kindConfig": str(kind_config) if not synthetic else None,
                    "loadImages": images,
                    "pythonPath": str(source / ".venv/bin/python"),
                },
            )
            response = _reply(process, 60 if synthetic else max(60, timeout_ms / 1000 + 600))
            if response.get("event") == "fatal":
                raise RuntimeError(response.get("reason", "AIOpsLab host failed"))
            if response.get("event") == "result":
                (native / "provider-result.json").write_text(
                    json.dumps(response["result"], ensure_ascii=False, indent=2) + "\n"
                )
                raise RuntimeError(
                    "AIOpsLab preparation failed; see native/provider-result.json and worker.log"
                )
            if response.get("event") != "ready":
                raise ValueError("AIOpsLab host did not report ready")
            if set(response["tools"]) != {"get_logs", "get_service_status", "submit"} and synthetic:
                raise ValueError("synthetic tool inventory changed")
            try:
                calls = play(
                    url=response["url"],
                    token=response["token"],
                    prompt=response["prompt"],
                    tools=response["tools"],
                    namespace=response.get("namespace"),
                    timeout=response["timeout"],
                )
            except (
                ValueError,
                OSError,
                TypeError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                error = exc
                _send(process, {"event": "abort"})
            else:
                if not isinstance(calls, list) or any(
                    not isinstance(call, dict)
                    or not {"name", "arguments", "is_error", "result"} <= set(call)
                    for call in calls
                ):
                    error = ValueError("pi trajectory missing required fields")
                    _send(process, {"event": "abort"})
                else:
                    _send(process, {"event": "done", "calls": calls})
            result_frame = _reply(process, 60 if synthetic else max(60, timeout_ms / 1000 + 240))
            if result_frame.get("event") == "fatal":
                raise RuntimeError(result_frame.get("reason", "AIOpsLab host failed"))
            if result_frame.get("event") != "result":
                raise ValueError("AIOpsLab host did not report result")
            process.stdin.close()
            process.wait(timeout=10)
            if process.returncode:
                raise RuntimeError("AIOpsLab host failed")
            if error:
                raise error
            result = result_frame["result"]
            (native / "provider-result.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n"
            )
            receipt = _receipt(native, result, task, synthetic)
            if receipt["worker_steps"] != len(calls):
                raise ValueError("worker and pi step counts differ")
            return receipt
    finally:
        if process is not None and process.poll() is None:
            try:
                if not process.stdin.closed:
                    _send(process, {"event": "abort"})
                    process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                process.wait(timeout=10 if synthetic else max(60, timeout_ms / 1000 + 240))
            except subprocess.TimeoutExpired as exc:
                if not synthetic:
                    raise RuntimeError(
                        f"AIOpsLab host {process.pid} is still active; cleanup is unconfirmed"
                    ) from exc
                process.terminate()
                process.wait(timeout=15)
