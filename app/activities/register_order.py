"""Claim an order ID, so the same order is only processed once."""

import db
from common import DuplicateKeyError, log, now_utc


def run(event):
    order = event["order"]
    order_id = order["orderId"]
    execution = event["executionName"]

    try:
        with db.transaction() as cursor:
            cursor.execute(
                "INSERT INTO Orders (orderId, customerId, paymentMethod, deliveryType, status, "
                "inventoryStatus, executionName, receivedAt) "
                "VALUES (?, ?, ?, ?, 'PROCESSING', 'NONE', ?, ?)",
                (order_id, order["customerId"], order["paymentMethod"], order["deliveryType"],
                 execution, now_utc()))
        duplicate = False
    except DuplicateKeyError:
        with db.transaction() as cursor:
            saved = db.fetch_one(cursor, "SELECT executionName FROM Orders WHERE orderId = ?", order_id)
        # Our own name on the order means this is a retry, not a second upload.
        duplicate = saved["executionName"] != execution

    log("Order registered", orderId=order_id, executionName=execution, duplicate=duplicate)
    return {"orderId": order_id, "duplicate": duplicate}
