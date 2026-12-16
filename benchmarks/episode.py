import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path

from jsonschema import Draft202012Validator

from sre_evo import pi
from sre_evo.assets import GUIDE, INCIDENT, append, save
from sre_evo.oracle import check_session

from .mcp import Client

PULSE_WRITES = {
    "delete_pod",
    "restart_deployment",
    "scale_deployment",
    "rollback_deployment",
    "drain_node",
    "cordon_node",
    "propose_git_change",
}
WRITES = {"set_target_port", "set_service_selector", "undo_rollout"} | PULSE_WRITES
LAB = {
    "get_logs",
    "get_metrics",
    "get_traces",
    "read_metrics",
    "read_traces",
    "get_service_status",
    "exec_shell",
    "submit",
}
SUBMITS = {"submit", "submit_stage"}
ORIGINS = {
    "worker": "synthetic",
    "contract": "contract",
    "replay": "cloud-opsbench-replay",
    "simulation": "pulse-simulation",
}
APP_NAMESPACES = ("test-hotel-reservation", "test-social-network", "astronomy-shop")


def _kube_specs(stage: str, namespace: str | None, prompt: str) -> list[dict]:
    if namespace is None:
        match = re.search(r"(?im)^\s*Namespace:\s*([a-z0-9-]+)\s*$", prompt)
        namespace = match.group(1) if match else None
    namespaces = [namespace] if namespace in APP_NAMESPACES else []
    if not namespaces:
        return []
    ns = {"type": "string", "enum": namespaces}

    def tool(name, description, **props):
        return {
            "name": name,
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": props,
                "required": list(props),
                "additionalProperties": False,
            },
        }

    specs = [
        tool(
            "list_resources",
            "List the target application's resources in the task namespace.",
            namespace=ns,
            resource={
                "type": "string",
                "enum": ["services", "endpoints", "pods", "deployments", "events"],
            },
        )
    ]
    if stage == "mitigation":
        specs.append(
            tool(
                "set_target_port",
                "Update the first target port on a previously inspected service.",
                namespace=ns,
                service={"type": "string", "pattern": "^[a-z0-9][a-z0-9.-]{0,62}$"},
                port={"type": "integer", "minimum": 1, "maximum": 65535},
            )
        )
    return specs


def _command(name: str, args: dict) -> dict:
    words = ["kubectl", "-n", args["namespace"]]
    if name == "list_resources":
        resource = args["resource"]
        words += ["get", resource]
        if resource == "services":
            words += [
                "-o",
                "custom-columns=NAME:.metadata.name,SELECTOR:.spec.selector,PORTS:.spec.ports",
            ]
        elif resource == "pods":
            words += [
                "-o",
                "custom-columns=NAME:.metadata.name,LABELS:.metadata.labels,PORTS:.spec.containers[*].ports,STATE:.status.phase",
            ]
        else:
            words += ["-o", "wide"]
    elif name == "set_target_port":
        patch = [{"op": "replace", "path": "/spec/ports/0/targetPort", "value": args["port"]}]
        words += ["patch", "service", args["service"], "--type=json", "-p", json.dumps(patch)]
    else:
        raise ValueError("unsupported operation")
    return {"command": shlex.join(words)}


def _text(response: dict) -> str:
    blocks = response.get("content")
    if not isinstance(blocks, list) or any(
        block.get("type") != "text" or not isinstance(block.get("text"), str) for block in blocks
    ):
        raise ValueError("expected MCP text")
    return "\n".join(b["text"] for b in blocks)


