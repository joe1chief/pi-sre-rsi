import hashlib
import json
import os
import platform
import re
import shutil
from importlib import import_module
from pathlib import Path

from sre_evo.assets import ROOT, digest

from . import local_route

WORKSPACE = ROOT.parent / "sources"
SOURCES = {
    "pulse": ("SRE_PULSE_SOURCE", ROOT.parent.parent / "work/pulse-sre-bench"),
    "aiopslab": (
        "SRE_AIOPSLAB_SOURCE",
        WORKSPACE / "aiopslab-full-suite/benchmarks/aiopslab",
    ),
    "sregym-lite": (
        "SRE_SREGYM_SOURCE",
        WORKSPACE / "sregym-lite-evals/benchmarks/sregym-lite",
    ),
    "cloud-opsbench": ("SRE_CLOUDOPS_SOURCE", WORKSPACE / "Cloud-OpsBench"),
}
MANIFESTS = {
    "aiopslab": (
        "suite-cases.json",
        "56f525d92f0741581d1c34e0cdce4c170909c95838fbf09798cdf6c1b29ccb37",
    ),
    "sregym-lite": (
        "suite.json",
        "fa50acc6aa0d3b03ea8a88535c25a701270aaaa92678d9add8ef073e7596792f",
    ),
}
MODES = {
    "pulse": ("simulation",),
    "local-route": ("local",),
    "aiopslab": ("native", "contract", "worker"),
    "sregym-lite": ("native", "contract"),
    "cloud-opsbench": ("replay",),
}
MODULES = {
    "pulse": "pulse",
    "aiopslab": "aiopslab",
    "sregym-lite": "sregym",
    "cloud-opsbench": "cloudops",
}


def source_dir(suite: str, source: Path | None = None) -> Path:
    key, default = SOURCES[suite]
    base = source or Path(os.environ.get(key, default))
    if not base.is_absolute() or not base.is_dir():
        raise ValueError(f"set {key} or --source to an absolute trusted benchmark directory")
    return base.resolve()


def adapter(suite: str, mode: str):
    return import_module("benchmarks." + ("contract" if mode == "contract" else MODULES[suite]))


def _native_catalog(suite: str, source: Path, mode: str) -> list[dict]:
    filename, expected = MANIFESTS[suite]
    raw = (source / filename).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("benchmark manifest differs from the reviewed revision")
    data = json.loads(raw)
    if suite == "aiopslab":
        groups = json.loads((Path(__file__).parent / "families.json").read_text())
        cases = adapter(suite, mode).cases(source)
        for task in cases:
            task["family"] = groups[task["id"]]
            if task["deployment"] != "k8s":
                task["excluded"] = "Flower Docker environment unsupported"
        paths = [
            *source.glob("*.py"),
            source / "../../adapters/aiopslab-provider.cjs",
            source / "suite.cjs",
            source / "vendor/AIOpsLab/aiopslab/orchestrator/problems/registry.py",
        ]
        if mode == "native":
            paths.extend(
                [
                    Path(
                        os.getenv("SRE_AIOPSLAB_RUNTIME_LOCK", source / "runtime/runtime-lock.json")
                    ),
                    Path(os.getenv("SRE_AIOPSLAB_KIND_CONFIG", source / "kind-arm64.yaml")),
                ]
            )
        revision = data["upstream_commit"]
    else:
        cases = [
            {
                "id": key,
                "family": "port_configuration"
                if key == "unschedulable_incorrect_port_assignment"
                else key,
                "stage": "staged",
                "suite": suite,
                "deployment": "dind",
                "source": str(source),
            }
            for key in data["cases"]
        ]
        for task in cases:
            if task["id"] in data["excluded"]:
                task["excluded"] = "excluded by pinned Lite manifest"
        paths = [source / name for name in ("run.py", "bridge.py", "inside.py", "agents.yaml")]
        revision = data["upstream"]
    binding = digest(
        {
            str(path): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            for path in paths
        }
    )
    if mode == "worker":
        cases = [
            {
                "id": "synthetic-detection",
                "family": "synthetic",
                "stage": "detection",
                "suite": suite,
                "deployment": "k8s",
                "source": str(source),
            }
        ]
    keys = (
        ("SRE_AIOPSLAB_TIMEOUT_MS", "SRE_AIOPSLAB_MAX_STEPS", "SRE_AIOPSLAB_LOAD_IMAGES")
        if suite == "aiopslab"
        else ("SRE_SREGYM_JUDGE_MODEL", "SRE_SREGYM_BASE_URL", "SRE_SREGYM_TIMEOUT")
    )
    settings = digest({k: os.getenv(k) for k in keys})
    return [
        dict(
            task,
            mode=mode,
            revision=revision,
            manifest_sha256=expected,
            source_hash=binding,
            settings_hash=settings,
        )
        for task in cases
    ]


