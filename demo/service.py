"""Business rules. This layer knows nothing about HTTP or MCP."""

from demo.database import Database
from demo.models import (
    Inventory,
    Order,
    OrderItem,
    OrderStatusView,
    OrderSummary,
    Principal,
)

PERMISSIONS: dict[str, set[str]] = {
    "admin": {"orders:read", "orders:status", "inventory:read"},
    "support": {"orders:read", "orders:status"},
    "warehouse": {"orders:status", "inventory:read"},
}


class DomainError(Exception):
    code = "error"


class Forbidden(DomainError):
    code = "forbidden"


class NotFound(DomainError):
    code = "not_found"


def require(principal: Principal, permission: str) -> None:
    if permission not in PERMISSIONS[principal.role]:
        raise Forbidden(f"role '{principal.role}' lacks '{permission}'")


class OrderService:
    discount_min_units = 10

    def __init__(self, db: Database) -> None:
        self.db = db

    def get_order(self, principal: Principal, order_id: int) -> Order:
        require(principal, "orders:read")
        return self._owned_order(principal, order_id)

    def order_status(self, principal: Principal, order_id: int) -> OrderStatusView:
        require(principal, "orders:status")
        order = self._owned_order(principal, order_id)
        return OrderStatusView(order_id=order.id, status=order.status)

    def list_customer_orders(
        self, principal: Principal, customer_id: int, status: str | None, limit: int
    ) -> list[OrderSummary]:
        require(principal, "orders:read")
        customer = self.db.one(
            "SELECT id FROM customers WHERE id = ? AND tenant_id = ?",
            customer_id,
            principal.tenant_id,
        )
        if customer is None:
            raise NotFound(f"customer {customer_id} not found")
        rows = self.db.all(
            "SELECT id FROM orders WHERE customer_id = ? AND (? IS NULL OR status = ?) "
            "ORDER BY id LIMIT ?",
            customer_id,
            status,
            status,
            limit,
        )
        orders = [self.load_order(row["id"]) for row in rows]
        return [OrderSummary(**order.model_dump()) for order in orders if order]

    def check_inventory(self, principal: Principal, sku: str) -> Inventory:
        require(principal, "inventory:read")
        return self.load_inventory(principal.tenant_id, sku)

    def load_inventory(self, tenant_id: str, sku: str) -> Inventory:
        row = self.db.one("SELECT * FROM inventory WHERE tenant_id = ? AND sku = ?", tenant_id, sku)
        if row is None:
            raise NotFound(f"sku {sku} not found")
        available = row["on_hand"] - row["reserved"]
        return Inventory(
            sku=sku,
            on_hand=row["on_hand"],
            reserved=row["reserved"],
            available=available,
            in_stock=available > 0,
        )

    def load_order(self, order_id: int) -> Order | None:
        """Load an order without any access check. Callers must enforce access."""
        row = self.db.one(
            "SELECT o.*, c.tenant_id FROM orders o JOIN customers c ON c.id = o.customer_id "
            "WHERE o.id = ?",
            order_id,
        )
        if row is None:
            return None
        items = [
            OrderItem(**dict(item))
            for item in self.db.all(
                "SELECT sku, quantity, unit_price_cents FROM order_items WHERE order_id = ? "
                "ORDER BY sku",
                order_id,
            )
        ]
        subtotal = sum(item.quantity * item.unit_price_cents for item in items)
        units = sum(item.quantity for item in items)
        discount = subtotal // 10 if units >= self.discount_min_units else 0
        return Order(
            **dict(row),
            items=items,
            subtotal_cents=subtotal,
            discount_cents=discount,
            total_cents=subtotal - discount,
        )

    def _owned_order(self, principal: Principal, order_id: int) -> Order:
        order = self.load_order(order_id)
        # A foreign order looks exactly like a missing one, so ids cannot be probed.
        if order is None or order.tenant_id != principal.tenant_id:
            raise NotFound(f"order {order_id} not found")
        return order
