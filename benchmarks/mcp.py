import json
import math
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PROTOCOL = "2025-06-18"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise ValueError("MCP redirect refused")


class Client:
    def __init__(self, url: str, token: str, timeout: float, *, opener=None):
        parsed = urlsplit(url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid MCP port") from exc
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or port is None
            or not 1 <= port <= 65535
            or parsed.path != "/mcp"
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise ValueError("MCP endpoint must be http://127.0.0.1:<port>/mcp")
        if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
            raise ValueError("Invalid MCP bearer token")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid MCP timeout")
        self.url = url
        self._token = token
        self.timeout = timeout
        self._opener = opener or build_opener(ProxyHandler({}), _RejectRedirects())
        self._session: str | None = None
        self._next_id = 0

    def __enter__(self):
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "pi-sre-evo", "version": "1"},
            },
        )
        if not isinstance(result, dict) or not isinstance(result.get("protocolVersion"), str):
            raise TypeError("Invalid MCP initialize response")
        self._rpc("notifications/initialized", notification=True)
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self):
        if self._session is None:
            return
        session, self._session = self._session, None
        request = Request(
            self.url,
            headers=self._headers(session),
            method="DELETE",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                if response.status not in (200, 202, 204):
                    raise ValueError(f"MCP session close HTTP {response.status}")
        except HTTPError as error:
            if error.code not in (404, 405):
                raise ValueError(f"MCP session close HTTP {error.code}") from None

    def tools(self) -> list[dict]:
        result = self._rpc("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list) or any(
            not isinstance(tool, dict)
            or not isinstance(tool.get("name"), str)
            or not isinstance(tool.get("inputSchema"), dict)
            for tool in tools
        ):
            raise ValueError("Invalid MCP tool inventory")
        if len({tool["name"] for tool in tools}) != len(tools):
            raise ValueError("Duplicate MCP tool name")
        return tools

    def call(self, name: str, arguments: dict) -> dict:
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise ValueError("Invalid MCP tool call")
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict) or not isinstance(result.get("content"), list):
            raise TypeError("Invalid MCP tool result")
        if result.get("isError", False) not in (True, False):
            raise ValueError("Invalid MCP tool error flag")
        return {**result, "isError": result.get("isError", False)}

    def _headers(self, session: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL,
        }
        if session:
            headers["Mcp-Session-Id"] = session
        return headers

    def _rpc(self, method: str, params: dict | None = None, *, notification: bool = False):
        if not notification:
            self._next_id += 1
            request_id = self._next_id
        body = {"jsonrpc": "2.0", "method": method}
        if not notification:
            body["id"] = request_id
        if params is not None:
            body["params"] = params
        request = Request(
            self.url,
            data=json.dumps(body, separators=(",", ":")).encode(),
            headers=self._headers(self._session),
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                status = response.status
                session = response.headers.get("mcp-session-id")
                if session:
                    if self._session and session != self._session:
                        raise ValueError("MCP session changed")
                    self._session = session
                if status == 202 and notification:
                    return None
                if status != 200:
                    raise ValueError(f"MCP HTTP {status}")
                data = response.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise ValueError("MCP response too large")
                content_type = response.headers.get("content-type", "")
        except HTTPError as error:
            raise ValueError(f"MCP HTTP {error.code}") from None
        except URLError:
            raise ConnectionError("MCP transport failed") from None
        if notification:
            return None
        if "text/event-stream" in content_type:
            packets = []
            for chunk in data.decode().replace("\r\n", "\n").split("\n\n"):
                lines = [
                    line[5:].lstrip() for line in chunk.splitlines() if line.startswith("data:")
                ]
                if lines and "\n".join(lines) != "[DONE]":
                    packets.append(json.loads("\n".join(lines)))
            packet = next((item for item in packets if item.get("id") == request_id), None)
        elif "application/json" in content_type:
            packet = json.loads(data)
        else:
            raise ValueError("Unexpected MCP content type")
        if (
            not isinstance(packet, dict)
            or packet.get("jsonrpc") != "2.0"
            or packet.get("id") != request_id
        ):
            raise ValueError("Invalid MCP response identity")
        if packet.get("error"):
            error = packet["error"]
            code = error.get("code") if isinstance(error, dict) else "unknown"
            raise ValueError(f"MCP RPC {code}")
        if "result" not in packet:
            raise ValueError("Missing MCP result")
        return packet["result"]
