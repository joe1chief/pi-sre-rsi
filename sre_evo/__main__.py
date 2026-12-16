import argparse
import hashlib
import json
import multiprocessing
import os
import re
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from time import time_ns

from benchmarks import base
from benchmarks.local_route import panel

from . import pi
from .assets import NAME, ROOT, RULES, append, digest, dumps, load_tree, save
from .search import Search


def profile(model: str, proposer: str | None, cases: list[dict]) -> dict:
    sources = (
        sorted((ROOT / "sre_evo").glob("*.py"))
        + sorted((ROOT / "runtime").glob("*.mjs"))
        + sorted(f for f in (ROOT / "benchmarks").iterdir() if f.suffix in {".cjs", ".py", ".json"})
        + [ROOT / "uv.lock"]
    )
    return {
        "pi": pi.preflight(model, proposer),
        "model": model,
        "task_hash": digest(cases),
        "runtime_hash": digest({str(f.relative_to(ROOT)): f.read_text() for f in sources}),
        "suite": cases[0].get("suite", "local-route"),
        "mode": cases[0].get("mode", "local"),
        "seed": 42,
    }


def holdout(path: Path, development: list[dict]) -> list[dict]:
    if "suite" not in development[0]:
        held = panel(path)
        if {(t["targetPort"], t["listenPort"]) for t in development} & {
            (t["targetPort"], t["listenPort"]) for t in held
        }:
            raise ValueError("holdout overlaps development panel")
    else:
        plan = json.loads(path.read_text())
        if (
            not isinstance(plan, dict)
            or set(plan) != {"benchmark", "mode", "cases"}
            or plan["benchmark"] not in base.MODES
            or plan["benchmark"] == "local-route"
            or not isinstance(plan["cases"], list)
            or not plan["cases"]
            or any(not isinstance(k, str) for k in plan["cases"])
        ):
            raise ValueError("use a holdout plan with benchmark, mode and cases")
        if plan["mode"] != development[0]["mode"]:
            raise ValueError("holdout mode differs from development")
        held = base.select(base.list_cases(plan["benchmark"], plan["mode"]), plan["cases"])
    for field in ("id", "family"):
        if {t[field] for t in development} & {t[field] for t in held}:
            raise ValueError("holdout overlaps development panel")
    return held


