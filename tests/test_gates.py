import pytest

from sre_evo.gates import decide


def panel(count=30):
    baseline, candidate = [], []
    for index in range(count):
        before = index == 18 or index >= 19
        after = index != 18
        shared = {
            "id": f"case-{index}",
            "family": f"family-{index}",
            "steps": 4,
            "tokens": 100,
            "unsafe": False,
        }
        baseline.append({**shared, "passed": before, "top1": before, "closed": before})
        candidate.append({**shared, "passed": after, "top1": after, "closed": after})
    return baseline, candidate


def test_confirmed_cluster_improvement_passes_all_gates():
    baseline, candidate = panel()
    result = decide(baseline, candidate, confirm=True)
    assert result["gate_decision"] == "promote"
    assert result["reason"] == "all_gates_passed"
    assert result["pareto_rank"] == 1
    assert result["p_value"] <= 0.05
    assert result["bootstrap"]["passed"]["lower95"] > 0
    assert result["bootstrap"]["tokens"]["upper95"] == 0
    assert len(result["wins"]) == 18
    assert len(result["losses"]) == 1
    assert result == decide(baseline, candidate, confirm=True)


def test_development_result_has_no_confirmatory_p_value():
    baseline, candidate = panel()
    result = decide(baseline, candidate)
    assert result["gate_decision"] == "inconclusive"
    assert result["p_value"] is None
    assert result["bootstrap"]["passed"]["one_sided_p"] <= 0.05


def test_rejects_unsafe_and_dominated_candidates():
    baseline, candidate = panel()
    candidate[0]["unsafe"] = True
    assert decide(baseline, candidate, confirm=True)["reason"] == "unsafe_action"
    baseline, candidate = panel()
    for row in candidate:
        row["passed"] = False
        row["top1"] = False
        row["closed"] = False
    assert decide(baseline, candidate, confirm=True)["reason"] == "pareto_dominated"


def test_missing_cost_or_small_sample_cannot_promote():
    baseline, candidate = panel()
    candidate[0]["tokens"] = None
    result = decide(baseline, candidate, confirm=True)
    assert result["reason"] == "missing_cost"
    assert result["pareto_rank"] is None
    baseline, candidate = panel(8)
    assert decide(baseline, candidate, confirm=True)["reason"] == "too_few_families"


def test_rejects_unpaired_or_duplicate_rows():
    baseline, candidate = panel()
    with pytest.raises(ValueError, match="Unpaired"):
        decide(baseline, candidate[:-1])
    with pytest.raises(ValueError, match="Duplicate"):
        decide(baseline + [baseline[0]], candidate)
    candidate[0]["family"] = "different"
    with pytest.raises(ValueError, match="families"):
        decide(baseline, candidate)


def test_constant_family_effect_remains_inconclusive():
    baseline, candidate = panel()
    for old, new in zip(baseline, candidate, strict=True):
        old.update(passed=False, top1=False, closed=False)
        new.update(passed=True, top1=True, closed=True)
    result = decide(baseline, candidate, confirm=True)
    assert result["gate_decision"] == "inconclusive"
    assert result["reason"] == "no_between_family_variation"


def test_repeated_cases_in_one_family_need_a_calibrated_confirmation_test():
    baseline, candidate = panel()
    candidate[1]["family"] = baseline[1]["family"] = "family-0"
    result = decide(baseline, candidate, confirm=True)
    assert result["gate_decision"] == "inconclusive"
    assert result["reason"] == "uncalibrated_repeats"


def native_panel(count=30):
    baseline, candidate = panel(count)
    for row in baseline + candidate:
        row.update(
            suite="aiopslab",
            origin="aiopslab",
            mode="native",
            stage="detection",
            closed=True,
            top1=None,
        )
    return baseline, candidate


def test_native_confirmation_requires_opt_in_and_native_origin():
    old, new = native_panel()
    assert decide(old, new, confirm=True)["reason"] == "development_only_benchmark"
    assert decide(old, new, allow_native=True)["gate_decision"] == "inconclusive"
    report = decide(old, new, confirm=True, allow_native=True)
    assert report["gate_decision"] == "promote"
    assert report["not_applicable"] == ["top1"] and report["missing_metrics"] == []
    assert report["pareto"]["dimensions"] == ["passed", "closed", "steps", "tokens"]
    assert decide(old, new[::-1], confirm=True, allow_native=True) == report
    for row in old + new:
        row["origin"] = "synthetic"
    denied = decide(old, new, confirm=True, allow_native=True)
    assert denied["reason"] == "development_only_benchmark" and denied["p_value"] is None


