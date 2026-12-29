"""INTENTIONALLY VULNERABLE demo app. Local use only, synthetic data only.

Every defect is a mistake that is easy to make when adding `app.mcp()` to an existing API.
Each is labelled DEFECT and is caught by parity.yaml. Requests that do not come from the
loopback interface are refused.
"""

from datetime import datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastmcp.dependencies import CurrentHeaders
from fastmcp.dependencies import Depends as MCPDepends
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from demo.auth import loopback_only, principal_for, rest_principal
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

RestUser = Annotated[Principal, Depends(rest_principal)]


def header_principal(headers: dict[str, str] = CurrentHeaders()) -> Principal:  # noqa: B008
    principal = principal_for(headers.get("authorization", "").removeprefix("Bearer "))
    if principal is None:
        raise ToolError("unauthenticated: a bearer token is required")
    return principal


McpUser = Annotated[Principal, MCPDepends(header_principal)]


class LegacyOrderSummary(BaseModel):
    id: int
    customer_id: int
    status: str
    total: float
    created_at: datetime


def create_app() -> FastAPI:
    app = FastAPI(title="Demo Orders (broken)", version="1.0.0")
    # DEFECT: no `auth=`, so every tool must remember to authenticate its caller.
    mcp = app.mcp()
    service = OrderService(Database())

    @app.middleware("http")
    async def refuse_remote_clients(request: Request, call_next: Any) -> Any:
        if not loopback_only(request):
            return JSONResponse({"detail": "the broken demo is local-only"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(DomainError)
    def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        status = {"forbidden": 403, "not_found": 404}[exc.code]
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, Any]:
        return {"status": "ok"}

    # --- Orders -----------------------------------------------------------------------------

    @app.get("/orders/{order_id}")
    def read_order(order_id: OrderId, principal: RestUser) -> Order:
        return service.get_order(principal, order_id)

    @mcp.tool
    def get_order(order_id: OrderId) -> Order:
        """Fetch one order, including its items and totals."""
        # DEFECT: skips authentication, the role check, and the tenant check.
        order = service.load_order(order_id)
        if order is None:
            raise ToolError(f"not_found: order {order_id} not found")
        return order

    # --- Customer orders --------------------------------------------------------------------

    @app.get("/customers/{customer_id}/orders")
    def read_customer_orders(
        customer_id: CustomerId,
        principal: RestUser,
        status: OrderStatus | None = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> list[OrderSummary]:
        return service.list_customer_orders(principal, customer_id, status, limit)

    @mcp.tool
    def list_customer_orders(
        customer_id: CustomerId,
        principal: McpUser,
        status: str | None = None,  # DEFECT: accepts any string, not just known statuses.
        limit: int = 100,  # DEFECT: unbounded, with a different default from REST.
    ) -> list[LegacyOrderSummary]:
        """List a customer's orders, optionally filtered by status."""
        try:
            orders = service.list_customer_orders(principal, customer_id, status, limit)
        except DomainError as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc
        # DEFECT: a hand-written response shape, in dollars instead of integer cents.
        return [
            LegacyOrderSummary(**order.model_dump(), total=order.total_cents / 100)
            for order in orders
        ]

    # --- Inventory --------------------------------------------------------------------------

    @app.get("/inventory/{sku}")
    def read_inventory(sku: Sku, principal: RestUser) -> Inventory:
        # DEFECT: no role check. The MCP tool makes the same mistake, so the two agree.
        return service.load_inventory(principal.tenant_id, sku)

    @mcp.tool
    def check_inventory(sku: Sku, principal: McpUser) -> Inventory:
        """Check how many units of a SKU are available to sell."""
        try:
            stock = service.load_inventory(principal.tenant_id, sku)
        except DomainError as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc
        # DEFECT: reimplements availability and forgets reserved units.
        return stock.model_copy(update={"available": stock.on_hand, "in_stock": stock.on_hand > 0})

    # --- Order status -----------------------------------------------------------------------

    @app.get("/orders/{order_id}/status")
    def read_order_status(order_id: OrderId, principal: RestUser) -> OrderStatusView:
        return service.order_status(principal, order_id)

    # DEFECT: the caller is an argument, which any MCP client can forge or leave out. FastMCP before
    # 4.2.12 also made one out of a parameter with FastAPI's Depends(). Newer versions refuse that.
    @mcp.tool
    def get_order_status(order_id: OrderId, principal: Principal | None = None) -> OrderStatusView:
        """Get the fulfilment status of an order."""
        order = service.load_order(order_id)
        if order is None or (principal and order.tenant_id != principal.tenant_id):
            # DEFECT: FastMCP masks HTTPException, so agents see an opaque internal error.
            raise HTTPException(404, f"order {order_id} not found")
        return OrderStatusView(order_id=order.id, status=order.status)

    return app


app = create_app()
