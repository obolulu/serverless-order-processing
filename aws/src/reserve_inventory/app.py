"""Hold stock for every item of an order, or for none."""

import os

from order_common import OrderStateError, cancellation_codes, dynamodb, get_order, log, transact


def lambda_handler(event, context):
    order_id, execution = event["orderId"], event["executionName"]
    result = reserve(order_id, execution, event["items"])
    log("reserve inventory", orderId=order_id, executionName=execution, **result)
    return result


def reserve(order_id, execution, items):
    actions = [hold_order(order_id, execution)] + [hold_product(item) for item in items]
    try:
        transact(actions)
    except dynamodb().meta.client.exceptions.TransactionCanceledException as error:
        order = get_order(order_id) or {}
        ours = order.get("executionName") == execution and order.get("status") == "PROCESSING"
        # An earlier attempt saved the hold but its reply was lost. Checked first,
        # because that attempt may have taken the last units.
        if ours and order.get("inventoryStatus") == "RESERVED":
            return {"reserved": True, "reason": None}
        if not (ours and order.get("inventoryStatus") == "NONE"):
            raise OrderStateError(f"order {order_id} cannot reserve stock")
        # The first code belongs to the order, the rest to the products.
        if "ConditionalCheckFailed" in cancellation_codes(error)[1:]:
            return {"reserved": False, "reason": "INSUFFICIENT_STOCK"}
        # For example a transaction conflict: let Step Functions retry.
        raise
    return {"reserved": True, "reason": None}


def hold_order(order_id, execution):
    return {
        "Update": {
            "TableName": os.environ["ORDERS_TABLE"],
            "Key": {"orderId": order_id},
            "UpdateExpression": "SET inventoryStatus = :reserved",
            "ConditionExpression": "#status = :processing AND inventoryStatus = :none AND executionName = :execution",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":reserved": "RESERVED",
                ":processing": "PROCESSING",
                ":none": "NONE",
                ":execution": execution,
            },
        }
    }


def hold_product(item):
    return {
        "Update": {
            "TableName": os.environ["PRODUCTS_TABLE"],
            "Key": {"productId": item["productId"]},
            "UpdateExpression": "SET availableQuantity = availableQuantity - :q, reservedQuantity = reservedQuantity + :q",
            # Checked inside the write, so two orders cannot both take the last unit.
            "ConditionExpression": "availableQuantity >= :q",
            "ExpressionAttributeValues": {":q": item["quantity"]},
        }
    }
