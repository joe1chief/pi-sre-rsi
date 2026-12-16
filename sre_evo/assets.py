import difflib
import hashlib
import json
import re
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
RULES = "hooks/rules.json"
SKILL = "skills/service-route/SKILL.md"
PLAN = "skills/service-route/checks.ptc.json"
SYSTEM = "prompts/system.md"
SCHEMA = "prompts/ledger.schema.json"
INCIDENT = "skills/incident/SKILL.md"
GUIDE = "prompts/benchmark.md"
SLOTS = (RULES, PLAN, SYSTEM, SKILL, SCHEMA, INCIDENT, GUIDE)
KEYS = {"requireInspectionBeforeWrite", "requireFreshProbe", "remindBeforeStop"}
TOOLS = {"read_service", "read_backend", "probe"}
EVIDENCE = ("service", "backend", "change", "probe")
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
DENY = re.compile(
    r"(?i)(?:evo_runs|gate_metrics|oracle\.py|cases\.json|https?://|file://|\.\./|/etc/|process\.env|os\.environ|api_key|exec_shell|kubectl|subprocess|aiopslab|sregym)"
)


def dumps(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def save(path: Path, data: object) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(dumps(data))
    temp.replace(path)


def append(path: Path, row: dict) -> None:
    with path.open("a") as fp:
        fp.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def load_tree(root: Path) -> dict[str, str]:
    files = {}
    if root.is_symlink():
        raise ValueError("snapshot symlink")
    for folder in ("skills", "hooks", "prompts"):
        base = root / folder
        if base.is_symlink() or not base.is_dir():
            raise ValueError(f"invalid folder {folder}")
        for file in base.rglob("*"):
            key = file.relative_to(root).as_posix()
            if file.is_symlink():
                raise ValueError("symlink in harness")
            if file.is_dir():
                continue
            if key not in SLOTS or not file.is_file() or file.stat().st_mode & 0o111:
                raise ValueError(f"outside editable slots or executable: {key}")
            if file.stat().st_size > 32768:
                raise ValueError(f"oversize asset {key}")
            files[key] = file.read_bytes().decode()
    return files


def validate(files: dict[str, str], cases: list[dict]) -> dict:
    if set(files) != set(SLOTS):
        raise ValueError("only registered slots are allowed")
    for name, body in files.items():
        if (
            not isinstance(body, str)
            or not body.strip()
            or len(body.encode()) > 32768
            or "\0" in body
        ):
            raise ValueError(f"invalid content {name}")
        text = body.replace("https://json-schema.org/draft/2020-12/schema", "")
        if DENY.search(text) or any(
            case["id"].casefold() in text.casefold()
            for case in cases
            if len(case["id"]) >= 5 and case["id"] not in {"healthy", "target_port"}
        ):
            raise ValueError(f"forbidden reference or case identifier in {name}")
    rules = json.loads(files[RULES])
    checks = json.loads(files[PLAN])
    schema = json.loads(files[SCHEMA])
    if (
        not isinstance(rules, dict)
        or set(rules) != KEYS
        or any(type(v) is not bool for v in rules.values())
        or not rules["requireInspectionBeforeWrite"]
    ):
        raise ValueError("invalid hook fields or write protection disabled")
    if (
        not isinstance(checks, list)
        or not 1 <= len(checks) <= 4
        or any(not isinstance(v, str) or v not in TOOLS for v in checks)
    ):
        raise ValueError("PTC accepts one to four read-only operations")
    required = ["diagnosis", *EVIDENCE]
    expected = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": {
            "diagnosis": {"enum": ["healthy", "target_port"]},
            **{key: {"type": ["string", "null"]} for key in EVIDENCE},
        },
    }
    if (
        not isinstance(schema, dict)
        or {k: v for k, v in schema.items() if k != "description"} != expected
    ):
        raise ValueError("ledger contract changed")
    Draft202012Validator.check_schema(schema)
    return {"rules": rules, "skill": files[SKILL], "checks": checks, "schema": schema}


def snapshot(folder: Path, files: dict[str, str], parent: dict[str, str], cases: list[dict]) -> str:
    changed = sorted(key for key in set(files) | set(parent) if files.get(key) != parent.get(key))
    diff = "".join(
        "".join(
            difflib.unified_diff(
                parent.get(path, "").splitlines(keepends=True),
                files.get(path, "").splitlines(keepends=True),
                fromfile="a/" + path,
                tofile="b/" + path,
            )
        )
        for path in changed
    )
    (folder / "mutation.diff").write_text(diff)
    report = {
        "parent_hash": digest(parent) if parent else None,
        "snapshot_hash": digest(files),
        "changed": changed,
        "diff_sha256": hashlib.sha256(diff.encode()).hexdigest(),
    }
    try:
        validate(files, cases)
        dest = folder / "harness_snapshot"
        dest.mkdir()
        for name, body in files.items():
            file = dest / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body)
            file.chmod(0o444)
        if load_tree(dest) != files:
            raise ValueError("snapshot readback mismatch")
    except Exception as exc:
        save(folder / "audit.json", {**report, "allowed": False, "reason": str(exc)})
        raise
    save(folder / "audit.json", {**report, "allowed": True})
    return report["snapshot_hash"]
