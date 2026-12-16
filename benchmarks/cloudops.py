from __future__ import annotations

import hashlib
import io
import json
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path


def _case_path(source: Path, case_id: str) -> Path:
    parts = case_id.split("/")
    if len(parts) != 3 or any(not part or part in {".", ".."} for part in parts):
        raise ValueError("Invalid Cloud-OpsBench case ID")
    root = (source / "benchmark").resolve(strict=True)
    case = (root.joinpath(*parts)).resolve(strict=True)
    if not case.is_relative_to(root) or not case.is_dir():
        raise ValueError("Case outside benchmark directory")
    return case


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_case(source: Path, case_id: str) -> tuple[Path, dict, dict[str, str]]:
    case = _case_path(source, case_id)
    metadata_path = case / "metadata.json"
    cache_path = case / "tool_cache.json"
    if not metadata_path.is_file() or not cache_path.is_file():
        raise ValueError("Incomplete Cloud-OpsBench case")
    if not metadata_path.resolve().is_relative_to(case) or not cache_path.resolve().is_relative_to(
        case
    ):
        raise ValueError("Case file outside benchmark directory")
    metadata_bytes = metadata_path.read_bytes()
    annotation_path = source / "process-label" / case_id / "milestone.json"
    if not annotation_path.is_file() or not annotation_path.resolve().is_relative_to(
        (source / "process-label").resolve(strict=True)
    ):
        raise ValueError("Missing or invalid process annotation")
    fingerprints = {
        "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
        "tool_cache_sha256": _sha256(cache_path),
        "milestone_sha256": _sha256(annotation_path),
    }
    return case, json.loads(metadata_bytes), fingerprints


def _code_hash(source: Path) -> str:
    source_hash = hashlib.sha256()
    for package in ("tools", "evaluation_utils"):
        for path in sorted((source / "cloudops_agent" / package).glob("*.py")):
            source_hash.update(path.name.encode())
            source_hash.update(path.read_bytes())
    return source_hash.hexdigest()


def list_cases(source: Path) -> list[dict]:
    source = source.resolve(strict=True)
    benchmark = source / "benchmark"
    if (
        not benchmark.is_dir()
        or not (source / "cloudops_agent/evaluation_utils/evaluator.py").is_file()
    ):
        raise ValueError("Not a Cloud-OpsBench repository")
    source_hash = _code_hash(source)
    cases = []
    for metadata_path in sorted(benchmark.glob("*/*/*/metadata.json")):
        case_id = metadata_path.parent.relative_to(benchmark).as_posix()
        try:
            _, metadata, fingerprints = _read_case(source, case_id)
        except (ValueError, FileNotFoundError):
            continue
        if not isinstance(metadata.get("query"), str):
            continue
        cases.append(
            {
                "id": case_id.replace("/", "__"),
                "case_id": case_id,
                "family": "/".join(case_id.split("/")[:2]),
                "stage": "analysis",
                "source": str(source),
                "suite": "cloud-opsbench",
                "mode": "replay",
                "source_hash": source_hash,
                **fingerprints,
            }
        )
    return cases


def _official(source: Path):
    source_text = str(source)
    sys.path.insert(0, source_text)
    try:
        from cloudops_agent.evaluation_utils.evaluator import evaluate_trajectory
        from cloudops_agent.evaluation_utils.schema import CaseAnnotation, ToolCall, TrajectoryStep
        from cloudops_agent.tools.adapters import call_tool
        from cloudops_agent.tools.definition import create_k8s_tools
    finally:
        sys.path.remove(source_text)
    return (
        create_k8s_tools,
        call_tool,
        CaseAnnotation,
        evaluate_trajectory,
        ToolCall,
        TrajectoryStep,
    )


