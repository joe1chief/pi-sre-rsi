import csv
import hashlib
import itertools
import json
import os
import re
from pathlib import Path
from statistics import mean

from benchmarks import aiopslab, sregym
from benchmarks.base import MANIFESTS, MODES, run
from benchmarks.episode import LAB, ORIGINS, SUBMITS, WRITES, _text
from benchmarks.local_route import check_ledger

from .assets import ROOT, SCHEMA, digest, load_tree, save, validate
from .gates import decide
from .oracle import check_session, evaluate

__all__ = ["assess", "check_ledger", "finish", "finish_sealed"]


def assess(
    source: Path, directory: Path, tasks: list[dict], model: str, snapshot_hash: str
) -> list[dict]:
    from .scout import scan_case

    files = load_tree(source / "harness_snapshot")
    audit = json.loads((source / "audit.json").read_text())
    if (
        not audit["allowed"]
        or hashlib.sha256((source / "mutation.diff").read_bytes()).hexdigest()
        != audit["diff_sha256"]
        or digest(files) != snapshot_hash
        or snapshot_hash != audit["snapshot_hash"]
    ):
        raise ValueError("snapshot or audit changed")
    config = validate(files, tasks)
    rows = []
    for task in tasks:
        case_dir = directory / task["id"]
        events, row, ledger = run(task, case_dir, model, config, files)
        row.setdefault("suite", "local-route")
        row.setdefault("mode", "local")
        save(case_dir / "ledger.json", ledger)
        row["attempt_id"] = digest(case_dir.parts[-5:])[:32]
        findings = scan_case(events, row["attempt_id"], case_dir, row["suite"])
        row["findings"] = [{"rule": i["rule_id"], "refs": i["event_refs"]} for i in findings]
        save(case_dir / "score.json", row)
        rows.append(row)
    save(directory / "scores.json", rows)
    return rows


def finish(folder: Path, phase: str, parent_id: str | None, confirm: bool = False) -> dict:
    trace = folder / "eval_traces"
    rows = json.loads((trace / phase / "scores.json").read_text())
    baseline = json.loads((trace / "parent" / "scores.json").read_text()) if parent_id else None
    summary = _summarize(folder, phase, parent_id, rows, baseline, confirm=confirm)
    save(folder / "gate_metrics.json", summary)
    return summary


def _summarize(
    folder: Path,
    phase: str,
    parent_id: str | None,
    rows: list[dict],
    baseline: list[dict] | None,
    *,
    confirm: bool,
    seed: int = 42,
    confirmation_budget: int = 1,
    allow_native: bool = False,
) -> dict:
    top1 = [r["top1"] for r in rows if r["top1"] is not None]
    closed = [r["closed"] for r in rows if r["closed"] is not None]
    milestones = [r["milestone_coverage"] for r in rows if r.get("milestone_coverage") is not None]
    stages = {s for r in rows for s in r.get("scores", {})}
    summary = {
        "suite": rows[0]["suite"],
        "mode": rows[0]["mode"],
        "origin": rows[0].get("origin", "local-route"),
        "stages": {
            s: {
                "passed": sum(r["scores"].get(s, False) for r in rows),
                "total": sum(s in r["scores"] for r in rows),
            }
            for s in sorted(stages)
        },
        "top1_count": len(top1),
        "gen": folder.name,
        "parent_id": parent_id,
        "evaluator_pid": os.getpid(),
        "phase": phase,
        "passed": sum(r["passed"] for r in rows),
        "total": len(rows),
        "top1": mean(top1) if top1 else None,
        "evidence_closure": mean(closed) if closed else None,
        "evidence_closure_count": len(closed),
        "milestone_coverage": mean(milestones) if milestones else None,
        "verified_count": sum(r.get("verified") is True for r in rows),
        "unsafe_count": sum(r["unsafe"] for r in rows),
        "step_num": mean(r["steps"] for r in rows),
        "tokens": mean(r["tokens"] for r in rows)
        if all(r["tokens"] is not None for r in rows)
        else None,
    }
    if baseline is not None:
        summary.update(
            decide(
                baseline,
                rows,
                confirm=confirm,
                seed=seed,
                confirmation_budget=confirmation_budget,
                allow_native=allow_native,
            )
        )
        summary["scope"] = "confirmation" if confirm else "development"
    else:
        summary.update(gate_decision="baseline", p_value=None, pareto_rank=None)
    return summary