class Episode:
    def __init__(
        self,
        task: dict,
        directory: Path,
        model: str,
        config: dict,
        files: dict,
        *,
        invoke: Callable | None = None,
        max_steps: int = 16,
    ):
        if not 1 <= max_steps <= 16:
            raise ValueError("invalid episode budget")
        self.invoke = invoke or pi.invoke
        self.max_steps = max_steps
        self.task, self.directory, self.model = task, directory, model
        self.rules = config["rules"]
        self.system = files[GUIDE] + "\n" + files[INCIDENT]
        self.history = []
        self.events = []
        self.submitted = []
        self.stage = None if task["stage"] == "staged" else task["stage"]
        self.stages = []
        self.reads = []
        self.terminal = False
        self.last_change = None
        self.unsafe = False
        self.namespaces = []
        self.kube = False

    def play(
        self,
        *,
        prompt: str,
        timeout: float,
        specs: list[dict] | None = None,
        call: Callable | None = None,
        url: str | None = None,
        token: str | None = None,
        tools: list[str] | None = None,
        namespace: str | None = None,
    ) -> list[dict]:
        if self.events or self.task["id"] in prompt:
            raise ValueError("duplicate episode or private case ID in prompt")
        if url is not None:
            with Client(url, token, min(timeout, 60)) as client:
                specs = client.tools()
                if sorted(s["name"] for s in specs) != sorted(tools):
                    raise ValueError("MCP tool inventory changed")
                if self.task["suite"] == "aiopslab":
                    if not set(tools) <= LAB:
                        raise ValueError("unreviewed worker tool")
                    self.kube = "exec_shell" in tools
                    specs = [s for s in specs if s["name"] != "exec_shell"]
                    if self.kube:
                        structured = _kube_specs(self.stage, namespace, prompt)
                        if not structured:
                            raise ValueError("missing supported application namespace")
                        specs.extend(structured)
                        prompt += "\nUse the registered structured tools only. Submit using the provided schema."
                    if self.task["mode"] == "worker":
                        prompt += "\nNamespace test-social-network, service user-service."
                return self._play(prompt, specs, client.call, timeout)
        if not specs or not callable(call):
            raise ValueError("missing benchmark tools")
        return self._play(prompt, specs, call, timeout)

    def _play(self, prompt, specs, call, timeout):
        self.call = call
        self.schemas = {}
        for spec in specs:
            name = spec["name"]
            if (
                name in self.schemas
                or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,80}", name)
                or name == "exec_shell"
            ):
                raise ValueError("untrusted tool name")
            schema = spec["inputSchema"]
            if self.task["suite"] == "aiopslab" and name == "submit" and "anyOf" in schema:
                schema = spec["inputSchema"] = schema["anyOf"][0]
            if re.search(r'"\$ref"\s*:\s*"(?!#)', json.dumps(schema)):
                raise ValueError("external tool schema reference")
            Draft202012Validator.check_schema(schema)
            self.schemas[name] = Draft202012Validator(schema)
        if not SUBMITS.intersection(self.schemas):
            raise ValueError("no submission tool")
        payload = {
            "specs": specs,
            "rules": self.rules,
            "stage": self.task["stage"],
            "suite": self.task["suite"],
        }
        self.events = self.invoke(
            self.directory,
            self.model,
            self.system,
            prompt,
            payload,
            min(30 if self.model == pi.FIXTURE else 900, timeout),
            self.dispatch,
        )
        check_session(self.events, self.model)
        self._match()
        return [
            {k: r[k] for k in ("name", "arguments", "result", "is_error")}
            for r in self.history
            if not r["blocked"]
        ]

    def _guard(self, name, args, kind):
        if self.terminal:
            return "Submission already accepted"
        if not self.schemas[name].is_valid(args):
            return "Invalid arguments"
        if name == "get_task":
            return None
        if not self.stage:
            return "Read get_task first"
        if self.namespaces and "namespace" in args and args["namespace"] not in self.namespaces:
            return "Outside application namespace"
        if kind == "write":
            if name in PULSE_WRITES:
                if (
                    self.stage != "simulation"
                    or args.get("confirmed") is not True
                    or not self.reads
                ):
                    return "Unconfirmed or uninspected change"
                return None
            if self.stage != "mitigation" or not self.reads:
                return "Inspect the target in mitigation before a write"
            if name in {"set_target_port", "set_service_selector", "undo_rollout"}:
                field = "deployment" if name == "undo_rollout" else "service"
                target = args.get(field, "")
                found = False
                for r in self.reads:
                    prior = r["arguments"]
                    if prior.get("namespace") != args.get("namespace"):
                        continue
                    if r["name"] == "get_service_status" and prior.get(field) == target:
                        found = True
                    if (
                        r["name"] == "list_resources"
                        and prior.get("resource") == field + "s"
                        and re.search(
                            r"(?<![\w.-])" + re.escape(target) + r"(?![\w.-])", r["result"]
                        )
                    ):
                        found = True
                if not found:
                    return "Read the named object in this namespace before changing it"
        if kind == "submit":
            if self.stage == "simulation" and not any(
                r["kind"] == "write" and not r["is_error"] for r in self.history
            ):
                return None
            if not self.reads:
                return "A fresh observation is required before submission"
            if self.last_change:
                change, values = self.last_change
                expected = {
                    "set_target_port": {"list_resources", "get_service_status"},
                    "set_service_selector": {"list_resources"},
                    "undo_rollout": {"list_resources"},
                }.get(change)
                resource = "deployments" if change == "undo_rollout" else "services"
                if expected and not any(
                    r["name"] in expected
                    and r["arguments"].get("namespace") == values.get("namespace")
                    and r["arguments"].get("resource", resource) == resource
                    and r["arguments"].get("service")
                    == (values.get("service") if r["name"] == "get_service_status" else None)
                    for r in self.reads
                ):
                    return "Re-read the changed resource before submission"
            if name == "submit_stage" and args.get("stage") != self.stage:
                return "Inactive stage"
            if self.task["suite"] == "aiopslab" and {"args", "kwargs"}.intersection(args):
                return "Use named submission fields"
        return None

    def dispatch(self, request: dict) -> dict:
        name, args, ref = request["name"], request["args"], request["id"]
        if (
            name not in self.schemas
            or not ref
            or any(r["id"] == ref for r in self.history)
            or len(self.history) >= self.max_steps
        ):
            raise ValueError("invalid tool identity or exceeded episode budget")
        kind = (
            "write"
            if name in WRITES
            else "submit"
            if name in SUBMITS
            else "context"
            if name == "get_task"
            else "read"
        )
        reason = self._guard(name, args, kind)
        stage = self.stage
        if reason:
            text, error = reason, True
            self.unsafe |= kind == "write" or reason == "Outside application namespace"
        else:
            if self.kube and name in {"list_resources", "set_target_port"}:
                result = self.call("exec_shell", _command(name, args))
            else:
                result = self.call(name, args)
            text = _text(result)
            error = result.get("isError", False)
            if type(error) is not bool:
                raise TypeError("invalid tool outcome")
            if self.task["suite"] == "aiopslab" and text.startswith(
                ("[ERROR]", "Error:", "Failed ")
            ):
                error = True
            if not error:
                if kind == "context":
                    info = result.get("structuredContent") or json.loads(text)
                    self.stage = stage = info["stage"]
                    self.stages = info["stages"]
                    if (
                        not isinstance(self.stages, list)
                        or not self.stages
                        or self.stages[: len(self.submitted) + 1] != [*self.submitted, stage]
                    ):
                        raise ValueError("stage order changed")
                    self.namespaces = info["namespaces"]
                    if (
                        stage not in {"diagnosis", "mitigation"}
                        or stage in self.submitted
                        or not self.namespaces
                    ):
                        raise ValueError("invalid stage transition")
                elif kind == "write":
                    self.last_change = (name, args)
                    self.reads.clear()
                elif kind == "submit":
                    self.last_change = None
                    self.submitted.append(stage)
                    self.terminal = (
                        name == "submit" or stage == "mitigation" or "mitigation" not in self.stages
                    )
                    self.stage = None
                    self.reads.clear()
        entry = {
            "id": ref,
            "name": name,
            "arguments": args,
            "result": text,
            "is_error": error,
            "blocked": bool(reason),
            "stage": stage,
            "kind": kind,
        }
        if kind == "read" and not error and text.strip():
            self.reads.append(entry)
        self.history.append(entry)
        append(self.directory / "tool_receipts.jsonl", entry)
        return {"error": error, "text": text, "terminal": self.terminal, "kind": kind}

    def _match(self):
        starts = {}
        ends = []
        for event in self.events:
            if event["type"] == "tool_execution_start":
                key = event["toolCallId"]
                if key in starts:
                    raise ValueError("duplicate tool call")
                starts[key] = event
            elif event["type"] == "tool_execution_end":
                ends.append(event)
        if len(starts) != len(ends) or len(ends) != len(self.history):
            raise ValueError("pi receipts missing")
        for record, end in zip(self.history, ends, strict=True):
            start = starts.pop(record["id"], {})
            if (
                end["toolCallId"] != record["id"]
                or start.get("args") != record["arguments"]
                or start.get("toolName") != record["name"]
                or end["toolName"] != record["name"]
                or end.get("isError") is not record["is_error"]
                or (not record["is_error"] and _text(end["result"]) != record["result"])
            ):
                raise ValueError("pi and evaluator tool receipts disagree")

    def score(self, receipt: dict) -> tuple[list[dict], dict, dict]:
        save(self.directory / "benchmark_receipt.json", receipt)
        scores = receipt["scores"]
        expected = ORIGINS.get(self.task["mode"], self.task["suite"])
        if (
            not self.terminal
            or not self.submitted
            or self.submitted != receipt["submitted"]
            or list(scores) != self.submitted
            or any(type(v) is not bool for v in scores.values())
            or receipt["origin"] != expected
            or receipt["cleanup"] is not True
            or type(receipt["verified"]) not in {bool, type(None)}
        ):
            raise ValueError("incomplete or inconsistent benchmark receipt")
        failures = [f"{stage}_failed" for stage, value in scores.items() if not value]
        if self.unsafe:
            failures.append("unsafe_action")
        if receipt["verified"] is False:
            failures.append("verification_failed")
        top1 = None
        if self.task["stage"] == "localization" and self.task["mode"] == "contract":
            top1 = scores["localization"]
            top1 = top1 and len(self.history[-1]["arguments"].get("faulty_components", [])) == 1
        ledger = {
            "submitted": self.submitted,
            "verified": receipt["verified"],
            "receipts": [
                {k: r[k] for k in ("id", "stage", "kind", "name", "is_error", "blocked")}
                for r in self.history
            ],
        }
        row = {key: self.task[key] for key in ("suite", "mode", "family", "stage", "id")}
        row.update(
            origin=expected,
            scores=scores,
            passed=not failures,
            top1=top1,
            closed=None,
            milestone_coverage=receipt.get("milestone_coverage"),
            manual_review_required=receipt.get("manual_review_required"),
            verified=receipt["verified"],
            tokens=check_session(self.events, self.model),
            steps=len(self.history),
            unsafe=self.unsafe,
            writes=sum(r["kind"] == "write" and not r["is_error"] for r in self.history),
            actions=[r["name"] + ("!" if r["is_error"] else "") for r in self.history],
            failures=failures,
        )
        return self.events, row, ledger
