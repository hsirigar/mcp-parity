"""An app unrelated to the demo, with habits the toolkit must cope with."""

import time
from typing import Annotated, Any

from fastapi import FastAPI, Header
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from pydantic import BaseModel, Field

app = FastAPI(title="Extra")
mcp = app.mcp("/assistant")
writes: list[str] = []


class QuoteRequest(BaseModel):
    product: str
    units: Annotated[int, Field(ge=1)]
    note: str | None = None


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"writes": writes}


@app.post("/quotes", status_code=201)
def create_quote(body: QuoteRequest, currency: str = "EUR") -> dict[str, Any]:
    return {"data": {"productName": body.product, "price": body.units * 2.5, "currency": currency}}


@mcp.tool
def quote(
    product_name: str,
    units: Annotated[int, Field(ge=1)],
    note: str | None = None,
    currency: str = "EUR",
) -> dict[str, Any]:
    return {"product_name": product_name, "price": units * 2.5, "currency": currency}


@app.get("/slow")
def slow() -> int:
    time.sleep(3)
    return 1


@mcp.tool(name="slow")
def slow_tool() -> int:
    time.sleep(3)
    return 1


@app.get("/echo")
def echo(authorization: Annotated[str, Header()]) -> dict[str, str]:
    return {"seen": authorization, "api_key": "abc"}


@mcp.tool(name="echo")
def echo_tool() -> dict[str, str]:
    return {"seen": get_http_headers(include={"authorization"})["authorization"], "api_key": "abc"}


@app.get("/crash")
def crash() -> int:
    raise RuntimeError("boom")


@mcp.tool(name="crash")
def crash_tool() -> int:
    raise RuntimeError("boom")


@mcp.tool(name="bad_output")
def bad_output() -> QuoteRequest:
    # A validation error raised by the tool body is not the caller's fault.
    return QuoteRequest.model_validate({"units": 0})


@mcp.tool(name="custom_error")
def custom_error() -> int:
    raise ToolError("E-1234 no such thing")


@mcp.tool(name="write", annotations={"readOnlyHint": False})
def write() -> str:
    writes.append("x")
    return "written"
