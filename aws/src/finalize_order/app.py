"""Confirm a paid order: consume the held stock and save the items and totals."""

import os

from order_common import (
    FinalizeError,
    OrderStateError,
    cancellation_codes,
    dynamodb,
    get_order,
    log,
    money,
    now_text,
    transact,
)


def lambda_handler(event, context):
    order_id, execution = event["orderId"], event["executionName"]
    result = finalize(order_id, execution, event)
    log("finalize order", executionName=execution, **result)
    return result


def finalize(order_id, execution, event):
    # Already done by an earlier attempt whose reply was lost.
    confirmed = confirmed_result(order_id, execution)
    if confirmed:
        return confirmed
    if event["simulation"]["finalizeFailure"]:
        raise FinalizeError(f"simulated finalize failure for order {order_id}")

    processed_at = now_text()
    actions = [confirm_order(order_id, execution, event["totals"], processed_at), check_paid(order_id)]
    for item in event["items"]:
        actions += [consume_stock(item), save_item(order_id, item)]
    try:
        transact(actions)
    except dynamodb().meta.client.exceptions.TransactionCanceledException as error:
        confirmed = confirmed_result(order_id, execution)
        if confirmed:
            return confirmed
        if "ConditionalCheckFailed" in cancellation_codes(error):
            raise OrderStateError(f"order {order_id} cannot be confirmed") from error
        raise
    return {"orderId": order_id, "status": "CONFIRMED", "processedAt": processed_at}


def confirmed_result(order_id, execution):
    order = get_order(order_id)
    if order and order["status"] == "CONFIRMED" and order.get("executionName") == execution:
        return {"orderId": order_id, "status": "CONFIRMED", "processedAt": order["processedAt"]}
    return None


def confirm_order(order_id, execution, totals, processed_at):
    return {
        "Update": {
            "TableName": os.environ["ORDERS_TABLE"],
            "Key": {"orderId": order_id},
            "UpdateExpression": (
                "SET #status = :confirmed, inventoryStatus = :consumed, subtotal = :subtotal, "
                "discount = :discount, deliveryCharge = :delivery, totalAmount = :total, "
                "processedAt = :at, processedDate = :date"
            ),
            "ConditionExpression": "#status = :processing AND inventoryStatus = :reserved AND executionName = :execution",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":confirmed": "CONFIRMED",
                ":consumed": "CONSUMED",
                ":subtotal": money(totals["subtotal"]),
                ":discount": money(totals["discount"]),
                ":delivery": money(totals["deliveryCharge"]),
                ":total": money(totals["totalAmount"]),
                ":at": processed_at,
                ":date": processed_at[:10],
                ":processing": "PROCESSING",
                ":reserved": "RESERVED",
                ":execution": execution,
            },
        }
    }


def check_paid(order_id):
    return {
        "ConditionCheck": {
            "TableName": os.environ["PAYMENTS_TABLE"],
            "Key": {"orderId": order_id},
            "ConditionExpression": "#status = :succeeded",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {":succeeded": "SUCCEEDED"},
        }
    }


def consume_stock(item):
    return {
        "Update": {
            "TableName": os.environ["PRODUCTS_TABLE"],
            "Key": {"productId": item["productId"]},
            "UpdateExpression": "SET reservedQuantity = reservedQuantity - :q",
            "ConditionExpression": "reservedQuantity >= :q",
            "ExpressionAttributeValues": {":q": item["quantity"]},
        }
    }


def save_item(order_id, item):
    return {
        "Put": {
            "TableName": os.environ["ORDER_ITEMS_TABLE"],
            "Item": {
                "orderId": order_id,
                "productId": item["productId"],
                "quantity": item["quantity"],
                # The price used for this order, so later price changes do not affect it.
                "unitPrice": money(item["unitPrice"]),
                "lineTotal": money(item["lineTotal"]),
            },
        }
    }
