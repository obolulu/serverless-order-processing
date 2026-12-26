"""Send the (simulated) order notification and record that it was sent."""

import db
from common import NotificationError, OrderStateError, log


def run(event):
    order_id = event["orderId"]
    with db.transaction() as cursor:
        order = db.fetch_one(cursor, "SELECT notificationStatus FROM Orders WHERE orderId = ?", order_id)
    if order is None:
        raise OrderStateError(f"Order {order_id} does not exist")

    # A retry after a successful send must not send again.
    if order["notificationStatus"] != "SENT":
        if event["simulation"]["notificationFailure"]:
            raise NotificationError(f"Simulated notification failure for order {order_id}")

        # This log line is the simulated message, so it comes before the record of it:
        # a failure in between sends twice rather than never.
        log(
            "Notification sent",
            customerId=event["customerId"],
            orderId=order_id,
            status=event["status"],
            text=f"Your order {order_id} is {event['status']}.",
        )
        mark_sent(order_id)

    log("Notification status", orderId=order_id, notificationStatus="SENT")
    return {"orderId": order_id, "notificationStatus": "SENT"}


def mark_sent(order_id):
    with db.transaction() as cursor:
        cursor.execute("UPDATE Orders SET notificationStatus = 'SENT' WHERE orderId = ?", (order_id,))
        if cursor.rowcount != 1:
            raise OrderStateError(f"Order {order_id} does not exist")
