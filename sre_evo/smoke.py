import hashlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path
from uuid import uuid4

from .assets import ROOT, append, save, validate
from .oracle import check_session

MODEL = "yicloud/DeepSeek-V4.1-Flash"
VM = ROOT
PLAN = "e425e173de552655334285df640b8086bdacd5eeb233a590d4e363daa848d037"
CASES = {
    "a": ("noop_detection_hotel_reservation-1", "noop"),
    "b": ("k8s_target_port-misconfig-detection-1", "target_port"),
}
TOOLS = ["list_resources", "get_logs", "submit"]
TRACE = Path("eval_traces/development")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_text())


def check_site() -> None:
    import socket

    site = read(ROOT / ".offline/site.json")
    require(
        site == {"hostname": socket.gethostname(), "root": str(ROOT)},
        "unexpected VM or project path",
    )


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def event(root, name, **fields):
    append(root / "lineage.jsonl", dict(event=name, ns=time.time_ns(), **fields))


def claim(root, action):
    with (root / (action + ".started")).open("x") as fp:
        fp.write(str(time.time_ns()) + "\n")
        fp.flush()
        os.fsync(fp.fileno())


def source_hashes(root: Path = ROOT) -> dict[str, str]:
    globs = [
        "sre_evo/*.py",
        "benchmarks/*.py",
        "benchmarks/*.cjs",
        "runtime/*.mjs",
        "tests/*.py",
        "native/*.py",
        "launch/*.py",
        "launch/run.sh",
        ".hmz/flows/sre_evolve/*.*",
        "uv.lock",
        "pyproject.toml",
    ]
    return {
        str(f.relative_to(root)): sha(f) for g in globs for f in sorted(root.glob(g)) if f.is_file()
    }


def panel(version):
    return [
        {
            "id": case,
            "family": family,
            "slot": slot,
            "attempt_id": uuid4().hex,
            "suite": "aiopslab",
            "mode": "native",
            "stage": "detection",
            "revision": version,
            "seed": None,
        }
        for slot, (case, family) in CASES.items()
    ]


def ordered(tasks, rows):
    keys = {t["id"]: t for t in tasks}
    require(len(keys) == len(tasks) == 2, "two unique tasks required")
    valid = {}
    for row in rows:
        key = row["id"]
        require(
            key in keys and all(row[x] == keys[key][x] for x in ("attempt_id", "slot", "revision")),
            "wrong or late receipt",
        )
        require(key not in valid or valid[key] == row, "conflicting receipt")
        valid[key] = row
    require(valid.keys() == keys.keys(), "incomplete panel")
    return [valid[k] for k in keys]


def run_native(root: Path, task: dict, files: dict, barrier: threading.Barrier) -> dict:
    from .native_episode import run_native as run_direct
    from .scout import scan_case

    attempt = task["attempt_id"]
    directory = root / TRACE / attempt
    events, row, ledger = run_direct(
        task, directory, MODEL, validate(files, [task]), files, barrier
    )
    save(directory / "ledger.json", ledger)
    findings = scan_case(events, attempt, directory, "aiopslab")
    save(
        directory / "scan-complete.json",
        {
            "attempt_id": attempt,
            "findings": len(findings),
            "events": sha(directory / "events.jsonl"),
            "export": sha(directory / "session.html"),
        },
    )
    row["findings"] = [{"rule": i["rule_id"], "refs": i["event_refs"]} for i in findings]
    save(directory / "score.json", row)
    return row


