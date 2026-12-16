import json
from email.message import Message

import pytest

from benchmarks.mcp import MAX_RESPONSE_BYTES, Client


class Response:
    def __init__(self, status, body=b"", content_type="application/json", session=None):
        self.status = status
        self.body = body
        self.headers = Message()
        self.headers["content-type"] = content_type
        if session:
            self.headers["mcp-session-id"] = session

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, count=-1):
        return self.body if count < 0 else self.body[:count]


def packet(request_id, result=None, error=None):
    data = {"jsonrpc": "2.0", "id": request_id}
    if error is None:
        data["result"] = result
    else:
        data["error"] = error
    return json.dumps(data).encode()


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        return next(self.responses)


def test_initialize_inventory_and_tool_call_with_json_and_sse():
    tools = [{"name": "submit", "description": "Submit", "inputSchema": {"type": "object"}}]
    opener = Opener(
        [
            Response(200, packet(1, {"protocolVersion": "2025-06-18"}), session="opaque-session"),
            Response(202),
            Response(200, packet(2, {"tools": tools})),
            Response(
                200,
                b"event: message\r\ndata: "
                + packet(3, {"content": [{"type": "text", "text": "ok"}], "isError": False})
                + b"\r\n\r\n",
                "text/event-stream",
            ),
            Response(204),
        ]
    )
    with Client("http://127.0.0.1:34343/mcp", "secret", 3, opener=opener) as client:
        assert client.tools() == tools
        assert client.call("submit", {"answer": "No"})["content"][0]["text"] == "ok"
    assert len(opener.calls) == 5
    assert [json.loads(req.data)["method"] for req, _ in opener.calls[:-1]] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert opener.calls[-1][0].get_method() == "DELETE"
    assert all(timeout == 3 for _, timeout in opener.calls)
    assert opener.calls[0][0].get_header("Mcp-session-id") is None
    assert opener.calls[2][0].get_header("Mcp-session-id") == "opaque-session"
    assert opener.calls[3][0].get_header("Authorization") == "Bearer secret"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.0.0.1:80/mcp",
        "http://localhost:80/mcp",
        "http://127.0.0.2:80/mcp",
        "http://127.0.0.1:80/other",
        "http://127.0.0.1/mcp",
        "http://127.0.0.1:80/mcp?redirect=true",
        "http://user:pass@127.0.0.1:80/mcp",
    ],
)
def test_rejects_non_loopback_or_noncanonical_endpoint(endpoint):
    with pytest.raises(ValueError, match="MCP endpoint"):
        Client(endpoint, "token", 2)


def test_rpc_errors_and_oversize_do_not_retry_or_echo_token():
    opener = Opener(
        [
            Response(200, packet(1, {"protocolVersion": "2025-06-18"})),
            Response(202),
            Response(200, packet(2, error={"code": -32601, "message": "secret"})),
        ]
    )
    with (
        Client("http://127.0.0.1:3/mcp", "secret", 1, opener=opener) as client,
        pytest.raises(ValueError, match="MCP RPC -32601") as error,
    ):
        client.tools()
    assert "secret" not in str(error.value)
    assert len(opener.calls) == 3

    huge = Opener([Response(200, b"x" * (MAX_RESPONSE_BYTES + 1))])
    with pytest.raises(ValueError, match="too large"):
        Client("http://127.0.0.1:3/mcp", "token", 1, opener=huge).__enter__()
    assert len(huge.calls) == 1


def test_session_mismatch_and_error_receipt():
    opener = Opener(
        [
            Response(200, packet(1, {"protocolVersion": "2025-06-18"}), session="first"),
            Response(202),
            Response(
                200, packet(2, {"content": [{"type": "text", "text": "bad"}], "isError": True})
            ),
            Response(204),
        ]
    )
    with Client("http://127.0.0.1:3/mcp", "token", 1, opener=opener) as client:
        assert client.call("submit", {})["isError"] is True

    mismatched = Opener(
        [
            Response(200, packet(1, {"protocolVersion": "2025-06-18"}), session="first"),
            Response(202, session="second"),
        ]
    )
    with pytest.raises(ValueError, match="session changed"):
        Client("http://127.0.0.1:3/mcp", "token", 1, opener=mismatched).__enter__()
