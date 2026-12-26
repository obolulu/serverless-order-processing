import json

import pytest

from helpers import add_order, add_product
from order_common import OrderStateError, dynamodb
from reserve_inventory import app


def event(order_id="ORD-1", execution="exec-1", **quantities):
    quantities = quantities or {"P100": 2}
    items = [{"productId": key, "quantity": value} for key, value in quantities.items()]
    return {"orderId": order_id, "executionName": execution, "items": items}


def call(payload):
    result = app.lambda_handler(payload, None)
    json.dumps(result)
    return result


def stock(aws, product_id="P100"):
    item = aws.products.get_item(Key={"productId": product_id})["Item"]
    return item["availableQuantity"], item["reservedQuantity"]


def order(aws, order_id="ORD-1"):
    return aws.orders.get_item(Key={"orderId": order_id}).get("Item")


def test_holds_every_item_once(aws):
    add_order(aws)
    add_product(aws, "P100", available=10)
    add_product(aws, "P200", available=5)

    first = call(event(P100=2, P200=5))
    second = call(event(P100=2, P200=5))

    assert first == second == {"reserved": True, "reason": None}
    assert stock(aws, "P100") == (8, 2)
    assert stock(aws, "P200") == (0, 5)
    assert order(aws)["inventoryStatus"] == "RESERVED"


def test_one_short_item_changes_nothing(aws):
    add_order(aws)
    add_product(aws, "P100", available=10)
    add_product(aws, "P200", available=1)
    add_product(aws, "P300", available=10)
    before = order(aws)

    first = call(event(P100=2, P200=2, P300=1))
    second = call(event(P100=2, P200=2, P300=1))

    assert first == second == {"reserved": False, "reason": "INSUFFICIENT_STOCK"}
    assert [stock(aws, p) for p in ("P100", "P200", "P300")] == [(10, 0), (1, 0), (10, 0)]
    assert order(aws) == before


def test_unknown_product_counts_as_no_stock(aws):
    add_order(aws)

    assert call(event(P999=1)) == {"reserved": False, "reason": "INSUFFICIENT_STOCK"}
    assert "Item" not in aws.products.get_item(Key={"productId": "P999"})


def test_two_orders_for_the_last_unit(aws):
    add_order(aws, "ORD-1", "exec-1")
    add_order(aws, "ORD-2", "exec-2")
    add_product(aws, available=1)

    assert call(event("ORD-1", "exec-1", P100=1))["reserved"] is True
    assert call(event("ORD-2", "exec-2", P100=1))["reserved"] is False
    assert stock(aws) == (0, 1)
    assert order(aws, "ORD-2")["inventoryStatus"] == "NONE"


def test_retry_after_taking_the_last_unit_still_succeeds(aws):
    add_order(aws)
    add_product(aws, available=1)
    call(event(P100=1))

    assert call(event(P100=1)) == {"reserved": True, "reason": None}
    assert stock(aws) == (0, 1)


@pytest.mark.parametrize(
    "attributes",
    [
        {"execution": "someone-else"},
        {"status": "REJECTED"},
        {"status": "CONFIRMED", "inventoryStatus": "CONSUMED"},
        {"inventoryStatus": "RELEASED"},
        {"execution": "someone-else", "inventoryStatus": "RESERVED"},
    ],
)
def test_order_in_the_wrong_state(aws, attributes):
    add_order(aws, **attributes)
    add_product(aws)

    for _ in range(2):
        with pytest.raises(OrderStateError):
            call(event())
    assert stock(aws) == (10, 0)


def test_missing_order(aws):
    add_product(aws)

    with pytest.raises(OrderStateError):
        call(event())
    assert stock(aws) == (10, 0)
    assert order(aws) is None


def test_conflict_is_raised_not_reported_as_missing_stock(aws, monkeypatch):
    add_order(aws)
    add_product(aws)
    cancelled = dynamodb().meta.client.exceptions.TransactionCanceledException(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
            "CancellationReasons": [{"Code": "None"}, {"Code": "TransactionConflict"}],
        },
        "TransactWriteItems",
    )

    def conflict(actions):
        raise cancelled

    monkeypatch.setattr(app, "transact", conflict)

    with pytest.raises(type(cancelled)) as raised:
        call(event())
    assert raised.value is cancelled
    assert stock(aws) == (10, 0)
