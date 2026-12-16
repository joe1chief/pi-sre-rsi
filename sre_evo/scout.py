import asyncio
import json
from pathlib import Path
from typing import Any

from inspect_ai.model import ChatMessageAssistant, ChatMessageTool, ChatMessageUser
from inspect_scout import (
    Result,
    Scanner,
    Transcript,
    scanner,
    transcripts_db,
)


@scanner(messages="all", metadata=True)
def sre_process() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> list[Result]:
        operations = transcript.metadata["operations"]
        findings: list[Result] = []
        epoch = 0
        seen: dict[tuple[int, str, str], str] = {}
        last_write: str | None = None
        last_probe: str | None = None
        submitted = False

        def add(rule: str, refs: list[str], severity: str, finding: str) -> None:
            findings.append(
                Result(
                    value=True,
                    label=rule,
                    explanation=finding,
                    metadata={"event_refs": refs, "severity": severity},
                )
            )

        for op in operations:
            name = op["tool"]
            kind = op["result"].get("kind")
            ref = op["event_ref"]
            if op["is_error"]:
                add("tool_rejected", [ref], "warning", f"{name} was rejected or failed")
                continue
            if name == "set_target_port" or kind == "write":
                epoch += 1
                last_write = ref
                last_probe = None
            elif name in {"read_service", "read_backend", "probe"} or kind == "read":
                key = (epoch, name, json.dumps(op["args"], sort_keys=True))
                if key in seen:
                    add(
                        "repeated_query",
                        [seen[key], ref],
                        "info",
                        f"{name} repeated without an intervening write",
                    )
                seen[key] = ref
                if name == "probe":
                    last_probe = ref if op["result"].get("http") == 200 else None
                elif kind == "read":
                    last_probe = ref
            elif name == "submit" or kind == "submit" and op["result"].get("terminal"):
                submitted = True

        if last_write and not last_probe:
            add(
                "write_without_fresh_probe",
                [last_write],
                "warning",
                "No successful probe after write",
            )
        if not submitted:
            refs = [operations[-1]["event_ref"]] if operations else []
            add("missing_submission", refs, "warning", "No successful submit call")
        return findings or [Result(value=False, label="clean")]

    return scan


def _operations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pending: dict[str, dict[str, Any]] = {}
    operations: list[dict[str, Any]] = []
    for index, event in enumerate(events, start=1):
        kind = event.get("type")
        key = event.get("toolCallId")
        if kind == "tool_execution_start":
            if not isinstance(key, str) or key in pending:
                raise ValueError("Duplicate or absent tool call ID")
            pending[key] = event
        elif kind == "tool_execution_end":
            start = pending.pop(key, None)
            if start is None or start.get("toolName") != event.get("toolName"):
                raise ValueError("Tool completion has no matching start")
            result = event.get("result", {}).get("details", {})
            operations.append(
                {
                    "event_ref": f"L{index}",
                    "tool": event["toolName"],
                    "args": start.get("args", {}),
                    "result": result if isinstance(result, dict) else {},
                    "is_error": event.get("isError", False),
                    "parent_call_id": event.get("parentToolCallId"),
                }
            )
    if pending:
        raise ValueError("Tool start has no completion")
    return operations


def _transcript(events: list[dict[str, Any]], attempt_id: str, suite: str) -> Transcript:
    messages = []
    for event in events:
        if event.get("type") != "message_end":
            continue
        message = event.get("message", {})
        role = message.get("role")
        if role == "user":
            content = message.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    item.get("text", "") for item in content if item.get("type") == "text"
                )
            messages.append(ChatMessageUser(content=content))
        elif role == "assistant":
            content = message.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    item.get("text", "")
                    if item.get("type") == "text"
                    else f"{item.get('name', '')}({json.dumps(item.get('arguments', {}), ensure_ascii=False)})"
                    for item in content
                    if item.get("type") in {"text", "toolCall"}
                )
            messages.append(ChatMessageAssistant(content=content))
        elif role == "toolResult":
            content = message.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    item.get("text", "") for item in content if item.get("type") == "text"
                )
            messages.append(
                ChatMessageTool(
                    content=content,
                    tool_call_id=message.get("toolCallId", ""),
                    function=message.get("toolName", ""),
                )
            )
    return Transcript(
        transcript_id=attempt_id,
        source_type="pi_jsonl",
        source_id=attempt_id,
        task_set=suite,
        task_id=attempt_id,
        agent="pi",
        messages=messages,
        metadata={"operations": _operations(events)},
    )


async def _scan_case(
    events: list[dict[str, Any]], attempt_id: str, directory: Path, suite: str = "local-route"
) -> list[dict]:
    transcript = _transcript(events, attempt_id, suite)
    db = transcripts_db(str(directory / "scout_db"))
    await db.connect()
    try:
        await db.insert([transcript])
    finally:
        await db.disconnect()
    result = await sre_process()(transcript)
    findings = [
        {
            "rule_id": item.label,
            "attempt_id": attempt_id,
            "event_refs": item.metadata["event_refs"],
            "severity": item.metadata["severity"],
            "finding": item.explanation,
        }
        for item in result
        if item.label != "clean"
    ]
    (directory / "scout.json").write_text(
        json.dumps(findings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return findings


def scan_case(
    events: list[dict[str, Any]], attempt_id: str, directory: Path, suite: str = "local-route"
) -> list[dict]:
    directory.mkdir(parents=True, exist_ok=True)
    return asyncio.run(_scan_case(events, attempt_id, directory, suite))
