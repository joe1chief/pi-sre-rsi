import re
from pathlib import Path

from hmz.flows import Env, FlowException, ShellEnvMixin, flow

ROOT = str(Path(__file__).resolve().parents[3])
PYTHON = ROOT + "/.venv/bin/python"


class Runner(Env, ShellEnvMixin): ...


@flow
async def sre_evolve(task: str, runner: Runner) -> str:
    if str(runner.workdir) != ROOT:
        raise ValueError("wrong_workdir")
    if task in {"probe-success", "probe-failure"}:
        await runner.exec(
            [
                PYTHON,
                "-B",
                "-c",
                (
                    "from launch.launch import runtime_tools\n"
                    "if not all(runtime_tools().values()): raise SystemExit(127)"
                ),
            ],
            timeout=15,
            check=True,
        )
        argv = [PYTHON, "-B", "launch/probe.py", task]
    elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", task):
        argv = [PYTHON, "-B", "-m", "sre_evo.campaign", task]
    else:
        raise ValueError("invalid_campaign")
    result = await runner.exec(argv, timeout=1740, check=False)
    if result.returncode:
        raise FlowException(f"worker_rc={result.returncode}")
    return "worker_rc=0"
