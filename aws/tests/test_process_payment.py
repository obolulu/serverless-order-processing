import json
from decimal import Decimal

import pytest

from order_common import OrderStateError, PermanentPaymentError, TemporaryPaymentError
from process_payment import app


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
    result = app.lambda_handler(payload, None)
    json.dumps(result)
    return result


def rows(aws):
    return aws.payments.scan()["Items"]


def test_pays_once(aws):
    first = call(event())
    second = call(event())

    assert first == second
    assert first["status"] == "SUCCEEDED"
    assert first["amount"] == "154.90"
    assert first["transactionId"].startswith("TXN-")
    [row] = rows(aws)
    assert row["amount"] == Decimal("154.90")
    assert row["paymentMethod"] == "CREDIT_CARD"
    assert row["transactionId"] == first["transactionId"]
    assert row["createdAt"].endswith("Z")


def test_temporary_failures_then_success(aws):
    for retry_count in (0, 1):
        with pytest.raises(TemporaryPaymentError):
            call(event(retry_count, temporary=2))
        assert rows(aws) == []

    assert call(event(2, temporary=2))["status"] == "SUCCEEDED"
    assert len(rows(aws)) == 1


def test_permanent_failure_saves_nothing(aws):
    for _ in range(2):
        with pytest.raises(PermanentPaymentError):
            call(event(permanent=True))
    assert rows(aws) == []


@pytest.mark.parametrize("failure", [{"permanent": True}, {"temporary": 5}])
def test_saved_payment_is_returned_even_if_failure_is_simulated(aws, failure):
    paid = call(event())

    assert call(event(**failure)) == paid
    assert len(rows(aws)) == 1


def lose_race(monkeypatch):
    """The first read finds nothing, as if the other attempt had not written yet."""
    real, calls = app.get_payment, []

    def get_payment(order_id):
        calls.append(order_id)
        return None if len(calls) == 1 else real(order_id)

    monkeypatch.setattr(app, "get_payment", get_payment)


def test_lost_race_returns_the_first_payment(aws, monkeypatch):
    paid = call(event())
    before = rows(aws)
    lose_race(monkeypatch)

    assert call(event()) == paid
    assert rows(aws) == before


@pytest.mark.parametrize("race", [False, True])
def test_refunded_payment_is_not_charged_again(aws, monkeypatch, race):
    row = {"orderId": "ORD-1", "status": "REFUNDED", "amount": Decimal("154.90"), "transactionId": "TXN-old"}
    aws.payments.put_item(Item=row)
    if race:
        lose_race(monkeypatch)

    with pytest.raises(OrderStateError):
        call(event())
    assert rows(aws) == [row]
