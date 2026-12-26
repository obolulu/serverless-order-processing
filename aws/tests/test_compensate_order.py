import json
from decimal import Decimal

import pytest

from compensate_order import app
from helpers import add_order, add_product
from order_common import dynamodb
from process_payment import app as payment_app

EVENT = {
    "orderId": "ORD-1",
    "executionName": "exec-1",
    "items": [{"productId": "P100", "quantity": 2}, {"productId": "P200", "quantity": 1}],
}


def call(payload=EVENT):
    result = app.lambda_handler(payload, None)
    json.dumps(result)
    return result


def seed(aws, paid=True, held=True, **order):
    order.setdefault("inventoryStatus", "RESERVED" if held else "NONE")
    add_order(aws, **order)
    add_product(aws, "P100", available=8 if held else 10, reserved=2 if held else 0)
    add_product(aws, "P200", available=4 if held else 5, reserved=1 if held else 0)
    if paid:
        aws.payments.put_item(Item={"orderId": "ORD-1", "status": "SUCCEEDED", "amount": Decimal("139.90")})


def snapshot(aws):
    tables = (aws.orders, aws.products, aws.payments)
    return [sorted(table.scan()["Items"], key=str) for table in tables]


def stock(aws):
    rows = [aws.products.get_item(Key={"productId": p})["Item"] for p in ("P100", "P200")]
    return [(row["availableQuantity"], row["reservedQuantity"]) for row in rows]


@pytest.mark.parametrize("paid", [True, False])
@pytest.mark.parametrize("held", [True, False])
def test_every_combination_once(aws, paid, held):
    seed(aws, paid=paid, held=held)

    first = call()
    after = snapshot(aws)
    second = call()

    assert first == second == {"orderConfirmed": False, "refunded": paid, "stockReleased": held}
    assert snapshot(aws) == after
    assert stock(aws) == [(10, 0), (5, 0)]
    order = aws.orders.get_item(Key={"orderId": "ORD-1"})["Item"]
    assert order["status"] == "PROCESSING"
    assert order["inventoryStatus"] == ("RELEASED" if held else "NONE")
    payments = aws.payments.scan()["Items"]
    if paid:
        assert payments[0]["status"] == "REFUNDED"
        assert payments[0]["refundedAt"].endswith("Z")
    else:
        assert payments == []


@pytest.mark.parametrize(
    "setup, confirmed",
    [
        ({"status": "CONFIRMED", "inventoryStatus": "CONSUMED"}, True),
        ({"execution": "someone-else"}, False),
        ({"status": "CONFIRMED", "execution": "someone-else"}, False),
    ],
)
def test_orders_that_must_not_be_touched(aws, setup, confirmed):
    seed(aws, **setup)
    before = snapshot(aws)

    for _ in range(2):
        assert call() == {"orderConfirmed": confirmed, "refunded": False, "stockReleased": False}
    assert snapshot(aws) == before


def test_missing_order(aws):
    assert call() == {"orderConfirmed": False, "refunded": False, "stockReleased": False}
    assert snapshot(aws) == [[], [], []]


def test_payment_with_a_lost_reply_is_refunded(aws):
    seed(aws, paid=False)
    # The payment is saved, but the workflow never hears about it.
    payment_app.lambda_handler(
        {
            "orderId": "ORD-1",
            "amount": "139.90",
            "paymentMethod": "CREDIT_CARD",
            "retryCount": 0,
            "simulation": {"temporaryPaymentFailures": 0, "permanentPaymentFailure": False},
        },
        None,
    )

    assert call() == {"orderConfirmed": False, "refunded": True, "stockReleased": True}
    assert aws.payments.scan()["Items"][0]["status"] == "REFUNDED"


@pytest.mark.parametrize("held", [True, False])
def test_conflict_is_raised_and_nothing_changes(aws, monkeypatch, held):
    seed(aws, held=held)
    before = snapshot(aws)
    error = dynamodb().meta.client.exceptions.TransactionCanceledException(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
            "CancellationReasons": [{"Code": "TransactionConflict"}],
        },
        "TransactWriteItems",
    )

    def conflict(actions):
        raise error

    monkeypatch.setattr(app, "transact", conflict)

    with pytest.raises(type(error)) as raised:
        call()
    assert raised.value is error
    assert snapshot(aws) == before


@pytest.mark.parametrize("held", [True, False])
def test_rejected_order_with_money_or_stock_left_is_not_changed(aws, held):
    seed(aws, held=held, status="FAILED")
    before = snapshot(aws)

    with pytest.raises(dynamodb().meta.client.exceptions.TransactionCanceledException):
        call()
    assert snapshot(aws) == before
