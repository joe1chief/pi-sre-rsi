import argparse
import fcntl
import hashlib
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(pwd.getpwuid(os.getuid()).pw_dir) / "benchmark/AIOpsLab"
CASES = {
    "noop_detection_hotel_reservation-1": ("a", "test-hotel-reservation"),
    "k8s_target_port-misconfig-detection-1": ("b", "test-social-network"),
}
LOCAL_ERRORS = (
    RuntimeError,
    OSError,
    subprocess.SubprocessError,
    ValueError,
    LookupError,
    TypeError,
)
KINDS = ["services", "pods", "deployments", "events", "endpoints"]
WORKLOAD = ["job/wrk2-job", "configmap/wrk2-payload-script"]


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def tool(name, description, **fields):
    schema = {
        "type": "object",
        "properties": {
            key: {"type": "string", **({"enum": values} if values else {})}
            for key, values in fields.items()
        },
        "required": list(fields),
        "additionalProperties": False,
    }
    return {"name": name, "description": description, "inputSchema": schema}


def tools(ns):
    return [
        tool(
            "list_resources",
            "Read Kubernetes resources and service port mappings.",
            namespace=[ns],
            resource=KINDS,
        ),
        tool(
            "get_logs",
            f"Read logs by service name in {ns} or use default / wrk2-job for request statistics.",
            namespace=[ns, "default"],
            service=None,
        ),
        tool(
            "submit",
            "Submit your anomaly detection after inspecting telemetry.",
            has_anomaly=["Yes", "No"],
        ),
    ]


def kubectl(*args, timeout=25):
    cmd = ["kubectl", "--request-timeout=15s", *args]
    run = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    if run.returncode:
        raise RuntimeError("kubectl failed: " + " ".join(args[:4]))
    return run.stdout.strip()


