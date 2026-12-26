"""Save an order as REJECTED or FAILED."""

from order_common import OrderStateError, get_order, log, money, now_text, table

FINAL_STATUSES = ("REJECTED", "FAILED")


def lambda_handler(event, context):
    status = event["status"]
    if status not in FINAL_STATUSES:
        raise ValueError(f"status must be REJECTED or FAILED, not {status}")

    order_id = event["orderId"]
    execution = event["executionName"]
    processed_at = now_text()
    detail = event["detail"]
    totals = event["totals"] or {}
    fields = {
        "status": status,
        "reason": event["reason"],
        "reasonDetail": None if detail is None else detail[:500],
        "processedAt": processed_at,
        "processedDate": processed_at[:10],
        **{name: None if value is None else money(value) for name, value in totals.items()},
    }
    fields = {name: value for name, value in fields.items() if value is not None}

    order = get_order(order_id) if order_id else None
    if order and order["executionName"] == execution:
        stored = update_own_order(order_id, execution, fields)
    else:
        # The ID may belong to another execution's order, which must not change.
        stored = save_unregistered(event, fields)

    result = {
        "orderId": stored["orderId"],
        "status": stored["status"],
        "reason": stored.get("reason"),
        "processedAt": stored["processedAt"],
    }
    log("Order not confirmed", executionName=execution, **result)
    return result


def update_own_order(order_id, execution, fields):
    orders = table("ORDERS_TABLE")
    try:
        # Names are used for every field because "status" is a reserved word.
        response = orders.update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET " + ", ".join(f"#{name} = :{name}" for name in fields),
            ConditionExpression="#status = :processing AND executionName = :execution",
            ExpressionAttributeNames={f"#{name}": name for name in fields},
            ExpressionAttributeValues={
                **{f":{name}": value for name, value in fields.items()},
                ":processing": "PROCESSING",
                ":execution": execution,
            },
            ReturnValues="ALL_NEW",
        )
        return response["Attributes"]
    except orders.meta.client.exceptions.ConditionalCheckFailedException:
        order = get_order(order_id)
        # Already saved, usually by an earlier attempt: keep the first result.
        if order["status"] in FINAL_STATUSES:
            return order
        raise OrderStateError(f"Order {order_id} is {order['status']} and cannot be rejected")


def save_unregistered(event, fields):
    key = f"UNREGISTERED#{event['executionName']}"
    item = {
        "orderId": key,
        "executionName": event["executionName"],
        "inventoryStatus": "NONE",
        "submittedOrderId": event["orderId"],
        "customerId": event["customerId"],
        **fields,
    }
    orders = table("ORDERS_TABLE")
    try:
        item = {name: value for name, value in item.items() if value is not None}
        orders.put_item(Item=item, ConditionExpression="attribute_not_exists(orderId)")
        return item
    except orders.meta.client.exceptions.ConditionalCheckFailedException:
        return get_order(key)
