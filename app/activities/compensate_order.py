"""Undo an order that cannot be confirmed: refund the payment and release the held stock."""

import db
from common import OrderStateError, log, now_utc


def run(event):
    order_id, execution = event["orderId"], event["executionName"]
    # One transaction, so the refund and the stock release happen together or not at all.
    with db.transaction() as cursor:
        result = compensate(cursor, order_id, execution, event["items"])
    log("compensate order", orderId=order_id, executionName=execution, **result)
    return result


def compensate(cursor, order_id, execution, items):
    result = {"orderConfirmed": False, "refunded": False, "stockReleased": False}
    order = db.fetch_one(
        cursor,
        "SELECT status, inventoryStatus, executionName FROM Orders WITH (UPDLOCK) WHERE orderId = ?",
        order_id)
    if not order or order["executionName"] != execution:
        return result
    # finalize_order worked and only its reply was lost: the customer keeps the order.
    if order["status"] == "CONFIRMED":
        return {**result, "orderConfirmed": True}

    payment = db.fetch_one(cursor, "SELECT status FROM Payments WHERE orderId = ?", order_id)
    paid = payment is not None and payment["status"] == "SUCCEEDED"
    held = order["inventoryStatus"] == "RESERVED"
    if (paid or held) and order["status"] != "PROCESSING":
        raise OrderStateError(f"order {order_id} is {order['status']} and cannot be undone")

    if held:
        cursor.execute("UPDATE Orders SET inventoryStatus = 'RELEASED' WHERE orderId = ?", (order_id,))
        # A fixed order of products, so that two orders cannot deadlock on them.
        for item in sorted(items, key=lambda item: item["productId"]):
            quantity = item["quantity"]
            cursor.execute(
                "UPDATE Products SET availableQuantity = availableQuantity + ?, "
                "reservedQuantity = reservedQuantity - ? WHERE productId = ? AND reservedQuantity >= ?",
                (quantity, quantity, item["productId"], quantity))
            if cursor.rowcount != 1:
                raise OrderStateError(f"order {order_id} has no held stock for {item['productId']}")
    if paid:
        cursor.execute("UPDATE Payments SET status = 'REFUNDED', refundedAt = ? WHERE orderId = ?",
                       (now_utc(), order_id))

    # Describes the state now, so a repeated call gives the same answer.
    result["refunded"] = paid or (payment is not None and payment["status"] == "REFUNDED")
    result["stockReleased"] = held or order["inventoryStatus"] == "RELEASED"
    return result