def run(args: argparse.Namespace, pool: ProcessPoolExecutor) -> None:
    if args.benchmark == "sregym":
        print("sregym currently resolves to sregym-lite only", file=sys.stderr)
        args.benchmark = "sregym-lite"
    if args.command == "list":
        suite = args.benchmark or "local-route"
        mode = args.mode or base.MODES[suite][0]
        tasks = base.list_cases(suite, mode, args.source, args.cases)
        if args.case:
            tasks = base.select(tasks, args.case, args.all)
        print(
            dumps(
                {
                    "benchmark": suite,
                    "mode": mode,
                    "total": len(tasks),
                    "eligible": sum(not t.get("excluded") for t in tasks),
                    "cases": [
                        {
                            k: v
                            for k, v in task.items()
                            if k in ("id", "family", "deployment", "stage", "excluded")
                        }
                        for task in tasks
                    ],
                }
            ),
            end="",
        )
        return
    if not NAME.fullmatch(args.experiment) or (
        args.parent and not re.fullmatch(r"gen_\d{3}", args.parent)
    ):
        raise ValueError("invalid experiment or parent name")
    if args.command == "demo" and (
        args.benchmark not in {None, "local-route"}
        or args.case
        or args.mode
        or args.all
        or args.model != pi.FIXTURE
        or args.proposer_model
        or args.rounds != 1
        or args.parent
        or args.holdout
    ):
        raise ValueError("demo is a single offline iteration")
    if args.command != "evolve" and (args.proposer_model or args.rounds != 1):
        raise ValueError("use evolve for automatic proposals")
    if args.command == "evolve" and args.parent:
        raise ValueError("evolve starts a fresh experiment")
    if args.command == "confirm" and not (args.parent and args.holdout):
        raise ValueError("confirmation requires --parent and a pre-registered --holdout")
    root = ROOT / "evo_runs" / args.experiment
    lock = root / "experiment.lock.json"
    confirm = args.command == "confirm"
    if args.parent:
        if root.is_symlink():
            raise ValueError("invalid experiment")
        initial = json.loads(lock.read_text())
    if confirm:
        if args.case or args.all or args.source:
            raise ValueError("confirmation uses the registered holdout plan")
        development = json.loads((root / "cases.json").read_text())
        if args.cases and panel(args.cases) != development:
            raise ValueError("development panel changed")
        if profile(args.model, None, development) != initial["profile"]:
            raise ValueError("model, runtime or panel changed")
        if hashlib.sha256(args.holdout.read_bytes()).hexdigest() != initial["holdout_hash"]:
            raise ValueError("unregistered holdout")
        tasks = holdout(args.holdout, development)
        if (
            digest(tasks) != initial["holdout_tasks"]
            or args.benchmark
            and args.benchmark != tasks[0].get("suite", "local-route")
            or args.mode
            and args.mode != tasks[0].get("mode", "local")
        ):
            raise ValueError("holdout profile changed")
        base.preflight(tasks, args.model)
    else:
        suite = args.benchmark or "local-route"
        if suite != "local-route" and not args.mode:
            raise ValueError("explicit benchmark --mode required")
        tasks = base.select(
            base.list_cases(suite, args.mode or "local", args.source, args.cases),
            args.case,
            args.all,
        )
        base.preflight(tasks, args.model)
        config = profile(args.model, args.proposer_model, tasks)
    if args.parent:
        if not confirm and config != initial["profile"]:
            raise ValueError("model, runtime or panel changed")
        prior = json.loads((root / args.parent / "gate_metrics.json").read_text())
        if (
            prior["gate_decision"] not in {"baseline", "inconclusive"}
            or (root / "confirmation.json").exists()
        ):
            raise ValueError("parent not eligible or experiment frozen")
        if confirm:
            if prior["parent_id"] is None:
                raise ValueError("select a challenger, not the seed")
            with (root / "confirmation.json").open("x") as fp:
                fp.write(
                    dumps(
                        {
                            "candidate": args.parent,
                            "baseline": "gen_000",
                            "profile": profile(args.model, None, tasks),
                        }
                    )
                )
        elif args.holdout:
            raise ValueError("holdout is registered only on the first run")
    else:
        held = holdout(args.holdout, tasks) if args.holdout else None
        root.mkdir(parents=True)
        save(
            lock,
            {
                "profile": config,
                "proposer_model": args.proposer_model,
                "rounds": args.rounds,
                "controller_pid": os.getpid(),
                "holdout_hash": hashlib.sha256(args.holdout.read_bytes()).hexdigest()
                if held
                else None,
                "holdout_tasks": digest(held) if held else None,
            },
        )
        save(root / "cases.json", tasks)
    search = Search(root, pool, tasks, args.model, args.proposer_model)
    try:
        if args.command in ("evolve", "demo"):
            files = load_tree(ROOT)
            if args.command == "demo":
                rules = json.loads(files[RULES])
                files[RULES] = dumps({**rules, "requireFreshProbe": False})
            search.optimize(files, args.rounds)
        else:
            gen = f"gen_{len(list(root.glob('gen_*'))):03d}"
            confirm = args.command == "confirm"
            search.begin(gen, "gen_000" if confirm else args.parent)
            try:
                files = load_tree(root / args.parent / "harness_snapshot" if confirm else ROOT)
            except ValueError as exc:
                save(search.folder / "audit.json", {"allowed": False, "reason": str(exc)})
                raise
            if confirm:
                audit = json.loads((root / args.parent / "audit.json").read_text())
                if digest(files) != audit["snapshot_hash"]:
                    raise ValueError("challenger changed")
                save(search.folder / "holdout.json", tasks)
            append(
                search.trace,
                {
                    "event": "confirm" if confirm else "manual",
                    "source": args.parent if confirm else "workspace",
                },
            )
            search.prepare(files)
            if search.parent:
                search.batch("parent", search.base, tasks)
            search.batch("candidate" if search.parent else "seed", files, tasks, confirm=confirm)
            search.record(args.command, None)
        print(root)
    except Exception as error:
        search.fail(error)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m sre_evo",
        description="Run isolated pi experiments on a selected SRE benchmark.",
    )
    parser.add_argument("command", choices=("list", "demo", "run", "evolve", "confirm"))
    parser.add_argument("experiment", nargs="?", default=f"exp_{time_ns()}")
    parser.add_argument("--parent")
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--benchmark", choices=[*base.MODES, "sregym"])
    parser.add_argument(
        "--mode", choices=sorted({mode for modes in base.MODES.values() for mode in modes})
    )
    parser.add_argument("--source", type=Path)
    parser.add_argument("--case", action="append")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--holdout", type=Path)
    parser.add_argument("--model", default=pi.FIXTURE)
    parser.add_argument("--proposer-model")
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=1)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    original_home = str(Path.home())
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(
            HOME=original_home if args.mode == "native" or args.command == "confirm" else home,
            XDG_CACHE_HOME=home + "/cache",
            XDG_CONFIG_HOME=home + "/config",
        )
        with ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            run(args, pool)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
