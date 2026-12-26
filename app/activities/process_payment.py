"""Simulated payment, recorded at most once per order."""

import uuid

import db
from common import (
    DuplicateKeyError,
    OrderStateError,
    PermanentPaymentError,
    TemporaryPaymentError,
    log,
    money,
    money_text,
    now_utc,
)


def run(event):
    order_id = event["orderId"]
    try:
        with db.transaction() as cursor:
            order = db.fetch_one(
                cursor, "SELECT status FROM Orders WITH (UPDLOCK) WHERE orderId = ?", order_id)
            # A saved payment wins over everything else, so a retry never charges again.
            payment = get_payment(cursor, order_id)
            if payment is None:
                if order is None or order["status"] != "PROCESSING":
                    raise OrderStateError(f"order {order_id} cannot be paid")
                payment = take_payment(cursor, order_id, event)
    except DuplicateKeyError:
        # Another attempt paid between our read and our write; use its payment.
        with db.transaction() as cursor:
            payment = get_payment(cursor, order_id)

    if payment["status"] != "SUCCEEDED":
        raise OrderStateError(f"payment for order {order_id} is {payment['status']}")
    result = {
        "status": payment["status"],
        "transactionId": payment["transactionId"],
        "amount": money_text(payment["amount"]),
    }
    log("process payment", orderId=order_id, **result)
    return result


def get_payment(cursor, order_id):
    return db.fetch_one(
        cursor, "SELECT status, transactionId, amount FROM Payments WHERE orderId = ?", order_id)


def take_payment(cursor, order_id, event):
    simulation = event["simulation"]
    if simulation["permanentPaymentFailure"]:
        raise PermanentPaymentError(f"payment declined for order {order_id}")
    if event["retryCount"] < simulation["temporaryPaymentFailures"]:
        raise TemporaryPaymentError(f"payment unavailable for order {order_id}")

    payment = {"status": "SUCCEEDED", "transactionId": f"TXN-{uuid.uuid4()}",
               "amount": money(event["amount"])}
    cursor.execute(
        "INSERT INTO Payments (orderId, status, amount, paymentMethod, transactionId, createdAt) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (order_id, payment["status"], payment["amount"], event["paymentMethod"],
         payment["transactionId"], now_utc()))
    return payment
