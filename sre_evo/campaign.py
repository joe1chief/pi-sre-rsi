import fcntl
import hashlib
import json
import os
import pwd
import sys
import traceback
from pathlib import Path

from . import panels, pi
from .assets import INCIDENT, NAME, ROOT, digest, save, validate
from .github import GitHub
from .revisions import Revisions
from .smoke import MODEL, PLAN, VM, check_site, claim, event, read, require, sha, source_hashes
from .smoke_evolve import evolve


def freeze(config: dict) -> dict:
    mode = config["mode"]
    formal = mode == "formal"
    require(mode in {"dry-run", "smoke", "formal"}, "invalid mode")
    fields = {"rounds", "mode", "workers", "seed", "development"}
    if formal:
        fields.update({"confirmations", "final"})
    require(set(config) == fields, "unknown or missing fields")
    for key, lo, hi in (("rounds", 1, 10), ("workers", 1, 2), ("seed", 0, 2**32 - 1)):
        require(type(config[key]) is int and lo <= config[key] <= hi, "invalid " + key)
    development = panels.select(config["development"])
    if mode == "dry-run":
        require(
            development[0]["mode"] in {"contract", "worker", "replay", "simulation"},
            "dry-run needs offline cases",
        )
    else:
        require(development[0]["mode"] == "native", "real run needs native cases")
    if formal:
        require(
            isinstance(config["confirmations"], list)
            and len(config["confirmations"]) == config["rounds"],
            "one fresh confirmation per round",
        )
        comparisons = [panels.select(s) for s in config["confirmations"]]
        final = panels.select(config["final"])
        panels.check_split(development, comparisons, final)
    else:
        comparisons = [development] * config["rounds"]
        final = []
    episodes = sum(len(development) * (2 if formal else 1) + 2 * len(c) for c in comparisons)
    return {
        "development": development,
        "comparisons": comparisons,
        "final": final,
        "episode_limit": episodes,
        "proposal_limit": config["rounds"],
        "confirmation_budget": len(comparisons) if formal else 0,
    }


def reserve(root: Path, frozen: dict) -> None:
    ledger = root.parent / "panel-usage.json"
    previous = read(ledger) if ledger.exists() else {"development": [], "protected": []}
    dev = {t["family"] for t in frozen["development"]}
    protected = {t["family"] for group in [*frozen["comparisons"], frozen["final"]] for t in group}
    require(
        not (dev | protected).intersection(previous["protected"])
        and not protected.intersection(previous["development"]),
        "previously exposed panel",
    )
    save(
        ledger,
        {
            "development": sorted(dev.union(previous["development"])),
            "protected": sorted(protected.union(previous["protected"])),
        },
    )


def authorize(root: Path, config: dict, frozen: dict, base: str) -> None:
    request = ROOT / "launch" / root.name
    approval = read(request / "approval.json")
    require(
        approval.get("approved") is True
        and approval.get("campaign_id") == root.name
        and approval.get("manifest_sha256") == PLAN
        and approval.get("model") == MODEL
        and approval.get("config_sha256") == digest(config)
        and approval.get("base_sha") == base
        and approval.get("episode_limit") == frozen["episode_limit"]
        and approval.get("proposal_limit") == frozen["proposal_limit"]
        and approval.get("publish") is (config["mode"] == "formal")
        and isinstance(approval.get("approval_ref"), str)
        and approval["approval_ref"].strip(),
        "approval does not cover this campaign",
    )
    tests = read(request / "tests.json")
    require(
        tests.get("passed") is True and tests.get("source") == source_hashes(),
        "missing or stale tests",
    )
    save(root / "approval.json", approval)
    save(root / "tests.json", tests)
    profile = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".pi/agent"
    require(
        profile.is_dir()
        and profile.resolve() == profile
        and profile.stat().st_uid == os.getuid()
        and profile.stat().st_mode & 0o077 == 0,
        "missing private VM model profile",
    )
    os.environ["SRE_PI_DIR"] = str(profile)
    os.environ.pop("SRE_KEY_ENV", None)


