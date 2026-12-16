import os
import subprocess
import sys
import time
from pathlib import Path

from sre_evo.assets import NAME, ROOT, save
from sre_evo.smoke import VM, check_site, read, require, sha
from sre_evo.smoke_preflight import inventory


def close(campaign: str):
    check_site()
    require(
        ROOT == VM and NAME.fullmatch(campaign),
        "invalid target",
    )
    root = ROOT / "evo_runs" / campaign
    r = ROOT / "launch/receipts" / campaign / "status.json"
    state = read(r)
    require(
        state["campaign_id"] == campaign
        and state["state"] in {"done", "failed"}
        and state["starts"] == 1,
        "unfinished job",
    )
    pre = read(root / "preflight.json")
    require(read(root / "campaign.json").get("scope") == "smoke", "historical smoke only")
    lanes = pre["lanes"]
    require(
        set(lanes) == {"a", "b"} and not (root / "cleanup.json").exists(),
        "unexpected lanes or duplicate close",
    )
    save(root / "humanize.json", state)
    todo = []
    for label, info in lanes.items():
        cluster = "rsi-smk-" + label
        node = cluster + "-control-plane"
        path = ROOT / "infra" / label
        members = {k: v for k, v in inventory().items() if v["kind"] == cluster}
        require(
            info["node"] == node
            and set(members) == {node}
            and members[node]["id"]
            == info["container_id"]
            == (path / "container.id").read_text().strip(),
            "container owner mismatch",
        )
        config = path / "kubeconfig"
        require(not config.is_symlink() and config.is_file(), "unknown kubeconfig")
        env = {**os.environ, "KUBECONFIG": str(config), "HOME": str(path / "home")}
        seen = subprocess.check_output(
            [
                "kubectl",
                "--request-timeout=10s",
                "get",
                "ns/kube-system",
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            text=True,
            env=env,
            timeout=15,
        )
        require(seen == info["cluster_uid"], "cluster ownership changed")
        todo.append((cluster, config, env))
    for cluster, config, env in todo:
        subprocess.run(
            ["kind", "delete", "cluster", "--name", cluster, "--kubeconfig", str(config)],
            env=env,
            timeout=185,
            check=True,
        )
    now = inventory()
    orig = pre["original_containers"]
    check = {
        "original_count": len(orig),
        "original_intact": all(now.get(k) == v for k, v in orig.items()),
        "removed": all(
            info["node"] not in now and all(c["id"] != info["container_id"] for c in now.values())
            for info in lanes.values()
        ),
        "inotify": int(Path("/proc/sys/fs/inotify/max_user_instances").read_text()),
        "time": time.time(),
        "humanize_sha256": sha(r),
        "remaining_original": {k: now.get(k) for k in orig},
    }
    save(root / "cleanup.json", check)
    print({k: v for k, v in check.items() if k != "remaining_original"})


if __name__ == "__main__":
    close(sys.argv[1])
