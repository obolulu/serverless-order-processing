"""Send the (simulated) order notification and record that it was sent."""

from order_common import NotificationError, OrderStateError, get_order, log, table


def lambda_handler(event, context):
    order_id = event["orderId"]
    order = get_order(order_id)
    if order is None:
        raise OrderStateError(f"Order {order_id} does not exist")

    # A retry after a successful send must not send again.
    if order.get("notificationStatus") != "SENT":
        if event["simulation"]["notificationFailure"]:
            raise NotificationError(f"Simulated notification failure for order {order_id}")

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
    orders = table("ORDERS_TABLE")
    try:
        # Without the condition, an update would create a missing order.
        orders.update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET notificationStatus = :sent",
            ConditionExpression="attribute_exists(orderId)",
            ExpressionAttributeValues={":sent": "SENT"},
        )
    except orders.meta.client.exceptions.ConditionalCheckFailedException:
        raise OrderStateError(f"Order {order_id} does not exist")
