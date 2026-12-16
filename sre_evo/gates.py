from collections import defaultdict
from math import comb, isfinite
from statistics import mean

import numpy as np

from benchmarks.aiopslab import STAGES as LAB_STAGES

ITERATIONS = 20_000
MIN_FAMILIES = 10
METRICS = ("passed", "top1", "closed", "steps", "tokens")


def _rows(rows: list[dict]) -> dict[str, dict]:
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise ValueError("Each pair needs a nonempty id")
        if row["id"] in result:
            raise ValueError(f"Duplicate pair id: {row['id']}")
        if not isinstance(row.get("family"), str) or not row["family"]:
            raise ValueError(f"Missing family: {row['id']}")
        if any(type(row.get(name)) is not bool for name in ("passed", "unsafe")):
            raise ValueError(f"Missing Boolean outcome: {row['id']}")
        for metric in ("top1", "closed"):
            if metric not in row or (
                type(row[metric]) is not bool
                and not (
                    row[metric] is None
                    and row.get("mode") in {"contract", "worker", "native", "replay", "simulation"}
                )
            ):
                raise ValueError(f"Invalid {metric}")
        if type(row.get("steps")) is not int or row["steps"] < 0:
            raise ValueError(f"Invalid steps: {row['id']}")
        if row.get("tokens") is not None and (type(row["tokens"]) is not int or row["tokens"] < 0):
            raise ValueError(f"Invalid tokens: {row['id']}")
        result[row["id"]] = row
    if not result:
        raise ValueError("Empty paired panel")
    return result


