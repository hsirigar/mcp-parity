"""An app unrelated to the demo, with habits the toolkit must cope with."""

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import Response, StreamingResponse
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from pydantic import BaseModel, Field

app = FastAPI(title="Extra")
mcp = app.mcp("/assistant")
writes: list[str] = []
items = {1, 2}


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


class SearchRequest(BaseModel):
    text: str = ""
    limit: int = 10


@app.post("/search")
def search(body: SearchRequest) -> SearchRequest:
    return body


@mcp.tool(name="search")
def search_tool(text: str = "", limit: int = 10) -> SearchRequest:
    return SearchRequest(text=text, limit=limit)


@app.post("/reports")
def report(body: QuoteRequest | None = None) -> dict[str, str]:
    # An empty object is invalid here, because a product is required once there is a body.
    return {"about": body.product if body else "everything"}


@mcp.tool(name="report")
def report_tool(
    product: str | None = None,
    units: Annotated[int, Field(ge=1)] | None = None,
    note: str | None = None,
) -> dict[str, str]:
    return {"about": product or "everything"}


@app.get("/slow")
def slow() -> int:
    time.sleep(3)
    return 1


@mcp.tool(name="slow")
def slow_tool() -> int:
    time.sleep(3)
    return 1


@app.get("/endless")
async def endless() -> StreamingResponse:
    async def parts() -> AsyncIterator[bytes]:
        yield b"{"
        while True:
            await asyncio.sleep(0.1)
            yield b" "

    return StreamingResponse(parts(), media_type="application/json")


ODD = {"half": '{"name": "bad \\ud800 text", "\\udfff": 1}', "deep": "[" * 100_000 + "]" * 100_000}


@app.get("/odd/{kind}")
def odd(kind: str) -> Response:
    return Response(ODD[kind], media_type="application/json")


@mcp.tool(name="odd", annotations={"readOnlyHint": True})
def odd_tool(kind: str) -> ToolResult:
    return ToolResult(content=ODD[kind])


@app.get("/echo")
def echo(authorization: Annotated[str, Header()]) -> dict[str, Any]:
    return {"seen": authorization, "api_key": "abc", "old_secret": ["abc"]}


@mcp.tool(name="echo")
def echo_tool() -> dict[str, Any]:
    seen = get_http_headers(include={"authorization"})["authorization"]
    return {"seen": seen, "api_key": "abc", "old_secret": ["abc"]}


@app.get("/keys")
def keys() -> dict[str, Any]:
    rows = [{"password": "word-of-rest"}]
    return {"api_key": "key-of-rest", "old_secret": ["key-of-rest", "key-of-both"], "rows": rows}


@mcp.tool(name="keys")
def keys_tool() -> dict[str, Any]:
    rows = [{"password": "word-of-mcp"}]
    return {"api_key": "key-of-mcp", "old_secret": ["key-of-mcp", "key-of-both"], "rows": rows}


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


@app.get("/tasks/{task_id}")
def task(task_id: int) -> dict[str, Any]:
    if task_id != 1:
        raise HTTPException(404, "no such task")
    return {"id": 1, "title": "Water the plants", "done": False}


@mcp.tool(name="task")
def task_tool(task_id: int) -> str:
    if task_id == 3:
        return "Error: there is no task 3"
    if task_id != 1:
        raise ToolError("not_found: no such task")
    return "[ ] Water the plants (task 1, private note: buy fertiliser)"


class HidesTools(Middleware):
    """Callers who may not use a tool are told that it does not exist."""

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        caller = get_http_headers(include={"authorization"}).get("authorization")
        if context.message.name == "audit" and caller != "Bearer user-secret-token":
            raise NotFoundError("Unknown tool: 'audit'")
        return await call_next(context)

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        caller = get_http_headers(include={"authorization"}).get("authorization")
        tools = await call_next(context)
        return [t for t in tools if t.name != "purge" or caller == "Bearer user-secret-token"]


mcp.add_middleware(HidesTools())


@app.get("/audit")
def audit(authorization: Annotated[str, Header()] = "") -> dict[str, int]:
    if authorization != "Bearer user-secret-token":
        raise HTTPException(403, "not for you")
    return {"entries": 3}


@mcp.tool(name="audit")
def audit_tool() -> dict[str, int]:
    return {"entries": 3}


def delete(item_id: int) -> bool:
    known = item_id in items
    items.discard(item_id)
    return known


@app.delete("/items/{item_id}")
def delete_item(item_id: int) -> dict[str, bool]:
    if not delete(item_id):
        raise HTTPException(404, "no such item")
    return {"deleted": True}


@mcp.tool(name="delete_item")
def delete_item_tool(item_id: int) -> dict[str, bool]:
    if not delete(item_id):
        raise ToolError("not_found: no such item")
    return {"deleted": True}


@app.get("/profile")
def profile() -> dict[str, int]:
    return {"id": 1}


@mcp.tool(name="profile")
def profile_tool() -> ToolResult:
    # What a model reads and what a program reads can differ.
    return ToolResult(content="Profile 1, owned by Müller", structured_content={"id": 1})


@mcp.tool(name="write", annotations={"readOnlyHint": False})
def write() -> str:
    writes.append("x")
    return "written"


@mcp.tool(name="purge", annotations={"readOnlyHint": False, "destructiveHint": True})
def purge() -> str:
    # Listed only for the user, but it runs for everybody.
    writes.append("purged")
    return "purged"


notes: dict[int, str] = {}


def add_note(text: str) -> dict[str, Any]:
    number = len(notes) + 100
    notes[number] = text
    return {"id": number, "text": text}


@app.post("/notes", status_code=201)
def create_note(text: Annotated[str, Body(embed=True)]) -> dict[str, Any]:
    return add_note(text)


@mcp.tool(name="create_note")
def create_note_tool(text: str) -> dict[str, Any]:
    return add_note(text)


@app.get("/notes/{note_id}")
def get_note(note_id: int) -> dict[str, Any]:
    if note_id not in notes:
        raise HTTPException(404, "no such note")
    return {"id": note_id, "text": notes[note_id]}


@mcp.tool(name="get_note")
def get_note_tool(note_id: int) -> dict[str, Any]:
    if note_id not in notes:
        raise ToolError("not_found: no such note")
    # A defect to find.
    return {"id": note_id, "text": notes[note_id].removesuffix("!")}
