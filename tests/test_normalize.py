import pytest
from mcp_types import CallToolResult, TextContent

from mcp_parity.config import ErrorPattern, McpTool, RestEndpoint
from mcp_parity.mcp_client import McpReply
from mcp_parity.models import Outcome
from mcp_parity.normalize import observe_mcp, observe_rest
from mcp_parity.rest_client import RestReply, build_request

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
    ],
)
def test_mcp_error_text(text, outcome):
    assert tool_error(text) is outcome


def test_user_patterns_take_precedence():
    pattern = ErrorPattern(pattern="^not_found: secret", outcome=Outcome.FORBIDDEN)
    assert tool_error("not_found: secret", [pattern]) is Outcome.FORBIDDEN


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
    whole = RestEndpoint(method="POST", path="/a", body_arg="payload")
    assert build_request(whole, {"payload": [1]}) == ("/a", {}, [1])
