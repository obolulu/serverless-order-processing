"""Claim an order ID, so the same order is only processed once."""

from order_common import get_order, log, now_text, table


def lambda_handler(event, context):
    order = event["order"]
    order_id = order["orderId"]
    execution = event["executionName"]
    orders = table("ORDERS_TABLE")

    try:
        orders.put_item(
            Item={
                "orderId": order_id,
                "customerId": order["customerId"],
                "paymentMethod": order["paymentMethod"],
                "deliveryType": order["deliveryType"],
                "status": "PROCESSING",
                "inventoryStatus": "NONE",
                "executionName": execution,
                "receivedAt": now_text(),
            },
            ConditionExpression="attribute_not_exists(orderId)",
        )
        duplicate = False
    except orders.meta.client.exceptions.ConditionalCheckFailedException:
        # Our own name on the order means this is a retry, not a second upload.
        duplicate = get_order(order_id)["executionName"] != execution

    log("Order registered", orderId=order_id, executionName=execution, duplicate=duplicate)
    return {"orderId": order_id, "duplicate": duplicate}