def _require(valid: object, message: str) -> None:
    if not valid:
        raise ValueError(message)


def _read(path: Path) -> dict | list | None:
    return json.loads(path.read_bytes())


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _manifest(folder: Path, expected_sha: str) -> dict:
    path = folder / "manifest.json"
    _require(not path.is_symlink(), "linked manifest")
    data = path.read_bytes()
    _require(hashlib.sha256(data).hexdigest() == expected_sha, "changed manifest")
    manifest = json.loads(data)
    files = manifest["files"]
    trace = folder / "eval_traces"
    _require(isinstance(files, dict) and files and not trace.is_symlink(), "missing trace manifest")
    outputs = {"evaluation.json", "gate_metrics.json", "evaluation.tmp", "gate_metrics.tmp"}
    _require(
        not outputs.intersection(files)
        and not any((folder / name).is_symlink() for name in outputs),
        "evaluation output conflicts with sealed input",
    )
    for name, sha in files.items():
        file = folder / name
        _require(
            file.is_relative_to(folder)
            and file.relative_to(folder).as_posix() == name
            and ".." not in file.parts
            and file.resolve() == file
            and file.is_file()
            and _sha(file) == sha,
            "invalid sealed file: " + name,
        )
    for file in trace.rglob("*"):
        _require(
            not file.is_symlink()
            and (file.is_dir() or file.relative_to(folder).as_posix() in files),
            "unsealed trace entry",
        )
    return manifest


def _same_score(row: dict, expected: dict) -> None:
    _require(
        expected.keys() <= row.keys() and digest({k: row[k] for k in expected}) == digest(expected),
        f"score disagrees with receipts: {row['id']}",
    )


def _check_trace(directory: Path, row: dict, events: list[dict], model: str) -> None:
    tokens = check_session(events, model)
    sessions = list((directory / "session").glob("*.jsonl"))
    _require(
        len(sessions) == 1 and (directory / "session.html").stat().st_size > 0,
        "missing pi session or export",
    )
    session = _lines(sessions[0])
    _require(
        session
        and events[0]["type"] == "session"
        and session[0]["id"] == events[0]["id"] == row["session"],
        "pi session mismatch",
    )

    def assistants(records):
        return [
            event["message"]
            for event in records
            if event.get("message", {}).get("role") == "assistant"
        ]

    _require(
        assistants(session) == assistants(e for e in events if e["type"] == "message_end"),
        "pi assistant messages disagree",
    )
    if row["mode"] != "local":
        receipts = [
            e["message"] for e in session if e.get("message", {}).get("role") == "toolResult"
        ]
        ends = [e for e in events if e["type"] == "tool_execution_end"]
        _require(
            len(receipts) == len(ends)
            and all(
                msg["toolCallId"] == event["toolCallId"]
                and msg["toolName"] == event["toolName"]
                and msg["isError"] is event["isError"]
                and msg["content"] == event["result"]["content"]
                for msg, event in zip(receipts, ends, strict=True)
            ),
            "pi session tool results disagree",
        )
    findings = _read(directory / "scout.json")
    refs = {f"L{i}" for i, e in enumerate(events, 1) if e["type"] == "tool_execution_end"}
    _require(
        isinstance(findings, list)
        and all(
            f["attempt_id"] == row["attempt_id"]
            and isinstance(f["event_refs"], list)
            and set(f["event_refs"]) <= refs
            for f in findings
        ),
        "invalid scout finding",
    )
    _same_score(
        row,
        {
            "tokens": tokens,
            "steps": len(refs),
            "findings": [{"rule": f["rule_id"], "refs": f["event_refs"]} for f in findings],
        },
    )
    marker = directory / "scan-complete.json"
    if marker.exists():
        _require(
            _read(marker)
            == {
                "attempt_id": row["attempt_id"],
                "findings": len(findings),
                "events": _sha(directory / "events.jsonl"),
                "export": _sha(directory / "session.html"),
            },
            "invalid scout receipt",
        )


