import json
from contextlib import contextmanager
from datetime import datetime

import pytest

import db
from activities import register_order
from common import DatabaseBusyError
from helpers import add_order, get_order


def make_event(execution="exec-1", **changes):
    order = {
        "orderId": "ORD-1",
        "customerId": "CUST-101",
        "items": [{"productId": "P100", "quantity": 2}],
        "paymentMethod": "CREDIT_CARD",
        "deliveryType": "STANDARD",
        "simulation": {},
    }
    return {"order": {**order, **changes}, "executionName": execution}


def test_new_order_is_saved(database):
    result = register_order.run(make_event())

    assert json.loads(json.dumps(result)) == {"orderId": "ORD-1", "duplicate": False}
    order = get_order()
    assert order.pop("receivedAt") is not None
    assert {name: value for name, value in order.items() if value is not None} == {
        "orderId": "ORD-1",
        "customerId": "CUST-101",
        "paymentMethod": "CREDIT_CARD",
        "deliveryType": "STANDARD",
        "status": "PROCESSING",
        "inventoryStatus": "NONE",
        "executionName": "exec-1",
    }


def test_retry_is_not_a_duplicate(database, monkeypatch):
    monkeypatch.setattr(register_order, "now_utc", lambda: datetime(2026, 1, 1))
    first = register_order.run(make_event())
    monkeypatch.setattr(register_order, "now_utc", lambda: datetime(2026, 1, 2))
    second = register_order.run(make_event())

    assert first == second == {"orderId": "ORD-1", "duplicate": False}
    assert get_order()["receivedAt"] == datetime(2026, 1, 1)


def test_other_execution_is_a_duplicate_and_changes_nothing(database):
    add_order(execution="exec-1", status="CONFIRMED")
    before = get_order()
    event = make_event("exec-2", customerId="CUST-999", paymentMethod="BANK_TRANSFER")

    first = register_order.run(event)
    second = register_order.run(event)

    assert first == second == {"orderId": "ORD-1", "duplicate": True}
    assert get_order() == before


def test_retry_after_lost_reply(database, monkeypatch):
    real = db.transaction

    @contextmanager
    def losing_reply():
        with real() as cursor:
            yield cursor
        raise ConnectionError("reply lost")

    with monkeypatch.context() as patch:
        patch.setattr(db, "transaction", losing_reply)
        with pytest.raises(ConnectionError):
            register_order.run(make_event())
    before = get_order()

    assert register_order.run(make_event()) == {"orderId": "ORD-1", "duplicate": False}
    assert get_order() == before


def test_failure_before_the_commit_saves_nothing(database, monkeypatch):
    real = db.transaction

    @contextmanager
    def failing():
        with real() as cursor:
            yield cursor
            raise DatabaseBusyError("deadlock")

    with monkeypatch.context() as patch:
        patch.setattr(db, "transaction", failing)
        with pytest.raises(DatabaseBusyError):
            register_order.run(make_event())

    assert get_order() is None
