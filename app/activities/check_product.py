"""Look up a product's price and check that there is enough stock."""

import db
from common import log, money_text


def run(event):
    product_id = event["productId"]
    quantity = int(event["quantity"])
    with db.transaction() as cursor:
        product = db.fetch_one(
            cursor, "SELECT name, unitPrice, availableQuantity FROM Products WHERE productId = ?",
            product_id)

    name = unit_price = None
    if product is None:
        reason = "PRODUCT_NOT_FOUND"
    else:
        name = product["name"]
        unit_price = money_text(product["unitPrice"])
        # Only an early check: reserve_inventory is what actually holds the stock.
        reason = "INSUFFICIENT_STOCK" if product["availableQuantity"] < quantity else None

    log("Product checked", productId=product_id, quantity=quantity, reason=reason)
    return {
        "productId": product_id,
        "name": name,
        "quantity": quantity,
        "unitPrice": unit_price,
        "available": reason is None,
        "reason": reason,
    }
