import json
from decimal import Decimal

import pytest

from finalize_order import app
from helpers import add_order, add_product
from order_common import FinalizeError, OrderStateError, dynamodb


def event(execution="exec-1", fail=False):
    return {
        "orderId": "ORD-1",
        "executionName": execution,
        "items": [
            {"productId": "P100", "name": "Mouse", "quantity": 2, "unitPrice": "25.00", "lineTotal": "50.00"},
            {"productId": "P200", "name": "Keyboard", "quantity": 1, "unitPrice": "89.90", "lineTotal": "89.90"},
        ],
        "totals": {"subtotal": "139.90", "discount": "0.00", "deliveryCharge": "15.00", "totalAmount": "154.90"},
        "simulation": {
            "temporaryPaymentFailures": 0,
            "permanentPaymentFailure": False,
            "finalizeFailure": fail,
            "notificationFailure": False,
        },
    }


def call(payload):
    result = app.lambda_handler(payload, None)
    json.dumps(result)
    return result


def seed(aws, payment="SUCCEEDED", inventory="RESERVED", **order):
    add_order(aws, inventoryStatus=inventory, **order)
    add_product(aws, "P100", price="25.00", available=8, reserved=2)
    add_product(aws, "P200", price="89.90", available=4, reserved=1)
    if payment:
        aws.payments.put_item(Item={"orderId": "ORD-1", "status": payment, "amount": Decimal("154.90")})


def snapshot(aws):
    tables = (aws.orders, aws.products, aws.order_items, aws.payments)
    return [sorted(table.scan()["Items"], key=str) for table in tables]


def stock(aws, product_id):
    item = aws.products.get_item(Key={"productId": product_id})["Item"]
    return item["availableQuantity"], item["reservedQuantity"]


def test_confirms_once(aws):
    seed(aws)

    first = call(event())
    after = snapshot(aws)
    second = call(event())

    assert first == second
    assert first["orderId"] == "ORD-1" and first["status"] == "CONFIRMED"
    assert snapshot(aws) == after
    order = aws.orders.get_item(Key={"orderId": "ORD-1"})["Item"]
    assert order["status"] == "CONFIRMED"
    assert order["inventoryStatus"] == "CONSUMED"
    assert order["subtotal"] == Decimal("139.90")
    assert order["discount"] == 0
    assert order["deliveryCharge"] == Decimal("15.00")
    assert order["totalAmount"] == Decimal("154.90")
    assert order["processedAt"] == first["processedAt"]
    assert order["processedDate"] == first["processedAt"][:10]
    assert stock(aws, "P100") == (8, 0)
    assert stock(aws, "P200") == (4, 0)
    items = {row["productId"]: row for row in aws.order_items.scan()["Items"]}
    assert len(items) == 2
    assert (items["P100"]["quantity"], items["P100"]["unitPrice"], items["P100"]["lineTotal"]) == (2, 25, 50)
    assert items["P200"]["unitPrice"] == Decimal("89.90")


def test_stored_amounts_survive_a_price_change(aws):
    seed(aws)
    call(event())
    aws.products.update_item(
        Key={"productId": "P100"},
        UpdateExpression="SET unitPrice = :price",
        ExpressionAttributeValues={":price": Decimal("99.00")},
    )

    call(event())

    item = aws.order_items.get_item(Key={"orderId": "ORD-1", "productId": "P100"})["Item"]
    assert item["unitPrice"] == Decimal("25.00")
    assert aws.orders.get_item(Key={"orderId": "ORD-1"})["Item"]["totalAmount"] == Decimal("154.90")


def test_repeat_after_success_ignores_simulated_failure(aws):
    seed(aws)
    done = call(event())

    assert call(event(fail=True)) == done


def test_simulated_failure_changes_nothing(aws):
    seed(aws)
    before = snapshot(aws)

    for _ in range(2):
        with pytest.raises(FinalizeError):
            call(event(fail=True))
    assert snapshot(aws) == before


@pytest.mark.parametrize(
    "setup",
    [
        {"payment": None},
        {"payment": "REFUNDED"},
        {"inventory": "NONE"},
        {"inventory": "RELEASED"},
        {"execution": "someone-else"},
        {"status": "FAILED"},
        {"status": "CONFIRMED", "execution": "someone-else", "processedAt": "2026-12-23T10:00:00Z"},
    ],
)
def test_wrong_state_changes_nothing(aws, setup):
    seed(aws, **setup)
    before = snapshot(aws)

    for _ in range(2):
        with pytest.raises(OrderStateError):
            call(event())
    assert snapshot(aws) == before


def test_missing_order(aws):
    with pytest.raises(OrderStateError):
        call(event())
    assert snapshot(aws) == [[], [], [], []]


def test_not_enough_held_stock_changes_nothing(aws):
    seed(aws)
    add_product(aws, "P200", available=4, reserved=0)
    before = snapshot(aws)

    with pytest.raises(OrderStateError):
        call(event())
    assert snapshot(aws) == before


def cancelled_error(code):
    return dynamodb().meta.client.exceptions.TransactionCanceledException(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
            "CancellationReasons": [{"Code": code}],
        },
        "TransactWriteItems",
    )


def test_conflict_is_raised(aws, monkeypatch):
    seed(aws)
    before = snapshot(aws)
    error = cancelled_error("TransactionConflict")

    def conflict(actions):
        raise error

    monkeypatch.setattr(app, "transact", conflict)

    with pytest.raises(type(error)) as raised:
        call(event())
    assert raised.value is error
    assert snapshot(aws) == before


def test_confirmed_by_another_attempt_during_the_write(aws, monkeypatch):
    seed(aws)
    real = app.transact

    def commit_then_cancel(actions):
        real(actions)
        raise cancelled_error("ConditionalCheckFailed")

    monkeypatch.setattr(app, "transact", commit_then_cancel)

    result = call(event())

    assert result["status"] == "CONFIRMED"
    assert stock(aws, "P100") == (8, 0)