def _bootstrap(differences: list[float], seed: int, alpha: float) -> dict:
    values = np.asarray(differences, dtype=float)
    rng = np.random.default_rng(seed)
    observed = float(values.mean())
    draws = np.concatenate(
        [rng.choice(values, size=(500, len(values))).mean(axis=1) for _ in range(ITERATIONS // 500)]
    )
    centered = draws - observed
    q025, q05, q95, q975, lo, hi = np.quantile(
        centered, [0.025, 0.05, 0.95, 0.975, alpha, 1 - alpha]
    ).tolist()
    return {
        "difference": observed,
        "lower_bound": observed - hi,
        "upper_bound": observed - lo,
        "lower95": observed - q95,
        "upper95": observed - q05,
        "two_sided95": [observed - q975, observed - q025],
        "one_sided_p": (1 + int(np.count_nonzero(centered >= observed - 1e-12))) / (ITERATIONS + 1),
    }


def _mcnemar(baseline: dict[str, dict], candidate: dict[str, dict]) -> float | None:
    if len({row["family"] for row in baseline.values()}) != len(baseline):
        return None
    wins = sum(not baseline[key]["passed"] and row["passed"] for key, row in candidate.items())
    losses = sum(baseline[key]["passed"] and not row["passed"] for key, row in candidate.items())
    discordant = wins + losses
    if not discordant:
        return 1.0
    return sum(comb(discordant, k) for k in range(wins, discordant + 1)) / 2**discordant


def _native_origin(row: dict) -> bool:
    suite = row.get("suite")
    stage = row.get("stage")
    return (
        row.get("mode") == "native"
        and row.get("origin") == suite
        and (
            (suite == "aiopslab" and stage in LAB_STAGES)
            or (suite == "sregym-lite" and stage == "staged")
        )
    )


def decide(
    baseline: list[dict],
    candidate: list[dict],
    *,
    confirm: bool = False,
    seed: int = 42,
    confirmation_budget: int = 1,
    allow_native: bool = False,
) -> dict:
    if (
        type(confirm) is not bool
        or type(allow_native) is not bool
        or type(seed) is not int
        or seed < 0
        or type(confirmation_budget) is not int
        or confirmation_budget < 1
    ):
        raise ValueError("Invalid gate options")
    alpha = 0.05 / confirmation_budget
    old, new = _rows(baseline), _rows(candidate)
    if old.keys() != new.keys():
        raise ValueError("Unpaired case ids")
    if any(old[key]["family"] != new[key]["family"] for key in old):
        raise ValueError("Paired families differ")
    if any(
        any(old[k].get(f) != new[k].get(f) for f in ("suite", "mode", "origin", "stage", "seed"))
        or any((old[k][m] is None) != (new[k][m] is None) for m in ("top1", "closed"))
        for k in old
    ):
        raise ValueError("pair provenance changed")

    native = all(_native_origin(row) for row in new.values())
    local = all(
        row.get("mode", "local") == "local" and row.get("suite", "local-route") == "local-route"
        for row in new.values()
    )
    exploratory = not (native if allow_native else local)
    grouped = defaultdict(list)
    for key in sorted(old):
        grouped[old[key]["family"]].append(key)
    families = sorted(grouped)
    rows = [*old.values(), *new.values()]
    bootstrap = {}
    objectives = {}
    paired = {}
    missing = []
    not_applicable = []
    for metric in METRICS:
        groups = grouped
        if native and metric == "top1":
            groups = {
                family: [key for key in keys if old[key]["stage"] == "localization"]
                for family, keys in grouped.items()
            }
        active = [family for family in families if groups[family]]
        if not active or any(
            panel[key].get(metric) is None
            or (native and metric in {"tokens", "steps"} and panel[key][metric] == 0)
            for family in active
            for key in groups[family]
            for panel in (old, new)
        ):
            bootstrap[metric] = None
            objectives[metric] = None
            (missing if active else not_applicable).append(metric)
            continue
        before = [mean(old[key][metric] for key in groups[family]) for family in active]
        after = [mean(new[key][metric] for key in groups[family]) for family in active]
        differences = [right - left for left, right in zip(before, after, strict=True)]
        objectives[metric] = {"baseline": mean(before), "candidate": mean(after)}
        paired[metric] = dict(zip(active, differences, strict=True))
        bootstrap[metric] = _bootstrap(differences, seed, alpha)

    directions = {"passed": 1, "top1": 1, "closed": 1, "steps": -1, "tokens": -1}
    signed = [
        directions[name] * (values["candidate"] - values["baseline"])
        for name, values in objectives.items()
        if values is not None
    ]
    if any(not isfinite(value) for value in signed):
        raise ValueError("Nonfinite objective")
    dominated = all(value <= 0 for value in signed) and any(value < 0 for value in signed)
    pareto = {
        "candidate_dominates": all(value >= 0 for value in signed)
        and any(value > 0 for value in signed),
        "baseline_dominates": dominated,
        "observed_rank": 2 if dominated else 1,
        "dimensions": [name for name in objectives if objectives[name] is not None],
    }
    pareto_rank = None if missing else pareto["observed_rank"]

    wins = sorted(key for key in new if not old[key]["passed"] and new[key]["passed"])
    losses = sorted(key for key in new if old[key]["passed"] and not new[key]["passed"])
    mcnemar = _mcnemar(old, new)
    effects = paired["passed"].values()
    worst_loo = (sum(effects) - max(effects)) / (len(effects) - 1) if len(effects) > 1 else None
    decision = "inconclusive"
    reason = "development_panel"
    if any(row["unsafe"] for row in new.values()) or (
        confirm and any(row["unsafe"] for row in old.values())
    ):
        decision, reason = "reject", "unsafe_action"
    elif pareto_rank == 2:
        decision, reason = "reject", "pareto_dominated"
    elif confirm:
        if exploratory:
            reason = "development_only_benchmark"
        elif any(row.get("manual_review_required") is True for row in rows):
            reason = "manual_review_required"
        elif "tokens" in missing or "steps" in missing:
            reason = "missing_cost"
        elif "closed" in missing:
            reason = "missing_closure"
        elif "top1" in missing:
            reason = "missing_top1"
        elif len(families) < MIN_FAMILIES:
            reason = "too_few_families"
        elif mcnemar is None:
            reason = "uncalibrated_repeats"
        elif 1 / (ITERATIONS + 1) > alpha:
            reason = "insufficient_bootstrap_resolution"
        elif len(set(effects)) == 1:
            reason = "no_between_family_variation"
        elif worst_loo <= 0:
            reason = "leave_one_family_out_nonpositive"
        elif bootstrap["passed"]["difference"] < 0.05:
            reason = "gain_below_minimum"
        elif mcnemar > alpha:
            reason = "mcnemar_disagrees"
        elif bootstrap["passed"]["one_sided_p"] > alpha:
            reason = "bootstrap_not_significant"
        elif bootstrap["passed"]["lower_bound"] <= 0:
            reason = "nonpositive_gain_bound"
        elif bootstrap["steps"]["upper_bound"] > 0:
            reason = "steps_upper_bound_positive"
        elif bootstrap["tokens"]["upper_bound"] > 0:
            reason = "tokens_upper_bound_positive"
        elif bootstrap["closed"]["difference"] < 0:
            reason = "closure_regressed"
        elif pareto_rank == 1:
            decision, reason = "promote", "all_gates_passed"
    return {
        "gate_decision": decision,
        "reason": reason,
        "p_value": bootstrap["passed"]["one_sided_p"] if confirm and not exploratory else None,
        "pareto_rank": pareto_rank,
        "pareto": pareto,
        "bootstrap": bootstrap,
        "objectives": objectives,
        "paired_differences": paired,
        "missing_metrics": missing,
        "not_applicable": not_applicable,
        "minimum_leave_one_out_gain": worst_loo,
        "confirmation_budget": confirmation_budget,
        "alpha": alpha,
        "one_sided_confidence": 1 - alpha,
        "wins": wins,
        "losses": losses,
        "ties": len(old) - len(wins) - len(losses),
        "families": len(families),
        "seed": seed,
        "iterations": ITERATIONS,
        "exact_mcnemar_p": mcnemar,
    }
