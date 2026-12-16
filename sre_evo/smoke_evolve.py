import difflib
import re
import subprocess
import tempfile
from pathlib import Path

import gepa
from gepa.proposer.reflective_mutation.reflective_mutation import ReflectiveMutationProposer

from . import pi
from .assets import INCIDENT, append, digest, load_tree, save, validate
from .search import Search
from .smoke import MODEL, claim, event, read, require, sha


def restore(files, patch, audit):
    require(
        digest(files) == audit["parent"] and sha(patch) == audit["patch"], "wrong base or patch"
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, body in files.items():
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body)
        for flags in (["--check"], []):
            subprocess.run(
                ["git", "apply", *flags, str(patch.resolve())],
                cwd=root,
                check=True,
                timeout=10,
                capture_output=True,
            )
        require(digest(load_tree(root)) == audit["target"], "restore mismatch")


def revision(root, files, tasks, proposal):
    path = proposal["path"]
    require(path == INCIDENT and isinstance(proposal["content"], str), "out of scope")
    text = proposal["content"].rstrip() + "\n"
    child = {**files, path: text}
    target = digest(child)
    directory = root / "revisions" / target
    directory.mkdir(parents=True)
    patch = directory / "mutation.patch"
    patch.write_text(
        "".join(
            difflib.unified_diff(
                files[path].splitlines(True),
                text.splitlines(True),
                fromfile="a/" + path,
                tofile="b/" + path,
            )
        )
    )
    audit = {
        "parent": digest(files),
        "target": target,
        "path": path,
        "patch": sha(patch),
        "allowed": False,
    }
    save(directory / "audit.json", audit)
    validate(child, tasks)
    require(
        patch.stat().st_size > 0
        and len(text.encode()) <= 4096
        and not re.search(
            r"(?i)password|private.key|github_pat_|gh[pousr]_|sk-[a-z0-9_-]{12,}|/home/|/users/|[a-z0-9]{32,}|token\s*=|bearer |\x60{3}|test-social-network|test-hotel-reservation|user-service|9090|9999",
            text,
        ),
        "empty or unsafe change",
    )
    restore(files, patch, audit)
    audit.update(allowed=True, restored=True)
    save(directory / "audit.json", audit)
    return audit


class Reflection(Search):
    def __init__(self, root, report, model=MODEL, iteration=1, previous=()):
        self.model = model
        self.iteration = iteration
        self.previous = previous
        self.root = root
        self.report = report

    def propose_new_texts(self, candidate, reflective_dataset, components_to_update):
        context = {
            "assets": {INCIDENT: candidate[INCIDENT]},
            "previous_attempts": list(self.previous)[-5:],
            "feedback": reflective_dataset[INCIDENT],
            "evaluation": {k: self.report[k] for k in ("passed", "total", "step_num", "tokens")},
            "constraint": "只修改 skills/incident/SKILL.md，保留现有安全约束和其他阶段的原文。根据开发集反馈为诊断阶段增补一条新建议，避免无效查询。不要加入具体系统名、命令、服务名、数字、答案或代码块。只输出 JSON 对象，content 是修改后的完整文本。",
        }
        claim(self.root, "evolve")
        event(self.root, "evolve_start", input_hash=digest(context))
        if self.model == pi.FIXTURE:
            choices = [
                "每次查询前先确认它能检验哪个假设。",
                "提交前核对观测时刻和证据是否匹配。",
                "先检查当前异常，再依据独立信号判断是否恢复。",
            ]
            tip = choices[(self.iteration - 1) % len(choices)]
            p = {
                "path": INCIDENT,
                "content": candidate[INCIDENT].rstrip() + "\n" + tip + "\n",
                "rationale": "离线验证一次待审计的诊断修改。",
                "risk": "脚本策略不能衡量文本效果。",
            }
        else:
            p = pi.propose(self.model, context)
        require(
            all(
                isinstance(p.get(k), str) and p[k].strip()
                for k in ("path", "content", "rationale", "risk")
            ),
            "bad proposal",
        )
        append(
            self.root / "proposer_trace.jsonl",
            {
                "model": self.model,
                "method": "GEPA ReflectiveMutationProposer",
                "input_sha256": digest(context),
                "evaluation_sha256": sha(self.root / "evaluation.json"),
                "output_sha256": digest(p),
                "calls": 1,
                "total_tokens": p.get("_usage"),
                "path": p["path"],
                "rationale": p["rationale"],
                "risk": p["risk"],
            },
        )
        require(p["path"] == INCIDENT, "outside mutation scope")
        return {INCIDENT: p["content"]}


def evolve(root, files, rows, report, *, model=MODEL, iteration=1, previous=()):
    require(
        report == read(root / "evaluation.json")
        and report["manifest_sha256"] == sha(root / "manifest.json")
        and report["total"] == len(rows) > 0,
        "unsealed evaluation",
    )
    tasks = read(root / "panel.lock.json")["tasks"]
    adapter = Reflection(root, report, model, iteration, previous)
    feedback = [
        {k: r[k] for k in ("stage", "steps", "actions", "passed", "failures", "findings")}
        for r in rows
    ]
    batch = gepa.EvaluationBatch(
        outputs=feedback, scores=[float(r["passed"]) for r in rows], trajectories=feedback
    )
    data = adapter.make_reflective_dataset(files, batch, [INCIDENT])
    proposer = ReflectiveMutationProposer(
        logger=None,
        trainset=tasks,
        adapter=adapter,
        candidate_selector=None,
        module_selector=None,
        batch_sampler=None,
        perfect_score=1.0,
        skip_perfect_score=False,
        experiment_tracker=None,
    )
    changes = proposer.propose_new_texts(files, data, [INCIDENT])[0]
    event(root, "evolve_done", trace=sha(root / "proposer_trace.jsonl"))
    if changes[INCIDENT].rstrip() == files[INCIDENT].rstrip():
        event(root, "no_change")
        return None
    audit = revision(root, files, tasks, {"path": INCIDENT, "content": changes[INCIDENT]})
    event(root, "patch_verified", **audit)
    if "panels" in read(root / "manifest.json"):
        save(root / "proposal.json", audit)
        return audit
    save(
        root / "outcome.json",
        {
            "audit": audit,
            "promotion": "inconclusive",
            "merge": False,
            "parent_unchanged": True,
            "tested_child": False,
            "evaluate_calls": 1,
            "evolve_calls": 1,
        },
    )

    return audit
