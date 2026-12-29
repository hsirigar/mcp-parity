"""Real MCP protocol calls over Streamable HTTP."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ClientError, FastMCPError, McpError
from mcp_types import CallToolResult, Tool
from pydantic import ValidationError

from toolparity.errors import TargetError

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
            raise TargetError(message)
        return {tool.name: tool for tool in tools}

    async def _run(
        self, headers: dict[str, str], action: Callable[[Client[Any]], Awaitable[T]]
    ) -> tuple[McpReply, T | None]:
        # The MCP SDK reports a rejected request as a generic error, so the HTTP status that
        # distinguishes a 401 from a 500 has to be read from the responses themselves.
        # Only the latest POST counts: protocol negotiation may involve rejected probes.
        last_status: int | None = None

        async def note_status(response: httpx2.Response) -> None:
            nonlocal last_status
            if response.request.method == "POST":
                last_status = response.status_code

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
                event_hooks={"response": [note_status]},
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
            return (
                McpReply(
                    http_status=last_status if (last_status or 0) >= 400 else None,
                    rpc_code=getattr(exc, "code", None),
                    error=f"{type(exc).__name__}: {exc}",
                ),
                None,
            )
