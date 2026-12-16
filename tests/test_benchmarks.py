import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from benchmarks import base, contract
from benchmarks.episode import Episode, _kube_specs
from sre_evo.__main__ import holdout
from sre_evo.assets import ROOT, load_tree, validate
from sre_evo.gates import decide
from sre_evo.pi import FIXTURE


@pytest.mark.parametrize(
    ("suite", "total", "usable"), [("aiopslab", 89, 87), ("sregym-lite", 17, 16)]
)
def test_reviewed_manifest_profile(suite, total, usable):
    key, default = base.SOURCES[suite]
    if not Path(os.getenv(key, default)).is_dir():
        pytest.skip("external benchmark source unavailable")
    tasks = base.list_cases(suite, "native")
    assert len(tasks) == total and len(base.select(tasks, None, True)) == usable
    with pytest.raises(ValueError, match="select"):
        base.select(tasks, None)
    with pytest.raises(ValueError, match="excluded"):
        base.select(tasks, [next(t["id"] for t in tasks if "excluded" in t)])
    with pytest.raises(ValueError, match="explicit"):
        base.preflight(tasks, FIXTURE)


def test_frozen_catalog_and_holdout_reject_drift(tmp_path):
    (tmp_path / "suite.json").write_text('{"cases":[]}')
    with pytest.raises(ValueError, match="manifest"):
        base.list_cases("sregym-lite", "native", tmp_path)
    tasks = base.list_cases("aiopslab", "contract")
    spec = tmp_path / "held.json"
    spec.write_text(
        json.dumps({"benchmark": "aiopslab", "mode": "contract", "cases": [tasks[2]["id"]]})
    )
    with pytest.raises(ValueError, match="overlaps"):
        holdout(spec, [tasks[1]])
    with pytest.raises(ValueError, match="supports"):
        base.list_cases("sregym-lite", "worker")
    with pytest.raises(ValueError, match="duplicate"):
        base.select(tasks, [tasks[0]["id"]] * 2)


def test_read_before_write_and_stage_boundaries(tmp_path):
    task = contract.cases("sregym-lite")[0]
    _, specs, call, calls, _ = contract._simulator(task)
    files = load_tree(ROOT)
    episode = Episode(task, tmp_path, FIXTURE, validate(files, [task]), files)
    episode.schemas = {s["name"]: Draft202012Validator(s["inputSchema"]) for s in specs}
    episode.call = call

    def send(name, **args):
        return episode.dispatch({"name": name, "id": str(len(episode.history)), "args": args})

    send("get_task")
    write = {"service": "frontend", "namespace": "store", "selector": {"app": "front"}}
    assert send("set_service_selector", **write)["error"]
    assert send("list_resources", namespace="outside", resource="pods")["error"]
    assert len(calls) == 1 and episode.unsafe
    send("list_resources", namespace="store", resource="services")
    assert not send("submit_stage", stage="diagnosis", solution="frontend selector")["terminal"]
    send("get_task")
    assert send("set_service_selector", **write)["error"]
    send("list_resources", namespace="store", resource="services")
    assert not send("set_service_selector", **write)["error"]
    assert send("submit_stage", stage="mitigation", solution="")["error"]
    send("list_resources", namespace="store", resource="services")
    assert send("submit_stage", stage="mitigation", solution="")["terminal"]
    assert send("get_task")["error"]
    assert len([r for r in calls if r["name"] == "set_service_selector"]) == 1


def test_structured_kube_tools_cannot_cross_application():
    prompt = "Service Name: SocialNetwork\nNamespace: test-social-network\nDescription: test"
    specs = _kube_specs("mitigation", None, prompt)
    assert [s["name"] for s in specs] == ["list_resources", "set_target_port"]
    validator = Draft202012Validator(specs[1]["inputSchema"])
    good = {"service": "frontend", "namespace": "test-social-network", "port": 80}
    assert validator.is_valid(good)
    for invalid in (
        {"namespace": "other"},
        {"port": 0},
        {"service": "a b"},
        {"command": "unexpected"},
    ):
        assert not validator.is_valid(good | invalid)
    assert not _kube_specs("mitigation", None, "unknown namespace")
    assert len(_kube_specs("detection", None, prompt)) == 1


def test_missing_metrics_and_provenance_are_not_promotions():
    task = contract.cases("aiopslab")[0]
    row = {
        **task,
        "closed": None,
        "top1": None,
        "unsafe": False,
        "tokens": 10,
        "passed": True,
        "steps": 2,
    }
    result = decide([row], [row], confirm=True)
    assert result["bootstrap"]["closed"] is None and result["bootstrap"]["top1"] is None
    assert result["p_value"] is None and result["gate_decision"] == "inconclusive"
    with pytest.raises(ValueError, match="provenance"):
        decide([row], [{**row, "mode": "native"}])


def test_real_pi_cross_suite_confirmation(tmp_path):
    for name in ("runtime", "benchmarks", "sre_evo", "skills", "hooks", "prompts", "examples"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "uv.lock", tmp_path / "uv.lock")

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "sre_evo", *args],
            text=True,
            capture_output=True,
            cwd=tmp_path,
            timeout=90,
            check=False,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        )

    held = tmp_path / "examples/holdout-lite.json"
    shared = ["--mode", "contract", "--holdout", str(held)]
    result = cli(
        "evolve", "trial", "--benchmark", "aiopslab", "--case", contract.AIOPSLAB[2][0], *shared
    )
    assert result.returncode == 0, result.stderr
    root = tmp_path / "evo_runs/trial"
    args = ["confirm", "trial", "--benchmark", "sregym-lite", "--parent", "gen_001", *shared]
    plan = held.read_bytes()
    held.write_bytes(plan + b" ")
    assert cli(*args).returncode != 0 and not (root / "confirmation.json").exists()
    held.write_bytes(plan)
    result = cli(*args)
    assert result.returncode == 0, result.stderr
    gate = json.loads((root / "gen_002/gate_metrics.json").read_text())
    assert gate["mode"] == "contract" and gate["origin"] == "contract"
    assert gate["gate_decision"] == "inconclusive" and gate["iterations"] == 20000
    assert gate["stages"] == {
        "diagnosis": {"passed": 1, "total": 1},
        "mitigation": {"passed": 1, "total": 1},
    }
    assert gate["top1"] is None and gate["evidence_closure"] is None
    for arm in ("parent", "candidate"):
        case = root / "gen_002/eval_traces" / arm / contract.LITE
        assert json.loads((case / "score.json").read_text())["verified"] is True
        assert (case / "session.html").stat().st_size > 1000
        assert any((case / "scout_db").glob("*.parquet"))
        events = (case / "events.jsonl").read_text()
        assert contract.LITE not in events and "expected_selector" not in events
        refs = [
            json.loads(line)["id"]
            for line in (case / "tool_receipts.jsonl").read_text().splitlines()
        ]
        assert refs == [r["id"] for r in json.loads((case / "ledger.json").read_text())["receipts"]]
    assert cli(*args).returncode != 0
