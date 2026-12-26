import json
from datetime import datetime

import pytest

from activities import aggregate_orders
from common import money
from helpers import add_order

SCHEDULED = "2026-12-23T20:00:00Z"
pytestmark = pytest.mark.usefixtures("database")


def add_processed(order_id, processed_at, status="CONFIRMED", total="10.00"):
    add_order(order_id, status=status, processedAt=datetime.fromisoformat(processed_at),
              totalAmount=None if total is None else money(total))


def aggregate(scheduled_time=SCHEDULED):
    return aggregate_orders.run({"scheduledTime": scheduled_time})


def test_period_includes_the_start_and_not_the_end():
    # Different amounts, so the revenue shows which orders were counted.
    add_processed("ORD-before", "2026-12-22T19:59:59", total="1.00")
    add_processed("ORD-start", "2026-12-22T20:00:00", total="2.00")
    add_processed("ORD-last", "2026-12-23T19:59:59", total="4.00")
    add_processed("ORD-end", "2026-12-23T20:00:00", total="8.00")

    assert aggregate() == {
        "periodStart": "2026-12-22T20:00:00Z",
        "periodEnd": "2026-12-23T20:00:00Z",
        "totalProcessed": 2,
        "successful": 2,
        "rejected": 0,
        "technicalFailures": 0,
        "totalRevenue": "6.00",
    }


def test_revenue_has_no_rounding_error():
    for number in range(10):
        add_processed(f"ORD-{number}", "2026-12-23T10:00:00", total="0.10")

    assert aggregate()["totalRevenue"] == "1.00"


def test_counts_by_status_and_adds_only_confirmed_revenue():
    add_processed("ORD-1", "2026-12-23T10:00:00", total="154.90")
    add_processed("ORD-2", "2026-12-23T10:00:01", status="REJECTED", total="99.00")
    add_processed("UNREGISTERED#exec-9", "2026-12-23T10:00:02", status="REJECTED", total=None)
    add_processed("ORD-3", "2026-12-23T10:00:03", status="FAILED", total="500.00")
    add_order("ORD-4")  # still being processed: no processedAt

    result = aggregate()

    assert result["successful"] == 1
    assert result["rejected"] == 2
    assert result["technicalFailures"] == 1
    assert result["totalProcessed"] == 3
    assert result["totalRevenue"] == "154.90"
    json.dumps(result)


def test_no_orders_gives_zeros():
    result = aggregate()

    assert result["totalProcessed"] == 0
    assert result["successful"] == 0
    assert result["rejected"] == 0
    assert result["technicalFailures"] == 0
    assert result["totalRevenue"] == "0.00"


@pytest.mark.parametrize(
    "scheduled_time", ["2026-12-23T23:00:00+03:00", "2026-12-23T20:00:00.987654Z"]
)
def test_scheduled_time_is_converted_to_whole_utc_seconds(scheduled_time):
    result = aggregate(scheduled_time)

    assert result["periodStart"] == "2026-12-22T20:00:00Z"
    assert result["periodEnd"] == "2026-12-23T20:00:00Z"


def test_scheduled_time_without_a_time_zone_is_refused():
    with pytest.raises(ValueError):
        aggregate("2026-12-23T20:00:00")
