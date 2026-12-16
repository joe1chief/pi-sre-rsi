import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import gepa
from gepa.core.callbacks import GEPACallback

from . import evaluator, pi
from .assets import (
    GUIDE,
    INCIDENT,
    PLAN,
    RULES,
    SKILL,
    SLOTS,
    append,
    digest,
    dumps,
    load_tree,
    save,
    snapshot,
)


def local_proposal(files: dict, feedback: list[dict]) -> dict:
    rules = json.loads(files[RULES])
    plan = json.loads(files[PLAN])
    failures = {reason for row in feedback for reason in row["failures"]}
    if "missing_fresh_probe" in failures and not rules["requireFreshProbe"]:
        path, content = RULES, dumps({**rules, "requireFreshProbe": True})
        reason = "提交前缺少最新的成功探测。要求写后重新验证。"
    elif "missing_inspection" in failures or len(set(plan)) < len(plan):
        path, content = PLAN, dumps(["read_service", "read_backend", "probe"])
        reason = "补齐端口读数并去掉重复查询。"
    else:
        note = "\n提交前检查最近一次成功探测是在最后一次写入之后。\n"
        path, content = SKILL, files[SKILL].rstrip() + note
        reason = "现有回执未暴露新的机械性缺口。只试验复验提示，不预期脚本策略会改善。"
        if note.strip() in files[SKILL]:
            raise ValueError("offline proposal policy exhausted")
    return {
        "path": path,
        "content": content,
        "rationale": reason,
        "risk": "可能增加工具调用或提示词长度。",
    }


