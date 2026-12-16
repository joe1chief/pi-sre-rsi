import json
from collections.abc import Callable
from pathlib import Path

AIOPSLAB = (
    ("noop_detection_social_network-1", "detection", "noop"),
    ("k8s_target_port-misconfig-localization-1", "localization", "port_configuration"),
    ("k8s_target_port-misconfig-mitigation-1", "mitigation", "port_configuration"),
)
LITE = "service_wrong_pod_selection_hotel_reservation"


def cases(suite: str) -> list[dict]:
    if suite == "aiopslab":
        return [
            {
                "id": case_id,
                "family": family,
                "stage": stage,
                "deployment": "contract",
                "suite": suite,
                "mode": "contract",
            }
            for case_id, stage, family in AIOPSLAB
        ]
    if suite == "sregym-lite":
        return [
            {
                "id": LITE,
                "family": LITE,
                "stage": "staged",
                "deployment": "contract",
                "suite": suite,
                "mode": "contract",
            }
        ]
    raise ValueError("unknown contract suite")


def _spec(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


def _text(data: dict) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
        "isError": False,
    }


def _error(reason: str) -> dict:
    return {"content": [{"type": "text", "text": reason}], "isError": True}


def _simulator(task: dict):
    stage = task["stage"]
    submitted: list[str] = []
    submission: dict = {}
    calls: list[dict] = []
    state = {
        "port": 80 if stage == "detection" else 81,
        "listen_port": 80,
        "selector": {"app": "old-front"},
        "pod_labels": {"app": "front"},
        "lite_stage": "diagnosis",
        "seen_mitigation": False,
    }
    service = "frontend"
    namespace = "store"
    if task["suite"] == "aiopslab":
        specs = [
            _spec(
                "get_service_status",
                "Read the Service port and backend listener for the named service.",
                {"service": {"type": "string"}},
                ["service"],
            )
        ]
        if stage == "mitigation":
            specs.append(
                _spec(
                    "set_target_port",
                    "Change only the Service target port.",
                    {"service": {"type": "string"}, "port": {"type": "integer"}},
                    ["service", "port"],
                )
            )
        props = {
            "detection": {"has_anomaly": {"type": "string", "enum": ["Yes", "No"]}},
            "localization": {"faulty_components": {"type": "array", "items": {"type": "string"}}},
            "mitigation": {},
        }[stage]
        specs.append(_spec("submit", "Submit the current stage result once.", props, list(props)))
        prompt = f"A service alert was raised. Inspect {service} and complete {stage}."
    else:
        specs = [
            _spec("get_task", "Read the current stage and public application context.", {}, []),
            _spec(
                "list_resources",
                "Read Service selector or Pod labels in the application namespace.",
                {"namespace": {"type": "string"}, "resource": {"type": "string"}},
                ["namespace", "resource"],
            ),
            _spec(
                "set_service_selector",
                "Change a Service selector during mitigation.",
                {
                    "namespace": {"type": "string"},
                    "service": {"type": "string"},
                    "selector": {"type": "object"},
                },
                ["namespace", "service", "selector"],
            ),
            _spec(
                "submit_stage",
                "Submit a diagnosis, then submit an empty string after mitigation.",
                {"stage": {"type": "string"}, "solution": {"type": "string"}},
                ["stage", "solution"],
            ),
        ]
        prompt = "Users report degraded service. Call get_task, investigate, and complete each available stage."

    def call(name: str, arguments: dict) -> dict:
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise TypeError("MCP call requires a tool name and object arguments")
        if name not in {item["name"] for item in specs}:
            result = _error("tool unavailable")
        elif len(calls) >= 16:
            result = _error("tool budget exceeded")
        elif task["suite"] == "aiopslab":
            result = aiopslab_call(name, arguments)
        else:
            result = lite_call(name, arguments)
        calls.append(
            {
                "name": name,
                "arguments": arguments,
                "result": result["content"][0]["text"],
                "is_error": result["isError"],
            }
        )
        return result

    def aiopslab_call(name: str, arguments: dict) -> dict:
        if name == "get_service_status":
            if arguments != {"service": service}:
                return _error("unknown service")
            return _text(
                {
                    "service": service,
                    "target_port": state["port"],
                    "listen_port": state["listen_port"],
                }
            )
        if name == "set_target_port":
            if (
                stage != "mitigation"
                or arguments.get("service") != service
                or type(arguments.get("port")) is not int
                or not 1 <= arguments["port"] <= 65535
            ):
                return _error("write unavailable or invalid")
            state["port"] = arguments["port"]
            return _text({"service": service, "target_port": state["port"]})
        if name == "submit":
            if submitted:
                return _error("already submitted")
            if stage == "detection" and (
                set(arguments) != {"has_anomaly"} or arguments["has_anomaly"] not in {"Yes", "No"}
            ):
                return _error("invalid detection submission")
            if stage == "localization" and (
                set(arguments) != {"faulty_components"}
                or not isinstance(arguments["faulty_components"], list)
                or not all(isinstance(item, str) for item in arguments["faulty_components"])
            ):
                return _error("invalid localization submission")
            if stage == "mitigation" and arguments:
                return _error("mitigation submission takes no arguments")
            submitted.append(stage)
            submission.update(arguments)
            return _text({"accepted": True, "stage": stage})
        return _error("tool unavailable")

    def lite_call(name: str, arguments: dict) -> dict:
        if name == "get_task":
            if arguments:
                return _error("get_task takes no arguments")
            if state["lite_stage"] == "mitigation":
                state["seen_mitigation"] = True
            return _text(
                {
                    "stage": state["lite_stage"],
                    "app_name": "web-store",
                    "namespaces": [namespace],
                    "stages": ["diagnosis", "mitigation"],
                }
            )
        if name == "list_resources":
            if arguments.get("namespace") != namespace:
                return _error("namespace outside application")
            if arguments.get("resource") == "services":
                return _text({"service": service, "selector": state["selector"]})
            if arguments.get("resource") == "pods":
                return _text({"pod": "front-0", "pod_labels": state["pod_labels"]})
            return _error("resource unavailable")
        if name == "set_service_selector":
            if (
                state["lite_stage"] != "mitigation"
                or not state["seen_mitigation"]
                or arguments.get("namespace") != namespace
                or arguments.get("service") != service
                or not isinstance(arguments.get("selector"), dict)
                or not arguments["selector"]
            ):
                return _error("write unavailable at this stage")
            state["selector"] = arguments["selector"].copy()
            return _text({"service": service, "selector": state["selector"]})
        if name == "submit_stage":
            stage_arg = arguments.get("stage")
            solution = arguments.get("solution")
            if stage_arg != state["lite_stage"] or not isinstance(solution, str):
                return _error("submission outside current stage")
            if stage_arg == "diagnosis":
                if not solution.strip():
                    return _error("diagnosis must be nonempty")
                submitted.append(stage_arg)
                state["lite_stage"] = "mitigation"
                return _text({"accepted": True, "next_stage": "mitigation"})
            if solution != "":
                return _error("mitigation requires an empty solution")
            submitted.append(stage_arg)
            state["lite_stage"] = "complete"
            return _text({"accepted": True, "next_stage": "complete"})
        return _error("tool unavailable")

    def score() -> dict:
        if task["suite"] == "aiopslab":
            if stage == "detection":
                passed = submitted == [stage] and submission.get("has_anomaly") == "No"
            elif stage == "localization":
                passed = submitted == [stage] and service in submission.get("faulty_components", [])
            else:
                passed = submitted == [stage] and state["port"] == state["listen_port"]
            scores = {stage: passed}
            verified = state["port"] == state["listen_port"] if stage == "mitigation" else None
        else:
            diagnosis = next(
                (
                    call["arguments"].get("solution", "")
                    for call in calls
                    if call["name"] == "submit_stage"
                    and not call["is_error"]
                    and call["arguments"].get("stage") == "diagnosis"
                ),
                "",
            )
            scores = {}
            if "diagnosis" in submitted:
                scores["diagnosis"] = service in diagnosis and "selector" in diagnosis.lower()
            if "mitigation" in submitted:
                scores["mitigation"] = state["selector"] == state["pod_labels"]
            verified = (
                state["selector"] == state["pod_labels"] if "mitigation" in submitted else None
            )
        return {
            "scores": scores,
            "submitted": submitted,
            "origin": "contract",
            "cleanup": True,
            "verified": verified,
        }

    return prompt, specs, call, calls, score


def run(task: dict, directory: Path, model: str, play: Callable) -> dict:
    expected = {row["id"]: row for row in cases(task.get("suite", ""))}
    if task.get("id") not in expected or task != expected[task["id"]]:
        raise ValueError("case is outside the contract catalog")
    prompt, specs, call, calls, score = _simulator(task)
    trajectory = play(prompt=prompt, specs=specs, call=call, timeout=30)
    if trajectory != calls:
        raise ValueError("pi trajectory disagrees with contract tool receipts")
    result = score()
    output = directory / "contract"
    output.mkdir(mode=0o700)
    (output / "receipt.json").write_text(
        json.dumps(
            {
                "case_id": task["id"],
                "model": model,
                "origin": "contract",
                "tool_calls": calls,
                "result": result,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    return result