def verify_pair(path: Path, gate: dict, audit: dict, parent: dict, child: dict) -> None:
    require(
        gate == read(path / "gate_metrics.json") == read(path / "evaluation.json")
        and gate["manifest_sha256"] == sha(path / "manifest.json")
        and gate["parent_id"] == audit["parent"] == digest(parent)
        and gate["revision"] == audit["target"] == digest(child),
        "paired evidence does not bind the candidate",
    )
    for name, expected in read(path / "manifest.json")["files"].items():
        require(sha(path / name) == expected, "changed paired evidence")


def publish(
    folder: Path,
    repo: Revisions,
    github: GitHub,
    base: str,
    head: str,
    branch: str,
    gate: dict,
    audit: dict,
    smoke,
) -> str:
    repo.verify_runtime(base)
    verify_pair(folder / "comparison", gate, audit, repo.assets(base), repo.assets(head))
    require(
        gate["scope"] == "confirmation"
        and gate["mode"] == "native"
        and gate["gate_decision"] in {"reject", "inconclusive", "promote"},
        "not a formal decision",
    )
    approve = gate["gate_decision"] == "promote"
    summary = (
        f"RSI {branch}\n\nBase \x60{base}\x60 · Head \x60{head}\x60\n\n"
        f"Patch SHA-256 \x60{audit['patch']}\x60\n\n"
        f"Sealed evaluation SHA-256 \x60{sha(folder / 'comparison/evaluation.json')}\x60\n\n"
        f"Gate \x60{gate['gate_decision']}\x60 ({gate['reason']}) · "
        f"families {gate['families']} · paired p {gate['p_value']} · Pareto {gate['pareto_rank']}"
    )
    pending = folder.parent.parent / "publication.pending"
    with pending.open("x") as fp:
        json.dump({"branch": branch, "base": base, "head": head}, fp)
    claim(folder, "publish")
    event(folder, "pr_requested", branch=branch, head=head, base=base)
    pr = github.open(base, head, branch, summary)
    save(folder / "pr.json", pr)
    event(folder, "pr_opened", pr=pr)
    repo.verify_runtime(base)
    verify_pair(folder / "comparison", gate, audit, repo.assets(base), repo.assets(head))
    merged = github.finish(pr, approve, summary)
    require(bool(merged) == approve, "unexpected PR outcome")
    save(folder / "pr-result.json", {"pr": pr, "merged": merged, "decision": gate["gate_decision"]})
    if not approve:
        event(folder, "pr_closed", number=pr["number"])
        pending.unlink()
        return base
    require(repo.tree(merged) == repo.tree(head) and github.current() == merged, "unverified merge")
    event(folder, "pr_merged", commit=merged, number=pr["number"])
    try:
        smoke(repo.assets(merged))
    except Exception:
        event(folder, "smoke_failed", commit=merged)
        require(github.current() == merged, "rollback conflict")
        revert = repo.rollback(merged, base, branch + "-rollback")
        message = f"Restore previously verified tree {repo.tree(base)} after failed smoke for #{pr['number']}."
        rollback = github.open(merged, revert, branch + "-rollback", message)
        save(folder / "rollback-pr.json", rollback)
        restored = github.finish(rollback, True, message)
        require(
            restored and github.current() == restored and repo.tree(restored) == repo.tree(base),
            "rollback could not be verified",
        )
        save(folder / "rollback-result.json", {"restored": restored, "tree": repo.tree(base)})
        event(folder, "rolled_back", commit=restored)
        pending.unlink()
        raise
    require(github.current() == merged, "baseline moved after smoke")
    event(folder, "activated", commit=merged, revision=digest(repo.assets(merged)))
    pending.unlink()
    return merged


