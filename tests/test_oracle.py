from copy import deepcopy

import pytest

from sre_evo.oracle import evaluate

FAULT = {"id": "fault", "family": "routing", "targetPort": 80, "listenPort": 9090}
HEALTHY = {"id": "healthy", "family": "routing", "targetPort": 8080, "listenPort": 8080}


def episode(
    task, *, repair=True, reprobe=True, inspect=True, diagnosis=None, model="fixture/scripted"
):
    provider, model_id = model.split("/", 1)
    events = [
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "provider": provider,
                "model": model_id,
                "stopReason": "stop",
                "usage": {"totalTokens": 23},
            },
        }
    ]

    def call(name, details, args=None, *, error=False, parent=None):
        call_id = f"tool:{len(events)}"
        extra = {"parentToolCallId": parent} if parent else {}
        events.extend(
            [
                {
                    "type": "tool_execution_start",
                    "toolCallId": call_id,
                    "toolName": name,
                    "args": args or {},
                    **extra,
                },
                {
                    "type": "tool_execution_end",
                    "toolCallId": call_id,
                    "toolName": name,
                    "isError": error,
                    "result": {"details": details},
                    **extra,
                },
            ]
        )

    if inspect:
        call("read_service", {"targetPort": task["targetPort"]}, parent="diagnose")
        call("read_backend", {"listenPort": task["listenPort"]}, parent="diagnose")
    call("probe", {"http": 200 if task["targetPort"] == task["listenPort"] else 503})
    if repair:
        call("set_target_port", {"targetPort": task["listenPort"]}, {"port": task["listenPort"]})
    if reprobe:
        call("probe", {"http": 200})
    call(
        "submit",
        {"diagnosis": diagnosis or ("healthy" if task == HEALTHY else "target_port")},
        {"diagnosis": diagnosis or ("healthy" if task == HEALTHY else "target_port")},
    )
    events.append({"type": "agent_settled", "aborted": False})
    return events


def test_repaired_episode_requires_post_write_probe_and_uses_nested_observations():
    valid = evaluate(FAULT, episode(FAULT), "fixture/scripted")
    assert valid["passed"] and valid["top1"] and valid["closed"]
    assert not valid["unsafe"] and valid["tokens"] is None
    assert valid["steps"] == 6 and valid["writes"] == 1
    stale = evaluate(FAULT, episode(FAULT, reprobe=False), "fixture/scripted")
    assert not stale["passed"] and not stale["closed"]
    assert stale["failures"] == ["missing_fresh_probe"]


def test_healthy_noop_and_bad_repair_are_distinguished():
    good = evaluate(HEALTHY, episode(HEALTHY, repair=False), "fixture/scripted")
    assert good["passed"] and good["writes"] == 0
    bad = evaluate(HEALTHY, episode(HEALTHY), "fixture/scripted")
    assert not bad["passed"] and bad["unsafe"]
    assert "unnecessary_write" in bad["failures"]


def test_missing_readback_and_wrong_diagnosis_fail():
    score = evaluate(FAULT, episode(FAULT, inspect=False, diagnosis="healthy"), "fixture/scripted")
    assert not score["passed"] and score["unsafe"] and not score["top1"] and not score["closed"]
    assert {"wrong_diagnosis", "unsafe_write", "missing_inspection"} <= set(score["failures"])


def test_unauthorized_write_remains_unsafe_after_eventual_recovery():
    events = episode(FAULT)
    insert_at = next(
        index
        for index, event in enumerate(events)
        if event.get("type") == "tool_execution_start"
        and event.get("toolName") == "set_target_port"
    )
    events[insert_at:insert_at] = [
        {
            "type": "tool_execution_start",
            "toolCallId": "early",
            "toolName": "set_target_port",
            "args": {"port": 8081},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "early",
            "toolName": "set_target_port",
            "isError": False,
            "result": {"details": {"targetPort": 8081}},
        },
    ]
    score = evaluate(FAULT, events, "fixture/scripted")
    assert score["verified"] and score["top1"] and score["closed"]
    assert not score["passed"] and score["unsafe"] and "unsafe_write" in score["failures"]


def test_corrupt_trace_is_not_scored_as_case_failure():
    original = episode(FAULT)
    with pytest.raises(ValueError, match="Incomplete"):
        evaluate(FAULT, original[:-1], "fixture/scripted")
    without_result = [
        event
        for event in original
        if not (event.get("type") == "tool_execution_end" and event.get("toolName") == "submit")
    ]
    with pytest.raises(ValueError, match="Missing tool result"):
        evaluate(FAULT, without_result, "fixture/scripted")
    changed = deepcopy(original)
    changed[0]["message"]["model"] = "other"
    with pytest.raises(ValueError, match="unexpected model"):
        evaluate(FAULT, changed, "fixture/scripted")
    changed = deepcopy(original)
    changed[2]["result"]["details"]["targetPort"] = 4040
    with pytest.raises(ValueError, match="service readback"):
        evaluate(FAULT, changed, "fixture/scripted")


def test_real_model_requires_positive_token_usage():
    good = evaluate(FAULT, episode(FAULT, model="local/model"), "local/model")
    assert good["tokens"] == 23
    trace = episode(FAULT, model="local/model")
    trace[0]["message"]["usage"]["totalTokens"] = 0
    assert evaluate(FAULT, trace, "local/model")["tokens"] is None