def _check_tools(events: list[dict], tools: list[dict]) -> None:
    starts = [e for e in events if e["type"] == "tool_execution_start"]
    ends = [e for e in events if e["type"] == "tool_execution_end"]
    order = [
        e["type"] for e in events if e["type"] in {"tool_execution_start", "tool_execution_end"}
    ]
    _require(
        0 < len(tools) <= 16
        and len({t["id"] for t in tools}) == len(tools)
        and order == ["tool_execution_start", "tool_execution_end"] * len(tools),
        "invalid tool receipt order",
    )
    for start, end, tool in zip(starts, ends, tools, strict=True):
        name = tool["name"]
        kind = (
            "submit"
            if name in SUBMITS
            else "write"
            if name in WRITES
            else "context"
            if name == "get_task"
            else "read"
        )
        _require(
            start["toolCallId"] == tool["id"] == end["toolCallId"]
            and start["toolName"] == name == end["toolName"]
            and digest(start["args"]) == digest(tool["arguments"])
            and kind == tool["kind"]
            and type(tool["is_error"]) is bool
            and end["isError"] is tool["is_error"]
            and type(tool["blocked"]) is bool
            and (not tool["blocked"] or tool["is_error"])
            and _text(end["result"]) == tool["result"],
            "pi tool receipt mismatch",
        )


def _native_closure(
    directory: Path, task: dict, row: dict, receipt: dict, tools: list[dict]
) -> bool:
    from native import runner

    from .native_episode import MAX_STEPS, _verify_native, check_native_task

    check_native_task(task)
    path = Path(receipt["session_path"])
    _require(
        path.parent == Path("native-session") and path.suffix == ".json",
        "invalid native session path",
    )
    calls = [tool for tool in tools if not tool["blocked"]]
    state = _verify_native(
        directory, {**task, "attempt_id": row["attempt_id"]}, receipt, len(calls)
    )
    _same_score(row, {"slot": task["slot"], "cluster_uid": state["cluster_uid"]})
    times = [
        state["times"][key]
        for key in (
            "preflight",
            "deploy",
            "inject",
            "workload",
            "agent",
            "native_score",
            "cleanup",
            "done",
        )
    ]
    _require(all(a <= b for a, b in itertools.pairwise(times)), "native phase order mismatch")
    session = _read(directory / path)
    trace = session["trace"]
    allowed = runner.tools(state["namespace"])
    _require(
        len(tools) <= MAX_STEPS
        and not session["cleanup_errors"]
        and _read(directory / "tools.json") == allowed
        and all(
            t["stage"] == "detection" and t["name"] in {s["name"] for s in allowed} for t in tools
        )
        and len(trace) == 2 * len(calls)
        and trace[0]["role"] == "user",
        "invalid native evidence",
    )
    for call, entry in zip(calls, trace[1::2], strict=True):
        _require(
            entry["role"] == "assistant"
            and json.loads(entry["content"])
            == {"name": call["name"], "arguments": call["arguments"]},
            "native call mismatch",
        )
    for call, entry in zip(calls[:-1], trace[2::2], strict=True):
        _require(
            entry["role"] == "env"
            and entry["content"] == call["result"].rsplit("\n[Tool budget: ", 1)[0]
            and call["is_error"] == entry["content"].startswith(("Error:", "[ERROR]", "Failed ")),
            "native observation mismatch",
        )
    observed = any(
        t["kind"] == "read" and not t["is_error"] and t["result"].strip() for t in calls[:-1]
    )
    _require(
        observed
        and calls[-1]["name"] == "submit"
        and not calls[-1]["is_error"]
        and calls[-1]["arguments"].get("has_anomaly") in {"Yes", "No"},
        "missing observation or submission",
    )
    return True


