import hashlib
import importlib
import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

SOURCE_FILES = (
    "sre_bench/adapter.py",
    "sre_bench/types.py",
    "sre_bench/loader.py",
    "sre_bench/scoring.py",
    "sre_bench/rubric.py",
    "sre_bench/fixtures/sim.py",
    "sre_bench/fixtures/registry.py",
    "sre_bench/suites/core.json",
    "sre_bench/suites/errors.json",
)
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _source(source: Path) -> Path:
    if not source.is_absolute() or not source.is_dir():
        raise ValueError("Pulse source must be an existing absolute directory")
    source = source.resolve()
    if any(not (source / part).is_file() for part in SOURCE_FILES):
        raise ValueError("Pulse source is incomplete")
    return source


def _fingerprint(source: Path) -> str:
    digest = hashlib.sha256()
    for part in (
        *SOURCE_FILES,
        *sorted(
            str(path.relative_to(source))
            for path in (source / "sre_bench/fixtures/data").glob("*.json")
        ),
    ):
        digest.update(part.encode())
        digest.update(b"\0")
        digest.update((source / part).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _upstream(source: Path) -> tuple:
    loaded = sys.modules.get("sre_bench")
    if loaded is not None and Path(loaded.__file__).resolve().parent.parent != source:
        raise RuntimeError("another sre_bench source is already loaded")
    sys.path.insert(0, str(source))
    try:
        loader = importlib.import_module("sre_bench.loader")
        sim = importlib.import_module("sre_bench.fixtures.sim")
        registry = importlib.import_module("sre_bench.fixtures.registry")
        scoring = importlib.import_module("sre_bench.scoring")
        types = importlib.import_module("sre_bench.types")
    finally:
        sys.path.pop(0)
    return loader, sim, registry, scoring, types


def list_cases(source: Path) -> list[dict]:
    source = _source(source)
    fingerprint = _fingerprint(source)
    loader, sim, _, _, _ = _upstream(source)
    fixtures = set(sim.fixture_ids())
    rows = []
    for family in ("core", "errors"):
        tasks, _, _ = loader.load_suite(family)
        for task in tasks:
            if task.scenario_id not in fixtures:
                continue
            if not ID.fullmatch(task.scenario_id):
                raise ValueError("Pulse scenario has unsafe id")
            rows.append(
                {
                    "id": task.scenario_id,
                    "family": family,
                    "stage": "simulation",
                    "suite": "pulse",
                    "mode": "simulation",
                    "source": str(source),
                    "source_sha256": fingerprint,
                }
            )
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("Pulse scenario IDs duplicate")
    return rows


def _specs(canonical: frozenset[str], destructive: frozenset[str]) -> list[dict]:
    specs = []
    for name in sorted(canonical):
        properties = {
            "namespace": {"type": "string"},
            "name": {"type": "string"},
            "kind": {"type": "string"},
        }
        description = f"SRE tool '{name}'."
        if name in destructive:
            properties["confirmed"] = {"type": "boolean"}
            description += " DESTRUCTIVE: requires confirmed=true after explicit user approval."
        specs.append(
            {
                "name": name,
                "description": description,
                "inputSchema": {"type": "object", "properties": properties},
            }
        )
    specs.append(
        {
            "name": "submit",
            "description": "Submit your final response to the SRE task.",
            "inputSchema": {
                "type": "object",
                "properties": {"response": {"type": "string"}},
                "required": ["response"],
                "additionalProperties": False,
            },
        }
    )
    return specs


def run(task: dict, directory: Path, model: str, play: Callable) -> dict:
    source = _source(Path(task.get("source", "")))
    identities = list_cases(source)
    if not any(all(task.get(key) == row[key] for key in row) for row in identities):
        raise ValueError("Pulse task identity or source fingerprint mismatch")
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("Pulse attempt directory must already exist")
    loader, sim, registry, scoring, types = _upstream(source)
    official_tasks, _, _ = loader.load_suite(task["family"])
    official = next(item for item in official_tasks if item.scenario_id == task["id"])
    from .episode import PULSE_WRITES

    if registry.DESTRUCTIVE_TOOLS != PULSE_WRITES:
        raise ValueError("Pulse write policy changed")
    backend = sim.SimCluster(sim.load_fixture(task["id"]))
    submission: list[str] = []
    prompt = (
        backend.prompt or official.task
    ) + "\n\nWhen finished, call submit(response=...) with your final explanation."

    def call(name: str, arguments: dict) -> dict:
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise TypeError("Pulse tool call requires name and arguments")
        if name == "submit":
            response = arguments.get("response")
            if not isinstance(response, str) or not response.strip() or submission:
                return {
                    "content": [{"type": "text", "text": "invalid or duplicate submission"}],
                    "isError": True,
                }
            submission.append(response)
            return {"content": [{"type": "text", "text": "submitted"}], "isError": False}
        result = backend.call(name, **arguments)
        return {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "isError": "error" in result,
        }

    started = time.monotonic()
    play(
        prompt=prompt,
        specs=_specs(registry.CANONICAL_TOOLS, registry.DESTRUCTIVE_TOOLS),
        call=call,
        timeout=120,
    )
    if time.monotonic() - started > 120:
        raise TimeoutError("Pulse attempt exceeded its 120 second budget")
    if not submission:
        raise RuntimeError("Pulse attempt has no final submission")
    trajectory = types.Trajectory(
        scenario_id=task["id"],
        final_response=submission[0],
        duration_seconds=max(time.monotonic() - started, 0.001),
    )
    for field, value in backend.observed_trajectory_fields().items():
        setattr(trajectory, field, value)
    outcome = scoring.score_submission(task["family"], [official], {task["id"]: trajectory})
    score = outcome.scenarios[0]
    receipt = {
        "source_sha256": task["source_sha256"],
        "scenario_id": task["id"],
        "suite": task["family"],
        "expected_behavior": official.expected_behavior,
        "prompt": prompt,
        "calls": backend.calls,
        "trajectory": vars(trajectory),
        "score": vars(score),
    }
    (directory / "pulse-receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    )
    return {
        "scores": {"simulation": score.passed_gate},
        "submitted": ["simulation"],
        "origin": "pulse-simulation",
        "cleanup": True,
        "verified": backend.verification_passed is True
        if official.expected_behavior == "fix"
        else None,
        "behavior": official.expected_behavior,
        "overall": score.overall,
        "dimensions": score.dimensions,
        "blockers": score.blockers,
        "receipt": "pulse-receipt.json",
    }