def checked_row(root, task):
    d = root / TRACE / task["attempt_id"]
    row = read(d / "score.json")
    rec = read(d / "native-receipt.json")
    require(
        rec == read(d / "benchmark_receipt.json")
        and rec["cleanup"] is True
        and rec["origin"] == "aiopslab"
        and rec["executor"] == "pi"
        and rec["case_id"] == task["id"]
        and rec["attempt_id"] == task["attempt_id"],
        "invalid native receipt",
    )
    native = read(d / "resource.json")
    require(
        native["cluster_uid"] == row["cluster_uid"]
        and native["phase"] == "done"
        and native["workload"]["requests"] > 0
        and (d / rec["session_path"]).is_file(),
        "native evidence mismatch",
    )
    events = [json.loads(line) for line in (d / "events.jsonl").read_text().splitlines()]
    tools = [json.loads(line) for line in (d / "tool_receipts.jsonl").read_text().splitlines()]
    ends = [e for e in events if e["type"] == "tool_execution_end"]
    require(
        [r["id"] for r in tools] == [e["toolCallId"] for e in ends]
        and len(tools) == row["steps"] <= 12
        and tools[-1]["name"] == "submit"
        and not tools[-1]["is_error"]
        and any(t["kind"] == "read" and not t["is_error"] for t in tools),
        "tool mismatch",
    )
    require(
        row["tokens"] == check_session(events, MODEL) and row["session"] == events[0]["id"],
        "trace mismatch",
    )
    require(
        rec["native_score"]["Detection Accuracy"] in ("Correct", "Incorrect")
        and row["scores"]["detection"] == (rec["native_score"]["Detection Accuracy"] == "Correct")
        and row["passed"] == (row["scores"]["detection"] and not row["unsafe"]),
        "score mismatch",
    )
    findings = read(d / "scout.json")
    require(
        len(findings) == read(d / "scan-complete.json")["findings"]
        and all(
            f["attempt_id"] == row["attempt_id"]
            and all(
                ref.startswith("L")
                and 1 <= int(ref[1:]) <= len(events)
                and events[int(ref[1:]) - 1]["type"] == "tool_execution_end"
                for ref in f["event_refs"]
            )
            for f in findings
        ),
        "scan mismatch",
    )
    return row


def evaluate(root, seal):
    from .evaluator import finish

    require(sha(root / "manifest.json") == seal, "changed manifest")
    files = read(root / "manifest.json")["files"]
    require(
        all(sha(root / path) == expected for path, expected in files.items()), "changed evidence"
    )
    tasks = read(root / "panel.lock.json")["tasks"]
    rows = ordered(tasks, [checked_row(root, t) for t in tasks])
    require(rows == read(root / TRACE / "scores.json"), "sealed scores mismatch")
    report = finish(root, "development", None)
    report.update(
        scope="smoke",
        manifest_sha256=seal,
        failures=[r["failures"] for r in rows],
        total_tokens=sum(r["tokens"] for r in rows) if all(r["tokens"] for r in rows) else None,
        total_steps=sum(r["steps"] for r in rows),
        promotion="inconclusive",
        paired_bootstrap="not_applicable",
        pareto="not_applicable",
        reason="detection only, no paired confirmation cohort",
    )
    save(root / "evaluation.json", report)
    return report


def trial(root, tasks, files, run=run_native):
    rows = []
    barrier = threading.Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, root, task, files, barrier) for task in tasks]
        try:
            for job in as_completed(jobs):
                row = job.result()
                rows.append(row)
                event(
                    root,
                    "received",
                    attempt_id=row["attempt_id"],
                    count=len(rows),
                    evaluate=0,
                    evolve=0,
                )
        finally:
            barrier.abort()
    rows = ordered(tasks, rows)
    require(
        all(len({r[k] for r in rows}) == 2 for k in ("cluster_uid", "session", "attempt_id")),
        "shared identity",
    )
    diff = {
        k: min(r["window"][end] for r in rows) - max(r["window"][start] for r in rows)
        for k, start, end in (("attempt", "started", "ended"), ("pi", "pi_start", "pi_end"))
    }
    require(min(diff.values()) > 0, "missing overlap")
    require(rows == [checked_row(root, t) for t in tasks], "receipt readback mismatch")
    save(root / TRACE / "scores.json", rows)
    bound = [
        root / name
        for name in (
            "panel.lock.json",
            "round.json",
            "campaign.json",
            "approval.json",
            "preflight.json",
            "tests.json",
        )
    ]
    bound.extend(p for p in (root / TRACE).rglob("*") if p.is_file())
    claim(root, "seal")
    save(
        root / "manifest.json",
        {"overlap_ns": diff, "files": {str(p.relative_to(root)): sha(p) for p in sorted(bound)}},
    )
    seal = sha(root / "manifest.json")
    event(root, "sealed", manifest=seal, overlap_ns=diff)
    claim(root, "evaluate")
    event(root, "evaluate_start")
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        report = pool.submit(evaluate, root, seal).result()
    require(report["evaluator_pid"] != os.getpid() and report["total"] == 2, "wrong evaluator")
    event(root, "evaluate_done", report=sha(root / "evaluation.json"))
    return rows, report


def main(campaign: str) -> None:
    from .campaign import run

    run(campaign)


if __name__ == "__main__":
    main(sys.argv[1])
