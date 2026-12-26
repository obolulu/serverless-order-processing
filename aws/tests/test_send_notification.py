import json

import pytest

from helpers import add_order
from order_common import NotificationError, OrderStateError, get_order
from send_notification import app

SENT = {"orderId": "ORD-1", "notificationStatus": "SENT"}


def make_event(fail=False):
    return {
        "orderId": "ORD-1",
        "customerId": "CUST-101",
        "status": "CONFIRMED",
        "simulation": {"notificationFailure": fail},
    }


def call(event):
    return json.loads(json.dumps(app.lambda_handler(event, None)))


def sent_count(capsys):
    lines = capsys.readouterr().out.splitlines()
    return sum(json.loads(line)["message"] == "Notification sent" for line in lines)


def test_sends_once_and_changes_only_notification_status(aws, capsys):
    add_order(aws, status="CONFIRMED")
    before = get_order("ORD-1")

    assert call(make_event()) == SENT
    assert call(make_event()) == SENT

    assert sent_count(capsys) == 1
    assert get_order("ORD-1") == {**before, "notificationStatus": "SENT"}


def test_already_sent_ignores_simulated_failure(aws, capsys):
    add_order(aws, notificationStatus="SENT")

    assert call(make_event(fail=True)) == SENT
    assert sent_count(capsys) == 0


def test_simulated_failure(aws, capsys):
    add_order(aws)
    before = get_order("ORD-1")

    for _ in range(2):
        with pytest.raises(NotificationError):
            call(make_event(fail=True))

    assert sent_count(capsys) == 0
    assert get_order("ORD-1") == before


def test_missing_order(aws):
    with pytest.raises(OrderStateError):
        call(make_event())

    assert get_order("ORD-1") is None


def test_order_removed_before_update_is_not_recreated(aws, monkeypatch):
    monkeypatch.setattr(app, "get_order", lambda order_id: {"orderId": order_id})

    with pytest.raises(OrderStateError):
        call(make_event())

    assert aws.orders.scan()["Items"] == []


def test_retry_after_lost_reply(aws, monkeypatch, capsys):
    add_order(aws)
    real_table = app.table

    def table_losing_reply(name):
        orders = real_table(name)
        real_update = orders.update_item

        def update_item(**kwargs):
            real_update(**kwargs)
            raise ConnectionError("reply lost")

        orders.update_item = update_item
        return orders

    with monkeypatch.context() as patch:
        patch.setattr(app, "table", table_losing_reply)
        with pytest.raises(ConnectionError):
            call(make_event())
    before = get_order("ORD-1")

    assert call(make_event()) == SENT
    assert sent_count(capsys) == 1
    assert get_order("ORD-1") == before
