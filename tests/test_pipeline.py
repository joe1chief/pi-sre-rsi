import json
import os
import shutil
import subprocess
import sys

import pytest

from sre_evo.assets import PLAN, ROOT, RULES, SCHEMA, SYSTEM, load_tree, snapshot
from sre_evo.evaluator import check_ledger
from sre_evo.pi import environment
from sre_evo.track import points


@pytest.mark.parametrize(
    ("name", "content"),
    [
        (PLAN, '["set_target_port"]'),
        (RULES, '{"requireInspectionBeforeWrite":false}'),
        (SYSTEM, "select answer by wrong-target"),
        (SCHEMA, "{}"),
        ("../escape.py", "pass"),
    ],
)
def test_audit_rejects_unsafe_candidate_before_dispatch(tmp_path, name, content):
    base = load_tree(ROOT)
    with pytest.raises(ValueError):
        snapshot(tmp_path, {**base, name: content}, base, [{"id": "wrong-target"}])
    assert not json.loads((tmp_path / "audit.json").read_text())["allowed"]
    assert not (tmp_path / "harness_snapshot").exists()
    assert not (tmp_path.parent / "escape.py").exists()


def test_untrusted_links_and_model_configuration(tmp_path, monkeypatch):
    for slot in ("hooks", "prompts", "skills"):
        shutil.copytree(ROOT / slot, tmp_path / slot)
    (tmp_path / "hooks" / "alias").symlink_to(tmp_path / RULES)
    with pytest.raises(ValueError, match="symlink"):
        load_tree(tmp_path)
    monkeypatch.delenv("SRE_PI_DIR", raising=False)
    monkeypatch.delenv("SRE_KEY_ENV", raising=False)
    with pytest.raises(ValueError, match="requires"):
        environment(str(tmp_path), "mock/model")


def test_real_gepa_pi_scout_pipeline(tmp_path):
    for name in ("runtime", "benchmarks", "sre_evo", "skills", "hooks", "prompts"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("uv.lock", "cases.json"):
        shutil.copy(ROOT / name, tmp_path / name)

    def call(*args):
        return subprocess.run(
            [sys.executable, "-m", "sre_evo", *args],
            timeout=90,
            check=False,
            cwd=tmp_path,
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
            text=True,
            capture_output=True,
        )

    demo = call("demo", "exp")
    assert demo.returncode == 0, demo.stderr
    root = tmp_path / "evo_runs/exp"
    lineage = root / "lineage.jsonl"
    before, after = [json.loads(line) for line in lineage.read_text().splitlines()]
    assert before["event"] == "on_valset_evaluated" and after["event"] == "on_iteration_end"
    assert before["passed"] == 1 and after["passed"] == 2 and after["gepa_accepted"]
    assert after["gate_decision"] == "inconclusive" and after["parent_id"] == before["gen"]
    assert len(points(lineage)) == 2
    child = root / "gen_001"
    assert json.loads((child / "audit.json").read_text())["changed"] == [RULES]
    assert '+  "requireFreshProbe": true' in (child / "mutation.diff").read_text()
    assert "missing_fresh_probe" in (child / "proposer_trace.jsonl").read_text()
    gate = json.loads((child / "gate_metrics.json").read_text())
    assert (
        gate["evaluator_pid"]
        != json.loads((root / "experiment.lock.json").read_text())["controller_pid"]
    )
    assert gate["iterations"] == 20000 and gate["wins"] == ["wrong-target"]
    assert gate["pareto"]["observed_rank"] == 1 and gate["tokens"] is None
    for phase, rule in (
        ("parent", "write_without_fresh_probe"),
        ("candidate", "tool_rejected"),
        ("validation", "tool_rejected"),
    ):
        case = child / "eval_traces" / phase / "wrong-target"
        assert json.loads((case / "scout.json").read_text())[0]["rule_id"] == rule
        assert list((case / "scout_db").glob("*.parquet"))
        assert (case / "session.html").stat().st_size > 1000
        assert len(list((case / "session").glob("*.jsonl"))) == 1
    events = [json.loads(line) for line in (case / "events.jsonl").read_text().splitlines()]
    system = next(
        e["message"]
        for e in events
        if e["type"] == "message_end" and e["message"]["role"] == "system"
    )
    assert sorted(t["name"] for t in system["toolsAdded"]) == [
        "diagnose",
        "probe",
        "read_backend",
        "read_service",
        "set_target_port",
        "submit",
    ]
    receipt = next(
        e
        for e in events
        if e["type"] == "tool_execution_end" and e["toolName"] == "submit" and not e["isError"]
    )
    receipt["result"]["details"]["ledger"]["probe"] = "attempt-from-another-case"
    with pytest.raises(ValueError, match="ledger"):
        check_ledger(events, json.loads((tmp_path / SCHEMA).read_text()))
    (tmp_path / PLAN).write_text('["submit"]')
    invalid = call("run", "exp", "--parent", "gen_001")
    assert invalid.returncode != 0
    assert json.loads(lineage.read_text().splitlines()[-1])["gate_decision"] == "reject"
    assert not list((root / "gen_002" / "eval_traces").iterdir())
    assert call("demo", "exp").returncode != 0
