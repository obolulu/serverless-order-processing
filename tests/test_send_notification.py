import json
import logging

import pytest

from activities import send_notification
from common import NotificationError, OrderStateError
from helpers import add_order, get_order

SENT = {"orderId": "ORD-1", "notificationStatus": "SENT"}


@pytest.fixture(autouse=True)
def capture_info(caplog):
    caplog.set_level(logging.INFO)


def make_event(fail=False):
    return {
        "orderId": "ORD-1",
        "customerId": "CUST-101",
        "status": "CONFIRMED",
        "simulation": {"notificationFailure": fail},
    }


def call(event):
    return json.loads(json.dumps(send_notification.run(event)))


def sent_count(caplog):
    return sum(json.loads(record.message)["message"] == "Notification sent" for record in caplog.records)


def test_sends_once_and_changes_only_notification_status(database, caplog):
    add_order(status="CONFIRMED")
    before = get_order()

    assert call(make_event()) == SENT
    assert call(make_event()) == SENT

    assert sent_count(caplog) == 1
    assert get_order() == {**before, "notificationStatus": "SENT"}


def test_already_sent_ignores_simulated_failure(database, caplog):
    add_order(notificationStatus="SENT")

    assert call(make_event(fail=True)) == SENT
    assert sent_count(caplog) == 0


def test_simulated_failure(database, caplog):
    add_order()
    before = get_order()

    for _ in range(2):
        with pytest.raises(NotificationError):
            call(make_event(fail=True))

    assert sent_count(caplog) == 0
    assert get_order() == before


def test_missing_order(database):
    with pytest.raises(OrderStateError):
        call(make_event())

    assert get_order() is None


def test_order_removed_before_update_is_not_recreated(database, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(send_notification.db, "fetch_one", lambda *args: {"notificationStatus": None})
        with pytest.raises(OrderStateError):
            call(make_event())

    assert get_order() is None


def test_retry_after_lost_reply(database, monkeypatch, caplog):
    add_order()
    real = send_notification.mark_sent

    def losing_reply(order_id):
        real(order_id)
        raise ConnectionError("reply lost")

    with monkeypatch.context() as patch:
        patch.setattr(send_notification, "mark_sent", losing_reply)
        with pytest.raises(ConnectionError):
            call(make_event())
    before = get_order()

    assert call(make_event()) == SENT
    assert sent_count(caplog) == 1
    assert get_order() == before
