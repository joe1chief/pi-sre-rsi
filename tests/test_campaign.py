import json
import shutil

import pytest

from sre_evo import campaign, panels, pi
from sre_evo.assets import INCIDENT, ROOT, digest, save
from sre_evo.gates import decide
from sre_evo.revisions import Revisions
from sre_evo.smoke import MODEL, read, sha
from sre_evo.smoke_evolve import revision


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "controller"
    path.mkdir()
    for key in ("skills", "prompts", "hooks"):
        shutil.copytree(ROOT / key, path / key)
    git = Revisions(path)
    git.git("init", "-q", "-b", "main")
    git.git("add", "skills", "prompts", "hooks")
    git.git("commit", "-qm", "initial")
    return git


class Service:
    def __init__(self, repo):
        self.repo = repo
        self.main = repo.head()
        self.pulls = []

    def current(self):
        return self.main

    def open(self, base, head, branch, summary):
        assert base == self.main
        assert self.repo.git("rev-parse", head + "^").strip() == base
        self.pulls.append((base, head, branch, summary))
        return {"base": base, "head": head, "branch": branch, "number": len(self.pulls)}

    def finish(self, pr, approve, summary):
        assert pr["base"] == self.main
        if not approve:
            return None
        self.main = self.repo.git(
            "commit-tree",
            self.repo.tree(pr["head"]),
            "-p",
            self.main,
            "-p",
            pr["head"],
            "-m",
            "isolated merge",
        ).strip()
        return self.main


def cases(group, count):
    return [
        {
            "suite": "aiopslab",
            "mode": "native",
            "stage": "detection",
            "id": f"{group}-case-{i}",
            "family": f"{group}-family-{i}",
        }
        for i in range(count)
    ]


def test_splits_and_reservation(tmp_path):
    dev, confirm, final = cases("dev", 2), cases("holdout", 10), cases("final", 2)
    panels.check_split(dev, [confirm], final)
    for bad in [confirm[:9], [dev[0]] + confirm[1:], confirm + [dict(confirm[0], id="variant")]]:
        with pytest.raises(ValueError):
            panels.check_split(dev, [bad], final)
    with pytest.raises(ValueError, match="leakage"):
        panels.check_split(dev, [confirm, confirm], final)
    frozen = {"development": dev, "comparisons": [confirm], "final": final}
    campaign.reserve(tmp_path / "first", frozen)
    with pytest.raises(ValueError, match="previously exposed"):
        campaign.reserve(tmp_path / "second", frozen)


def test_unapproved_panels_block_before_dispatch():
    dry = read(ROOT / "examples/vm-dry.json")
    assert campaign.freeze(dry)["episode_limit"] == 12
    smoke = read(ROOT / "examples/vm-native.json")
    assert campaign.freeze(smoke)["episode_limit"] == 6
    for config in [
        {**dry, "mode": "smoke"},
        {**smoke, "mode": "dry-run"},
        {**smoke, "rounds": 0},
        {**smoke, "workers": True},
        {**dry, "mode": "formal", "confirmations": [], "final": dry["development"]},
        {
            **smoke,
            "mode": "formal",
            "confirmations": [smoke["development"]],
            "final": smoke["development"],
        },
    ]:
        with pytest.raises(ValueError):
            campaign.freeze(config)


def test_git_roundtrip_and_wrong_base(repo, tmp_path):
    ref = repo.head()
    original = repo.assets(ref)
    change = {"path": INCIDENT, "content": original[INCIDENT] + "复核观测。\n"}
    audit = revision(tmp_path, original, [], change)
    patch = next(tmp_path.rglob("mutation.patch"))
    head = repo.candidate(ref, patch, audit, "trial")
    assert repo.head() == ref and digest(repo.assets(head)) == audit["target"]
    assert not repo.git("status", "--porcelain")
    with pytest.raises(ValueError, match="audit mismatch"):
        repo.candidate(head, patch, audit, "wrong")
    patch.write_text(patch.read_text() + "\n")
    with pytest.raises(ValueError, match="audit mismatch"):
        repo.candidate(ref, patch, audit, "tampered")


def test_missing_attempt_cannot_evaluate(tmp_path, repo, monkeypatch):
    def broken(*args):
        raise RuntimeError("missing receipt")

    monkeypatch.setattr(panels, "_attempt", broken)
    folder = tmp_path / "trial"
    with pytest.raises(RuntimeError, match="missing receipt"):
        panels.evaluate(
            folder,
            panels.select(read(ROOT / "examples/vm-dry.json")["development"]),
            repo.assets(repo.head()),
            pi.FIXTURE,
            2,
        )
    assert not (folder / "manifest.json").exists() and not (folder / "evaluate.started").exists()