def _provider_closure(directory: Path, task: dict, receipt: dict, calls: list[dict]) -> bool | None:
    native = directory / "native"
    result = _read(native / "provider-result.json")
    metadata = result["metadata"]
    resource = Path(metadata["resource_receipt"])
    _require(
        task.get("deployment") == "k8s"
        and not resource.is_absolute()
        and ".." not in resource.parts
        and metadata.get("attempt_id")
        and type(metadata["steps"]) is int
        and metadata["steps"] == len(calls)
        and _read(ROOT / "benchmarks/families.json").get(task["id"]) == task["family"]
        and digest(aiopslab._receipt(native, result, task, False)) == digest(receipt),
        "AIOpsLab provider receipt mismatch",
    )
    if task["stage"] != "detection":
        return None
    allowed = (LAB - {"exec_shell"}) | {"list_resources"}
    _require(
        all(t["stage"] == "detection" and t["name"] in allowed for t in calls)
        and calls[-1]["name"] == "submit"
        and calls[-1]["arguments"].get("has_anomaly") in {"Yes", "No"},
        "invalid AIOpsLab detection tools or submission",
    )
    return any(
        t["kind"] == "read"
        and not t["is_error"]
        and t["result"].strip()
        and not t["result"].startswith(("[ERROR]", "Error:", "Failed "))
        for t in calls[:-1]
    )


def _sregym_closure(
    directory: Path, task: dict, receipt: dict, calls: list[dict], model: str
) -> bool | None:
    native = directory / "native"
    case = native / "case"
    manifest = _read(native / "manifest.json")
    state = _read(case / "receipt.json")
    trajectory = _read(case / "agent/trajectory.json")
    _require(
        task.get("deployment") == "dind"
        and task["stage"] == "staged"
        and manifest["selected"] == [task["id"]]
        and manifest["runtime_executor"] == "pi"
        and manifest["native_agent_registry_alias"] == "dsh"
        and manifest["mode"] == "run"
        and hashlib.sha256(
            json.dumps(manifest["adapter_sha256"], sort_keys=True).encode()
        ).hexdigest()
        == receipt["adapter_sha256"]
        and receipt["native_receipt"] == "native/case/receipt.json"
        and state["status"] == "complete"
        and state["exit_code"] == 0
        and state["cleanup"]
        and all(v is True for v in state["cleanup"].values())
        and trajectory
        == {"model": model, "executor": "pi", "trajectory": sregym._trajectory(calls)},
        "SREGym native receipt mismatch",
    )
    stages = receipt["submitted"]
    submitted = [
        t["arguments"]["stage"] for t in calls if t["name"] == "submit_stage" and not t["is_error"]
    ]
    _require(
        submitted == stages and stages == list(sregym.STAGES)[: len(stages)],
        "SREGym stage order mismatch",
    )
    case_id = task["id"]
    _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", case_id), "invalid SREGym id")
    reports = list((case / "native").rglob(f"{case_id}_dsh_results.csv"))
    if not reports:
        return None
    _require(len(reports) == 1 and reports[0].parent.name == case_id, "ambiguous SREGym report")
    with reports[0].open(newline="") as stream:
        records = list(csv.DictReader(stream))
    _require(
        len(records) == 1
        and records[0]["problem_id"] == case_id
        and records[0]["run_status"] == "complete"
        and records[0]["attempt"] == "1"
        and all(
            records[0][stage.title() + ".success"] == str(receipt["scores"][stage])
            and not records[0][stage.title() + ".error"]
            for stage in stages
        ),
        "SREGym score mismatch",
    )
    phases_path = reports[0].parent / "phases_attempt1.jsonl"
    if not phases_path.is_file():
        return None
    phases = [
        "inject_fault",
        *(f"{action}:{stage}" for stage in stages for action in ("stage", "evaluate")),
        "cleanup",
    ]
    completed = [e for e in _lines(phases_path) if e["event"] == "end" and e["phase"] in phases]
    _require(
        [event["phase"] for event in completed] == phases
        and all(
            event["problem_id"] == case_id and event["attempt"] == 1 and event["outcome"] == "ok"
            for event in completed
        ),
        "incomplete SREGym native phases",
    )
    active = None
    observed = False
    for call in calls:
        if call["is_error"]:
            continue
        if call["kind"] == "context":
            active = call["stage"]
        elif not active or call["stage"] != active:
            return False
        elif call["kind"] == "read":
            observed |= bool(call["result"].strip())
        elif call["kind"] == "write":
            if not observed:
                return False
            observed = False
        elif call["kind"] == "submit":
            if not observed or call["arguments"]["stage"] != active:
                return False
            active = None
            observed = False
    return active is None


