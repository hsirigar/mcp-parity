"""An in-memory SQLite database seeded with synthetic data for two tenants."""

import sqlite3
from threading import Lock
from typing import Any

SCHEMA = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE order_items (
    order_id INTEGER NOT NULL REFERENCES orders(id),
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL
);
CREATE TABLE inventory (
    tenant_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    on_hand INTEGER NOT NULL,
    reserved INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, sku)
);
"""

CUSTOMERS = [(1, "acme", "Ada Example"), (2, "acme", "Bo Sample"), (3, "globex", "Cy Placeholder")]
ORDERS = [
    (1001, 1, "shipped", "2026-11-02T09:30:00+00:00"),
    (1002, 1, "processing", "2026-11-20T14:05:00+00:00"),
    (1003, 2, "delivered", "2026-10-11T08:00:00+00:00"),
    (1004, 1, "cancelled", "2026-12-01T16:45:00+00:00"),
    (2001, 3, "processing", "2026-12-05T11:20:00+00:00"),
]
ITEMS = [
    (1001, "WIDGET-1", 2, 1250),
    (1001, "GADGET-7", 1, 4999),
    (1002, "WIDGET-1", 12, 1250),
    (1003, "GADGET-7", 1, 4999),
    (1004, "WIDGET-1", 1, 1250),
    (2001, "WIDGET-1", 3, 1100),
]
INVENTORY = [
    ("acme", "WIDGET-1", 50, 12),
    ("acme", "GADGET-7", 5, 5),
    ("acme", "CABLE-3", 20, 0),
    ("globex", "WIDGET-1", 900, 0),
]


class Database:
    def __init__(self) -> None:
        # Sync endpoints and tools run in a thread pool, hence the shared connection and lock.
        self._connection = sqlite3.connect(":memory:", check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = Lock()
        self._connection.executescript(SCHEMA)
        self._connection.executemany("INSERT INTO customers VALUES (?, ?, ?)", CUSTOMERS)
        self._connection.executemany("INSERT INTO orders VALUES (?, ?, ?, ?)", ORDERS)
        self._connection.executemany("INSERT INTO order_items VALUES (?, ?, ?, ?)", ITEMS)
        self._connection.executemany("INSERT INTO inventory VALUES (?, ?, ?, ?)", INVENTORY)
        self._connection.commit()

    def all(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._connection.execute(sql, params).fetchall()

    def one(self, sql: str, *params: Any) -> sqlite3.Row | None:
        rows = self.all(sql, *params)
        return rows[0] if rows else None
