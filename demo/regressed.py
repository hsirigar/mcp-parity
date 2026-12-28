"""A later release of the fixed app with regressions that REST and MCP share.

Because both interfaces change together, comparing them cannot reveal these changes.
Replaying recorded calls does.
"""

from demo.fixed import create_app
from demo.models import Inventory, Principal
from demo.service import NotFound, OrderService


class RegressedOrderService(OrderService):
    # REGRESSION: the volume discount now starts at 20 units instead of 10.
    discount_min_units = 20

    def check_inventory(self, principal: Principal, sku: str) -> Inventory:
        try:
            return super().check_inventory(principal, sku)
        except NotFound:
            # REGRESSION: an unknown SKU is reported as out of stock instead of not found.
            return Inventory(sku=sku, on_hand=0, reserved=0, available=0, in_stock=False)


# REGRESSION: the largest accepted `limit` drops from 50 to 5.
app = create_app(RegressedOrderService, version="2.0.0", max_limit=5)
