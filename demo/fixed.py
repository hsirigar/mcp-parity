"""The corrected app: one service layer, one set of types, authentication on both interfaces."""

from collections.abc import Callable
from functools import wraps
from typing import Annotated, Any, ParamSpec, TypeVar

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp.dependencies import Depends as MCPDepends
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from pydantic import Field

from demo.auth import principal_for, rest_principal
from demo.database import Database
from demo.models import (
    CustomerId,
    Inventory,
    Order,
    OrderId,
    OrderStatus,
    OrderStatusView,
    OrderSummary,
    Principal,
    Sku,
)
from demo.service import DomainError, OrderService

HTTP_STATUS = {"forbidden": 403, "not_found": 404}
READ_ONLY = {"readOnlyHint": True}

P = ParamSpec("P")
R = TypeVar("R")


class DemoTokenVerifier(TokenVerifier):
    """Authenticates MCP requests against the same credentials REST uses."""

    async def verify_token(self, token: str) -> AccessToken | None:
        principal = principal_for(token)
        if principal is None:
            return None
        return AccessToken(
            token=token, client_id=principal.subject, scopes=[], claims=principal.model_dump()
        )


def mcp_principal() -> Principal:
    token = get_access_token()
    if token is None:
        raise ToolError("unauthenticated: a bearer token is required")
    return Principal.model_validate(token.claims)


RestUser = Annotated[Principal, Depends(rest_principal)]
McpUser = Annotated[Principal, MCPDepends(mcp_principal)]


def domain_errors(func: Callable[P, R]) -> Callable[P, R]:
    """Turn domain errors into ToolError, the only exception text FastMCP does not mask."""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return func(*args, **kwargs)
        except DomainError as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc

    return wrapper


def create_app(
    service_class: type[OrderService] = OrderService,
    *,
    version: str = "1.0.0",
    max_limit: int = 50,
) -> FastAPI:
    app = FastAPI(title="Demo Orders (fixed)", version=version)
    mcp = app.mcp(auth=DemoTokenVerifier())
    service = service_class(Database())
    Limit = Annotated[int, Field(ge=1, le=max_limit)]

    @app.exception_handler(DomainError)
    def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=HTTP_STATUS[exc.code])

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, Any]:
        return {"status": "ok"}

    @app.get("/orders/{order_id}")
    def read_order(order_id: OrderId, principal: RestUser) -> Order:
        return service.get_order(principal, order_id)

    @app.get("/customers/{customer_id}/orders")
    def read_customer_orders(
        customer_id: CustomerId,
        principal: RestUser,
        status: OrderStatus | None = None,
        limit: Limit = 10,
    ) -> list[OrderSummary]:
        return service.list_customer_orders(principal, customer_id, status, limit)

    @app.get("/inventory/{sku}")
    def read_inventory(sku: Sku, principal: RestUser) -> Inventory:
        return service.check_inventory(principal, sku)

    @app.get("/orders/{order_id}/status")
    def read_order_status(order_id: OrderId, principal: RestUser) -> OrderStatusView:
        return service.order_status(principal, order_id)

    @mcp.tool(annotations=READ_ONLY)
    @domain_errors
    def get_order(order_id: OrderId, principal: McpUser) -> Order:
        """Fetch one order, including its items and totals."""
        return service.get_order(principal, order_id)

    @mcp.tool(annotations=READ_ONLY)
    @domain_errors
    def list_customer_orders(
        customer_id: CustomerId,
        principal: McpUser,
        status: OrderStatus | None = None,
        limit: Limit = 10,
    ) -> list[OrderSummary]:
        """List a customer's orders, optionally filtered by status."""
        return service.list_customer_orders(principal, customer_id, status, limit)

    @mcp.tool(annotations=READ_ONLY)
    @domain_errors
    def check_inventory(sku: Sku, principal: McpUser) -> Inventory:
        """Check how many units of a SKU are available to sell."""
        return service.check_inventory(principal, sku)

    @mcp.tool(annotations=READ_ONLY)
    @domain_errors
    def get_order_status(order_id: OrderId, principal: McpUser) -> OrderStatusView:
        """Get the fulfilment status of an order."""
        return service.order_status(principal, order_id)

    return app


app = create_app()
