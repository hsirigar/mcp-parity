"""Real MCP protocol calls over Streamable HTTP."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ClientError, FastMCPError, McpError
from mcp_types import CallToolResult, Tool
from pydantic import ValidationError

from toolparity.errors import RefusedError, TargetError

T = TypeVar("T")


def unsafe_reason(tool: Tool) -> str | None:
    """Server annotations can veto a read-only designation, never grant one."""
    hints = tool.annotations
    if hints and (hints.read_only_hint is False or hints.destructive_hint):
        return "the server declares this tool is not read-only"
    return None


@dataclass(frozen=True)
class McpReply:
    """A tool result, or the reason there is none."""

    result: CallToolResult | None = None
    http_status: int | None = None
    rpc_code: int | None = None
    error: str | None = None
    # Whether the server itself sent this error as its answer to the call.
    answered: bool = False


class _Copy(httpx2.AsyncByteStream):
    """Passes a response on as it arrives and keeps a copy."""

    def __init__(self, response: httpx2.Response) -> None:
        self._stream = response.stream
        self._headers = response.headers
        self._chunks: list[bytes] = []

    async def __aiter__(self) -> AsyncIterator[bytes]:
        assert isinstance(self._stream, httpx2.AsyncByteStream)  # noqa: S101
        async for chunk in self._stream:
            self._chunks.append(chunk)
            yield chunk

    async def aclose(self) -> None:
        if isinstance(self._stream, httpx2.AsyncByteStream):
            await self._stream.aclose()

    def has_error(self, code: Any, message: Any) -> bool:
        """Whether the server sent this JSON-RPC error, as JSON or as a server-sent event."""
        try:
            text = httpx2.Response(200, headers=self._headers, content=b"".join(self._chunks)).text
        except httpx2.HTTPError:  # Compressed and incomplete.
            return False
        events = re.split(r"\r?\n\r?\n", text)
        for part in (text, *("\n".join(re.findall(r"(?m)^data: ?(.*)$", e)) for e in events)):
            try:
                error = json.loads(part)["error"]
                if (error["code"], error["message"]) == (code, message):
                    return True
            except (ValueError, LookupError, TypeError):
                continue
        return False


class McpClient:
    """Opens one connection per call, so no identity can reuse another's session."""

    def __init__(self, url: str, timeout: float) -> None:
        self._url = url
        self._timeout = timeout

    async def call(self, tool: str, args: dict[str, Any], headers: dict[str, str]) -> McpReply:
        # call_tool_mcp returns the protocol result as is, including errors.
        reply, result = await self._run(headers, lambda client: client.call_tool_mcp(tool, args))
        return reply if result is None else McpReply(result=result)

    async def list_tools(self, headers: dict[str, str]) -> dict[str, Tool]:
        reply, tools = await self._run(headers, lambda client: client.list_tools())
        if tools is None:
            status = f" (HTTP {reply.http_status})" if reply.http_status else ""
            message = f"cannot list MCP tools{status}: {reply.error}"
            if reply.http_status in (401, 403):
                message += ". Set 'discovery_identity' to an identity that may list tools."
                raise RefusedError(message)
            raise RefusedError(message) if reply.answered else TargetError(message)
        return {tool.name: tool for tool in tools}

    async def _run(
        self, headers: dict[str, str], action: Callable[[Client[Any]], Awaitable[T]]
    ) -> tuple[McpReply, T | None]:
        # The MCP SDK reports a rejected request as a generic error, so the HTTP status that
        # distinguishes a 401 from a 500 has to be read from the responses themselves.
        # Only the latest POST counts: protocol negotiation may involve rejected probes.
        last_status: int | None = None
        # The client reports a lost connection with codes that servers use as well, such as -32000.
        # Only what the server really sent shows whether it answered the call.
        connected = False
        sent: _Copy | None = None

        async def note_response(response: httpx2.Response) -> None:
            nonlocal last_status, sent
            if response.request.method == "POST":
                last_status = response.status_code
                response.stream = sent = _Copy(response)

        def client_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
            **options: Any,
        ) -> httpx2.AsyncClient:
            return httpx2.AsyncClient(
                headers=headers,
                timeout=timeout or httpx2.Timeout(self._timeout, read=None),
                auth=auth,
                event_hooks={"response": [note_response]},
                **options,
            )

        transport = StreamableHttpTransport(
            self._url,
            headers=headers,
            httpx_client_factory=client_factory,
        )
        try:
            async with (
                asyncio.timeout(self._timeout),
                Client(transport, timeout=self._timeout) as client,
            ):
                connected = True
                return McpReply(), await action(client)
        except TimeoutError:
            return McpReply(error=f"no answer within {self._timeout:g}s"), None
        except (
            httpx2.HTTPError,
            httpx2.InvalidURL,
            OSError,
            McpError,
            ClientError,
            FastMCPError,
            ValidationError,
            RuntimeError,  # FastMCP wraps connection and session failures.
        ) as exc:
            code = getattr(exc, "code", None)
            return (
                McpReply(
                    http_status=last_status if (last_status or 0) >= 400 else None,
                    rpc_code=code,
                    error=f"{type(exc).__name__}: {exc}",
                    answered=bool(connected and sent and sent.has_error(code, str(exc))),
                ),
                None,
            )