class Search(GEPACallback):
    def __init__(
        self,
        root: Path,
        pool: ProcessPoolExecutor,
        tasks: list[dict],
        model: str,
        proposer: str | None,
    ):
        self.root = root
        self.pool = pool
        self.tasks = tasks
        self.model = model
        self.proposer = proposer
        self.indices = {0: "gen_000"}
        self.completed = 0
        self.folder = None
        self.parent = None
        self.history = []

    def begin(self, gen: str, parent: str | None) -> None:
        folder = self.root / gen
        folder.mkdir()
        self.folder = folder
        self.parent = parent
        self.proposed = False
        self.metrics = None
        self.recorded = False
        self.trace = folder / "proposer_trace.jsonl"
        (folder / "eval_traces").mkdir()
        append(self.trace, {"event": "start", "gen": gen, "parent_id": parent})
        self.base = load_tree(self.root / parent / "harness_snapshot") if parent else {}
        if parent:
            audit = json.loads((self.root / parent / "audit.json").read_text())
            if not audit["allowed"] or audit["snapshot_hash"] != digest(self.base):
                raise ValueError("parent snapshot changed")

    def prepare(self, files: dict) -> None:
        self.snapshot_hash = snapshot(self.folder, files, self.base, self.tasks)
        self.proposed = True

    def batch(
        self, phase: str, files: dict, batch: list[dict], confirm: bool = False
    ) -> list[dict]:
        if sorted(map(digest, batch)) != sorted(map(digest, self.tasks)):
            raise ValueError("expected the full development panel")
        expected = digest(self.base) if phase == "parent" else self.snapshot_hash
        if digest(files) != expected:
            raise ValueError("GEPA candidate differs from audited files")
        source = self.root / self.parent if phase == "parent" else self.folder
        dest = self.folder / "eval_traces" / phase
        rows = self.pool.submit(
            evaluator.assess, source, dest, batch, self.model, expected
        ).result()
        if phase in ("seed", "candidate"):
            self.metrics = self.pool.submit(
                evaluator.finish, self.folder, phase, self.parent, confirm
            ).result()
        return rows

    def record(self, event: str, accepted: bool | None) -> None:
        if self.recorded:
            raise ValueError("duplicate lineage record")
        metrics = self.metrics
        row = {
            k: metrics.get(k)
            for k in (
                "gen",
                "parent_id",
                "gate_decision",
                "reason",
                "p_value",
                "pareto_rank",
                "suite",
                "mode",
                "origin",
                "top1",
                "evidence_closure",
                "step_num",
                "tokens",
                "passed",
                "total",
            )
        }
        row.update(
            event=event,
            gepa_accepted=accepted,
            observed_rank=metrics.get("pareto", {}).get("observed_rank"),
            exploratory_p=metrics.get("bootstrap", {}).get("passed", {}).get("one_sided_p"),
        )
        append(self.root / "lineage.jsonl", row)
        self.recorded = True
        self.completed += 1
        score = f"{row['passed']}/{row['total']}" if row["total"] else "unscored"
        print(row["gen"], score, row["gate_decision"], row["reason"] or "", flush=True)
        self.history.append(
            {
                **{
                    k: row[k]
                    for k in ("gen", "parent_id", "gate_decision", "passed", "total", "step_num")
                },
                "changed": json.loads((self.folder / "audit.json").read_text())["changed"]
                if event != "error"
                else [],
            }
        )

    def fail(self, exc: Exception) -> None:
        if not self.folder or self.recorded:
            return
        audit = self.folder / "audit.json"
        rejected = audit.exists() and not json.loads(audit.read_text())["allowed"]
        reason = type(exc).__name__ if isinstance(exc, OSError) else str(exc)[:400]
        self.metrics = {
            "gen": self.folder.name,
            "parent_id": self.parent,
            "gate_decision": "reject" if rejected else "incomplete",
            "suite": self.tasks[0].get("suite", "local-route"),
            "mode": self.tasks[0].get("mode", "local"),
            "reason": reason,
        }
        save(self.folder / "gate_metrics.json", self.metrics)
        self.record("error", False)

    def evaluate(self, batch, candidate, capture_traces=False):
        if not self.parent:
            phase = "seed"
        elif self.metrics is not None:
            phase = "validation"
        else:
            phase = "candidate" if self.proposed else "parent"
        rows = self.batch(phase, candidate, batch)
        feedback = [
            {
                key: r[key]
                for key in (
                    "attempt_id",
                    "failures",
                    "actions",
                    "steps",
                    "findings",
                    "milestone_coverage",
                )
                if r.get(key) is not None
            }
            for r in rows
        ]
        return gepa.EvaluationBatch(
            outputs=feedback,
            scores=[float(r["passed"]) for r in rows],
            trajectories=feedback if capture_traces else None,
        )

    def make_reflective_dataset(self, candidate, eval_batch, components_to_update):
        return {key: eval_batch.trajectories for key in components_to_update}

    def propose_new_texts(self, candidate, reflective_dataset, components_to_update):
        feedback = reflective_dataset[components_to_update[0]]
        active = (
            (GUIDE, INCIDENT, RULES)
            if "suite" in self.tasks[0]
            else tuple(s for s in SLOTS if s not in {GUIDE, INCIDENT})
        )
        context = {
            "assets": {s: candidate[s] for s in active},
            "feedback": feedback,
            "history": self.history[-8:],
        }
        append(
            self.trace,
            {
                "event": "feedback",
                "parent_hash": digest(candidate),
                "feedback": feedback,
                "history": context["history"],
                "proposer": self.proposer or "local-rule",
            },
        )
        if not self.proposer and INCIDENT in active:
            notes = [
                "提交之前核对当前阶段和证据是否匹配。",
                "写入前先记录变更对象和预期状态，完成后重新查询同一对象。",
                "优先选择能排除备选原因的观测。",
            ]
            note = next((n for n in notes if n not in candidate[INCIDENT]), None)
            if not note:
                raise ValueError("offline proposal policy exhausted")
            change = {
                "path": INCIDENT,
                "content": candidate[INCIDENT].rstrip() + "\n" + note + "\n",
                "rationale": "试验一次现场诊断提示的影响。",
                "risk": "脚本策略无法衡量提示效果。",
            }
        else:
            change = (
                pi.propose(self.proposer, context)
                if self.proposer
                else local_proposal(candidate, feedback)
            )
        if not isinstance(change, dict) or not all(
            isinstance(change.get(k), str) for k in ("path", "content", "rationale", "risk")
        ):
            raise ValueError("proposer must supply path, content, rationale and risk")
        append(
            self.trace,
            {
                "event": "proposal",
                **{k: change[k] for k in ("path", "content", "rationale", "risk")},
            },
        )
        path = change["path"]
        if path not in active or path not in components_to_update:
            save(self.folder / "audit.json", {"allowed": False, "reason": "outside GEPA slots"})
            raise ValueError("outside GEPA slots")
        self.prepare({**candidate, path: change["content"]})
        return {path: change["content"]}

    def on_candidate_selected(self, event):
        self.begin(f"gen_{event['iteration']:03d}", self.indices[event["candidate_idx"]])

    def on_valset_evaluated(self, event):
        if event["iteration"] == 0:
            self.record("on_valset_evaluated", None)

    def on_candidate_accepted(self, event):
        self.indices[event["new_candidate_idx"]] = self.folder.name

    def on_error(self, event):
        self.metrics = None

    def on_iteration_end(self, event):
        if self.metrics and self.metrics.get("gate_decision") not in ("baseline", "incomplete"):
            self.record("on_iteration_end", event["proposal_accepted"])

    def should_accept(self, proposal, state):
        return self.metrics["gate_decision"] != "reject" and sum(
            proposal.subsample_scores_after
        ) > sum(proposal.subsample_scores_before)

    def optimize(self, files: dict, rounds: int) -> None:
        self.begin("gen_000", None)
        self.prepare(files)
        gepa.optimize(
            seed_candidate=files,
            trainset=self.tasks,
            valset=self.tasks,
            adapter=self,
            callbacks=[self],
            module_selector="all",
            candidate_selection_strategy="pareto",
            acceptance_criterion=self,
            skip_perfect_score=False,
            reflection_minibatch_size=len(self.tasks),
            use_merge=False,
            cache_evaluation=False,
            seed=42,
            raise_on_exception=True,
            max_metric_calls=len(self.tasks) * (1 + rounds * 3),
            stop_callbacks=lambda state: state.i + 1 >= rounds,
        )
        if self.completed != rounds + 1:
            raise RuntimeError("GEPA callback or evaluation missing")
