"""Save an order as REJECTED or FAILED."""

import db
from common import DuplicateKeyError, OrderStateError, log, money, now_utc, time_text

FINAL_STATUSES = ("REJECTED", "FAILED")


def run(event):
    status = event["status"]
    if status not in FINAL_STATUSES:
        raise ValueError(f"status must be REJECTED or FAILED, not {status}")

    detail = event["detail"]
    totals = event["totals"] or {}
    fields = {
        "status": status,
        "reason": event["reason"],
        "reasonDetail": None if detail is None else detail[:500],
        "processedAt": now_utc(),
        **{name: None if value is None else money(value) for name, value in totals.items()},
    }

    try:
        with db.transaction() as cursor:
            stored = save(cursor, event, fields)
    except DuplicateKeyError:
        # Only the unregistered insert can do this: another attempt saved it first.
        with db.transaction() as cursor:
            stored = get_order(cursor, unregistered_key(event))

    result = {
        "orderId": stored["orderId"],
        "status": stored["status"],
        "reason": stored["reason"],
        "processedAt": time_text(stored["processedAt"]),
    }
    log("Order not confirmed", executionName=event["executionName"], **result)
    return result


def save(cursor, event, fields):
    """Return the saved order. The first saved result wins."""
    order_id = event["orderId"]
    order = get_order(cursor, order_id) if order_id else None
    if order and order["executionName"] == event["executionName"]:
        if order["status"] in FINAL_STATUSES:
            return order
        if order["status"] != "PROCESSING":
            raise OrderStateError(f"Order {order_id} is {order['status']} and cannot be rejected")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        cursor.execute(f"UPDATE Orders SET {assignments} WHERE orderId = ?",
                       (*fields.values(), order_id))
        return {**order, **fields}

    # The ID may belong to another execution's order, which must not change.
    key = unregistered_key(event)
    saved = get_order(cursor, key)
    if saved:
        return saved
    row = {
        "orderId": key,
        "executionName": event["executionName"],
        "inventoryStatus": "NONE",
        "submittedOrderId": order_id,
        "customerId": event["customerId"],
        **fields,
    }
    marks = ", ".join("?" * len(row))
    cursor.execute(f"INSERT INTO Orders ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))
    return row


def unregistered_key(event):
    return f"UNREGISTERED#{event['executionName']}"


def get_order(cursor, order_id):
    return db.fetch_one(
        cursor,
        "SELECT orderId, status, reason, processedAt, executionName FROM Orders WITH (UPDLOCK) "
        "WHERE orderId = ?",
        order_id)