def list_cases(
    suite: str, mode: str, source: Path | None = None, cases: Path | None = None
) -> list[dict]:
    if mode not in MODES[suite]:
        raise ValueError(f"{suite} supports {MODES[suite]}")
    if suite == "local-route":
        if source:
            raise ValueError("use --cases for local-route")
        return local_route.panel(cases or ROOT / "cases.json")
    if cases:
        raise ValueError("use --case for benchmark identifiers")
    if mode == "contract":
        if source:
            raise ValueError("contract has no external source")
        tasks = adapter(suite, mode).cases(suite)
    else:
        root = source_dir(suite, source)
        tasks = (
            _native_catalog(suite, root, mode)
            if suite in MANIFESTS
            else adapter(suite, mode).list_cases(root)
        )
    seen = set()
    for task in tasks:
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", task["id"])
            or task["id"].casefold() in seen
            or not task["family"]
            or task["suite"] != suite
            or task["mode"] != mode
        ):
            raise ValueError("invalid or duplicate benchmark identity")
        seen.add(task["id"].casefold())
    if not tasks:
        raise ValueError("empty benchmark")
    return tasks


def select(tasks: list[dict], ids: list[str] | None, all_cases: bool = False) -> list[dict]:
    if all_cases and ids:
        raise ValueError("choose --case or --all")
    allowed = {t["id"]: t for t in tasks if not t.get("excluded")}
    if not ids:
        if not all_cases and tasks[0].get("mode") in {"native", "replay", "simulation"}:
            raise ValueError("select one or more --case or explicitly use --all")
        return list(allowed.values())
    if len(ids) != len(set(ids)) or not set(ids) <= allowed.keys():
        raise ValueError("unknown, excluded or duplicate case")
    return [allowed[key] for key in ids]


def preflight(tasks: list[dict], model: str) -> None:
    task = tasks[0]
    if task.get("mode") != "native":
        return
    if model == "fixture/scripted":
        raise ValueError("native requires an explicit --model provider/model")
    if task["suite"] == "sregym-lite" and (
        platform.system() != "Linux" or platform.machine() not in {"x86_64", "amd64"}
    ):
        raise ValueError("SREGym-Lite requires a Linux amd64 DinD host")
    required = ["docker"] + (["kind", "kubectl"] if task["suite"] == "aiopslab" else [])
    if missing := [c for c in required if not shutil.which(c)]:
        raise ValueError(f"missing native tools {missing}")
    if task["suite"] == "sregym-lite":
        from .sregym import _configuration

        _configuration()


def run(
    task: dict, directory: Path, model: str, config: dict, files: dict
) -> tuple[list[dict], dict, dict | None]:
    if "suite" not in task:
        return local_route.run(task, directory, model, config, files)
    if task["mode"] in {"native", "worker"}:
        current = _native_catalog(task["suite"], Path(task["source"]), task["mode"])
        if task not in current or task.get("excluded"):
            raise ValueError("benchmark source or settings changed")
    from .episode import Episode

    directory.mkdir(parents=True)
    episode = Episode(task, directory, model, config, files)
    receipt = adapter(task["suite"], task["mode"]).run(task, directory, model, episode.play)
    return episode.score(receipt)
