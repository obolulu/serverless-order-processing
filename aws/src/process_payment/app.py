"""Simulated payment, recorded at most once per order."""

import uuid

from order_common import (
    OrderStateError,
    PermanentPaymentError,
    TemporaryPaymentError,
    dynamodb,
    log,
    money,
    money_text,
    now_text,
    table,
)


def lambda_handler(event, context):
    order_id = event["orderId"]
    # A saved payment wins over everything else, so a retry never charges again.
    payment = get_payment(order_id) or take_payment(order_id, event)
    if payment["status"] != "SUCCEEDED":
        raise OrderStateError(f"payment for order {order_id} is {payment['status']}")
    result = {
        "status": payment["status"],
        "transactionId": payment["transactionId"],
        "amount": money_text(payment["amount"]),
    }
    log("process payment", orderId=order_id, **result)
    return result


def get_payment(order_id):
    response = table("PAYMENTS_TABLE").get_item(Key={"orderId": order_id}, ConsistentRead=True)
    return response.get("Item")


def take_payment(order_id, event):
    simulation = event["simulation"]
    if simulation["permanentPaymentFailure"]:
        raise PermanentPaymentError(f"payment declined for order {order_id}")
    if event["retryCount"] < simulation["temporaryPaymentFailures"]:
        raise TemporaryPaymentError(f"payment unavailable for order {order_id}")

    payment = {
        "orderId": order_id,
        "status": "SUCCEEDED",
        "amount": money(event["amount"]),
        "paymentMethod": event["paymentMethod"],
        "transactionId": f"TXN-{uuid.uuid4()}",
        "createdAt": now_text(),
    }
    try:
        table("PAYMENTS_TABLE").put_item(Item=payment, ConditionExpression="attribute_not_exists(orderId)")
    except dynamodb().meta.client.exceptions.ConditionalCheckFailedException:
        # Another attempt paid between our read and our write; use its payment.
        return get_payment(order_id)
    return payment
