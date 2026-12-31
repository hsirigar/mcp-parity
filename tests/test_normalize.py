import asyncio
import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

import httpx2
import pytest
from mcp_types import CallToolResult, TextContent

from toolparity.compare import compare
from toolparity.config import ErrorPattern, McpTool, Normalize, RestEndpoint
from toolparity.mcp_client import McpReply
from toolparity.models import Outcome
from toolparity.normalize import canonical_value, observe_mcp, observe_rest
from toolparity.rest_client import RestClient, RestReply, build_request

ENDPOINT = RestEndpoint(path="/x")
TOOL = McpTool(tool="x")


def tool_error(text, patterns=()):
    result = CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
    return observe_mcp(McpReply(result=result), TOOL, list(patterns), {}).outcome


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, Outcome.SUCCESS),
        (201, Outcome.SUCCESS),
        (307, Outcome.UNCLASSIFIED_ERROR),
        (401, Outcome.UNAUTHENTICATED),
        (403, Outcome.FORBIDDEN),
        (404, Outcome.NOT_FOUND),
        (422, Outcome.INVALID_INPUT),
        (503, Outcome.SERVER_ERROR),
    ],
)
def test_rest_status(status, outcome):
    assert observe_rest(RestReply(status, "{}"), ENDPOINT).outcome is outcome


@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        ("not_found: order 1", Outcome.NOT_FOUND),
        ("Forbidden: nope", Outcome.FORBIDDEN),
        ("1 validation error for call[get_order]\norder_id ...", Outcome.INVALID_INPUT),
        ("Error calling tool 'get_order'", Outcome.SERVER_ERROR),
        ("Unknown tool: 'x'", Outcome.UNCLASSIFIED_ERROR),
        ("the order was not found", Outcome.UNCLASSIFIED_ERROR),
        # The official Python SDK.
        ("Error executing tool get_order: not_found: order 1", Outcome.NOT_FOUND),
        ("Error executing tool a: Error executing tool b: forbidden: x", Outcome.FORBIDDEN),
        (
            "Error executing tool add: 1 validation error for addArguments\nx",
            Outcome.INVALID_INPUT,
        ),
        (
            "Error executing tool add: 1 validation error for Order\nx",
            Outcome.UNCLASSIFIED_ERROR,
        ),
        ("Error executing tool add", Outcome.SERVER_ERROR),
        # The official TypeScript SDK.
        (
            "MCP error -32602: Input validation error: Invalid arguments for tool add: x",
            Outcome.INVALID_INPUT,
        ),
        (
            "MCP error -32602: Output validation error: Invalid structured content for tool add",
            Outcome.SERVER_ERROR,
        ),
        ("MCP error -32602: Tool nope not found", Outcome.UNCLASSIFIED_ERROR),
    ],
)
def test_mcp_error_text(text, outcome):
    assert tool_error(text) is outcome


def test_user_patterns_take_precedence():
    pattern = ErrorPattern(pattern="^not_found: secret", outcome=Outcome.FORBIDDEN)
    assert tool_error("not_found: secret", [pattern]) is Outcome.FORBIDDEN
    # They may describe the tool's own message, without what an SDK puts in front of it.
    wrapped = "Error executing tool x: not_found: secret"
    assert tool_error(wrapped, [pattern]) is Outcome.FORBIDDEN


def test_a_missing_tool_never_looks_like_rejected_input():
    def outcome(message):
        reply = McpReply(rpc_code=-32602, error=f"McpError: {message}")
        return observe_mcp(reply, TOOL, [], {}).outcome

    assert outcome("Invalid arguments for tool x") is Outcome.INVALID_INPUT
    assert outcome("Unknown tool: x") is Outcome.UNCLASSIFIED_ERROR
    assert outcome("MCP error -32602: Tool x not found") is Outcome.UNCLASSIFIED_ERROR


@pytest.mark.parametrize("pattern", ["^unknown tool", "^MCPError: unknown tool", 'tool "x"$'])
def test_user_patterns_apply_to_a_tool_that_the_server_hides(pattern):
    hidden = McpReply(rpc_code=-32602, error='MCPError: unknown tool "x"')
    entry = ErrorPattern(pattern=pattern, outcome=Outcome.FORBIDDEN)
    seen = observe_mcp(hidden, TOOL, [entry], {})
    assert (seen.outcome, seen.unknown_tool) == (Outcome.FORBIDDEN, True)
    # They still do not apply to other protocol errors.
    invalid = McpReply(rpc_code=-32602, error='MCPError: invalid arguments for tool "x"')
    assert observe_mcp(invalid, TOOL, [entry], {}).outcome is Outcome.INVALID_INPUT
    lost = McpReply(rpc_code=-32000, error='MCPError: unknown tool "x"')
    assert observe_mcp(lost, TOOL, [entry], {}).outcome is Outcome.TRANSPORT_ERROR


