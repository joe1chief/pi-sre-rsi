import json
import sys
from datetime import datetime
from pathlib import Path

from sre_evo.assets import NAME, ROOT, digest, load_tree
from sre_evo.smoke import (
    MODEL,
    TRACE,
    checked_row,
    ordered,
    read,
    require,
    sha,
    source_hashes,
)
from sre_evo.smoke_evolve import restore

ARCHIVE = ROOT.parent / "rsi-archive/pre-vm/outputs/pi-sre-evo"
ORIGINAL_PLAN = ROOT.parent / "rsi-archive/original-plan"
PLAN = "f7560e0ffed2e0b1a6b2141f0beb7660227826e5a906fdc893ceed00a1fb055b"


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def verify(root: Path):
    template = read(ORIGINAL_PLAN / "pi-sre-execution-record.json")
    campaign = read(root / "campaign.json")
    template["supersedes"] = read(root / "approval.json").get("supersedes")
    current = read(root / "round.json")
    tasks = read(root / "panel.lock.json")["tasks"]
    pre = read(root / "preflight.json")
    checks = {c["id"]: c for c in template["checks"]}
    raw = lines(root / "lineage.jsonl")
    timeline = [r["event"] for r in raw]
    manifest = read(root / "manifest.json")

    def mark(code, ok, observed, files):
        evidence = []
        for f in files:
            path = root / f
            if not path.is_file():
                ok = False
                continue
            evidence.append(
                {
                    "path_or_event": str(f),
                    "sha256": sha(path),
                    "lines": f"1-{len(path.read_bytes().splitlines())}",
                    "source_kind": "offline tests" if f == "tests.json" else "VM native smoke",
                }
            )
        checks[code].update(
            status="通过" if ok else "失败",
            observed=observed,
            evidence=evidence,
            reason=None if ok else "核对条件未满足，见观测值与原始文件",
        )

    mark(
        "S01",
        campaign["manifest_sha256"] == PLAN
        and campaign["approval_sha256"] == sha(root / "approval.json")
        and all(sha(ORIGINAL_PLAN / f) == v["sha256"] for f, v in campaign["files"].items())
        and read(root / "approval.json")["approved"] is True
        and campaign["campaign_id"] == root.name,
        campaign["plan_version"],
        ["campaign.json", "approval.json"],
    )
    lanes = pre["lanes"]
    mark(
        "S02",
        all(x["ready"] for x in lanes.values())
        and len({l["cluster_uid"] for l in lanes.values()}) == 2,
        [l["context"] for l in lanes.values()],
        ["preflight.json"],
    )
    files = load_tree(ARCHIVE)
    mark(
        "S03",
        source_hashes(ARCHIVE) == current["source"]
        and current["source_sha256"] == digest(current["source"])
        and current["asset_sha256"] == digest(files)
        and current["model"] == MODEL
        and current["max_steps_per_task"] == 12
        and current["max_proposals"] == 1
        and len(tasks) == 2
        and len({t["id"] for t in tasks}) == 2
        and {t["revision"] for t in tasks} == {digest(files)}
        and current["panel_sha256"] == sha(root / "panel.lock.json"),
        {"revision": digest(files), "cases": [t["id"] for t in tasks]},
        ["round.json", "panel.lock.json"],
    )
    tests = read(root / "tests.json")
    mark(
        "S04",
        tests["passed"] and tests["exit"] == 0 and tests["source"] == current["source"],
        tests["pytest"][-1],
        ["tests.json"],
    )
    rows = ordered(tasks, [checked_row(root, t) for t in tasks])

    def per(*paths):
        return [str(TRACE / r["attempt_id"] / p) for r in rows for p in paths]

    hmz = read(root / "humanize.json")
    ids = [lines(root / TRACE / r["attempt_id"] / "session/pi.jsonl")[0]["id"] for r in rows]
    mark(
        "S05",
        hmz["starts"] == 1
        and hmz["state"] == "done"
        and hmz["worker_rc"] == hmz["exit_code"] == 0
        and hmz["away"]
        and len(set(ids)) == 2
        and ids == [r["session"] for r in rows]
        and all(r["writes"] == 0 for r in rows),
        {"state": hmz["state"], "starts": hmz["starts"], "sessions": len(set(ids))},
        ["humanize.json", *per("session/pi.jsonl", "tools.json")],
    )
    overlap = {k: round(v / 1e6, 3) for k, v in manifest["overlap_ns"].items()}
    sessions = [
        [
            datetime.fromisoformat(line["timestamp"])
            for line in lines(root / TRACE / r["attempt_id"] / "session/pi.jsonl")
            if line.get("timestamp")
        ]
        for r in rows
    ]
    overlap["pi_session"] = round(
        (min(map(max, sessions)) - max(map(min, sessions))).total_seconds() * 1000, 3
    )
    windows = [read(root / TRACE / r["attempt_id"] / "resource.json")["times"] for r in rows]
    native_overlap = round(
        1000 * (min(w["native_score"] for w in windows) - max(w["agent"] for w in windows)), 3
    )
    mark(
        "S06",
        min(overlap.values()) > 0
        and native_overlap > 0
        and all(r["cluster_uid"] == lanes[r["slot"]]["cluster_uid"] for r in rows),
        {"overlap_ms": overlap, "native_agent_overlap_ms": native_overlap},
        ["manifest.json", "lineage.jsonl", *per("resource.json", "session/pi.jsonl")],
    )
    mark(
        "S07",
        all(read(root / TRACE / r["attempt_id"] / "resource.json")["cleanup"] for r in rows),
        [{k: r[k] for k in ("id", "passed", "steps", "tokens", "failures")} for r in rows],
        per("benchmark_receipt.json", "score.json", "resource.json"),
    )
    good = True
    for r in rows:
        d = root / TRACE / r["attempt_id"]
        events = lines(d / "events.jsonl")
        calls = lines(d / "tool_receipts.jsonl")
        for phase in ("start", "end"):
            good &= [
                ev["toolCallId"] for ev in events if ev["type"] == "tool_execution_" + phase
            ] == [c["id"] for c in calls]
        good &= sha(d / "session.html") == read(d / "scan-complete.json")["export"] and any(
            (d / "scout_db").rglob("*.parquet")
        )
    mark(
        "S08",
        good,
        {"tools": [r["steps"] for r in rows], "findings": [r["findings"] for r in rows]},
        per(
            "ledger.json",
            "session/pi.jsonl",
            "events.jsonl",
            "tool_receipts.jsonl",
            "scout.json",
            "scan-complete.json",
            "session.html",
        ),
    )
    events = [
        "prepared",
        "dispatch",
        "received",
        "received",
        "sealed",
        "evaluate_start",
        "evaluate_done",
        "evolve_start",
        "evolve_done",
        "patch_verified",
    ]
    good = (
        timeline == events
        and raw[2]["evaluate"] == raw[2]["evolve"] == 0
        and raw[4]["manifest"] == sha(root / "manifest.json")
    )
    mark(
        "S09",
        good and all(sha(root / p) == h for p, h in manifest["files"].items()),
        timeline,
        ["lineage.jsonl", "manifest.json"],
    )
    report = read(root / "evaluation.json")
    tokens = sum(r["tokens"] for r in rows) if all(r["tokens"] for r in rows) else None
    mark(
        "S10",
        good
        and report["total"] == 2
        and report["passed"] == sum(r["passed"] for r in rows)
        and report["total_steps"] == sum(r["steps"] for r in rows)
        and report["total_tokens"] == tokens
        and report["evaluator_pid"] != raw[1]["controller_pid"]
        and report["manifest_sha256"] == sha(root / "manifest.json"),
        {k: report[k] for k in ("total", "passed", "total_steps", "total_tokens", "failures")},
        ["evaluation.json", "gate_metrics.json"],
    )
    trace = lines(root / "proposer_trace.jsonl")
    mark(
        "S11",
        good
        and len(trace) == 1
        and trace[0]["calls"] == 1
        and trace[0]["evaluation_sha256"] == sha(root / "evaluation.json")
        and raw[7]["input_hash"] == trace[0]["input_sha256"]
        and raw[8]["trace"] == sha(root / "proposer_trace.jsonl"),
        {"proposals": len(trace), "tokens": trace[0].get("total_tokens")},
        ["proposer_trace.jsonl", "lineage.jsonl"],
    )
    audit = read(root / "outcome.json")["audit"]
    folder = Path("revisions") / audit["target"]
    restore(files, root / folder / "mutation.patch", audit)
    patches = len(list(root.rglob("mutation.patch")))
    mark(
        "S12",
        audit["allowed"]
        and audit["restored"]
        and patches == 1
        and audit == read(root / folder / "audit.json")
        and not list(root.rglob("harness_snapshot")),
        audit,
        [str(folder / "mutation.patch"), str(folder / "audit.json"), "tests.json"],
    )
    cleanup = read(root / "cleanup.json")
    usage = {
        "scope": "current campaign only",
        "cases": [{"id": r["id"], "tokens": r["tokens"], "steps": r["steps"]} for r in rows],
        "task_tokens": tokens,
        "proposal_tokens": trace[0].get("total_tokens"),
        "total_tokens": tokens + trace[0]["total_tokens"]
        if tokens and trace[0].get("total_tokens")
        else None,
    }
    require(read(root / "usage.json") == usage, "recorded usage differs from evidence")
    mark(
        "S13",
        cleanup["original_intact"]
        and cleanup["removed"]
        and cleanup["inotify"] == pre["limits"]["inotify_max_user_instances"]
        and cleanup["socket"] is False
        and not campaign["publish"]
        and not campaign["promote"]
        and not read(root / "outcome.json")["merge"],
        {
            "inotify": cleanup["inotify"],
            "original_intact": cleanup["original_intact"],
            "task_tokens": tokens,
            "proposal_tokens": trace[0].get("total_tokens"),
        },
        ["cleanup.json", "outcome.json", "gate_metrics.json", "lineage.jsonl", "usage.json"],
    )
    template.update(
        approval_ref=campaign["approval_ref"],
        campaign_id=root.name,
        run_id=root.name,
        round_id=current["round_id"],
        run_directory=str(root),
        tested_revision_id=audit["parent"],
        proposal_revision_id=audit["target"],
    )
    template["observed"].update(
        case_count=len(tasks),
        valid_cases=len(rows),
        overlap_ms=native_overlap,
        evaluate_calls=timeline.count("evaluate_start"),
        evolve_calls=timeline.count("evolve_start"),
        patches=patches,
    )
    passed = [key for key in template["required"] if checks[key]["status"] == "通过"]
    template["result"].update(
        smoke="通过" if passed == template["required"] else "失败",
        patch_restored=checks["S12"]["status"] == "通过",
        promotion="未执行",
        recursive_improvement="未执行",
    )
    require(
        read(root / "execution-record.json") == template, "historical execution record mismatch"
    )
    print(template["result"], len(passed), [c for c in template["required"] if c not in passed])
    require(passed == template["required"], "smoke not accepted")


if __name__ == "__main__":
    require(NAME.fullmatch(sys.argv[1]), "invalid campaign")
    verify(ROOT / "evo_runs" / sys.argv[1])
