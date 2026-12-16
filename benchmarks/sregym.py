import hashlib
import importlib.util
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import Request

TOOLS = (
    "get_task",
    "list_resources",
    "pod_logs",
    "undo_rollout",
    "set_service_selector",
    "submit_stage",
)
STAGES = ("diagnosis", "mitigation")


def _source(task: dict) -> Path:
    path = Path(task["source"])
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError("invalid SREGym-Lite source")
    for required in ("run.py", "bridge.py", "inside.py", "suite.json", "agents.yaml"):
        if not (path / required).is_file() or (path / required).is_symlink():
            raise ValueError("incomplete SREGym-Lite source")
    return path


def _load_module(source: Path):
    spec = importlib.util.spec_from_file_location("sre_sregym_native", source / "run.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("SREGym-Lite runner cannot load")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _configuration() -> tuple[str, str, int]:
    judge_model = os.getenv("SRE_SREGYM_JUDGE_MODEL")
    base_url = os.getenv("SRE_SREGYM_BASE_URL", "https://token-api.yicloud.com/v1")
    key = os.getenv("OPENAI_API_KEY")
    if not judge_model or not key:
        raise ValueError("SREGym-Lite requires SRE_SREGYM_JUDGE_MODEL and OPENAI_API_KEY")
    if base_url.rstrip("/") != "https://token-api.yicloud.com/v1":
        raise ValueError("SREGym-Lite runner requires the pinned YiCloud endpoint")
    timeout = int(os.getenv("SRE_SREGYM_TIMEOUT", "7200"))
    if not 1 <= timeout <= 7200:
        raise ValueError("SREGym-Lite timeout must be 1-7200 seconds")
    return judge_model, base_url, timeout


def _wait_ready(native, container: str, token: str, deadline: float) -> str:
    port = native.docker("port", container, "8974/tcp")
    if not re.fullmatch(r"127\.0\.0\.1:[0-9]+", port):
        raise ValueError("SREGym-Lite bridge is not loopback-bound")
    url = f"http://{port}"
    request = Request(url + "/ready", headers={"Authorization": "Bearer " + token})
    while time.monotonic() < deadline:
        if native.docker("inspect", "-f", "{{.State.Running}}", container) != "true":
            raise RuntimeError("native runner exited before agent stage")
        try:
            with native.LOCAL_HTTP.open(request, timeout=5) as response:
                if json.load(response).get("ready") is True:
                    return url + "/mcp"
        except HTTPError as exc:
            if exc.code != 503:
                raise
        except (URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(min(4, max(0, deadline - time.monotonic())))
    raise TimeoutError("SREGym-Lite agent readiness deadline")


def _trajectory(calls: list[dict]) -> list[dict]:
    if not isinstance(calls, list):
        raise TypeError("pi trajectory must be a list")
    result = []
    for call in calls:
        if (
            not isinstance(call, dict)
            or call.get("name") not in TOOLS
            or not isinstance(call.get("arguments"), dict)
            or type(call.get("is_error")) is not bool
            or not isinstance(call.get("result"), str)
        ):
            raise ValueError("incomplete pi tool trajectory")
        result.append(
            {
                "name": "mcp__sregym__" + call["name"],
                "arguments": call["arguments"],
                "is_error": call["is_error"],
                "result": call["result"],
            }
        )
    if not result:
        raise ValueError("empty pi tool trajectory")
    return result


def run(task: dict, directory: Path, model: str, play: Callable) -> dict:
    source = _source(task)
    native = _load_module(source)
    suite = json.loads((source / "suite.json").read_text())
    case_id = task["id"]
    if (
        task.get("suite") != "sregym-lite"
        or task.get("mode") != "native"
        or task.get("deployment") != "dind"
        or task.get("stage") != "staged"
        or case_id not in suite["cases"]
        or case_id in suite["excluded"]
        or native.SUITE != suite
    ):
        raise ValueError("case is outside pinned SREGym-Lite executable set")
    native.select_cases([case_id])
    judge, base_url, timeout = _configuration()
    image_info = json.loads(native.docker("image", "inspect", native.IMAGE))
    if (
        len(image_info) != 1
        or image_info[0]["Config"]["Labels"].get(native.REV_LABEL) != native.REV
    ):
        raise ValueError("SREGym-Lite image revision mismatch")
    image_id = image_info[0]["Id"]
    artifact = directory / "native"
    artifact.mkdir(mode=0o700)
    module_dir = artifact / "adapter" / "benchmarks" / "sregym-lite"
    source_hashes = native.freeze_adapter(source, module_dir)
    native.save(
        artifact / "manifest.json",
        {
            **suite,
            "selected": [case_id],
            "image": image_id,
            "mode": "run",
            "runtime_executor": "pi",
            "native_agent_registry_alias": "dsh",
            "adapter_sha256": source_hashes,
        },
    )
    args = SimpleNamespace(
        action="run", model=model, judge_model=judge, base_url=base_url, timeout=timeout
    )
    calls: list[dict] | None = None

    def wait_pi(container, root, _args, env, deadline, _module):
        nonlocal calls
        url = _wait_ready(native, container, env["SREGYM_CASE_TOKEN"], deadline)
        remaining = max(1, deadline - time.monotonic())
        public_prompt = (
            "Users report degraded service. Call get_task to learn the current stage and app. "
            "Investigate within the listed namespaces. Submit diagnosis text with "
            "submit_stage. If mitigation opens, perform permitted recovery and submit "
            "an empty mitigation solution. Recheck get_task after a submission."
        )
        calls = play(
            url=url,
            token=env["SREGYM_CASE_TOKEN"],
            prompt=public_prompt,
            tools=list(TOOLS),
            timeout=remaining,
        )
        trajectory = _trajectory(calls)
        (root / "agent").mkdir()
        native.save(
            root / "agent" / "trajectory.json",
            {"model": model, "executor": "pi", "trajectory": trajectory},
        )

    native.wait_agent = wait_pi
    result_dir = artifact / "case"
    native.run_case(case_id, result_dir, image_id, args, module_dir)
    receipt = json.loads((result_dir / "receipt.json").read_text())
    if (
        receipt.get("status") != "complete"
        or receipt.get("exit_code") != 0
        or not receipt.get("cleanup")
        or not all(receipt["cleanup"].values())
        or calls is None
    ):
        raise RuntimeError("SREGym-Lite native receipt or cleanup incomplete")
    trajectory = _trajectory(calls)
    submitted = [
        call["arguments"]["stage"]
        for call in trajectory
        if call["name"] == "mcp__sregym__submit_stage" and not call["is_error"]
    ]
    scores = native.native_scores(result_dir / "native", case_id)
    if list(scores) != submitted:
        raise ValueError("pi submissions disagree with native stage scores")
    return {
        "scores": scores,
        "submitted": submitted,
        "origin": "sregym-lite",
        "cleanup": True,
        "verified": None,
        "executor": "pi",
        "native_agent_registry_alias": "dsh",
        "native_receipt": str((result_dir / "receipt.json").relative_to(directory)),
        "adapter_sha256": hashlib.sha256(
            json.dumps(source_hashes, sort_keys=True).encode()
        ).hexdigest(),
    }
