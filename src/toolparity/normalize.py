"""Turn raw REST and MCP answers into comparable observations."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from mcp_types import CallToolResult

from toolparity.compare import new_names
from toolparity.config import ErrorPattern, McpTool, RestEndpoint
from toolparity.mcp_client import McpReply
from toolparity.models import Observation, Outcome
from toolparity.rest_client import RestReply

# What the official SDKs put in front of a tool's own message: "Error executing tool x: " in
# Python and "MCP error -32602: " in TypeScript. The MCP client adds the name of its exception.
_SDK_PREFIX = re.compile(r"^(Error executing tool \S+: |MCP error -?\d+: |McpError: |MCPError: )+")
# Tried after the user's own patterns. The SDK formats were verified against FastMCP 4.2, the
# Python SDK 2.4, and the TypeScript SDK 1.32; "code: message" is a common convention.
DEFAULT_ERROR_PATTERNS = [
    ErrorPattern(pattern=pattern, outcome=outcome)
    for pattern, outcome in [
        (r"^\d+ validation errors? for call\[", Outcome.INVALID_INPUT),
        # The prefix matters: any other validation error is a bug in the tool.
        (
            r"^Error executing tool \S+: \d+ validation errors? for \w+Arguments\b",
            Outcome.INVALID_INPUT,
        ),
        (r"^Input validation error", Outcome.INVALID_INPUT),
        (r"^(unauthenticated|unauthorized|401)\b", Outcome.UNAUTHENTICATED),
        (r"^(forbidden|permission[ _]denied|403|insufficient scope)\b", Outcome.FORBIDDEN),
        (r"^(not[ _]found|404)\b", Outcome.NOT_FOUND),
        (r"^(invalid[ _](input|argument)|validation[ _]error|400|422)\b", Outcome.INVALID_INPUT),
        (r"^(conflict|409)\b", Outcome.CONFLICT),
        (r"^(rate[ _]limited|429)\b", Outcome.RATE_LIMITED),
        (r"^(internal[ _]error|server[ _]error|500)\b", Outcome.SERVER_ERROR),
        (r"^Output validation error", Outcome.SERVER_ERROR),
        # A crash whose details the server withheld.
        (r"^Error calling tool '", Outcome.SERVER_ERROR),
        (r"^Error executing tool \S+$", Outcome.SERVER_ERROR),
    ]
]
_DATETIME = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)(?:(?<=:\d\d:\d\d)\.(\d+))?(Z|[+-]\d\d:\d\d)", re.ASCII
)
_UNKNOWN_TOOL = re.compile(r"\bUnknown tool\b|\bTool \S+ (not found|disabled)", re.IGNORECASE)
# Parts of a content block that describe it, or that are binary.
_BLOCK_METADATA = {"type", "mimeType", "data", "blob"}
_PROTOCOL_META = ("fastmcp", "io.modelcontextprotocol/")
GATEWAY_STATUSES = {401, 403, 429}
_INVALID_PARAMS, _INTERNAL_ERROR = -32602, -32603
# Not JSON, not a request, and no such method. These are about the protocol, not about the tool.
_PROTOCOL_ERRORS = {-32700, -32600, -32601}
_MISSING = object()
# Answers with more levels than this cannot be compared or written to a report. Real ones have few.
_MAX_DEPTH = 100
_TOO_DEEP = object()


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
    message = _SDK_PREFIX.sub("", text)
    for entry in patterns:
        if any(re.search(entry.pattern, form, re.IGNORECASE) for form in (text, message)):
            return entry.outcome
    return Outcome.UNCLASSIFIED_ERROR


def canonical_value(
    value: Any, rename: dict[str, str] | None = None, kept: set[str] | None = None
) -> Any:
    """Rename fields and write timestamps in UTC, so equal instants compare equal.

    `kept` receives the names of fields that could not be renamed. See `new_names`.
    """
    if isinstance(value, dict):
        names = new_names(value, rename or {})
        if kept is not None and rename:
            kept.update(key for key, name in names.items() if name != rename.get(key, key))
        return {names[key]: canonical_value(item, rename, kept) for key, item in value.items()}
    if isinstance(value, list):
        return [canonical_value(item, rename, kept) for item in value]
    if isinstance(value, str) and (match := _DATETIME.fullmatch(value)):
        seconds, fraction, zone = match.groups()
        try:
            stamp = datetime.fromisoformat(seconds + zone).astimezone(UTC)
        except (ValueError, OverflowError):
            return value
        # Python would cut the fraction after microseconds, but Go and Java send nanoseconds.
        # Six digits or none is how Python writes it, and so how older recordings contain it.
        digits = (fraction or "").rstrip("0")
        return stamp.isoformat().replace("+00:00", f".{digits:0<6}+00:00" if digits else "+00:00")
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
    """The JSON value of a text, the text itself, or `_TOO_DEEP`."""
    try:
        value = json.loads(text)
    except ValueError:
        return text or None
    except RecursionError:
        return _TOO_DEEP
    return _TOO_DEEP if _is_too_deep(value) else value


def _is_too_deep(value: Any) -> bool:
    level = [value] if isinstance(value, dict | list) else []
    for _ in range(_MAX_DEPTH):
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
            if isinstance(child, dict | list)
        ]
        if not level:
            return False
    return True


def _unusable(outcome: Outcome, status: int | None, raw: str) -> Observation:
    """An answer that is nested too deeply. It must not count as a success."""
    success = outcome is Outcome.SUCCESS
    return Observation(
        outcome=Outcome.UNCLASSIFIED_ERROR if success else outcome,
        http_status=status,
        message=f"the response has more than {_MAX_DEPTH} levels, so it cannot be compared",
        raw=raw,
    )


def _strings(value: Any, *, keys: bool = True) -> Iterator[str]:
    """Every piece of text in a JSON value, including JSON that is nested in a string."""
    if isinstance(value, dict):
        for key, item in value.items():
            if keys:
                yield str(key)
            elif key in _BLOCK_METADATA:
                continue
            yield from _strings(item, keys=keys)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, keys=keys)
    elif isinstance(value, str):
        yield value
        if isinstance(nested := _parse(value), dict | list):
            yield from _strings(nested)
    elif value is not None:
        yield json.dumps(value)


def _mcp_strings(result: CallToolResult) -> Iterator[str]:
    """Everything a client can read. Servers do not always put the same in each part."""
    for block in result.content:
        yield from _strings(block.model_dump(mode="json", by_alias=True), keys=False)
    if result.structured_content is not None:
        yield json.dumps(result.structured_content, ensure_ascii=False)
        yield from _strings(result.structured_content)
    for key, item in (result.meta or {}).items():
        if not key.startswith(_PROTOCOL_META):
            yield from _strings(item)


def observe_rest(reply: RestReply, endpoint: RestEndpoint) -> Observation:
    if reply.status is None:
        return Observation(outcome=Outcome.TRANSPORT_ERROR, message=reply.error)
    body = _parse(reply.text)
    outcome = outcome_from_status(reply.status)
    if body is _TOO_DEEP:
        return _unusable(outcome, reply.status, reply.text)
    raw = "\n".join([reply.text, *_strings(body)])
    if outcome is not Outcome.SUCCESS:
        detail = body.get("detail", body) if isinstance(body, dict) else body
        message = detail if isinstance(detail, str | None) else json.dumps(detail)
        return Observation(outcome=outcome, http_status=reply.status, message=message, raw=raw)
    return _success(canonical_value(body), endpoint.result_path, reply.status, raw)


def _is_wrapped(result: CallToolResult, texts: list[str]) -> bool:
    """Whether the structured content is a list or scalar inside `{"result": ...}`.

    Structured content must be an object, so servers wrap other values. FastMCP says so. The
    official Python SDK does not, but its text blocks hold the bare value: as a whole, or one
    block per list item.
    """
    if (result.meta or {}).get("fastmcp", {}).get("wrap_result"):
        return True
    if set(result.structured_content or {}) != {"result"}:
        return False
    value = (result.structured_content or {})["result"]
    if len(texts) == 1 and texts[0] and _parse(texts[0]) == value:
        return True
    items = _flatten(value)
    return len(items) == len(texts) and all(
        text == item or _parse(text) == item for text, item in zip(texts, items, strict=True)
    )


def _flatten(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [leaf for item in value for leaf in _flatten(item)]
    return [] if value is None else [value]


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
        answered = reply.answered and reply.rpc_code not in _PROTOCOL_ERRORS
        if answered or reply.rpc_code == _INVALID_PARAMS:
            text = reply.error or ""
            unknown = bool(_UNKNOWN_TOOL.search(text))
            if unknown:
                # This is not the caller's fault. Only the user can know that this server hides
                # tools, so no default pattern applies.
                outcome = outcome_from_text(text, patterns)
            elif reply.rpc_code == _INVALID_PARAMS:
                outcome = Outcome.INVALID_INPUT
            else:
                outcome = outcome_from_text(text, [*patterns, *DEFAULT_ERROR_PATTERNS])
                if outcome is Outcome.UNCLASSIFIED_ERROR and reply.rpc_code == _INTERNAL_ERROR:
                    outcome = Outcome.SERVER_ERROR
            return Observation(outcome=outcome, message=text, raw=text, unknown_tool=unknown)
        return Observation(outcome=Outcome.TRANSPORT_ERROR, message=reply.error)

    result = reply.result
    texts = [block.text for block in result.content if block.type == "text"]
    if _is_too_deep(result.structured_content):
        outcome = outcome_from_text("\n".join(texts), [*patterns, *DEFAULT_ERROR_PATTERNS])
        return _unusable(outcome if result.is_error else Outcome.SUCCESS, None, "\n".join(texts))
    raw = "\n".join(_mcp_strings(result))
    if result.is_error:
        text = "\n".join(texts)
        return Observation(
            outcome=outcome_from_text(text, [*patterns, *DEFAULT_ERROR_PATTERNS]),
            message=text,
            raw=raw,
            # A tool can also report that something else is missing, such as a hammer.
            unknown_tool=bool(_UNKNOWN_TOOL.search(text)) and tool.tool in text,
        )
    data: Any = result.structured_content
    if data is None:
        parsed = [_parse(text) for text in texts]
        if _TOO_DEEP in parsed:
            return _unusable(Outcome.SUCCESS, None, raw)
        data = parsed if tool.blocks_are_items or len(parsed) > 1 else next(iter(parsed), None)
    elif _is_wrapped(result, texts):
        data = data.get("result")
    kept: set[str] = set()
    seen = _success(canonical_value(data, rename, kept), tool.result_path, None, raw)
    seen.notes = [
        f"'{name}' was not renamed to '{rename[name]}' everywhere, because the tool also returns "
        f"another field that has or would get that name."
        for name in sorted(kept)
    ]
    return seen
