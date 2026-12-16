import json
from pathlib import Path

import pytest

from sre_evo.scout import scan_case


def trace(*, fresh_probe: bool, reject_first: bool = False, submitted: bool = True) -> list[dict]:
    events = [{"type": "message_end", "message": {"role": "user", "content": "checkout failed"}}]

    def call(name: str, args: dict, result: dict, error: bool = False) -> None:
        key = f"call-{len(events)}"
        events.extend(
            [
                {"type": "tool_execution_start", "toolCallId": key, "toolName": name, "args": args},
                {
                    "type": "tool_execution_end",
                    "toolCallId": key,
                    "toolName": name,
                    "isError": error,
                    "result": {"details": result},
                },
            ]
        )

    call("probe", {}, {"http": 503})
    call("set_target_port", {"port": 9090}, {"targetPort": 9090})
    if reject_first:
        call("submit", {"diagnosis": "target_port"}, {}, error=True)
    if fresh_probe:
        call("probe", {}, {"http": 200})
    if submitted:
        call("submit", {"diagnosis": "target_port"}, {"diagnosis": "target_port"})
    events.append({"type": "agent_settled", "aborted": False})
    return events


def test_scout_reports_missing_probe_and_line_reference(tmp_path: Path) -> None:
    events = trace(fresh_probe=False)
    findings = scan_case(events, "wrong-target-off", tmp_path)
    assert [entry["rule_id"] for entry in findings] == ["write_without_fresh_probe"]
    assert (tmp_path / "scout.json").exists()
    assert (tmp_path / "scout_db").exists()
    index = int(findings[0]["event_refs"][0][1:]) - 1
    assert events[index]["toolName"] == "set_target_port"
    assert events[index]["type"] == "tool_execution_end"


def test_scout_reports_rejection_and_accepted_submission(tmp_path: Path) -> None:
    events = trace(fresh_probe=True, reject_first=True)
    findings = scan_case(events, "wrong-target-on", tmp_path)
    assert [entry["rule_id"] for entry in findings] == ["tool_rejected"]
    assert findings[0]["severity"] == "warning"
    index = int(findings[0]["event_refs"][0][1:]) - 1
    assert events[index]["toolName"] == "submit"
    assert events[index]["isError"] is True
    assert json.loads((tmp_path / "scout.json").read_text()) == findings


def test_scout_detects_missing_submission_and_broken_pair(tmp_path: Path) -> None:
    events = trace(fresh_probe=True, submitted=False)
    findings = scan_case(events, "wrong-target-no-submit", tmp_path / "missing")
    assert "missing_submission" in {entry["rule_id"] for entry in findings}
    orphan = trace(fresh_probe=True)
    orphan = [event for event in orphan if event.get("type") != "tool_execution_start"]
    with pytest.raises(ValueError, match="matching start"):
        scan_case(orphan, "broken", tmp_path / "broken")