def test_no_default_pattern_applies_to_an_unknown_tool():
    reply = McpReply(rpc_code=-32602, error="McpError: not found: unknown tool x")
    assert observe_mcp(reply, TOOL, [], {}).outcome is Outcome.UNCLASSIFIED_ERROR


def test_a_tool_that_finds_nothing_is_not_an_unknown_tool():
    def unknown(text):
        result = CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
        return observe_mcp(McpReply(result=result), McpTool(tool="lend"), [], {}).unknown_tool

    assert unknown("Unknown tool: 'lend'") and unknown("MCP error -32602: Tool lend not found")
    assert not unknown("not_found: Tool hammer not found")


def test_only_auth_statuses_of_the_mcp_endpoint_say_something_about_the_call():
    def outcome(status):
        reply = McpReply(http_status=status, error="failed")
        return observe_mcp(reply, TOOL, [], {}).outcome

    assert outcome(401) is Outcome.UNAUTHENTICATED
    assert outcome(403) is Outcome.FORBIDDEN
    # A mistyped MCP URL must never satisfy an expected 'not_found'.
    assert outcome(404) is Outcome.TRANSPORT_ERROR
    assert outcome(None) is Outcome.TRANSPORT_ERROR


def test_results_are_unwrapped_renamed_and_in_utc():
    wrapped = CallToolResult(
        content=[],
        structured_content={"result": [{"orderId": 1, "at": "2026-01-01T02:00:00+02:00"}]},
        _meta={"fastmcp": {"wrap_result": True}},
    )
    mcp = observe_mcp(McpReply(result=wrapped), TOOL, [], {"orderId": "order_id"})
    rest = observe_rest(RestReply(200, '[{"order_id": 1, "at": "2026-01-01T00:00:00Z"}]'), ENDPOINT)
    assert mcp.data == rest.data


def test_a_real_field_named_result_is_not_unwrapped():
    plain = CallToolResult(content=[], structured_content={"result": 1})
    assert observe_mcp(McpReply(result=plain), TOOL, [], {}).data == {"result": 1}


@pytest.mark.parametrize(
    ("value", "texts"),
    [
        (["a", "b"], ["a", "b"]),
        ([], []),
        ([], ["[]"]),
        ([1, 2], ["[1, 2]"]),
        (None, []),
        (5, ["5"]),
        ("5", ["5"]),
        ([{"id": 1}, {"id": 2}], ['{"id":1}', '{"id":2}']),
        ([[1, 2], [3]], ["1", "2", "3"]),
    ],
)
def test_the_wrapper_of_the_official_python_sdk_is_recognised(value, texts):
    content = [TextContent(type="text", text=text) for text in texts]
    result = CallToolResult(content=content, structured_content={"result": value})
    assert observe_mcp(McpReply(result=result), TOOL, [], {}).data == value


def test_an_object_that_only_has_a_result_field_is_not_unwrapped():
    content = [TextContent(type="text", text='{"result": [1]}')]
    result = CallToolResult(content=content, structured_content={"result": [1]})
    assert observe_mcp(McpReply(result=result), TOOL, [], {}).data == {"result": [1]}


def test_lists_as_one_text_block_per_item():
    def data(tool, *texts):
        result = CallToolResult(content=[TextContent(type="text", text=text) for text in texts])
        return observe_mcp(McpReply(result=result), tool, [], {}).data

    assert data(TOOL, '{"id": 1}', "b") == [{"id": 1}, "b"]
    assert data(TOOL, "a") == "a"
    items = McpTool(tool="x", blocks_are_items=True)
    assert data(items, "a") == ["a"]
    assert data(items) == []


