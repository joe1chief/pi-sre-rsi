import contextlib
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

HOME = Path(__file__).resolve().parent
PROJECT = HOME.parent
STORAGE = HOME / "receipts"
TESTS = {"--probe-pass": "probe-success", "--probe-fail": "probe-failure"}


def runtime_tools() -> dict[str, bool]:
    return {
        "pi": shutil.which("pi") == str(PROJECT / ".offline/pi/bin/pi"),
        "node": shutil.which("node") == str(PROJECT / ".offline/pi/bin/node"),
        "git": bool(shutil.which("git")),
    }


def emit(summary, path=None):
    line = json.dumps(summary, separators=(",", ":"))
    if path:
        temp = path.with_suffix(".tmp")
        temp.write_text(line + "\n")
        temp.replace(path)
    print(line, flush=True)


def invoke(argv):
    from hmz.cli import main

    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]


def launch(arg, tmp, info):
    from hmz import cache, config, data, state, where
    from hmz.daemon.private import Private
    from hmz.runtime import Holding
    from hmz.sdk.client import Client

    if not all(
        p.resolve().is_relative_to(tmp)
        for p in (where.at(), config(), state(), cache(), data(), Path.home())
    ):
        raise RuntimeError("isolation")
    check = arg == "--check"
    campaign = TESTS.get(arg, arg)
    cwd = PROJECT
    info.update(
        hmz=version("hmz"),
        check_only=check,
        fixture=arg in TESTS,
        entry_ready=(cwd / "sre_evo/campaign.py").is_file(),
        **runtime_tools(),
        python=os.access(PROJECT / ".venv/bin/python", os.X_OK),
        runtime_ready=(PROJECT.parent / "hmz-env/bin/python").is_file(),
    )
    if info["hmz"] != "0.4.0" or not all(
        info[field] for field in ("runtime_ready", "python", "pi", "node", "git")
    ):
        info["state"] = "preflight_failed"
        return 2
    daemon = Private(where.at(), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM), Holding)

    def local(*, name="", kind="cli", newest=False):
        return Client.over(daemon.paired(), name=name, kind=kind, newest=False)

    try:
        with patch.object(Client, "local", side_effect=local):
            common = ["-w", str(PROJECT), "-e", f"runner=local{cwd}", "-p", "budget.duration=30m"]
            rc, responses = invoke(
                ["flows", "check", "sre_evolve", *common, "--backup", "none", "--json"]
            )
            info["check_rc"] = rc
            if rc:
                info["state"] = "check_failed"
                return 2
            checked = responses[-1]
            decl = checked["declared"]
            if (
                decl["agents"]
                or [r["name"] for r in decl["envs"]] != ["runner"]
                or checked["backup"]
                or checked["budget"]["duration"] != "PT30M"
            ):
                raise RuntimeError("declaration")
            if check:
                info["state"] = "flow_valid"
                return 0
            if not info["fixture"]:
                config_path = HOME / campaign / "campaign.json"
                if not (
                    info["entry_ready"]
                    and config_path.is_file()
                    and config_path.resolve() == config_path
                ):
                    info["state"] = "preflight_missing"
                    return 2
                target = STORAGE / campaign
                try:
                    target.mkdir(mode=0o700)
                except FileExistsError:
                    info["state"] = "duplicate_campaign_blocked"
                    return 2
                info.update(campaign_id=campaign, state="starting")
                emit(info, target / "status.json")
            rc, events = invoke(
                [
                    "epic",
                    "start",
                    "sre_evolve",
                    campaign,
                    *common,
                    "--no-backup",
                    "--away",
                    "--follow",
                    "--json",
                ]
            )
            started = [i for i, r in enumerate(events) if r.get("type") == "started"]
            final = [e for e in events if e.get("type") == "ended"]
            info.update(
                hmz_rc=rc,
                starts=len(started),
                away=bool(
                    started
                    and any(e.get("type") == "away" and e.get("all") for e in events[: started[0]])
                ),
            )
            if len(final) != 1:
                info["state"] = "unknown_no_retry"
                return 1
            terminal = final[0]
            info["state"] = (
                terminal["how"]
                if terminal.get("how")
                in {"failed", "stopped", "done", "unfinished", "crashed", "budget", "refused"}
                else "unknown"
            )
            code = re.search(
                r"worker_rc=(-?\d+)", terminal.get("why", "") or str(terminal.get("result", ""))
            )
            worker_rc = int(code[1]) if code else None
            info["worker_rc"] = worker_rc
            if worker_rc is not None and worker_rc != 0:
                return worker_rc if 1 <= worker_rc <= 255 else 1
            if (
                not info["away"]
                or len(started) != 1
                or rc
                or worker_rc != 0
                or info["state"] != "done"
            ):
                return 1
            return 0
    finally:
        daemon.close()


def main():
    if len(sys.argv) != 2:
        emit({"state": "expected_campaign_id"})
        return 2
    arg = sys.argv[1]
    if (
        arg not in TESTS
        and arg != "--check"
        and (arg in TESTS.values() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", arg))
    ):
        emit({"state": "invalid_campaign"})
        return 2
    info = {}
    with tempfile.TemporaryDirectory(dir=HOME, prefix=".session-") as sandbox:
        tmp = Path(sandbox)
        for name in (
            "HOME",
            "TMPDIR",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "XDG_DATA_HOME",
            "XDG_RUNTIME_DIR",
            "XDG_CACHE_HOME",
        ):
            (tmp / name).mkdir(mode=0o700)
            os.environ[name] = str(tmp / name)
        tempfile.tempdir = os.environ["TMPDIR"]
        os.chdir(PROJECT)
        try:
            rc = launch(arg, tmp, info)
        except (
            RuntimeError,
            OSError,
            ValueError,
            LookupError,
            TypeError,
            KeyboardInterrupt,
        ) as exc:
            info.update(state="unknown_no_retry", failure_type=type(exc).__name__)
            rc = 1
    info["exit_code"] = rc
    dest = STORAGE / arg / "status.json" if "campaign_id" in info else None
    emit(info, dest)
    return rc


if __name__ == "__main__":
    sys.exit(main())
