import json
import sys
from pathlib import Path

from sre_evo.assets import NAME, ROOT, digest
from sre_evo.campaign import verify_pair
from sre_evo.evaluator import _manifest
from sre_evo.gates import decide
from sre_evo.revisions import Revisions
from sre_evo.smoke import PLAN, read, require, sha
from sre_evo.smoke_evolve import restore


def records(folder: Path) -> list[dict]:
    return [json.loads(line) for line in (folder / "lineage.jsonl").read_text().splitlines()]


def check_batch(folder: Path, tasks: list[dict], versions: dict, sessions: set, model: str) -> dict:
    report = read(folder / "evaluation.json")
    manifest = _manifest(folder, report["manifest_sha256"])
    require(
        manifest["model"] == model and set(manifest["panels"]) == set(versions),
        "wrong arms or model",
    )
    events = records(folder)
    names = [e["event"] for e in events]
    expected = []
    for arm, version in versions.items():
        expected += ["dispatch"] + ["received"] * len(tasks)
        panel = manifest["panels"][arm]
        require(panel == {"tasks": tasks, "revision": version}, "wrong task panel or revision")
        trace = folder / "eval_traces" / arm
        attempts = read(trace / "attempts.json")
        rows = read(trace / "scores.json")
        require(
            [r["id"] for r in rows] == [t["id"] for t in tasks] and len(rows) == len(attempts),
            "panel incomplete",
        )
        received = {
            e["attempt_id"]: e["score_sha256"]
            for e in events
            if e["event"] == "received" and e["phase"] == arm
        }
        for item in rows:
            key = attempts[item["id"]]
            directory = trace / key
            require(
                key == item["attempt_id"]
                and item["session"] not in sessions
                and item["harness_revision"] == version
                and read(directory / "score.json") == item
                and received[key] == sha(directory / "score.json")
                and read(directory / "scan-complete.json")["events"]
                == sha(directory / "events.jsonl")
                and read(directory / "scan-complete.json")["export"]
                == sha(directory / "session.html"),
                "invalid or reused receipt",
            )
            sessions.add(item["session"])
    expected += ["sealed", "evaluate_start", "evaluate_done"]
    if folder.name == "development":
        expected += ["evolve_start", "evolve_done", "patch_verified"]
        trace = json.loads((folder / "proposer_trace.jsonl").read_text())
        require(
            trace["calls"] == 1
            and trace["evaluation_sha256"] == sha(folder / "evaluation.json")
            and events[-2]["trace"] == sha(folder / "proposer_trace.jsonl"),
            "invalid proposal",
        )
    require(
        names == expected
        and events[expected.index("evaluate_done")]["evaluation_sha256"]
        == sha(folder / "evaluation.json")
        and events[expected.index("evaluate_start")]["controller_pid"] != report["evaluator_pid"]
        and events[expected.index("sealed")]["manifest_sha256"] == report["manifest_sha256"]
        and report == read(folder / "gate_metrics.json")
        and report["total"] == len(tasks),
        "wrong barrier, evaluator or proposal order",
    )
    return report


