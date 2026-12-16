import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

from . import assets, pi
from .smoke import (
    CASES,
    MODEL,
    PLAN,
    ROOT,
    TOOLS,
    VM,
    check_site,
    event,
    panel,
    read,
    require,
    sha,
    source_hashes,
)


def approved_plan(root: Path) -> dict:
    directory = VM / "plan"
    manifest = directory / "pi-sre-plan-manifest.json"
    require(not manifest.is_symlink() and sha(manifest) == PLAN, "plan manifest changed")
    plan = read(manifest)
    files = plan["files"]
    require(len(files) == 5, "incomplete frozen plan")
    for name, info in files.items():
        path = directory / name
        require(
            path.resolve().parent == directory
            and not path.is_symlink()
            and path.stat().st_size == info["bytes"]
            and sha(path) == info["sha256"],
            f"plan artifact mismatch: {name}",
        )
    approval = read(root / "approval.json")
    require(
        approval.get("approved") is True
        and approval.get("manifest_sha256") == PLAN
        and isinstance(approval.get("approval_ref"), str)
        and approval["approval_ref"].strip(),
        "missing approval for frozen plan",
    )
    return {
        "campaign_id": root.name,
        "run_directory": str(root),
        "scope": "smoke",
        "plan_version": plan["plan_version"],
        "plan_sha256": files["pi-sre-harness-evolution.md"]["sha256"],
        "checklist_sha256": files["pi-sre-execution-checklist.md"]["sha256"],
        "manifest_sha256": PLAN,
        "files": files,
        "approval_ref": approval["approval_ref"],
        "approval_sha256": sha(root / "approval.json"),
        "publish": False,
        "promote": False,
    }


def inventory() -> dict:
    fields = '{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Label "io.x-k8s.kind.cluster"}}'
    rows = subprocess.check_output(
        ["docker", "ps", "-a", "--no-trunc", "--format", fields], text=True, timeout=20
    )
    items = {}
    for row in rows.splitlines():
        identifier, name, state, cluster = row.split("\t")
        items[name] = {"id": identifier, "state": state, "kind": cluster}
    return items


def lane(slot: str, containers: dict) -> dict:
    directory = VM / "infra" / slot
    cluster = f"rsi-smk-{slot}"
    context = f"kind-{cluster}"
    node = f"{cluster}-control-plane"
    ready = directory / "ready.log"
    log = ready.read_text()
    require(
        log.splitlines()[-1] == f"READY {cluster}"
        and f"node/{node} condition met" in log
        and "deathstarbench/wrk2-client:latest" in log,
        f"readiness receipt missing: {slot}",
    )
    container = containers[node]
    require(
        container["id"] == (directory / "container.id").read_text().strip()
        and container["kind"] == cluster
        and container["state"] == "running",
        f"container mismatch: {slot}",
    )
    config = directory / "kubeconfig"
    home = directory / "home"
    require(
        config.resolve(strict=True) == config and (home / ".kube/config").resolve() == config,
        f"invalid private configuration: {slot}",
    )
    env = dict(os.environ, HOME=str(home), KUBECONFIG=str(config))

    def kube(*args: str) -> str:
        return subprocess.check_output(
            ["kubectl", "--request-timeout=15s", *args], env=env, text=True, timeout=20
        ).strip()

    require(kube("config", "current-context") == context, f"context mismatch: {slot}")
    server = kube("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    require(bool(re.fullmatch(r"https://127\.0\.0\.1:\d+", server)), f"unexpected API: {slot}")
    require(kube("get", "--raw=/readyz") == "ok", f"API not ready: {slot}")
    nodes = json.loads(kube("get", "--raw=/api/v1/nodes"))["items"]
    require(
        len(nodes) == 1
        and nodes[0]["metadata"]["name"] == node
        and any(
            c["type"] == "Ready" and c["status"] == "True" for c in nodes[0]["status"]["conditions"]
        ),
        f"unexpected or unhealthy node: {slot}",
    )
    uid = json.loads(kube("get", "--raw=/api/v1/namespaces/kube-system"))["metadata"]["uid"]
    require(bool(uid), f"missing cluster UID: {slot}")
    return {
        "context": context,
        "node": node,
        "node_uid": nodes[0]["metadata"]["uid"],
        "cluster_uid": uid,
        "server": server,
        "container_id": container["id"],
        "ready_sha256": sha(ready),
        "ready_log": log,
        "ready": True,
    }


def prepare(root: Path) -> tuple[list[dict], dict]:
    require(
        ROOT == VM and root == root.resolve() and root.parent == VM / "evo_runs", "wrong VM path"
    )
    host = socket.gethostname()
    check_site()
    require(assets.NAME.fullmatch(root.name), "invalid smoke target")
    for name in ("campaign.json", "preflight.json", "round.json", "panel.lock.json"):
        require(not (root / name).exists(), f"campaign already started: {name}")
    campaign = approved_plan(root)
    source = source_hashes()
    tests = read(root / "tests.json")
    require(tests.get("passed") is True and tests.get("source") == source, "tests missing or stale")
    files = assets.load_tree(ROOT)
    version = assets.digest(files)
    tasks = panel(version)
    require(
        len(tasks) == 2
        and len({t["attempt_id"] for t in tasks}) == 2
        and len({t["id"] for t in tasks}) == 2
        and {t["slot"]: (t["id"], t["family"]) for t in tasks} == CASES
        and all(
            t["revision"] == version
            and t["suite"] == "aiopslab"
            and t["mode"] == "native"
            and t["stage"] == "detection"
            and t["seed"] is None
            for t in tasks
        ),
        "expected two distinct native tasks on one frozen revision",
    )
    assets.validate(files, tasks)
    containers = inventory()
    lanes = {slot: lane(slot, containers) for slot in ("a", "b")}
    for key in ("cluster_uid", "node_uid", "node", "server", "context", "container_id"):
        require(lanes["a"][key] != lanes["b"][key], f"shared resource: {key}")
    pi_version = pi.preflight(MODEL, MODEL)
    preflight = {
        "hostname": host,
        "checked_at": time.time(),
        "lanes": lanes,
        "original_containers": {
            k: v for k, v in containers.items() if k not in {s["node"] for s in lanes.values()}
        },
        "limits": {
            "cpu_affinity_count": len(os.sched_getaffinity(0)),
            "disk_free_bytes": shutil.disk_usage(VM).free,
            "inotify_max_user_instances": int(
                Path("/proc/sys/fs/inotify/max_user_instances").read_text()
            ),
            "max_workers": 2,
        },
        "pi": pi_version,
        "tests_sha256": sha(root / "tests.json"),
    }
    assets.save(root / "campaign.json", campaign)
    assets.save(root / "preflight.json", preflight)
    assets.save(root / "panel.lock.json", {"tasks": tasks})
    assets.save(
        root / "round.json",
        {
            "campaign_id": root.name,
            "round_id": "round_001",
            "source": source,
            "source_sha256": assets.digest(source),
            "asset_sha256": version,
            "tested_revision_id": version,
            "base_sha": None,
            "panel_sha256": sha(root / "panel.lock.json"),
            "model": MODEL,
            "pi": pi_version,
            "tools": list(TOOLS),
            "max_steps_per_task": 12,
            "max_workers": 2,
            "max_proposals": 1,
            "max_retries": 0,
            "proposer": "GEPA",
            "seed": None,
            "seed_applicability": "not applicable to native AIOpsLab tasks",
        },
    )
    event(
        root, "prepared", revision=version, round_sha256=sha(root / "round.json"), tasks=len(tasks)
    )
    return tasks, files