def run(task: dict, directory: Path, model: str, play: Callable) -> dict:
    source = Path(task["source"]).resolve(strict=True)
    if task["source_hash"] != _code_hash(source):
        raise ValueError("Cloud-OpsBench evaluator changed")
    case_id = task["case_id"]
    case, metadata, fingerprints = _read_case(source, case_id)
    if task.get("id") != case_id.replace("/", "__") or any(
        task.get(key) != value for key, value in fingerprints.items()
    ):
        raise ValueError("Cloud-OpsBench task identity or fingerprint changed")
    annotation_path = (source / "process-label" / case_id / "milestone.json").resolve(strict=True)
    if not annotation_path.is_relative_to((source / "process-label").resolve(strict=True)):
        raise ValueError("Annotation outside process-label directory")
    annotation_data = json.loads(annotation_path.read_text(encoding="utf-8"))
    if annotation_data["case_id"] != case_id or any(
        annotation_data[key] != metadata[key] for key in ("query", "namespace")
    ):
        raise ValueError("mismatched Cloud-OpsBench process label")
    create_tools, call_tool, CaseAnnotation, evaluate, ToolCall, Step = _official(source)
    system, fault_category, _ = case_id.split("/")
    system = {"trainticket": "train-ticket", "boutique": "boutique"}.get(system, system)
    tools = create_tools(str(case), system=system, fault_category=fault_category)
    tools_by_name = {tool.name: tool for tool in tools}
    specs = [
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.args_schema.model_json_schema()
            if tool.args_schema is not None
            else {"type": "object", "properties": {}},
        }
        for tool in tools
    ]
    specs.append(
        {
            "name": "submit",
            "description": "Submit the final diagnosis after using diagnostic tools.",
            "inputSchema": {
                "type": "object",
                "properties": {"diagnosis": {"type": "string"}},
                "required": ["diagnosis"],
                "additionalProperties": False,
            },
        }
    )
    observations = []
    actual_calls = []
    submitted = False

    def call(name: str, arguments: dict) -> dict:
        nonlocal submitted
        if submitted or not isinstance(arguments, dict):
            return {"content": [{"type": "text", "text": "Invalid tool call"}], "isError": True}
        actual_calls.append(name)
        if name == "submit":
            if (
                not observations
                or not isinstance(arguments.get("diagnosis"), str)
                or not arguments["diagnosis"].strip()
            ):
                return {
                    "content": [{"type": "text", "text": "Diagnosis and evidence required"}],
                    "isError": True,
                }
            submitted = True
            return {"content": [{"type": "text", "text": "Diagnosis submitted"}], "isError": False}
        tool = tools_by_name.get(name)
        if tool is None:
            return {"content": [{"type": "text", "text": "Unknown tool"}], "isError": True}
        if name in {"ListCodeFiles", "GetSourceCode"}:
            from cloudops_agent.tools.implement import BOUTIQUE_CODE_SERVICES

            if arguments.get("app_name") not in BOUTIQUE_CODE_SERVICES:
                return {
                    "content": [{"type": "text", "text": "Unknown application"}],
                    "isError": True,
                }
            if name == "GetSourceCode":
                file_path = arguments.get("file_path")
                service_root = case / "code" / arguments["app_name"]
                if not isinstance(file_path, str) or not (
                    service_root / file_path
                ).resolve().is_relative_to(service_root.resolve()):
                    return {
                        "content": [{"type": "text", "text": "File outside case snapshot"}],
                        "isError": True,
                    }
        try:
            with redirect_stdout(io.StringIO()):
                result = call_tool(tool, arguments)
        except (TypeError, ValueError) as exc:
            result = f"Error: {exc}"
        is_error = result.startswith(("Error:", "An unexpected error"))
        if not is_error:
            observations.append(Step(ToolCall(name, dict(arguments)), result))
        return {"content": [{"type": "text", "text": result}], "isError": is_error}

    prompt = f"Investigate this incident using the read-only diagnostic tools. Namespace: {metadata['namespace']}\nIncident: {metadata['query']}\nSubmit a diagnosis after inspecting evidence."
    trajectory = play(prompt=prompt, specs=specs, call=call, timeout=120)
    if (
        not isinstance(trajectory, list)
        or not trajectory
        or trajectory[-1].get("name") != "submit"
        or not submitted
    ):
        raise ValueError("Cloud-OpsBench replay must end with a successful submit")
    if [step.get("name") for step in trajectory] != actual_calls:
        raise ValueError("Reported trajectory differs from executed tool calls")
    if not any(
        step.get("name") in tools_by_name and not step.get("is_error") for step in trajectory[:-1]
    ):
        raise ValueError("Cloud-OpsBench replay needs a successful diagnostic call")
    if any(step.get("name") == "submit" for step in trajectory[:-1]):
        raise ValueError("submit must be the final tool call")
    for milestone in annotation_data["milestones"]:
        milestone.setdefault("description", "")
    evaluation = evaluate(CaseAnnotation.from_dict(annotation_data), observations)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "milestones.json").write_text(
        json.dumps(asdict(evaluation), ensure_ascii=False, indent=2) + "\n"
    )
    return {
        "scores": {"analysis": evaluation.process_complete},
        "submitted": ["analysis"],
        "origin": "cloud-opsbench-replay",
        "cleanup": True,
        "verified": None,
        "milestone_coverage": evaluation.milestone_coverage,
        "evidence_order_coverage": evaluation.evidence_order_coverage,
        "manual_review_required": bool(evaluation.manual_review_milestones),
        "milestone_receipt": "milestones.json",
        "scoring_scope": "official-process-milestones-only",
        "model": model,
    }