def test_everything_a_client_can_read_is_searched_for_forbidden_content():
    def raw(**parts):
        result = CallToolResult.model_validate({"content": []} | parts)
        return observe_mcp(McpReply(result=result), TOOL, [], {}).raw

    leak = "Müller"
    escaped = json.dumps({"name": leak})
    assert leak not in escaped
    assert leak in raw(structured_content={"name": leak})
    assert leak in raw(
        structured_content={"id": 1}, content=[{"type": "text", "text": f"by {leak}"}]
    )
    assert leak in raw(content=[{"type": "text", "text": escaped}])
    assert leak in raw(_meta={"owner": leak})
    resource = {"uri": "file:///x", "mimeType": "text/plain", "text": leak}
    searched = raw(content=[{"type": "resource", "resource": resource}])
    assert leak in searched
    assert "mimeType" not in searched
    assert "text/plain" not in searched
    assert leak in observe_rest(RestReply(200, escaped), ENDPOINT).raw
    assert leak in observe_rest(RestReply(404, escaped), ENDPOINT).raw


def test_unusual_bodies():
    assert observe_rest(RestReply(401, ""), ENDPOINT).message is None
    first_day = '"0001-01-01T00:00:00+05:00"'
    assert observe_rest(RestReply(200, first_day), ENDPOINT).data == json.loads(first_day)


@pytest.mark.parametrize(
    ("one", "other", "equal"),
    [
        ("2026-01-01T00:00:00.123456789Z", "2026-01-01T00:00:00.123456001Z", False),
        ("2026-01-01T00:00:00.1234567Z", "2026-01-01T00:00:00.123456Z", False),
        ("2026-01-01T00:00:00.000000001Z", "2026-01-01T00:00:00Z", False),
        ("2026-01-01T00:00:00.123456789Z", "2026-01-01T05:30:00.123456789000+05:30", True),
        ("2026-01-01T00:00:00.100000000Z", "2026-01-01T01:00:00.1+01:00", True),
        ("2026-01-01T00:00:00.000Z", "2026-01-01T00:00+00:00", True),
    ],
)
def test_timestamps_are_compared_with_every_digit(one, other, equal):
    assert (canonical_value(one) == canonical_value(other)) is equal


@pytest.mark.parametrize(
    "text", ["2026-01-01T00:00:00Z\n", "2026-01-01T00:00.5Z", "2026-13-01T00:00Z"]
)
def test_other_text_is_not_a_timestamp(text):
    assert canonical_value(text) == text


def test_timestamps_are_written_as_in_older_recordings():
    for text in ("0099-01-01T00:00:00", "2026-01-01T10:00:00.1", "2026-01-01T10:00:00.123456"):
        assert canonical_value(text + "+01:00") == (
            datetime.fromisoformat(text + "+01:00").astimezone(UTC).isoformat()
        )


def test_text_only_results_are_parsed_as_json():
    result = CallToolResult(content=[TextContent(type="text", text='{"a": 1}')])
    assert observe_mcp(McpReply(result=result), TOOL, [], {}).data == {"a": 1}


def test_result_path():
    endpoint = RestEndpoint(path="/x", result_path="data.item")
    assert observe_rest(RestReply(200, '{"data": {"item": 1}}'), endpoint).data == 1
    assert observe_rest(RestReply(200, "{}"), endpoint).outcome is Outcome.UNCLASSIFIED_ERROR


def test_requests_are_split_into_path_query_and_body():
    get = RestEndpoint(path="/a/{id}", arg_names={"key": "id"})
    assert build_request(get, {"key": "x/../y", "q": 1, "none": None}) == (
        "/a/x%2F..%2Fy",
        {"q": 1},
        None,
    )
    post = RestEndpoint(method="POST", path="/a", query_args=["dry"])
    assert build_request(post, {"dry": True, "n": None}) == ("/a", {"dry": True}, {"n": None})
    # Without fields, only a required body is sent: an empty one can be invalid.
    assert build_request(post, {"dry": True}) == ("/a", {"dry": True}, None)
    assert build_request(post, {"dry": True}, body_required=True) == ("/a", {"dry": True}, {})
    assert build_request(RestEndpoint(method="DELETE", path="/a"), {}) == ("/a", {}, None)
    whole = RestEndpoint(method="POST", path="/a", body_arg="payload")
    assert build_request(whole, {}) == ("/a", {}, None)
    assert build_request(whole, {}, body_required=True) == ("/a", {}, None)
    assert build_request(whole, {"payload": [1]}) == ("/a", {}, [1])


