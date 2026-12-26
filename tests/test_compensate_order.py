import json
from contextlib import contextmanager
from decimal import Decimal

import pytest

import db
from activities import compensate_order, process_payment
from common import DatabaseBusyError, OrderStateError
from helpers import add_order, add_payment, add_product, get_order, get_payment, get_product

EVENT = {
    "orderId": "ORD-1",
    "executionName": "exec-1",
    "items": [{"productId": "P100", "quantity": 2}, {"productId": "P200", "quantity": 1}],
}


def call(payload=EVENT):
    result = compensate_order.run(payload)
    json.dumps(result)
    return result


def seed(paid=True, held=True, **order):
    order.setdefault("inventoryStatus", "RESERVED" if held else "NONE")
    add_order(**order)
    add_product("P100", available=8 if held else 10, reserved=2 if held else 0)
    add_product("P200", available=4 if held else 5, reserved=1 if held else 0)
    if paid:
        add_payment(amount=Decimal("139.90"))


def snapshot():
    return [get_order(), get_product("P100"), get_product("P200"), get_payment()]


def stock():
    rows = [get_product(p) for p in ("P100", "P200")]
    return [(row["availableQuantity"], row["reservedQuantity"]) for row in rows]


@pytest.mark.parametrize("paid", [True, False])
@pytest.mark.parametrize("held", [True, False])
def test_every_combination_once(database, paid, held):
    seed(paid=paid, held=held)

    first = call()
    after = snapshot()
    second = call()

    assert first == second == {"orderConfirmed": False, "refunded": paid, "stockReleased": held}
    assert snapshot() == after
    assert stock() == [(10, 0), (5, 0)]
    order = get_order()
    assert order["status"] == "PROCESSING"
    assert order["inventoryStatus"] == ("RELEASED" if held else "NONE")
    payment = get_payment()
    if paid:
        assert payment["status"] == "REFUNDED"
        assert payment["refundedAt"] is not None
    else:
        assert payment is None


@pytest.mark.parametrize(
    "setup, confirmed",
    [
        ({"status": "CONFIRMED", "inventoryStatus": "CONSUMED"}, True),
        ({"execution": "someone-else"}, False),
        ({"status": "CONFIRMED", "execution": "someone-else"}, False),
    ],
)
def test_orders_that_must_not_be_touched(database, setup, confirmed):
    seed(**setup)
    before = snapshot()

    for _ in range(2):
        assert call() == {"orderConfirmed": confirmed, "refunded": False, "stockReleased": False}
    assert snapshot() == before


def test_missing_order(database):
    assert call() == {"orderConfirmed": False, "refunded": False, "stockReleased": False}
    assert get_order() is None


def test_payment_with_a_lost_reply_is_refunded(database):
    seed(paid=False)
    # The payment is saved, but the workflow never hears about it.
    process_payment.run({
        "orderId": "ORD-1",
        "amount": "139.90",
        "paymentMethod": "CREDIT_CARD",
        "retryCount": 0,
        "simulation": {"temporaryPaymentFailures": 0, "permanentPaymentFailure": False},
    })

    assert call() == {"orderConfirmed": False, "refunded": True, "stockReleased": True}
    assert get_payment()["status"] == "REFUNDED"


def test_retry_after_lost_reply(database, monkeypatch):
    seed()
    with broken_transaction(monkeypatch, committed=True):
        with pytest.raises(ConnectionError):
            call()
    after = snapshot()

    assert call() == {"orderConfirmed": False, "refunded": True, "stockReleased": True}
    assert snapshot() == after
    assert stock() == [(10, 0), (5, 0)]


@pytest.mark.parametrize("held", [True, False])
def test_database_failure_is_raised_and_nothing_changes(database, monkeypatch, held):
    seed(held=held)
    before = snapshot()

    with broken_transaction(monkeypatch, committed=False):
        with pytest.raises(DatabaseBusyError):
            call()
    assert snapshot() == before


def test_missing_held_stock_changes_nothing(database):
    add_order(inventoryStatus="RESERVED")
    add_product("P100", available=8, reserved=2)
    add_product("P200", available=5, reserved=0)
    add_payment()
    before = snapshot()

    # P100 is released before P200 fails, so this also proves the rollback.
    with pytest.raises(OrderStateError):
        call()
    assert snapshot() == before


@pytest.mark.parametrize("held", [True, False])
def test_rejected_order_with_money_or_stock_left_is_not_changed(database, held):
    seed(held=held, status="FAILED")
    before = snapshot()

    with pytest.raises(OrderStateError):
        call()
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
