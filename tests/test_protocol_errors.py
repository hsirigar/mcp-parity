"""Servers that reject a call with a protocol error, and connections that fail in similar ways."""

import asyncio
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from toolparity.config import ErrorPattern, McpTool
from toolparity.mcp_client import McpClient
from toolparity.models import Outcome
from toolparity.normalize import observe_mcp

ANYTHING_IS_FORBIDDEN = [ErrorPattern(pattern="", outcome=Outcome.FORBIDDEN)]
ERRORS = {
    "json": (-32003, "tenant 7 is off limits"),
    "sse": (-32000, "tenant 7 is off limits"),
    "gzip": (-32001, "tenant 7 is off limits"),
    "convention": (-32001, "not_found: order 9"),
    "internal": (-32603, "Internal server error"),
    "hidden": (-32001, "Unknown tool: hidden"),
    "protocol": (-32601, "Method not found"),
}


class RawServer(BaseHTTPRequestHandler):
    """Speaks JSON-RPC without an SDK. The name of the tool selects what happens to the call."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_error(405)

    def do_DELETE(self):
        self.send_error(405)

    def answer(self, body, status=200, **headers):
        self.send_response(status)
        for name, value in ({"Content-Type": "application/json"} | headers).items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method, reply = request["method"], {"jsonrpc": "2.0", "id": request.get("id")}
        if "id" not in request:
            return self.answer(b"", 202)
        if method == "initialize":
            version = request["params"]["protocolVersion"]
            about = {"serverInfo": {"name": "raw", "version": "1"}, "capabilities": {"tools": {}}}
            return self.answer(
                json.dumps(reply | {"result": about | {"protocolVersion": version}}).encode()
            )
        if method != "tools/call":
            error = {"code": -32601, "message": "Method not found"}
            return self.answer(json.dumps(reply | {"error": error}).encode())

        tool = request["params"]["name"]
        if tool in ERRORS:
            code, message = ERRORS[tool]
            body = json.dumps(reply | {"error": {"code": code, "message": message}}).encode()
            if tool == "sse":
                event = b"event: message\r\ndata: " + body + b"\r\n\r\n"
                return self.answer(event, **{"Content-Type": "text/event-stream"})
            if tool == "gzip":
                return self.answer(gzip.compress(body), Content_Encoding="gzip")
            return self.answer(body)
        if tool == "dropped":
            return self.answer(b": wait\r\n\r\n", **{"Content-Type": "text/event-stream"})
        if tool == "html":
            return self.answer(b"<html>", **{"Content-Type": "text/html"})
        if tool == "garbage":
            return self.answer(b"{")
        if tool == "gone":
            return self.answer(b"gone", 404)
        time.sleep(1.5)  # "slow"
        return self.answer(b"{}")


@pytest.fixture(scope="module")
def raw_url():
    with ThreadingHTTPServer(("127.0.0.1", 0), RawServer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/mcp"
        server.shutdown()


def observe(url, tool, patterns=()):
    reply = asyncio.run(McpClient(url, 1).call(tool, {}, {}))
    return observe_mcp(reply, McpTool(tool=tool), list(patterns), {})


@pytest.mark.parametrize("tool", ["json", "sse", "gzip"])
def test_error_patterns_apply_to_a_protocol_error(raw_url, tool):
    pattern = ErrorPattern(pattern="^tenant .* off limits$", outcome=Outcome.FORBIDDEN)
    seen = observe(raw_url, tool, [pattern])
    assert (seen.outcome, "off limits" in seen.raw) == (Outcome.FORBIDDEN, True)
    assert observe(raw_url, tool).outcome is Outcome.UNCLASSIFIED_ERROR


def test_known_messages_and_codes_need_no_pattern(raw_url):
    assert observe(raw_url, "convention").outcome is Outcome.NOT_FOUND
    assert observe(raw_url, "internal").outcome is Outcome.SERVER_ERROR


def test_an_unknown_tool_is_recognised_under_any_code(raw_url):
    # The runner uses this to refuse a misspelled name.
    assert observe(raw_url, "hidden", ANYTHING_IS_FORBIDDEN).unknown_tool
    assert observe(raw_url, "hidden").outcome is Outcome.UNCLASSIFIED_ERROR


@pytest.mark.parametrize("tool", ["dropped", "html", "garbage", "gone", "slow", "protocol"])
def test_a_failed_connection_is_never_an_answer(raw_url, tool):
    seen = observe(raw_url, tool, ANYTHING_IS_FORBIDDEN)
    assert seen.outcome is Outcome.TRANSPORT_ERROR


def test_a_refused_connection_is_never_an_answer():
    seen = observe("http://127.0.0.1:1/mcp", "json", ANYTHING_IS_FORBIDDEN)
    assert seen.outcome is Outcome.TRANSPORT_ERROR
