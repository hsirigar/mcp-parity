"""Turn raw REST and MCP answers into comparable observations."""

import json
import re
from datetime import UTC, datetime
from typing import Any

from mcp_parity.config import ErrorPattern, McpTool, RestEndpoint
from mcp_parity.mcp_client import McpReply
from mcp_parity.models import Observation, Outcome
from mcp_parity.rest_client import RestReply

# Tried after the user's own patterns. The masking and pydantic formats were verified
# against FastMCP 4.2; the "code: message" forms are a common convention.
DEFAULT_ERROR_PATTERNS = [
    ErrorPattern(pattern=pattern, outcome=outcome)
    for pattern, outcome in [
        (r"^\d+ validation errors? for call\[", Outcome.INVALID_INPUT),
        (r"^Input validation error", Outcome.INVALID_INPUT),
        (r"^(unauthenticated|unauthorized|401)\b", Outcome.UNAUTHENTICATED),
        (r"^(forbidden|permission[ _]denied|403|insufficient scope)\b", Outcome.FORBIDDEN),
        (r"^(not[ _]found|404)\b", Outcome.NOT_FOUND),
        (r"^(invalid[ _](input|argument)|validation[ _]error|400|422)\b", Outcome.INVALID_INPUT),
        (r"^(conflict|409)\b", Outcome.CONFLICT),
        (r"^(rate[ _]limited|429)\b", Outcome.RATE_LIMITED),
        (r"^(internal[ _]error|server[ _]error|500)\b", Outcome.SERVER_ERROR),
        (r"^Error calling tool '", Outcome.SERVER_ERROR),
    ]
]
_DATETIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)$")
GATEWAY_STATUSES = {401, 403, 429}
_MISSING = object()


def outcome_from_status(status: int) -> Outcome:
    if 200 <= status < 300:
        return Outcome.SUCCESS
    if status >= 500:
        return Outcome.SERVER_ERROR
    return {
        400: Outcome.INVALID_INPUT,
        401: Outcome.UNAUTHENTICATED,
        403: Outcome.FORBIDDEN,
        404: Outcome.NOT_FOUND,
        409: Outcome.CONFLICT,
        422: Outcome.INVALID_INPUT,
        429: Outcome.RATE_LIMITED,
    }.get(status, Outcome.UNCLASSIFIED_ERROR)


def outcome_from_text(text: str, patterns: list[ErrorPattern]) -> Outcome:
    for entry in [*patterns, *DEFAULT_ERROR_PATTERNS]:
        if re.search(entry.pattern, text, re.IGNORECASE):
            return entry.outcome
    return Outcome.UNCLASSIFIED_ERROR


def canonical_value(value: Any, rename: dict[str, str] | None = None) -> Any:
    """Rename fields and write timestamps in UTC, so equal instants compare equal."""
    if isinstance(value, dict):
        names = rename or {}
        return {names.get(k, k): canonical_value(item, rename) for k, item in value.items()}
    if isinstance(value, list):
        return [canonical_value(item, rename) for item in value]
    if isinstance(value, str) and _DATETIME.match(value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC).isoformat()
        except ValueError:
            return value
    return value


def _select(data: Any, path: str | None) -> Any:
    for part in path.split(".") if path else []:
        if not isinstance(data, dict) or part not in data:
            return _MISSING
        data = data[part]
    return data


def _success(data: Any, result_path: str | None, status: int | None, raw: str) -> Observation:
    selected = _select(data, result_path)
    if selected is _MISSING:
        return Observation(
            outcome=Outcome.UNCLASSIFIED_ERROR,
            http_status=status,
            data=data,
            message=f"the response has no field at result_path '{result_path}'",
            raw=raw,
        )
    return Observation(outcome=Outcome.SUCCESS, http_status=status, data=selected, raw=raw)


def _parse(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text or None


def observe_rest(reply: RestReply, endpoint: RestEndpoint) -> Observation:
    if reply.status is None:
        return Observation(outcome=Outcome.TRANSPORT_ERROR, message=reply.error)
    body = _parse(reply.text)
    outcome = outcome_from_status(reply.status)
    if outcome is not Outcome.SUCCESS:
        detail = body.get("detail", body) if isinstance(body, dict) else body
        message = detail if isinstance(detail, str) else json.dumps(detail)
        return Observation(
            outcome=outcome, http_status=reply.status, message=message, raw=reply.text
        )
    return _success(canonical_value(body), endpoint.result_path, reply.status, reply.text)


def observe_mcp(
    reply: McpReply, tool: McpTool, patterns: list[ErrorPattern], rename: dict[str, str]
) -> Observation:
    if reply.result is None:
        if reply.http_status in GATEWAY_STATUSES or (reply.http_status or 0) >= 500:
            # Rejected before the tool ran, usually by the server's `auth` provider. Other
            # statuses, such as 404 for a wrong URL, say nothing about the tool.
            return Observation(
                outcome=outcome_from_status(reply.http_status or 500),
                http_status=reply.http_status,
                message=f"the MCP endpoint answered HTTP {reply.http_status}",
            )
        if reply.rpc_code == -32602:
            return Observation(outcome=Outcome.INVALID_INPUT, message=reply.error)
        return Observation(outcome=Outcome.TRANSPORT_ERROR, message=reply.error)

    result = reply.result
    text = "\n".join(block.text for block in result.content if block.type == "text")
    raw = text if result.structured_content is None else json.dumps(result.structured_content)
    if result.is_error:
        return Observation(outcome=outcome_from_text(text, patterns), message=text, raw=text)
    data: Any = result.structured_content
    if data is None:
        data = _parse(text)
    elif (result.meta or {}).get("fastmcp", {}).get("wrap_result"):
        # Structured content must be an object, so FastMCP wraps lists and scalars.
        data = data.get("result")
    return _success(canonical_value(data, rename), tool.result_path, None, raw)
