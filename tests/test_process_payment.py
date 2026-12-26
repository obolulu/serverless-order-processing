import json
from contextlib import contextmanager
from decimal import Decimal

import pytest

import db
from activities import process_payment
from common import DatabaseBusyError, OrderStateError, PermanentPaymentError, TemporaryPaymentError
from helpers import add_order, add_payment, get_payment


def event(retry_count=0, temporary=0, permanent=False):
    return {
        "orderId": "ORD-1",
        "amount": "154.90",
        "paymentMethod": "CREDIT_CARD",
        "retryCount": retry_count,
        "simulation": {
            "temporaryPaymentFailures": temporary,
            "permanentPaymentFailure": permanent,
            "finalizeFailure": False,
            "notificationFailure": False,
        },
    }


def call(payload):
    result = process_payment.run(payload)
    json.dumps(result)
    return result


def test_pays_once(database):
    add_order()

    first = call(event())
    second = call(event())

    assert first == second
    assert first["status"] == "SUCCEEDED"
    assert first["amount"] == "154.90"
    assert first["transactionId"].startswith("TXN-")
    row = get_payment()
    assert row["amount"] == Decimal("154.90")
    assert row["paymentMethod"] == "CREDIT_CARD"
    assert row["transactionId"] == first["transactionId"]
    assert row["createdAt"] is not None


def test_temporary_failures_then_success(database):
    add_order()
    for retry_count in (0, 1):
        with pytest.raises(TemporaryPaymentError):
            call(event(retry_count, temporary=2))
        assert get_payment() is None

    assert call(event(2, temporary=2))["status"] == "SUCCEEDED"
    assert get_payment() is not None


def test_permanent_failure_saves_nothing(database):
    add_order()
    for _ in range(2):
        with pytest.raises(PermanentPaymentError):
            call(event(permanent=True))
    assert get_payment() is None


@pytest.mark.parametrize("failure", [{"permanent": True}, {"temporary": 5}])
def test_saved_payment_is_returned_even_if_failure_is_simulated(database, failure):
    add_order()
    paid = call(event())

    assert call(event(**failure)) == paid


def lose_race(monkeypatch):
    """The first read finds nothing, as if the other attempt had not written yet."""
    real, calls = process_payment.get_payment, []

    def read(cursor, order_id):
        calls.append(order_id)
        return None if len(calls) == 1 else real(cursor, order_id)

    monkeypatch.setattr(process_payment, "get_payment", read)


def test_lost_race_returns_the_first_payment(database, monkeypatch):
    add_order()
    paid = call(event())
    before = get_payment()
    lose_race(monkeypatch)

    assert call(event()) == paid
    assert get_payment() == before


@pytest.mark.parametrize("race", [False, True])
def test_refunded_payment_is_not_charged_again(database, monkeypatch, race):
    add_order()
    add_payment(status="REFUNDED", transactionId="TXN-old")
    before = get_payment()
    if race:
        lose_race(monkeypatch)

    with pytest.raises(OrderStateError):
        call(event())
    assert get_payment() == before


@pytest.mark.parametrize("columns", [None, {"status": "REJECTED"}, {"status": "FAILED"}])
def test_order_that_cannot_be_paid(database, columns):
    if columns:
        add_order(**columns)

    with pytest.raises(OrderStateError):
        call(event())
    assert get_payment() is None


def test_retry_after_lost_reply(database, monkeypatch):
    add_order()
    with broken_transaction(monkeypatch, committed=True):
        with pytest.raises(ConnectionError):
            call(event())
    saved = get_payment()

    assert call(event())["transactionId"] == saved["transactionId"]
    assert get_payment() == saved


def test_failure_before_the_commit_saves_nothing(database, monkeypatch):
    add_order()
    with broken_transaction(monkeypatch, committed=False):
        with pytest.raises(DatabaseBusyError):
            call(event())

    assert get_payment() is None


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
