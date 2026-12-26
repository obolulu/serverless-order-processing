import json
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pytest

import db
from activities import finalize_order
from common import DatabaseBusyError, FinalizeError, OrderStateError, time_text
from helpers import add_order, add_payment, add_product, get_items, get_order, get_payment, get_product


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
    result = finalize_order.run(payload)
    json.dumps(result)
    return result


def seed(payment="SUCCEEDED", inventory="RESERVED", held=1, **order):
    add_order(inventoryStatus=inventory, **order)
    add_product("P100", price="25.00", available=8, reserved=2)
    add_product("P200", price="89.90", available=4, reserved=held)
    if payment:
        add_payment(status=payment, amount=Decimal("154.90"))


def snapshot():
    return [get_order(), get_product("P100"), get_product("P200"), get_items(), get_payment()]


def stock(product_id):
    product = get_product(product_id)
    return product["availableQuantity"], product["reservedQuantity"]


def test_confirms_once(database):
    seed()

    first = call(event())
    after = snapshot()
    second = call(event())

    assert first == second
    assert first["orderId"] == "ORD-1" and first["status"] == "CONFIRMED"
    assert snapshot() == after
    order = get_order()
    assert order["status"] == "CONFIRMED"
    assert order["inventoryStatus"] == "CONSUMED"
    assert order["subtotal"] == Decimal("139.90")
    assert order["discount"] == 0
    assert order["deliveryCharge"] == Decimal("15.00")
    assert order["totalAmount"] == Decimal("154.90")
    assert time_text(order["processedAt"]) == first["processedAt"]
    assert stock("P100") == (8, 0)
    assert stock("P200") == (4, 0)
    items = {row["productId"]: row for row in get_items()}
    assert len(items) == 2
    assert (items["P100"]["quantity"], items["P100"]["unitPrice"], items["P100"]["lineTotal"]) == (2, 25, 50)
    assert items["P200"]["unitPrice"] == Decimal("89.90")


def test_stored_amounts_survive_a_price_change(database):
    seed()
    call(event())
    with db.transaction() as cursor:
        cursor.execute("UPDATE Products SET unitPrice = ? WHERE productId = ?", (Decimal("99.00"), "P100"))

    call(event())

    assert get_items()[0]["unitPrice"] == Decimal("25.00")
    assert get_order()["totalAmount"] == Decimal("154.90")


def test_repeat_after_success_ignores_simulated_failure(database):
    seed()
    done = call(event())

    assert call(event(fail=True)) == done


def test_simulated_failure_changes_nothing(database):
    seed()
    before = snapshot()

    for _ in range(2):
        with pytest.raises(FinalizeError):
            call(event(fail=True))
    assert snapshot() == before


@pytest.mark.parametrize(
    "setup",
    [
        {"payment": None},
        {"payment": "REFUNDED"},
        {"inventory": "NONE"},
        {"inventory": "RELEASED"},
        {"execution": "someone-else"},
        {"status": "FAILED"},
        {"status": "CONFIRMED", "execution": "someone-else", "processedAt": datetime(2026, 12, 23, 10)},
    ],
)
def test_wrong_state_changes_nothing(database, setup):
    seed(**setup)
    before = snapshot()

    for _ in range(2):
        with pytest.raises(OrderStateError):
            call(event())
    assert snapshot() == before


def test_missing_order(database):
    with pytest.raises(OrderStateError):
        call(event())
    assert get_order() is None
    assert get_items() == []


def test_not_enough_held_stock_changes_nothing(database):
    # P100 is consumed before P200 fails, so this also proves the rollback.
    seed(held=0)
    before = snapshot()

    with pytest.raises(OrderStateError):
        call(event())
    assert snapshot() == before


def test_retry_after_lost_reply(database, monkeypatch):
    seed()
    with broken_transaction(monkeypatch, committed=True):
        with pytest.raises(ConnectionError):
            call(event())
    after = snapshot()

    result = call(event())

    assert result["status"] == "CONFIRMED"
    assert result["processedAt"] == time_text(after[0]["processedAt"])
    assert snapshot() == after
    assert stock("P100") == (8, 0)


def test_database_failure_is_raised_and_nothing_changes(database, monkeypatch):
    seed()
    before = snapshot()

    with broken_transaction(monkeypatch, committed=False):
        with pytest.raises(DatabaseBusyError):
            call(event())
    assert snapshot() == before


@contextmanager
def broken_transaction(monkeypatch, committed):
    """Fail at the end of a transaction: after the commit (a lost reply) or just before it."""
    real = db.transaction

    @contextmanager
    def transaction():
        with real() as cursor:
            yield cursor
            if not committed:
                raise DatabaseBusyError("failed before the commit")
        raise ConnectionError("reply lost")

    with monkeypatch.context() as patch:
        patch.setattr(db, "transaction", transaction)
        yield