@pytest.mark.parametrize(
    "condition", ["approve", "reject", "rollback", "timeout", "tamper", "conflict"]
)
def test_campaign_uses_merged_git_tree_or_stops(tmp_path, monkeypatch, repo, condition):
    root = tmp_path / "runs" / "integration"
    root.mkdir(parents=True)
    save(root / "campaign.json", {})
    config = {"mode": "formal", "seed": 1, "workers": 2}
    frozen = {
        "development": cases("dev", 2),
        "comparisons": [cases("first", 10), cases("second", 10)],
        "confirmation_budget": 2,
        "final": cases("final", 1),
    }
    panels.check_split(frozen["development"], frozen["comparisons"], frozen["final"])
    service = Service(repo)
    loaded = []
    original = repo.head()

    def simulate(
        path, tasks, parent, model, workers, *, candidate=None, confirm=False, budget=1, seed=42
    ):
        assert model == MODEL
        path.mkdir()
        save(path / "panel.lock.json", {"tasks": tasks})
        save(path / "manifest.json", {"files": {"panel.lock.json": sha(path / "panel.lock.json")}})
        report = {
            "revision": digest(candidate or parent),
            "manifest_sha256": sha(path / "manifest.json"),
            "unsafe_count": 0,
            "total": len(tasks),
            "passed": len(tasks),
            "tokens": 400,
            "step_num": 3,
        }
        if path.name == "post_merge":
            if condition == "rollback":
                report["passed"] = 0
            if condition == "conflict":
                service.main = original
                raise RuntimeError("changed remote")
        elif candidate is None:
            loaded.append(digest(parent))
            (path / "eval_traces/development").mkdir(parents=True)
            save(
                path / "eval_traces/development/scores.json",
                [
                    dict(t, passed=True, steps=3, actions=[], failures=[], findings=[])
                    for t in tasks
                ],
            )
        else:
            assert budget == 2 and confirm
            old = [
                dict(
                    t,
                    origin="aiopslab",
                    unsafe=False,
                    steps=3,
                    tokens=400,
                    passed=i < 2,
                    top1=None,
                    closed=True,
                )
                for i, t in enumerate(tasks)
            ]
            new = [dict(row, passed=condition != "reject") for row in old]
            gate = decide(
                old, new, confirm=confirm, confirmation_budget=budget, seed=seed, allow_native=True
            )
            report.update(gate, scope="confirmation", mode="native", parent_id=digest(parent))
            if condition == "tamper":
                save(path / "panel.lock.json", {})
        save(path / "evaluation.json", report)
        save(path / "gate_metrics.json", report)
        return report

    def propose(model, context):
        assert not any(
            word in json.dumps(context) for word in ("first-case", "second-case", "final-case")
        )
        return {
            "path": INCIDENT,
            "content": context["assets"][INCIDENT] + f"复核观测{'。' * len(loaded)}\n",
            "rationale": "复核",
            "risk": "增加成本",
        }

    monkeypatch.setattr(panels, "evaluate", simulate)
    monkeypatch.setattr(pi, "propose", propose)
    if condition == "timeout":

        def timeout(*args):
            raise TimeoutError("merge state unknown")

        monkeypatch.setattr(service, "finish", timeout)

    def run():
        return campaign.iterate(root, config, frozen, repo, original, MODEL, service)

    if condition in {"rollback", "timeout", "tamper", "conflict"}:
        with pytest.raises((TimeoutError, ValueError)):
            run()
        assert len(loaded) == 1
        assert (root.parent / "publication.pending").exists() == (
            condition in {"timeout", "conflict"}
        )
        if condition == "rollback":
            assert len(service.pulls) == 2 and service.main != original
            assert repo.tree(service.main) == repo.tree(original)
        if condition == "timeout":
            assert len(service.pulls) == 1
        if condition == "tamper":
            assert not service.pulls
        return
    result = run()
    first = read(root / "round_001/outcome.json")
    assert len(service.pulls) == len(loaded) == 2 and service.main == result
    assert repo.head() == original and not repo.git("status", "--porcelain")
    assert read(root / "round_002/round.json")["base_sha"] == first["next_base"]
    assert loaded[1] == first["next_revision"]
    if condition == "approve":
        assert loaded[0] != loaded[1] and loaded[1] == first["revision"]
        assert first["next_base"] not in {first["candidate"], original}
        assert repo.tree(first["next_base"]) == repo.tree(first["candidate"])
    else:
        assert loaded[0] == loaded[1] and result == original and first["gate_decision"] == "reject"
