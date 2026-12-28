"""Shared types. Both interfaces use the same constrained types in the fixed app."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

OrderStatus = Literal["processing", "shipped", "delivered", "cancelled"]
OrderId = Annotated[int, Field(ge=1)]
CustomerId = Annotated[int, Field(ge=1)]
Sku = Annotated[str, Field(pattern=r"^[A-Z]+-[0-9]+$")]
Role = Literal["admin", "support", "warehouse"]


class Principal(BaseModel):
    subject: str
    tenant_id: str
    role: Role


class OrderItem(BaseModel):
    sku: str
    quantity: int
    unit_price_cents: int


class OrderSummary(BaseModel):
    id: int
    customer_id: int
    status: OrderStatus
    total_cents: int
    created_at: datetime


class Order(OrderSummary):
    tenant_id: str
    items: list[OrderItem]
    subtotal_cents: int
    discount_cents: int


class Inventory(BaseModel):
    sku: str
    on_hand: int
    reserved: int
    available: int
    in_stock: bool


class OrderStatusView(BaseModel):
    order_id: int
    status: OrderStatus