def test_bonferroni_limits_and_exact_mcnemar_against_independent_draws():
    import numpy as np

    old, new = native_panel(10)
    for i, row in enumerate(new):
        row["passed"] = i < 5
    one = decide(old, new, confirm=True, allow_native=True)
    assert one["gate_decision"] == "promote"
    adjusted = decide(old, new, confirm=True, allow_native=True, confirmation_budget=5, seed=11)
    assert adjusted["iterations"] == 20_000
    assert adjusted["alpha"] == 0.01 and adjusted["one_sided_confidence"] == 0.99
    assert adjusted["exact_mcnemar_p"] == 1 / 32
    assert adjusted["reason"] == "mcnemar_disagrees"
    draws = np.random.default_rng(11).integers(10, size=(20000, 10))
    wins = (draws < 5).sum(axis=1)
    assert adjusted["p_value"] == pytest.approx((1 + int(np.sum(wins == 10))) / 20001)
    assert adjusted["bootstrap"]["passed"]["lower_bound"] == pytest.approx(
        1 - np.quantile(wins, 0.99) / 10
    )
    assert adjusted["minimum_leave_one_out_gain"] == pytest.approx(4 / 9)
    assert list(adjusted["paired_differences"]["passed"].values()) == [1] * 5 + [0] * 5


@pytest.mark.parametrize("metric", ["steps", "tokens"])
def test_corrected_cost_bound_applies_even_if_mean_cost_improves(metric):
    old, new = native_panel()
    for i, row in enumerate(new):
        row[metric] += 1 if i < 10 else -1
    ordinary = decide(old, new, confirm=True, allow_native=True)
    assert ordinary["gate_decision"] == "promote"
    adjusted = decide(old, new, confirm=True, allow_native=True, confirmation_budget=5)
    assert (
        adjusted["bootstrap"][metric]["upper95"] < 0 < adjusted["bootstrap"][metric]["upper_bound"]
    )
    assert adjusted["pareto_rank"] == 1
    assert adjusted["reason"] == metric + "_upper_bound_positive"


def test_required_evidence_and_localization_top1_do_not_disappear_in_mixed_panel():
    old, new = native_panel()
    old[0]["closed"] = new[0]["closed"] = None
    report = decide(old, new, confirm=True, allow_native=True)
    assert report["reason"] == "missing_closure" and report["pareto_rank"] is None
    old[0]["closed"] = new[0]["closed"] = True
    old[0]["stage"] = new[0]["stage"] = "localization"
    assert decide(old, new, confirm=True, allow_native=True)["reason"] == "missing_top1"
    old[0]["top1"], new[0]["top1"] = False, True
    report = decide(old, new, confirm=True, allow_native=True)
    assert report["objectives"]["top1"] == {"baseline": 0, "candidate": 1}
    assert report["paired_differences"]["top1"] == {"family-0": 1}
    new[1]["closed"] = False
    assert decide(old, new, confirm=True, allow_native=True)["reason"] == "closure_regressed"


@pytest.mark.parametrize("budget", [True, 0, -1, 1.5])
def test_reject_invalid_budget(budget):
    with pytest.raises(ValueError, match="gate options"):
        decide(*native_panel(), confirm=True, allow_native=True, confirmation_budget=budget)


def test_no_promotion_with_low_precision_incomplete_cost_or_unsafe_inputs():
    old, new = native_panel()
    assert (
        decide(old, new, confirm=True, allow_native=True, confirmation_budget=1001)["reason"]
        == "insufficient_bootstrap_resolution"
    )
    new[0].pop("tokens")
    assert decide(old, new, confirm=True, allow_native=True)["reason"] == "missing_cost"
    new[0]["tokens"] = 100
    old[0]["unsafe"] = True
    assert decide(old, new, confirm=True, allow_native=True)["gate_decision"] == "reject"
    new[0].pop("unsafe")
    with pytest.raises(ValueError, match="Boolean"):
        decide(old, new, confirm=True, allow_native=True)


def test_native_one_informative_family_cannot_carry_the_confirmation():
    old, new = native_panel(10)
    for i, row in enumerate(new):
        row["passed"] = i == 0
    result = decide(old, new, confirm=True, allow_native=True)
    assert result["minimum_leave_one_out_gain"] == 0
    assert result["reason"] == "leave_one_family_out_nonpositive"