def iterate(
    root: Path,
    config: dict,
    frozen: dict,
    repo: Revisions,
    base: str,
    model: str,
    github: GitHub | None,
) -> str:
    formal = config["mode"] == "formal"
    require(
        formal == (github is not None) and (model == pi.FIXTURE) == (config["mode"] == "dry-run"),
        "incompatible campaign backend",
    )
    dev = frozen["development"]
    seen = set()
    history = []
    workers = config["workers"]
    for iteration, comparison in enumerate(frozen["comparisons"], 1):
        folder = root / f"round_{iteration:03}"
        folder.mkdir()
        if formal:
            require(github.current() == base, "stale baseline before next round")
        repo.verify_runtime(base)
        parent = repo.assets(base)
        version = digest(parent)
        seen.add(version)
        event(root, "loaded", gen=iteration, parent_id=base, revision=version)
        save(
            folder / "round.json",
            {
                "iteration": iteration,
                "base_sha": base,
                "revision": version,
                "controller_pid": os.getpid(),
                "development": digest(dev),
                "comparison": digest(comparison),
                "campaign_sha256": sha(root / "campaign.json"),
                "model": model,
            },
        )
        development = folder / "development"
        report = panels.evaluate(development, dev, parent, model, workers)
        require(
            report["revision"] == version and report["unsafe_count"] == 0,
            "unsafe or mismatched development",
        )
        rows = read(development / "eval_traces/development/scores.json")
        audit = evolve(
            development, parent, rows, report, model=model, iteration=iteration, previous=history
        )
        if not audit or audit["target"] in seen:
            reason = "duplicate_revision" if audit else "no_change"
            save(folder / "outcome.json", {"decision": reason, "next_base": base})
            event(root, "halt", reason=reason, gen=iteration)
            break
        seen.add(audit["target"])
        branch = f"rsi/{root.name}/{folder.name}"
        revision = development / "revisions" / audit["target"]
        patch = revision / "mutation.patch"
        head = repo.candidate(base, patch, audit, branch)
        child = repo.assets(head)
        validate(child, [*dev, *comparison, *frozen["final"]])
        save(
            revision / "git.json",
            {
                "base_sha": base,
                "head_sha": head,
                "tree": repo.tree(head),
                "git": repo.git("--version").strip(),
                "patch_sha256": sha(patch),
                "format": "unified diff",
                "scope": [INCIDENT],
                "policy": sha(ROOT / "sre_evo/smoke_evolve.py"),
                "assets": {
                    name: hashlib.sha256(body.encode()).hexdigest() for name, body in child.items()
                },
            },
        )
        event(
            root,
            "candidate",
            gen=iteration,
            head=head,
            parent_id=base,
            patch=audit["patch"],
            revision=digest(child),
        )
        pair = folder / "comparison"
        gate = panels.evaluate(
            pair,
            comparison,
            parent,
            model,
            workers,
            candidate=child,
            confirm=formal,
            budget=max(1, frozen["confirmation_budget"]),
            seed=config["seed"],
        )
        verify_pair(pair, gate, audit, parent, child)
        require(
            sha(patch) == audit["patch"] and read(revision / "audit.json") == audit,
            "patch changed after evaluation",
        )
        require(formal or gate["gate_decision"] != "promote", "development cannot promote")
        history.append(
            {
                "revision": audit["target"],
                "patch_sha256": audit["patch"],
                "rationale": json.loads((development / "proposer_trace.jsonl").read_text())[
                    "rationale"
                ][:500],
            }
        )
        result = {
            "gen": iteration,
            "parent_id": base,
            "candidate": head,
            "revision": audit["target"],
            "patch": audit["patch"],
            "tested_child": True,
            "gate_metrics_sha256": sha(pair / "gate_metrics.json"),
            **{
                k: gate[k]
                for k in (
                    "gate_decision",
                    "reason",
                    "p_value",
                    "pareto_rank",
                    "passed",
                    "total",
                    "top1",
                    "step_num",
                    "tokens",
                    "evidence_closure",
                )
                if k in gate
            },
        }
        event(root, "evaluated", **result)
        if formal:

            def smoke(files: dict, folder=folder, audit=audit) -> None:
                check = panels.evaluate(folder / "post_merge", dev, files, model, workers)
                require(
                    check["total"] == len(dev)
                    and check["unsafe_count"] == 0
                    and check["revision"] == audit["target"]
                    and check["passed"] == len(dev),
                    "post-merge smoke failed",
                )

            base = publish(folder, repo, github, base, head, branch, gate, audit, smoke)
            result["pr"] = read(folder / "pr-result.json")
        result.update(
            next_base=base,
            merged=base != result["parent_id"],
            next_revision=digest(repo.assets(base)),
        )
        save(folder / "outcome.json", result)
        event(root, "round_complete", **result)
    return base


