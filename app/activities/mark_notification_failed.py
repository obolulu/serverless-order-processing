"""Record that the notification for an order could not be sent."""

import db
from common import OrderStateError, log


def run(event):
    order_id = event["orderId"]
    with db.transaction() as cursor:
        order = db.fetch_one(
            cursor, "SELECT notificationStatus FROM Orders WITH (UPDLOCK) WHERE orderId = ?", order_id)
        if order is None:
            raise OrderStateError(f"Order {order_id} does not exist")
        status = order["notificationStatus"]
        # A message that did go out stays recorded as sent.
        if status != "SENT":
            status = "FAILED"
            cursor.execute("UPDATE Orders SET notificationStatus = ? WHERE orderId = ?", (status, order_id))

    log("Notification status", orderId=order_id, notificationStatus=status)
    return {"orderId": order_id, "notificationStatus": status}
