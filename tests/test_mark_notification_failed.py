import json
from contextlib import contextmanager

import pytest

import db
from activities import mark_notification_failed
from common import DatabaseBusyError, OrderStateError
from helpers import add_order, get_order

FAILED = {"orderId": "ORD-1", "notificationStatus": "FAILED"}


def call():
    return json.loads(json.dumps(mark_notification_failed.run({"orderId": "ORD-1"})))


def test_marks_failed_and_changes_nothing_else(database):
    add_order(status="CONFIRMED")
    before = get_order()

    assert call() == call() == FAILED
    assert get_order() == {**before, "notificationStatus": "FAILED"}


def test_sent_is_never_replaced(database):
    add_order(notificationStatus="SENT")

    assert call() == {"orderId": "ORD-1", "notificationStatus": "SENT"}
    assert get_order()["notificationStatus"] == "SENT"


def test_missing_order(database):
    with pytest.raises(OrderStateError):
        call()
    assert get_order() is None


def test_retry_after_lost_reply(database, monkeypatch):
    add_order()
    with broken_transaction(monkeypatch, committed=True):
        with pytest.raises(ConnectionError):
            call()

    assert call() == FAILED


def test_failure_before_the_commit_saves_nothing(database, monkeypatch):
    add_order()
    with broken_transaction(monkeypatch, committed=False):
        with pytest.raises(DatabaseBusyError):
            call()

    assert get_order()["notificationStatus"] is None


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