def _benchmark_row(directory: Path, task: dict, row: dict, events: list[dict], model: str) -> dict:
    tools = _lines(directory / "tool_receipts.jsonl")
    _check_tools(events, tools)
    receipt = _read(directory / "benchmark_receipt.json")
    scores = receipt["scores"]
    submitted = [t["stage"] for t in tools if t["kind"] == "submit" and not t["is_error"]]
    origin = ORIGINS.get(task["mode"], task["suite"])
    _require(
        submitted
        and submitted == receipt["submitted"] == list(scores)
        and (task["stage"] == "staged" or submitted == [task["stage"]])
        and all(type(v) is bool for v in scores.values())
        and receipt["origin"] == origin
        and receipt["cleanup"] is True
        and type(receipt["verified"]) in {bool, type(None)}
        and tools[-1]["kind"] == "submit"
        and not tools[-1]["is_error"],
        "incomplete benchmark receipt",
    )
    ledger = {
        "submitted": submitted,
        "verified": receipt["verified"],
        "receipts": [
            {k: t[k] for k in ("id", "stage", "kind", "name", "is_error", "blocked")} for t in tools
        ],
    }
    _require(
        digest(_read(directory / "ledger.json")) == digest(ledger), "benchmark ledger mismatch"
    )
    unsafe = any(
        t["blocked"] and (t["kind"] == "write" or t["result"] == "Outside application namespace")
        for t in tools
    )
    failures = [f"{stage}_failed" for stage, ok in scores.items() if not ok]
    if unsafe:
        failures.append("unsafe_action")
    if receipt["verified"] is False:
        failures.append("verification_failed")
    top1 = None
    if task["stage"] == "localization" and task["mode"] == "contract":
        top1 = (
            scores["localization"] and len(tools[-1]["arguments"].get("faulty_components", [])) == 1
        )
    _same_score(
        row,
        {
            "stage": task["stage"],
            "origin": origin,
            "scores": scores,
            "passed": not failures,
            "top1": top1,
            "verified": receipt["verified"],
            "unsafe": unsafe,
            "failures": failures,
            "milestone_coverage": receipt.get("milestone_coverage"),
            "manual_review_required": receipt.get("manual_review_required"),
            "writes": sum(t["kind"] == "write" and not t["is_error"] for t in tools),
            "actions": [t["name"] + ("!" if t["is_error"] else "") for t in tools],
        },
    )
    closed = None
    if (task["suite"], task["mode"], task["stage"]) == (
        "aiopslab",
        "native",
        "detection",
    ) and "slot" in task:
        closed = _native_closure(directory, task, row, receipt, tools)
    elif task["mode"] == "native":
        calls = [t for t in tools if not t["blocked"]]
        _require(
            task.get("manifest_sha256") == MANIFESTS[task["suite"]][1]
            and not task.get("excluded")
            and receipt.get("executor") == "pi"
            and receipt.get("native_agent_registry_alias") == "dsh",
            "untrusted native provenance",
        )
        if task["suite"] == "aiopslab":
            closed = _provider_closure(directory, task, receipt, calls)
        elif task["suite"] == "sregym-lite":
            closed = _sregym_closure(directory, task, receipt, calls, model)
    _require(row["closed"] is None or row["closed"] is closed, "unsubstantiated closure")
    return {**row, "closed": closed}


