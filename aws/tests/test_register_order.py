import json

import pytest

from helpers import add_order
from order_common import get_order
from register_order import app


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


def test_new_order_is_saved(aws):
    result = app.lambda_handler(make_event(), None)

    assert json.loads(json.dumps(result)) == {"orderId": "ORD-1", "duplicate": False}
    item = get_order("ORD-1")
    assert item.pop("receivedAt").endswith("Z")
    assert item == {
        "orderId": "ORD-1",
        "customerId": "CUST-101",
        "paymentMethod": "CREDIT_CARD",
        "deliveryType": "STANDARD",
        "status": "PROCESSING",
        "inventoryStatus": "NONE",
        "executionName": "exec-1",
    }


def test_retry_is_not_a_duplicate(aws, monkeypatch):
    monkeypatch.setattr(app, "now_text", lambda: "2026-01-01T00:00:00Z")
    first = app.lambda_handler(make_event(), None)
    monkeypatch.setattr(app, "now_text", lambda: "2026-01-02T00:00:00Z")
    second = app.lambda_handler(make_event(), None)

    assert first == second == {"orderId": "ORD-1", "duplicate": False}
    assert get_order("ORD-1")["receivedAt"] == "2026-01-01T00:00:00Z"


def test_other_execution_is_a_duplicate_and_changes_nothing(aws):
    add_order(aws, execution="exec-1", status="CONFIRMED")
    before = get_order("ORD-1")
    event = make_event("exec-2", customerId="CUST-999", paymentMethod="BANK_TRANSFER")

    first = app.lambda_handler(event, None)
    second = app.lambda_handler(event, None)

    assert first == second == {"orderId": "ORD-1", "duplicate": True}
    assert get_order("ORD-1") == before


def test_retry_after_lost_reply(aws, monkeypatch):
    real_table = app.table

    def table_losing_reply(name):
        orders = real_table(name)
        real_put = orders.put_item

        def put_item(**kwargs):
            real_put(**kwargs)
            raise ConnectionError("reply lost")

        orders.put_item = put_item
        return orders

    with monkeypatch.context() as patch:
        patch.setattr(app, "table", table_losing_reply)
        with pytest.raises(ConnectionError):
            app.lambda_handler(make_event(), None)
    before = get_order("ORD-1")

    assert app.lambda_handler(make_event(), None) == {"orderId": "ORD-1", "duplicate": False}
    assert get_order("ORD-1") == before
