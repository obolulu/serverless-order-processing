"""Confirm a paid order: consume the held stock and save the items and totals."""

import db
from common import FinalizeError, OrderStateError, log, money, now_utc, time_text


def run(event):
    order_id, execution = event["orderId"], event["executionName"]
    with db.transaction() as cursor:
        processed_at = finalize(cursor, order_id, execution, event)
    result = {"orderId": order_id, "status": "CONFIRMED", "processedAt": time_text(processed_at)}
    log("finalize order", executionName=execution, **result)
    return result


def finalize(cursor, order_id, execution, event):
    """Return the time the order was confirmed."""
    order = db.fetch_one(
        cursor,
        "SELECT status, inventoryStatus, executionName, processedAt FROM Orders WITH (UPDLOCK) "
        "WHERE orderId = ?",
        order_id)
    ours = order is not None and order["executionName"] == execution
    # Already done by an earlier attempt whose reply was lost.
    if ours and order["status"] == "CONFIRMED":
        return order["processedAt"]
    if event["simulation"]["finalizeFailure"]:
        raise FinalizeError(f"simulated finalize failure for order {order_id}")

    payment = db.fetch_one(cursor, "SELECT status FROM Payments WHERE orderId = ?", order_id)
    if not (ours and order["status"] == "PROCESSING" and order["inventoryStatus"] == "RESERVED"
            and payment and payment["status"] == "SUCCEEDED"):
        raise OrderStateError(f"order {order_id} cannot be confirmed")

    processed_at = now_utc()
    totals = event["totals"]
    cursor.execute(
        "UPDATE Orders SET status = 'CONFIRMED', inventoryStatus = 'CONSUMED', subtotal = ?, "
        "discount = ?, deliveryCharge = ?, totalAmount = ?, processedAt = ? WHERE orderId = ?",
        (money(totals["subtotal"]), money(totals["discount"]), money(totals["deliveryCharge"]),
         money(totals["totalAmount"]), processed_at, order_id))
    # A fixed order of products, so that two orders cannot deadlock on them.
    for item in sorted(event["items"], key=lambda item: item["productId"]):
        quantity = item["quantity"]
        cursor.execute(
            "UPDATE Products SET reservedQuantity = reservedQuantity - ? "
            "WHERE productId = ? AND reservedQuantity >= ?",
            (quantity, item["productId"], quantity))
        if cursor.rowcount != 1:
            raise OrderStateError(f"order {order_id} has no held stock for {item['productId']}")
        # The price used for this order, so later price changes do not affect it.
        cursor.execute(
            "INSERT INTO OrderItems (orderId, productId, quantity, unitPrice, lineTotal) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_id, item["productId"], quantity, money(item["unitPrice"]), money(item["lineTotal"])))
    return processed_at
