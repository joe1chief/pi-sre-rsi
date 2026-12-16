import os
import subprocess
import sys

from native.runner import SOURCE
from sre_evo.assets import NAME, ROOT, save
from sre_evo.smoke import VM, check_site, require, source_hashes


def main(campaign: str):
    check_site()
    require(ROOT == VM and NAME.fullmatch(campaign), "unexpected project or name")
    os.umask(0o077)
    target = ROOT / "launch" / campaign
    require(not (ROOT / "launch/receipts" / campaign).exists(), "already dispatched")
    target.mkdir()
    commit = source_hashes()
    python = ROOT / ".venv/bin/python"
    commands = [
        [
            ".venv/bin/ruff",
            "check",
            "sre_evo",
            "benchmarks",
            "native",
            "launch",
            "tests",
            ".hmz",
            "tools",
        ],
        [
            ".venv/bin/ruff",
            "format",
            "--check",
            "sre_evo",
            "benchmarks",
            "native",
            "launch",
            "tests",
            ".hmz",
            "tools",
        ],
        [
            python,
            "-B",
            "-m",
            "pytest",
            "-vv",
            "tests",
            "--tb=short",
        ],
        [str(SOURCE / ".venv/bin/python"), "-B", "native/test_runner.py"],
        ["/bin/sh", "launch/run.sh", "--check"],
    ]
    logs = []
    for n, cmd in enumerate(commands):
        env = (
            {
                **os.environ,
                "HOME": str(ROOT / "infra/a/home"),
                "KUBECONFIG": str(ROOT / "infra/a/kubeconfig"),
            }
            if n == 3
            else None
        )
        run = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=540, env=env)
        log = run.stdout + run.stderr
        (target / f"{n}.log").write_text(log)
        require(run.returncode == 0, f"see {target}/{n}.log")
        logs.append(log.splitlines())
    require(commit == source_hashes(), "version changed during tests")
    save(
        target / "tests.json",
        {
            "passed": True,
            "exit": 0,
            "source": commit,
            "pytest": logs[2],
            "native": logs[3],
            "mode": "VM campaign tests",
        },
    )
    print(target / "tests.json")


if __name__ == "__main__":
    main(sys.argv[1])