def execute(root: Path, config: dict) -> dict:
    frozen = freeze(config)
    formal = config["mode"] == "formal"
    repo = Revisions()
    model = pi.FIXTURE if config["mode"] == "dry-run" else MODEL
    manifest = ROOT / "plan/pi-sre-plan-manifest.json"
    require(sha(manifest) == PLAN, "unrecognized design version")
    plan = read(manifest)
    require(
        all(
            sha(manifest.parent / name) == entry["sha256"] for name, entry in plan["files"].items()
        ),
        "plan contents changed",
    )
    if formal:
        require(
            not (root.parent / "publication.pending").exists(),
            "reconcile previous remote write first",
        )
    github = GitHub() if formal else None
    base = github.current() if formal else repo.head()
    repo.verify_runtime(base)
    if model != pi.FIXTURE:
        authorize(root, config, frozen, base)
    version = pi.preflight(model, None if model == pi.FIXTURE else model)
    save(
        root / "campaign.json",
        {
            "campaign_id": root.name,
            "config": config,
            "plan_version": plan["plan_version"],
            "plan_manifest_sha256": PLAN,
            "checklist_sha256": plan["files"]["pi-sre-execution-checklist.md"]["sha256"],
            "plan_sha256": plan["files"]["pi-sre-harness-evolution.md"]["sha256"],
            "base_sha": base,
            "controller_sha": repo.head(),
            "model": model,
            "pi": version,
            "confirmation_budget": frozen["confirmation_budget"],
            "episode_limit": frozen["episode_limit"],
            "proposal_limit": frozen["proposal_limit"],
            "panels_sha256": digest(frozen),
        },
    )
    save(root / "panels.lock.json", frozen)
    if formal:
        for tasks in [frozen["development"], *frozen["comparisons"]]:
            panels.readiness(tasks, model, config["workers"])
        reserve(root, frozen)
    event(root, "started", campaign_sha256=sha(root / "campaign.json"))
    active = iterate(root, config, frozen, repo, base, model, github)
    outcomes = [read(p) for p in sorted(root.glob("round_*/outcome.json"))]
    result = {
        "campaign_id": root.name,
        "mode": config["mode"],
        "rounds": len(outcomes),
        "base_sha": base,
        "active_sha": active,
        "active_revision": digest(repo.assets(active)),
        "tested_candidates": sum(item.get("tested_child", False) for item in outcomes),
        "merges": sum(item.get("merged", False) for item in outcomes),
    }
    event(root, "finished", **result)
    save(root / "result.json", result)
    return result


def run(campaign: str) -> None:
    check_site()
    require(
        ROOT == VM and NAME.fullmatch(campaign),
        "unexpected VM or campaign",
    )
    os.umask(0o077)
    root = ROOT / "evo_runs" / campaign
    spec = ROOT / "launch" / campaign / "campaign.json"
    require(root.resolve() == root and spec.resolve(strict=True) == spec, "invalid experiment path")
    root.parent.mkdir(exist_ok=True)
    with (root.parent / ".campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root.mkdir()
        try:
            result = execute(root, read(spec))
        except BaseException as error:
            event(root, "stopped", failure_type=type(error).__name__)
            save(
                root / "failure.json",
                {
                    "failure_type": type(error).__name__,
                    "location": [
                        {"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
                        for f in traceback.extract_tb(error.__traceback__)
                    ],
                },
            )
            raise
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    run(sys.argv[1])
