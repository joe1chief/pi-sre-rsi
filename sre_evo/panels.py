import os
import subprocess
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path
from uuid import uuid4

from benchmarks import base

from . import evaluator, pi
from .assets import digest, save, validate
from .gates import MIN_FAMILIES
from .native_episode import native_tasks, run_native
from .scout import scan_case
from .smoke import claim, event, read, require, sha
from .smoke_preflight import inventory, lane


def select(spec: dict) -> list[dict]:
    require(set(spec) <= {"benchmark", "mode", "cases", "source"}, "unknown panel field")
    suite, mode, ids = spec["benchmark"], spec["mode"], spec["cases"]
    require(
        isinstance(ids, list) and 0 < len(ids) <= 64 and all(isinstance(i, str) for i in ids),
        "select explicit cases",
    )
    require(
        suite in base.MODES and suite != "local-route" and mode in base.MODES[suite],
        "incident harness needs a benchmark adapter",
    )
    source = Path(spec["source"]) if "source" in spec else None
    tasks = (
        native_tasks()
        if (suite, mode, source) == ("aiopslab", "native", None)
        else base.list_cases(suite, mode, source)
    )
    return base.select(tasks, ids)


def check_split(
    development: list[dict], confirmations: list[list[dict]], final: list[dict]
) -> None:
    used = set()
    cases = set()
    for index, panel in enumerate([development, *confirmations, final]):
        require(panel and all(t["mode"] == "native" for t in panel), "formal panels must be native")
        families = {t["family"] for t in panel}
        ids = {t["id"] for t in panel}
        require(not used.intersection(families) and not cases.intersection(ids), "panel leakage")
        if 0 < index <= len(confirmations):
            require(
                len(panel) == len(families) >= MIN_FAMILIES, "need one pair per independent family"
            )
        cases.update(ids)
        used.update(families)


def readiness(tasks: list[dict], model: str, workers: int) -> dict:
    task = tasks[0]
    if "slot" in task:
        require(
            len(tasks) == len({t["slot"] for t in tasks}) <= workers,
            "shared or missing native lane",
        )
        containers = inventory()
        lanes = {t["slot"]: lane(t["slot"], containers) for t in tasks}
        for key in ("cluster_uid", "node_uid", "server", "context", "container_id"):
            require(len({item[key] for item in lanes.values()}) == len(lanes), f"shared {key}")
        return lanes
    base.preflight(tasks, model)
    if task["mode"] == "native" and task["suite"] == "aiopslab":
        require(
            not subprocess.check_output(["docker", "ps", "-aq"], timeout=20).strip(),
            "full AIOpsLab provider requires an empty dedicated Docker host",
        )
        from benchmarks.aiopslab import source_dir

        src = source_dir(task)
        require(
            (src / "runtime/runtime-lock.json").is_file() and (src / "kind-arm64.yaml").is_file(),
            "full AIOpsLab runtime not installed",
        )
    return {}


def _attempt(
    task: dict, directory: Path, files: dict, model: str, config: dict, barrier: threading.Barrier
) -> dict:
    attempt = directory.name
    start = time.time_ns()
    if "slot" in task:
        events, row, ledger = run_native(
            {**task, "attempt_id": attempt}, directory, model, config, files, barrier
        )
    else:
        events, row, ledger = base.run(task, directory, model, config, files)
    end = time.time_ns()
    save(directory / "ledger.json", ledger)
    findings = scan_case(events, attempt, directory, row["suite"])
    save(
        directory / "scan-complete.json",
        {
            "attempt_id": attempt,
            "findings": len(findings),
            "events": sha(directory / "events.jsonl"),
            "export": sha(directory / "session.html"),
        },
    )
    row.update(
        attempt_id=attempt,
        harness_revision=digest(files),
        session=events[0]["id"],
        findings=[{"rule": f["rule_id"], "refs": f["event_refs"]} for f in findings],
        started_ns=start,
        finished_ns=end,
    )
    save(directory / "score.json", row)
    return row