def check_target(slot):
    directory = ROOT / "infra" / slot
    kube = directory / "kubeconfig"
    home = directory / "home"
    cluster = "rsi-smk-" + slot
    require(
        os.getenv("KUBECONFIG") == str(kube) and os.getenv("HOME") == str(home), "wrong environment"
    )
    require(kube.is_file() and not kube.is_symlink(), "missing private kubeconfig")
    require(
        (home / ".kube/config").resolve(strict=True) == kube, "unexpected observer configuration"
    )
    context = kubectl("config", "current-context")
    require(context == "kind-" + cluster, "unexpected context")
    host = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    require(re.fullmatch(r"https://127\.0\.0\.1:\d+", host), "unexpected API server")
    os.environ.update(
        AIOPSLAB_CLUSTER=cluster,
        AIOPSLAB_SKIP_INFRA_BOOTSTRAP="1",
        AIOPSLAB_TEARDOWN_INFRA="0",
        TIKTOKEN_CACHE_DIR=str(SOURCE / "staging/tiktoken-cache"),
        USE_WANDB="false",
        WANDB_MODE="disabled",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return context


def cluster_identity(slot):
    nodes = json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
    require(
        len(nodes) == 1 and nodes[0]["metadata"]["name"] == f"rsi-smk-{slot}-control-plane",
        "unexpected cluster nodes",
    )
    require(
        any(
            c["type"] == "Ready" and c["status"] == "True" for c in nodes[0]["status"]["conditions"]
        ),
        "node not ready",
    )
    return kubectl("get", "ns/kube-system", "-o", "jsonpath={.metadata.uid}")


def vacant(ns):
    return (
        not kubectl("get", "ns/" + ns, "--ignore-not-found", "-o", "name")
        and not kubectl("get", *WORKLOAD, "-n", "default", "--ignore-not-found", "-o", "name")
        and not any(
            i["spec"].get("claimRef", {}).get("namespace") == ns
            for i in json.loads(kubectl("get", "pv", "-o", "json"))["items"]
        )
    )


def inspect_services(ns, resource):
    args = ["get", resource, "-n", ns]
    if resource == "services":
        args.extend(
            [
                "-o",
                "custom-columns=NAME:.metadata.name,PORT:.spec.ports[*].port,TARGET:.spec.ports[*].targetPort",
            ]
        )
    return kubectl(*args)


def read_tool(problem, ns, name, args):
    if (
        name == "list_resources"
        and set(args) == {"namespace", "resource"}
        and args["namespace"] == ns
        and args["resource"] in KINDS
    ):
        return inspect_services(ns, args["resource"])
    if name == "get_logs" and set(args) == {"namespace", "service"}:
        namespace, service = args["namespace"], args["service"]
        if (
            namespace == ns
            and isinstance(service, str)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", service)
        ) or (namespace, service) == ("default", "wrk2-job"):
            return str(problem.perform_action("get_logs", namespace, service))
    return "Error: invalid tool name or arguments"


def scrub(text):
    text = re.sub(r"(?i)(bearer|basic)\s+\S+", r"\1 [redacted]", text)
    text = re.sub(r"(?i)(://)[^/\s@]+@", r"\1[redacted]@", text)
    return re.sub(
        r"""(?i)\b(password|passwd|secret|access[_-]?key|api[_-]?key|token|authorization)\b["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|\S+)""",
        r"\1=[redacted]",
        text,
    )


def transact(problem, session, ns, emit):
    from aiopslab.utils.status import SubmissionStatus

    prompt = problem.get_task_description()
    session.start()
    session.add({"role": "user", "content": prompt})
    emit(type="ready", prompt=prompt, tools=tools(ns), namespace=ns)
    inspected = False
    for steps in range(1, 13):
        line = sys.stdin.readline(65536)
        require(line and line.endswith("\n"), "EOF or invalid line")
        request = json.loads(line)
        require(isinstance(request, dict) and request.get("type") != "abort", "aborted")
        name, args = request.get("name"), request.get("arguments")
        require(isinstance(name, str) and isinstance(args, dict), "bad protocol")
        if name == "submit":
            answer = args.get("has_anomaly")
            if inspected and set(args) == {"has_anomaly"} and answer in ("Yes", "No"):
                status = problem.perform_action("submit", answer)
                require(status == SubmissionStatus.VALID_SUBMISSION, "submission rejected")
                session.add({"role": "assistant", "content": scrub(line.strip())})
                session.set_solution(answer)
                session.end()
                return steps
            result = "Error: inspect first and submit has_anomaly as Yes or No"
        else:
            result = read_tool(problem, ns, name, args)
        result = scrub(result)[-12000:] or "Error: empty response"
        error = result.startswith("Error:")
        inspected |= not error
        session.add({"role": "assistant", "content": scrub(line.strip())})
        session.add({"role": "env", "content": result})
        emit(type="result", result=result, is_error=error)
    raise RuntimeError("step budget exhausted")


def service_state(ns):
    data = json.loads(kubectl("get", "services", "-n", ns, "-o", "json"))
    return {
        s["metadata"]["name"]: [port["targetPort"] for port in s["spec"].get("ports", [])]
        for s in data["items"]
    }


def workload(problem):
    signal.alarm(90)
    problem.start_workload()
    info = json.loads(kubectl("get", "job/wrk2-job", "-n", "default", "-o", "json"))
    for _ in range(35):
        if info["status"].get("succeeded") == 1:
            break
        require(not info["status"].get("failed"), "workload failed")
        time.sleep(1)
        info = json.loads(kubectl("get", "job/wrk2-job", "-n", "default", "-o", "json"))
    require(info["status"].get("succeeded") == 1, "workload incomplete")
    log = kubectl("logs", "-n", "default", "job/wrk2-job")
    match = re.search(r"\b(\d+) requests in\b", log)
    require(match and int(match[1]) > 0, "no measured requests")
    return {
        "uid": info["metadata"]["uid"],
        "requests": int(match[1]),
        "status": "Complete",
        "log_sha256": hashlib.sha256(log.encode()).hexdigest(),
    }


def persist(record, path="resource.json"):
    out = Path(path)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n")
    tmp.replace(out)


def failure(err):
    tb = traceback.extract_tb(err.__traceback__)
    return {
        "type": type(err).__name__,
        "where": [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in tb[-6:]],
        "reason": str(err) if tb[-1].filename == __file__ and type(err) is RuntimeError else "",
    }


def clean(problem, injected, data):
    errors = []
    ns = data["namespace"]
    if injected:
        try:
            problem.recover_fault()
            data["recovered"] = service_state(ns)
            require(data["recovered"] == data["before"], "fault recovery mismatch")
        except Exception as err:
            if isinstance(err, (MemoryError, RecursionError)):
                raise
            errors.append(failure(err))
    try:
        kubectl(
            "delete",
            *WORKLOAD,
            "-n",
            "default",
            "--ignore-not-found",
            "--cascade=foreground",
            "--timeout=35s",
            timeout=40,
        )
    except LOCAL_ERRORS as err:
        errors.append(failure(err))
    try:
        kubectl("delete", "namespace/" + ns, "--ignore-not-found", "--wait=false")
        for _ in range(65):
            if vacant(ns):
                break
            time.sleep(3)
        data["resources_removed"] = vacant(ns)
        require(data["resources_removed"], "resources left behind")
    except LOCAL_ERRORS as err:
        errors.append(failure(err))
    data["cleanup_errors"] = errors
    data["cleanup"] = not errors


def diagnostics(ns):
    pods = {}
    for scope in [ns, "default"]:
        selector = ["-l", "job-name=wrk2-job"] if scope == "default" else []
        result = json.loads(kubectl("get", "pods", "-n", scope, *selector, "-o", "json"))
        for item in result["items"]:
            status = item["status"]
            pods[item["metadata"]["name"]] = {
                "phase": status.get("phase"),
                "containers": [
                    c["state"].get("waiting", {}).get("reason")
                    or c["state"].get("terminated", {}).get("reason")
                    or ("ready" if c.get("ready") else "unready")
                    for c in status.get("containerStatuses", [])
                ],
            }
    return pods


def run(case, attempt_id, emit):
    slot, ns = CASES[case]
    record = {
        "case_id": case,
        "attempt_id": attempt_id,
        "namespace": ns,
        "origin": "aiopslab",
        "executor": "pi",
        "cleanup": False,
        "times": {},
    }

    def mark(phase):
        record["phase"] = phase
        record["times"][phase] = time.time()
        persist(record)

    mark("preflight")
    problem = session = None
    owned = injected = False
    try:
        signal.alarm(60)
        record["context"] = check_target(slot)
        record["cluster_uid"] = cluster_identity(slot)
        require(record["cluster_uid"] and vacant(ns), "resources already in use")
        sys.path.insert(0, str(SOURCE))
        from aiopslab.orchestrator.problems.registry import ProblemRegistry
        from aiopslab.paths import config
        from aiopslab.session import Session
        from aiopslab.utils.status import ExecutionStatus

        require(config.get("qualitative_eval") is False, "qualitative eval must be off")
        registry = ProblemRegistry()
        require(callable(registry.get_problem(case)), "unregistered case")
        signal.alarm(480)
        mark("deploy")
        owned = True
        problem = registry.get_problem_instance(case)
        require(problem.app.namespace == ns, "unexpected application namespace")
        session = Session(results_dir=Path.cwd() / "native-session")
        session.set_agent("pi")
        session.set_problem(problem, pid=case)
        record["session_id"] = str(session.session_id)
        record["problem_class"] = type(problem).__qualname__
        problem.app.deploy()
        record["before"] = service_state(ns)
        require(record["before"], "no services")
        mark("inject")
        injected = True
        problem.inject_fault()
        record["after"] = service_state(ns)
        if slot == "b":
            require(
                9090 in record["before"]["user-service"]
                and 9999 in record["after"]["user-service"],
                "port fault not applied",
            )
        else:
            require(record["before"] == record["after"], "unexpected service changes")
        mark("workload")
        record["workload"] = workload(problem)
        signal.alarm(850)
        mark("agent")
        record["worker_steps"] = transact(problem, session, ns, emit)
        emit(type="accepted", result="submitted")
        mark("native_score")
        scores = problem.eval(session.solution, session.history, session.get_duration())
        require(
            scores.get("Detection Accuracy") in {"Correct", "Incorrect"}, "invalid native score"
        )
        session.set_results(scores)
        record.update(
            native_score=scores,
            submitted=["detection"],
            scores={"detection": scores["Detection Accuracy"] == "Correct"},
        )
    except Exception as err:
        if isinstance(err, (MemoryError, RecursionError)):
            raise
        record["error"] = {"phase": record["phase"], **failure(err)}
    finally:
        signal.alarm(0)
        if owned:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            mark("cleanup")
            signal.alarm(340)
            try:
                require(record["context"] == check_target(slot), "context changed")
                uid = kubectl("get", "ns/kube-system", "-o", "jsonpath={.metadata.uid}")
                require(uid == record["cluster_uid"], "cluster changed")
                if record.get("error"):
                    try:
                        record["pods_at_failure"] = diagnostics(ns)
                    except LOCAL_ERRORS as err:
                        record["diagnostic_error"] = failure(err)
                clean(problem, injected, record)
            except LOCAL_ERRORS as err:
                record["cleanup_errors"] = [failure(err)]
            finally:
                signal.alarm(0)
    ok = record["cleanup"] and "error" not in record and "native_score" in record
    if session and session.start_time:
        session.set_status(ExecutionStatus.COMPLETED if ok else ExecutionStatus.FAILED)
        session.to_json()
        record["session_path"] = f"native-session/{session.session_id}_{session.start_time}.json"
    mark("done" if ok else "failed")
    if not ok:
        emit(
            type="error",
            reason=record.get("error", {}).get("phase", "cleanup"),
            cleanup=record["cleanup"],
            resource_receipt="resource.json",
        )
        return 1
    keys = (
        "case_id",
        "attempt_id",
        "scores",
        "submitted",
        "origin",
        "cleanup",
        "executor",
        "native_score",
        "worker_steps",
        "session_id",
        "session_path",
    )
    receipt = {key: record[key] for key in keys}
    receipt.update(verified=None, resource_receipt="resource.json")
    persist(receipt, "native-receipt.json")
    emit(type="done", result="submitted", receipt=receipt)
    return 0


def interrupt(signum, frame):
    raise InterruptedError(signum)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    out = args.directory.resolve()
    require(
        out == args.directory and out.is_relative_to(ROOT) and out != ROOT,
        "require absolute private attempt directory",
    )
    os.umask(0o077)
    sys.dont_write_bytecode = True
    out.mkdir(parents=True, exist_ok=True)
    os.chdir(out)
    stream = os.fdopen(os.dup(1), "w", buffering=1)
    with open(os.devnull, "w") as quiet:
        os.dup2(quiet.fileno(), 1)
        os.dup2(quiet.fileno(), 2)

    def emit(**message):
        print(json.dumps(message, ensure_ascii=False), file=stream, flush=True)

    try:
        slot = CASES[args.case][0]
        with (ROOT / "native" / f"slot-{slot}.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(
                not any(
                    Path(p).exists()
                    for p in ("resource.json", "native-receipt.json", "native-session")
                ),
                "attempt exists",
            )
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGALRM):
                signal.signal(sig, interrupt)
            return run(args.case, out.name, emit)
    except LOCAL_ERRORS as err:
        emit(type="error", reason=failure(err))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
