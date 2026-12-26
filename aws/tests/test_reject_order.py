import json
from decimal import Decimal

import pytest

from helpers import add_order
from order_common import OrderStateError, get_order
from reject_order import app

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
    return json.loads(json.dumps(app.lambda_handler(event, None)))


def set_time(monkeypatch, value):
    monkeypatch.setattr(app, "now_text", lambda: value)


def all_orders(aws):
    return aws.orders.scan()["Items"]


@pytest.mark.parametrize("status", ["REJECTED", "FAILED"])
def test_own_order_is_updated(aws, monkeypatch, status):
    add_order(aws)
    assert "processedDate" not in get_order("ORD-1")
    set_time(monkeypatch, "2026-03-04T05:06:07Z")

    result = call(make_event(status=status, totals=TOTALS))

    assert result == {
        "orderId": "ORD-1",
        "status": status,
        "reason": "PAYMENT_DECLINED",
        "processedAt": "2026-03-04T05:06:07Z",
    }
    item = get_order("ORD-1")
    assert item["status"] == status
    assert item["reasonDetail"] == "Card declined"
    assert item["processedDate"] == "2026-03-04"
    assert item["totalAmount"] == Decimal("545.00")
    assert item["discount"] == Decimal("60.00")
    assert item["subtotal"] == Decimal("600.00")
    assert item["deliveryCharge"] == Decimal("5.00")
    assert item["inventoryStatus"] == "NONE"
    assert len(all_orders(aws)) == 1


def test_missing_values_are_not_stored(aws):
    add_order(aws)

    call(make_event(detail=None, totals=None))

    item = get_order("ORD-1")
    for name in ("reasonDetail", "subtotal", "discount", "deliveryCharge", "totalAmount"):
        assert name not in item


def test_long_detail_is_cut(aws):
    add_order(aws)

    call(make_event(detail="x" * 600))

    assert get_order("ORD-1")["reasonDetail"] == "x" * 500


def test_inventory_status_is_kept(aws):
    add_order(aws, inventoryStatus="RELEASED")

    call(make_event())

    assert get_order("ORD-1")["inventoryStatus"] == "RELEASED"


def test_second_call_keeps_first_result(aws, monkeypatch):
    add_order(aws)
    set_time(monkeypatch, "2026-01-01T00:00:00Z")
    first = call(make_event())
    before = get_order("ORD-1")

    set_time(monkeypatch, "2026-01-02T00:00:00Z")
    second = call(make_event())
    other = call(make_event(status="FAILED", reason="TECHNICAL_ERROR"))

    assert first == second == other
    assert get_order("ORD-1") == before


def test_confirmed_order_raises_and_is_unchanged(aws):
    add_order(aws, status="CONFIRMED")
    before = get_order("ORD-1")

    with pytest.raises(OrderStateError):
        call(make_event())

    assert get_order("ORD-1") == before
    assert len(all_orders(aws)) == 1


@pytest.mark.parametrize("status", ["CONFIRMED", "PROCESSING", None])
def test_wrong_status_raises_and_writes_nothing(aws, status):
    add_order(aws)
    before = get_order("ORD-1")

    with pytest.raises(ValueError):
        call(make_event(status=status))

    assert all_orders(aws) == [before]


def test_reused_id_leaves_other_order_alone(aws, monkeypatch):
    add_order(aws, execution="exec-old")
    before = get_order("ORD-1")
    set_time(monkeypatch, "2026-01-01T00:00:00Z")

    first = call(make_event(reason="INVALID_ORDER", totals=TOTALS))
    set_time(monkeypatch, "2026-01-02T00:00:00Z")
    second = call(make_event(reason="INVALID_ORDER", totals=TOTALS))

    assert first == second
    assert first["orderId"] == "UNREGISTERED#exec-1"
    assert first["processedAt"] == "2026-01-01T00:00:00Z"
    assert get_order("ORD-1") == before
    saved = get_order("UNREGISTERED#exec-1")
    assert saved["submittedOrderId"] == "ORD-1"
    assert saved["customerId"] == "CUST-101"
    assert saved["executionName"] == "exec-1"
    assert saved["inventoryStatus"] == "NONE"
    assert saved["processedDate"] == "2026-01-01"
    assert saved["totalAmount"] == Decimal("545.00")
    assert len(all_orders(aws)) == 2


def test_unknown_id_is_not_claimed(aws):
    result = call(make_event(reason="INVALID_ORDER"))

    assert result["orderId"] == "UNREGISTERED#exec-1"
    assert get_order("ORD-1") is None


def test_no_ids(aws):
    result = call(make_event(orderId=None, customerId=None, detail=None))

    saved = get_order(result["orderId"])
    assert set(saved) == {
        "orderId", "executionName", "inventoryStatus", "status", "reason", "processedAt", "processedDate",
    }


@pytest.mark.parametrize("method, owned", [("update_item", True), ("put_item", False)])
def test_retry_after_lost_reply(aws, monkeypatch, method, owned):
    if owned:
        add_order(aws)
    real_table = app.table

    def table_losing_reply(name):
        orders = real_table(name)
        real_write = getattr(orders, method)

        def write(**kwargs):
            real_write(**kwargs)
            raise ConnectionError("reply lost")

        setattr(orders, method, write)
        return orders

    with monkeypatch.context() as patch:
        patch.setattr(app, "table", table_losing_reply)
        set_time(patch, "2026-01-01T00:00:00Z")
        with pytest.raises(ConnectionError):
            call(make_event())
    before = all_orders(aws)
    set_time(monkeypatch, "2026-01-02T00:00:00Z")

    result = call(make_event())

    assert result["processedAt"] == "2026-01-01T00:00:00Z"
    assert result["orderId"] == ("ORD-1" if owned else "UNREGISTERED#exec-1")
    assert all_orders(aws) == before
