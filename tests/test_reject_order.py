import json
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pytest

import db
from activities import reject_order
from common import DatabaseBusyError, OrderStateError
from helpers import add_order, get_order

TOTALS = {"subtotal": "600.00", "discount": "60.00", "deliveryCharge": "5.00", "totalAmount": "545.00"}


def make_event(**changes):
    event = {
        "orderId": "ORD-1",
        "customerId": "CUST-101",
        "executionName": "exec-1",
        "status": "REJECTED",
        "reason": "PAYMENT_DECLINED",
        "detail": "Card declined",
        "totals": None,
    }
    return {**event, **changes}


def call(event):
    return json.loads(json.dumps(reject_order.run(event)))


def set_time(monkeypatch, day):
    monkeypatch.setattr(reject_order, "now_utc", lambda: datetime(2026, 1, day, 5, 6, 7))


def all_orders():
    with db.transaction() as cursor:
        return db.fetch_all(cursor, "SELECT * FROM Orders ORDER BY orderId")


@pytest.mark.parametrize("status", ["REJECTED", "FAILED"])
def test_own_order_is_updated(database, monkeypatch, status):
    add_order()
    set_time(monkeypatch, 4)

    result = call(make_event(status=status, totals=TOTALS))

    assert result == {
        "orderId": "ORD-1",
        "status": status,
        "reason": "PAYMENT_DECLINED",
        "processedAt": "2026-01-04T05:06:07Z",
    }
    order = get_order()
    assert order["status"] == status
    assert order["reasonDetail"] == "Card declined"
    assert order["processedAt"] == datetime(2026, 1, 4, 5, 6, 7)
    assert order["totalAmount"] == Decimal("545.00")
    assert order["discount"] == Decimal("60.00")
    assert order["subtotal"] == Decimal("600.00")
    assert order["deliveryCharge"] == Decimal("5.00")
    assert order["inventoryStatus"] == "NONE"
    assert len(all_orders()) == 1


def test_missing_values_are_not_stored(database):
    add_order()

    call(make_event(detail=None, totals=None))

    order = get_order()
    for name in ("reasonDetail", "subtotal", "discount", "deliveryCharge", "totalAmount"):
        assert order[name] is None


def test_long_detail_is_cut(database):
    add_order()

    call(make_event(detail="x" * 600))

    assert get_order()["reasonDetail"] == "x" * 500


def test_inventory_status_is_kept(database):
    add_order(inventoryStatus="RELEASED")

    call(make_event())

    assert get_order()["inventoryStatus"] == "RELEASED"


def test_second_call_keeps_first_result(database, monkeypatch):
    add_order()
    set_time(monkeypatch, 1)
    first = call(make_event())
    before = get_order()

    set_time(monkeypatch, 2)
    second = call(make_event())
    other = call(make_event(status="FAILED", reason="TECHNICAL_ERROR"))

    assert first == second == other
    assert get_order() == before


def test_confirmed_order_raises_and_is_unchanged(database):
    add_order(status="CONFIRMED")
    before = all_orders()

    with pytest.raises(OrderStateError):
        call(make_event())

    assert all_orders() == before


@pytest.mark.parametrize("status", ["CONFIRMED", "PROCESSING", None])
def test_wrong_status_raises_and_writes_nothing(database, status):
    add_order()
    before = all_orders()

    with pytest.raises(ValueError):
        call(make_event(status=status))

    assert all_orders() == before


def test_reused_id_leaves_other_order_alone(database, monkeypatch):
    add_order(execution="exec-old")
    before = get_order()
    set_time(monkeypatch, 1)

    first = call(make_event(reason="INVALID_ORDER", totals=TOTALS))
    set_time(monkeypatch, 2)
    second = call(make_event(reason="INVALID_ORDER", totals=TOTALS))

    assert first == second
    assert first["orderId"] == "UNREGISTERED#exec-1"
    assert first["processedAt"] == "2026-01-01T05:06:07Z"
    assert get_order() == before
    saved = get_order("UNREGISTERED#exec-1")
    assert saved["submittedOrderId"] == "ORD-1"
    assert saved["customerId"] == "CUST-101"
    assert saved["executionName"] == "exec-1"
    assert saved["inventoryStatus"] == "NONE"
    assert saved["totalAmount"] == Decimal("545.00")
    assert len(all_orders()) == 2


def test_unknown_id_is_not_claimed(database):
    result = call(make_event(reason="INVALID_ORDER"))

    assert result["orderId"] == "UNREGISTERED#exec-1"
    assert get_order() is None


def test_no_ids(database):
    result = call(make_event(orderId=None, customerId=None, detail=None))

    saved = get_order(result["orderId"])
    assert {name for name, value in saved.items() if value is not None} == {
        "orderId", "executionName", "inventoryStatus", "status", "reason", "processedAt",
    }


def test_unregistered_saved_by_another_attempt_during_the_write(database, monkeypatch):
    event = make_event(orderId=None)
    set_time(monkeypatch, 1)
    first = call(event)
    real, calls = reject_order.get_order, []

    def read(cursor, order_id):
        calls.append(order_id)
        return None if len(calls) == 1 else real(cursor, order_id)

    monkeypatch.setattr(reject_order, "get_order", read)
    set_time(monkeypatch, 2)

    assert call(event) == first
    assert len(all_orders()) == 1


@pytest.mark.parametrize("owned", [True, False])
def test_retry_after_lost_reply(database, monkeypatch, owned):
    if owned:
        add_order()
    set_time(monkeypatch, 1)
    with broken_transaction(monkeypatch, committed=True):
        with pytest.raises(ConnectionError):
            call(make_event())
    before = all_orders()
    set_time(monkeypatch, 2)

    result = call(make_event())

    assert result["processedAt"] == "2026-01-01T05:06:07Z"
    assert result["orderId"] == ("ORD-1" if owned else "UNREGISTERED#exec-1")
    assert all_orders() == before


@pytest.mark.parametrize("owned", [True, False])
def test_failure_before_the_commit_saves_nothing(database, monkeypatch, owned):
    if owned:
        add_order()
    before = all_orders()

    with broken_transaction(monkeypatch, committed=False):
        with pytest.raises(DatabaseBusyError):
            call(make_event())

    assert all_orders() == before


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
