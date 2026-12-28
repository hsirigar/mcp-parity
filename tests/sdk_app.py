"""A server built with the official Python SDK instead of FastMCP, next to a REST API."""

from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Path
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

mcp = MCPServer("Official SDK")
mcp_app = mcp.streamable_http_app()
app = FastAPI(title="Official SDK", lifespan=mcp_app.router.lifespan_context)


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {}


@app.get("/orders/{order_id}")
def read_order(order_id: Annotated[int, Path(ge=1)]) -> dict[str, Any]:
    if order_id != 1:
        raise HTTPException(404, "no such order")
    return {"id": 1, "total": 5}


@mcp.tool()
def get_order(order_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    if order_id != 1:
        raise ToolError("not_found: no such order")
    return {"id": 1, "total": 5}


@app.get("/tags")
def read_tags(prefix: str = "") -> list[str]:
    return [tag for tag in ("a", "ab", "b") if tag.startswith(prefix)]


@mcp.tool()
def list_tags(prefix: str = "") -> list[str]:
    return read_tags(prefix)


@app.get("/count")
def read_count() -> int:
    return 3


@mcp.tool()
def count() -> int:
    return 3


@app.get("/crash")
def read_crash() -> int:
    raise RuntimeError("boom")


@mcp.tool()
def crash() -> int:
    raise RuntimeError("boom")


app.mount("/", mcp_app)