def verify(root: Path) -> dict:
    repo = Revisions()
    campaign = read(root / "campaign.json")
    frozen = read(root / "panels.lock.json")
    result = read(root / "result.json")
    status = read(ROOT / "launch/receipts" / root.name / "status.json")
    require(
        status["state"] == "done"
        and status["worker_rc"] == status["exit_code"] == 0
        and status["starts"] == 1
        and status["campaign_id"] == campaign["campaign_id"] == root.name,
        "missing successful worker receipt",
    )
    require(
        campaign["plan_manifest_sha256"] == PLAN == sha(ROOT / "plan/pi-sre-plan-manifest.json")
        and digest(frozen) == campaign["panels_sha256"],
        "wrong plan or freeze",
    )
    lineage = records(root)
    require(
        lineage[0]["campaign_sha256"] == sha(root / "campaign.json")
        and lineage[-1]["event"] == "finished"
        and all(lineage[-1][k] == v for k, v in result.items()),
        "incomplete campaign",
    )
    base = campaign["base_sha"]
    sessions = set()
    checks = []
    formal = campaign["config"]["mode"] == "formal"
    model = campaign["model"]
    dev = frozen["development"]
    for index, comparison in enumerate(frozen["comparisons"], 1):
        folder = root / f"round_{index:03}"
        state = read(folder / "round.json")
        out = read(folder / "outcome.json")
        require(
            out.get("tested_child")
            and out["parent_id"] == state["base_sha"] == base
            and state["campaign_sha256"] == sha(root / "campaign.json")
            and out
            in [
                {k: v for k, v in e.items() if k not in {"ns", "event"}}
                for e in lineage
                if e["event"] == "round_complete"
            ],
            "round missing or stale",
        )
        parent = repo.assets(base)
        child = repo.assets(out["candidate"])
        old, new = digest(parent), digest(child)
        development = folder / "development"
        check_batch(development, dev, {"development": old}, sessions, model)
        rev = development / "revisions" / new
        audit = read(rev / "audit.json")
        binding = read(rev / "git.json")
        restore(parent, rev / "mutation.patch", audit)
        require(
            binding["base_sha"] == base
            and binding["head_sha"] == out["candidate"]
            and binding["tree"] == repo.tree(out["candidate"])
            and audit["target"] == new
            and audit["patch"] == out["patch"] == binding["patch_sha256"]
            and read(development / "proposal.json") == audit,
            "Git receipt mismatch",
        )
        pair = folder / "comparison"
        gate = check_batch(pair, comparison, {"parent": old, "candidate": new}, sessions, model)
        verify_pair(pair, gate, audit, parent, child)
        arms = []
        for arm in ("parent", "candidate"):
            rows = read(pair / "eval_traces" / arm / "scores.json")
            arms.append([{**r, **c} for r, c in zip(rows, gate["recomputed"][arm], strict=True)])
        repeated = decide(
            *arms,
            confirm=formal,
            allow_native=True,
            seed=campaign["config"]["seed"],
            confirmation_budget=max(1, frozen["confirmation_budget"]),
        )
        require(
            all(gate[k] == v for k, v in repeated.items())
            and gate["gate_decision"] == out["gate_decision"]
            and out["gate_metrics_sha256"] == sha(pair / "gate_metrics.json"),
            "decision mismatch",
        )
        if formal:
            require(
                out["pr"] == read(folder / "pr-result.json")
                and out["pr"]["pr"]["head"] == out["candidate"]
                and out["pr"]["pr"]["base"] == base
                and out["merged"] == (gate["gate_decision"] == "promote"),
                "PR mismatch",
            )
        else:
            require(not out["merged"] and "pr" not in out, "development published")
        if out["merged"]:
            base = out["pr"]["merged"]
            smoke = check_batch(folder / "post_merge", dev, {"development": new}, sessions, model)
            require(
                smoke["passed"] == len(dev)
                and not smoke["unsafe_count"]
                and repo.tree(base) == binding["tree"],
                "unverified promotion",
            )
        require(
            base == out["next_base"] and digest(repo.assets(base)) == out["next_revision"],
            "bad reload",
        )
        checks.append(out["gate_decision"])
    require(
        base == result["active_sha"]
        and len(checks) == result["rounds"] == result["tested_candidates"]
        and len(sessions) <= campaign["episode_limit"],
        "partial run",
    )
    return {
        "campaign_id": root.name,
        "mode": result["mode"],
        "sessions": len(sessions),
        "verified_rounds": len(checks),
        "decisions": checks,
        "active_sha": base,
    }


if __name__ == "__main__":
    require(NAME.fullmatch(sys.argv[1]), "invalid campaign")
    print(json.dumps(verify(ROOT / "evo_runs" / sys.argv[1])))