def test_renaming_never_loses_a_value():
    names = {"order_id": "id", "ref": "id", "id": "order"}
    for given, renamed in [
        ({"order_id": 1}, {"id": 1}),
        ({"order_id": 1, "id": 2}, {"id": 1, "order": 2}),  # Both move, so there is room.
        ({"order_id": 1, "ref": 2}, {"order_id": 1, "ref": 2}),
        # If `id` has to stay, nothing else can be called `id` either.
        ({"order_id": 1, "id": 2, "order": 3}, {"order_id": 1, "id": 2, "order": 3}),
        ({"a": [{"order_id": 1, "ref": 1}], "ref": 5}, {"a": [{"order_id": 1, "ref": 1}], "id": 5}),
    ]:
        for fields in (given, dict(reversed(given.items()))):
            assert canonical_value(fields, names) == renamed


@pytest.mark.parametrize("order", [("id", "order_id"), ("order_id", "id")])
def test_a_wrong_value_cannot_hide_behind_a_renamed_field(order):
    values = {"id": 999, "order_id": 1}
    reply = McpReply(
        result=CallToolResult(content=[], structured_content={name: values[name] for name in order})
    )
    seen = observe_mcp(reply, McpTool(tool="t"), [], {"order_id": "id"})
    differences = compare({"id": 1}, seen.data, Normalize())
    assert {item.path for item in differences} == {"$.id", "$.order_id"}
    [note] = seen.notes
    assert note.startswith("'order_id' was not renamed to 'id'")


def test_values_in_the_address_are_written_as_json():
    endpoint = RestEndpoint(path="/x/{key}")
    value = {"a": [1, True, None], "b": "ü'"}
    path, query, _ = build_request(endpoint, {"key": value, "object": value, "list": [value, [1]]})
    text = '{"a":[1,true,null],"b":"ü\'"}'
    assert unquote(path) == f"/x/{text}"
    assert query == {"object": text, "list": [text, "[1]"]}
    # Simple values look the same with and without this rule, also after httpx2 has written them.
    simple = {"text": "a b", "number": 1.5, "yes": True, "list": ["a", 1, False], "none": None}
    query = build_request(endpoint, {"key": True} | simple)[1]
    sent = str(httpx2.QueryParams(query))
    assert sent == "text=a+b&number=1.5&yes=true&list=a&list=1&list=false"
    assert build_request(endpoint, {"key": True})[0] == "/x/true"


def test_body_arg_sends_explicit_json_null():
    received = []

    class Capture(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append((data, self.headers.get("Content-Type")))
            self.send_response(204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Capture) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            rest = RestClient(f"http://127.0.0.1:{server.server_port}", 3)
            endpoint = RestEndpoint(method="POST", path="/example", body_arg="payload")
            for args, headers in (
                ({}, {}),
                ({"payload": None}, {}),
                ({"payload": None}, {"content-type": "application/merge-patch+json"}),
                ({"payload": False}, {}),
            ):
                reply = asyncio.run(rest.call(endpoint, args, headers))
                assert reply.status == 204
        finally:
            server.shutdown()
            thread.join()
    assert received == [
        (b"", None),
        (b"null", "application/json"),
        (b"null", "application/merge-patch+json"),
        (b"false", "application/json"),
    ]


def nested(levels):
    return "[" * levels + "]" * levels


def test_an_answer_that_is_nested_too_deeply_is_never_a_success():
    def rest(text, status=200):
        return observe_rest(RestReply(status, text), ENDPOINT)

    def mcp(text, structured=None, is_error=False):
        content = [TextContent(type="text", text=text)]
        result = CallToolResult(content=content, structured_content=structured, is_error=is_error)
        return observe_mcp(McpReply(result=result), TOOL, [], {})

    for seen in (rest(nested(100)), mcp(nested(100)), mcp("x", {"a": json.loads(nested(99))})):
        assert seen.outcome is Outcome.SUCCESS
    for levels in (101, 100_000):
        for seen in (rest(nested(levels)), mcp(nested(levels))):
            assert (seen.outcome, seen.data) == (Outcome.UNCLASSIFIED_ERROR, None)
            assert "more than 100 levels" in seen.message
    deep = {"a": json.loads(nested(200))}
    assert mcp("secret", deep).outcome is Outcome.UNCLASSIFIED_ERROR
    # An error keeps its meaning, and the text can still be searched.
    assert rest(nested(101), 403).outcome is Outcome.FORBIDDEN
    assert mcp("not_found: x", deep, is_error=True).outcome is Outcome.NOT_FOUND
    assert "secret" in mcp("secret", deep).raw
    # A text that contains such JSON is an ordinary text.
    assert rest(json.dumps({"text": nested(101)})).outcome is Outcome.SUCCESS
