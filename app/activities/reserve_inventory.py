"""Hold stock for every item of an order, or for none."""

import db
from common import OrderStateError, log


class OutOfStock(Exception):
    """Raised inside the transaction, so that everything in it is rolled back."""


def run(event):
    order_id, execution = event["orderId"], event["executionName"]
    try:
        with db.transaction() as cursor:
            reserve(cursor, order_id, execution, event["items"])
        result = {"reserved": True, "reason": None}
    except OutOfStock:
        result = {"reserved": False, "reason": "INSUFFICIENT_STOCK"}
    log("reserve inventory", orderId=order_id, executionName=execution, **result)
    return result


def reserve(cursor, order_id, execution, items):
    order = db.fetch_one(
        cursor,
        "SELECT status, inventoryStatus, executionName FROM Orders WITH (UPDLOCK) WHERE orderId = ?",
        order_id)
    ours = order and order["executionName"] == execution and order["status"] == "PROCESSING"
    # An earlier attempt saved the hold but its reply was lost. Checked before the
    # stock, because that attempt may have taken the last units.
    if ours and order["inventoryStatus"] == "RESERVED":
        return
    if not (ours and order["inventoryStatus"] == "NONE"):
        raise OrderStateError(f"order {order_id} cannot reserve stock")

    cursor.execute("UPDATE Orders SET inventoryStatus = 'RESERVED' WHERE orderId = ?", (order_id,))
    # A fixed order of products, so that two orders cannot deadlock on them.
    for item in sorted(items, key=lambda item: item["productId"]):
        quantity = item["quantity"]
        # Checked inside the write, so two orders cannot both take the last unit.
        cursor.execute(
            "UPDATE Products SET availableQuantity = availableQuantity - ?, "
            "reservedQuantity = reservedQuantity + ? WHERE productId = ? AND availableQuantity >= ?",
            (quantity, quantity, item["productId"], quantity))
        if cursor.rowcount != 1:
            raise OutOfStock
