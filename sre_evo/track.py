import argparse
import json
from pathlib import Path

from .assets import NAME, ROOT


def points(source: Path) -> list[tuple[int, dict]]:
    results = []
    for line in source.read_text().splitlines():
        row = json.loads(line)
        if not isinstance(row.get("gen"), str) and row.get("event") != "round_complete":
            continue
        metrics = {
            key: row[key]
            for key in (
                "passed",
                "total",
                "top1",
                "step_num",
                "tokens",
                "evidence_closure",
                "p_value",
                "pareto_rank",
                "observed_rank",
                "exploratory_p",
            )
            if row.get(key) is not None
        }
        metrics["promoted"] = int(row["gate_decision"] == "promote")
        metrics["incomplete"] = int(row["gate_decision"] == "incomplete")
        results.append((int(str(row["gen"]).removeprefix("gen_")), metrics))
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment")
    parser.add_argument("--to", choices=("mlflow", "wandb", "stdout"), default="stdout")
    args = parser.parse_args()
    if not NAME.fullmatch(args.experiment):
        raise ValueError("invalid experiment")
    series = points(ROOT / "evo_runs" / args.experiment / "lineage.jsonl")
    if args.to == "mlflow":
        import mlflow

        with mlflow.start_run(run_name=args.experiment):
            for step, values in series:
                mlflow.log_metrics(values, step=step)
    elif args.to == "wandb":
        import wandb

        with wandb.init(project="pi-sre-evo", name=args.experiment, save_code=False) as run:
            for step, values in series:
                run.log(values, step=step)
    else:
        for step, values in series:
            print(json.dumps({"step": step, **values}, allow_nan=False))


if __name__ == "__main__":
    main()
