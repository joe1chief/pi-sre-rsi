import json
from pathlib import Path

from jsonschema import Draft202012Validator

from sre_evo.assets import EVIDENCE, NAME
from sre_evo.oracle import evaluate
from sre_evo.pi import execute


def panel(path: Path) -> list[dict]:
    tasks = json.loads(path.read_text())
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("empty panel")
    seen = set()
    for row in tasks:
        if (
            not isinstance(row, dict)
            or set(row) != {"id", "family", "targetPort", "listenPort"}
            or any(
                not isinstance(row[k], str) or not NAME.fullmatch(row[k]) for k in ("id", "family")
            )
            or row["id"].casefold() in seen
            or any(
                type(row[k]) is not int or not 1 <= row[k] <= 65535
                for k in ("targetPort", "listenPort")
            )
        ):
            raise ValueError("invalid or duplicate case")
        seen.add(row["id"].casefold())
    return tasks


def check_ledger(events: list[dict], schema: dict) -> dict | None:
    refs = dict.fromkeys(EVIDENCE)
    keys = {
        "read_service": "service",
        "read_backend": "backend",
        "set_target_port": "change",
        "probe": "probe",
    }
    for event in events:
        if event["type"] != "tool_execution_end" or event["isError"]:
            continue
        name = event["toolName"]
        if name in keys:
            refs[keys[name]] = event["toolCallId"]
            if name == "set_target_port":
                refs["probe"] = None
        if name == "submit":
            details = event["result"]["details"]
            ledger = details["ledger"]
            Draft202012Validator(schema).validate(ledger)
            if ledger != {**refs, "diagnosis": details["diagnosis"]}:
                raise ValueError("ledger does not match tool receipts")
            return ledger
    return None


def run(
    task: dict, directory: Path, model: str, config: dict, files: dict
) -> tuple[list[dict], dict, dict | None]:
    events = execute(directory, model, task, config, files)
    return events, evaluate(task, events, model), check_ledger(events, config["schema"])