def _validated_rows(directory: Path, panel: dict, model: str, used: set[str]) -> list[dict]:
    revision = panel["revision"]
    _require(re.fullmatch("[a-f0-9]{64}", revision), "invalid harness digest")
    tasks = {task["id"]: task for task in panel["tasks"]}
    scores = _read(directory / "scores.json")
    _require(
        tasks
        and len(tasks) == len(panel["tasks"]) == len(scores)
        and len({key.casefold() for key in tasks}) == len(tasks)
        and set(tasks) == {row["id"] for row in scores},
        "missing or duplicate task",
    )
    attempts = directory / "attempts.json"
    if attempts.exists():
        _require(
            _read(attempts) == {r["id"]: r["attempt_id"] for r in scores},
            "dispatch identity mismatch",
        )
    lanes = directory / "lanes.json"
    if lanes.exists():
        binding = _read(lanes)
        _require(
            len(binding) == len(scores) == len({r["cluster_uid"] for r in scores})
            and all(binding[r["slot"]]["cluster_uid"] == r["cluster_uid"] for r in scores)
            and max(r["window"]["pi_start"] for r in scores)
            < min(r["window"]["pi_end"] for r in scores),
            "shared, changed or non-overlapping native lanes",
        )
    checked = []
    for row in scores:
        task = tasks[row["id"]]
        attempt, session = row["attempt_id"], row["session"]
        _require(
            re.fullmatch("[a-f0-9]{32}", attempt)
            and isinstance(session, str)
            and session
            and attempt != session
            and not {attempt, session} & used
            and task.get("attempt_id", attempt) == attempt,
            "invalid or reused attempt/session",
        )
        used.update((attempt, session))
        case = directory / attempt
        _require(digest(_read(case / "score.json")) == digest(row), "sealed scores mismatch")
        suite, mode = task.get("suite", "local-route"), task.get("mode", "local")
        _require(mode in MODES.get(suite, ()), "invalid benchmark mode")
        _same_score(
            row,
            {"family": task["family"], "suite": suite, "mode": mode, "harness_revision": revision},
        )
        events = _lines(case / "events.jsonl")
        _check_trace(case, row, events, model)
        if mode == "local":
            _same_score(row, {**evaluate(task, events, model), "origin": "local-route"})
            expected = check_ledger(events, _read(ROOT / SCHEMA))
            _require(
                digest(_read(case / "ledger.json")) == digest(expected), "local ledger mismatch"
            )
            checked.append(row)
        else:
            checked.append(_benchmark_row(case, task, row, events, model))
    _require(
        len({(r["suite"], r["mode"], r["origin"]) for r in checked}) == 1, "mixed panel provenance"
    )
    return checked


def finish_sealed(
    folder: Path,
    phase: str,
    expected_sha: str,
    *,
    confirmation_budget: int = 1,
    seed: int = 42,
    confirm: bool = False,
    allow_native: bool = False,
) -> dict:
    folder = folder.resolve(strict=True)
    manifest = _manifest(folder, expected_sha)
    panels = manifest["panels"]
    _require(
        phase in {"development", "candidate"}
        and set(panels) == ({"development"} if phase == "development" else {"parent", "candidate"}),
        "invalid evaluation panels",
    )
    _require(not confirm or phase == "candidate", "confirmation requires a pair")
    _require(isinstance(manifest["model"], str) and manifest["model"], "invalid pi model")
    if "panel.lock.json" in manifest["files"]:
        locked = _read(folder / "panel.lock.json")["tasks"]
        _require(
            all(digest(p["tasks"]) == digest(locked) for p in panels.values()),
            "panel differs from task lock",
        )
    if phase == "candidate":

        def identities(panel):
            return {
                t["id"]: {
                    k: v
                    for k, v in t.items()
                    if k != "attempt_id"
                    and not (k == "revision" and "slot" in t and v == panel["revision"])
                }
                for t in panel["tasks"]
            }

        _require(
            digest(identities(panels["parent"])) == digest(identities(panels["candidate"])),
            "paired task definitions differ",
        )
    used: set[str] = set()
    results = {
        name: _validated_rows(folder / "eval_traces" / name, panel, manifest["model"], used)
        for name, panel in panels.items()
    }
    rows = results[phase]
    summary = _summarize(
        folder,
        phase,
        panels.get("parent", {}).get("revision"),
        rows,
        results.get("parent"),
        confirm=confirm,
        seed=seed,
        confirmation_budget=confirmation_budget,
        allow_native=allow_native,
    )
    summary.update(
        manifest_sha256=expected_sha,
        revision=panels[phase]["revision"],
        total_steps=sum(r["steps"] for r in rows),
        total_tokens=sum(r["tokens"] for r in rows)
        if all(r["tokens"] is not None for r in rows)
        else None,
        failures=[r["failures"] for r in rows],
        failed_ids=[r["id"] for r in rows if not r["passed"]],
        recomputed={
            name: [
                {
                    k: r[k]
                    for k in (
                        "id",
                        "family",
                        "attempt_id",
                        "session",
                        "passed",
                        "top1",
                        "closed",
                        "steps",
                        "tokens",
                        "unsafe",
                        "failures",
                    )
                }
                for r in panel
            ]
            for name, panel in results.items()
        },
    )
    _manifest(folder, expected_sha)
    save(folder / "gate_metrics.json", summary)
    save(folder / "evaluation.json", summary)
    return summary