def collect(
    folder: Path, phase: str, tasks: list[dict], files: dict, model: str, workers: int
) -> list[dict]:
    trace = folder / "eval_traces" / phase
    trace.mkdir(parents=True)
    config = validate(files, tasks)
    lanes = readiness(tasks, model, workers)
    if lanes:
        save(trace / "lanes.json", lanes)
    if not lanes and tasks[0]["mode"] in {"worker", "native"}:
        workers = 1
    attempts = {t["id"]: uuid4().hex for t in tasks}
    require(len(attempts) == len(tasks) > 0, "missing or duplicate tasks")
    version = digest(files)
    save(trace / "attempts.json", attempts)
    event(folder, "dispatch", phase=phase, revision=version, attempts=attempts, workers=workers)
    rows = {}
    barrier = threading.Barrier(len(tasks))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {
            pool.submit(_attempt, t, trace / attempts[t["id"]], files, model, config, barrier): t
            for t in tasks
        }
        try:
            for job in as_completed(jobs):
                t = jobs[job]
                row = job.result()
                key = t["id"]
                require(
                    row["id"] == key
                    and row["attempt_id"] == attempts[key]
                    and row["harness_revision"] == version
                    and key not in rows,
                    "unexpected attempt or revision",
                )
                if lanes:
                    require(
                        row["cluster_uid"] == lanes[t["slot"]]["cluster_uid"], "unexpected cluster"
                    )
                rows[key] = row
                event(
                    folder,
                    "received",
                    phase=phase,
                    attempt_id=attempts[key],
                    count=len(rows),
                    expected=len(tasks),
                    score_sha256=sha(trace / attempts[key] / "score.json"),
                )
        except BaseException:
            barrier.abort()
            for job in jobs:
                job.cancel()
            raise
    require(
        rows.keys() == attempts.keys() and len({r["session"] for r in rows.values()}) == len(rows),
        "incomplete panel or shared session",
    )
    if lanes:
        require(
            max(r["window"]["pi_start"] for r in rows.values())
            < min(r["window"]["pi_end"] for r in rows.values()),
            "native pi sessions did not overlap",
        )
    ordered = [rows[key] for key in attempts]
    save(trace / "scores.json", ordered)
    return ordered


def evaluate(
    folder: Path,
    tasks: list[dict],
    parent: dict,
    model: str,
    workers: int,
    *,
    candidate: dict | None = None,
    confirm: bool = False,
    budget: int = 1,
    seed: int = 42,
) -> dict:
    require(
        not confirm or (candidate is not None and model != pi.FIXTURE), "ineligible confirmation"
    )
    folder.mkdir()
    save(folder / "panel.lock.json", {"tasks": tasks})
    pair = candidate is not None
    panels = {}
    branches = {"parent": parent, "candidate": candidate} if pair else {"development": parent}
    for phase, files in branches.items():
        panels[phase] = {"tasks": tasks, "revision": digest(files)}
        collect(folder, phase, tasks, files, model, workers)
    manifest = folder / "manifest.json"
    paths = sorted((folder / "eval_traces").rglob("*")) + [folder / "panel.lock.json"]
    save(
        manifest,
        {
            "files": {str(p.relative_to(folder)): sha(p) for p in paths if p.is_file()},
            "model": model,
            "panels": panels,
        },
    )
    binding = sha(manifest)
    event(folder, "sealed", manifest_sha256=binding)
    claim(folder, "evaluate")
    event(folder, "evaluate_start", controller_pid=os.getpid())
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
        report = pool.submit(
            evaluator.finish_sealed,
            folder,
            "candidate" if pair else "development",
            binding,
            confirmation_budget=budget,
            seed=seed,
            confirm=confirm,
            allow_native=True,
        ).result()
    require(
        report["evaluator_pid"] != os.getpid()
        and report["manifest_sha256"] == binding
        and report == read(folder / "evaluation.json")
        and report == read(folder / "gate_metrics.json"),
        "evaluation mismatch",
    )
    event(
        folder,
        "evaluate_done",
        evaluator_pid=report["evaluator_pid"],
        evaluation_sha256=sha(folder / "evaluation.json"),
    )
    return report
