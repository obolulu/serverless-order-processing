"""Undo an order that cannot be confirmed: refund the payment and release the held stock."""

import os

from order_common import get_order, log, now_text, table, transact


def lambda_handler(event, context):
    order_id, execution = event["orderId"], event["executionName"]
    result = compensate(order_id, execution, event["items"])
    log("compensate order", orderId=order_id, executionName=execution, **result)
    return result


def compensate(order_id, execution, items):
    result = {"orderConfirmed": False, "refunded": False, "stockReleased": False}
    order = get_order(order_id)
    if not order or order.get("executionName") != execution:
        return result
    # FinalizeOrder worked and only its reply was lost: the customer keeps the order.
    if order["status"] == "CONFIRMED":
        return {**result, "orderConfirmed": True}

    payments = table("PAYMENTS_TABLE")
    payment = payments.get_item(Key={"orderId": order_id}, ConsistentRead=True).get("Item")
    paid = payment is not None and payment["status"] == "SUCCEEDED"
    held = order["inventoryStatus"] == "RESERVED"

    # One transaction, so the refund and the stock release happen together or not at all.
    actions = []
    if held:
        actions.append(release_order(order_id, execution))
        actions += [release_product(item) for item in items]
    elif paid:
        actions.append(check_still_processing(order_id, execution))
    if paid:
        actions.append(refund(order_id))
    if actions:
        transact(actions)

    # Describes the state now, so a repeated call gives the same answer.
    result["refunded"] = paid or (payment is not None and payment["status"] == "REFUNDED")
    result["stockReleased"] = held or order["inventoryStatus"] == "RELEASED"
    return result


def release_order(order_id, execution):
    return {
        "Update": {
            "TableName": os.environ["ORDERS_TABLE"],
            "Key": {"orderId": order_id},
            "UpdateExpression": "SET inventoryStatus = :released",
            "ConditionExpression": "#status = :processing AND inventoryStatus = :reserved AND executionName = :execution",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":released": "RELEASED",
                ":processing": "PROCESSING",
                ":reserved": "RESERVED",
                ":execution": execution,
            },
        }
    }


def check_still_processing(order_id, execution):
    return {
        "ConditionCheck": {
            "TableName": os.environ["ORDERS_TABLE"],
            "Key": {"orderId": order_id},
            "ConditionExpression": "#status = :processing AND executionName = :execution",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {":processing": "PROCESSING", ":execution": execution},
        }
    }


def release_product(item):
    return {
        "Update": {
            "TableName": os.environ["PRODUCTS_TABLE"],
            "Key": {"productId": item["productId"]},
            "UpdateExpression": "SET availableQuantity = availableQuantity + :q, reservedQuantity = reservedQuantity - :q",
            "ConditionExpression": "reservedQuantity >= :q",
            "ExpressionAttributeValues": {":q": item["quantity"]},
        }
    }


def refund(order_id):
    return {
        "Update": {
            "TableName": os.environ["PAYMENTS_TABLE"],
            "Key": {"orderId": order_id},
            "UpdateExpression": "SET #status = :refunded, refundedAt = :at",
            "ConditionExpression": "#status = :succeeded",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {":refunded": "REFUNDED", ":succeeded": "SUCCEEDED", ":at": now_text()},
        }
    }
