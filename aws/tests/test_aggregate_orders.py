import json
from decimal import Decimal

import pytest

from aggregate_orders import app

SCHEDULED = "2026-12-23T20:00:00Z"


def add_processed(aws, order_id, processed_at, status="CONFIRMED", total="10.00"):
    item = {
        "orderId": order_id,
        "status": status,
        "processedAt": processed_at,
        "processedDate": processed_at[:10],
    }
    if total is not None:
        item["totalAmount"] = Decimal(total)
    aws.orders.put_item(Item=item)


def aggregate(scheduled_time=SCHEDULED):
    return app.lambda_handler({"scheduledTime": scheduled_time}, None)


def watch_queries(monkeypatch, **extra):
    """Record every query as (request, response); `extra` is added to each request."""
    queries = []
    real_table = app.table

    class Watched:
        def __init__(self, env_name):
            self.real = real_table(env_name)

        def query(self, **request):
            response = self.real.query(**request, **extra)
            queries.append((dict(request), response))
            return response

    monkeypatch.setattr(app, "table", Watched)
    return queries


def queried_dates(queries):
    return [request["ExpressionAttributeValues"][":date"] for request, _ in queries]


def test_period_includes_the_start_and_not_the_end(aws):
    # Different amounts, so the revenue shows which orders were counted.
    add_processed(aws, "ORD-before", "2026-12-22T19:59:59Z", total="1.00")
    add_processed(aws, "ORD-start", "2026-12-22T20:00:00Z", total="2.00")
    add_processed(aws, "ORD-last", "2026-12-23T19:59:59Z", total="4.00")
    add_processed(aws, "ORD-end", "2026-12-23T20:00:00Z", total="8.00")

    result = aggregate()

    assert result == {
        "periodStart": "2026-12-22T20:00:00Z",
        "periodEnd": "2026-12-23T20:00:00Z",
        "totalProcessed": 2,
        "successful": 2,
        "rejected": 0,
        "technicalFailures": 0,
        "totalRevenue": "6.00",
    }


def test_both_utc_dates_are_queried(aws, monkeypatch):
    add_processed(aws, "ORD-1", "2026-12-22T23:00:00Z")
    add_processed(aws, "ORD-2", "2026-12-23T01:00:00Z")
    queries = watch_queries(monkeypatch)

    assert aggregate()["successful"] == 2
    assert queried_dates(queries) == ["2026-12-22", "2026-12-23"]


def test_period_starting_at_midnight_queries_one_date(aws, monkeypatch):
    add_processed(aws, "ORD-first", "2026-12-23T00:00:00Z")
    add_processed(aws, "ORD-last", "2026-12-23T23:59:59Z")
    add_processed(aws, "ORD-next", "2026-12-24T00:00:00Z")
    queries = watch_queries(monkeypatch)

    assert aggregate("2026-12-24T00:00:00Z")["successful"] == 2
    assert queried_dates(queries) == ["2026-12-23"]


def test_every_page_is_read(aws, monkeypatch):
    for number in range(5):
        add_processed(aws, f"ORD-{number}", f"2026-12-23T1{number}:00:00Z")
    queries = watch_queries(monkeypatch, Limit=2)

    result = aggregate()

    assert result["successful"] == 5
    assert result["totalRevenue"] == "50.00"
    pages = [response for request, response in queries
             if request["ExpressionAttributeValues"][":date"] == "2026-12-23"]
    assert len(pages) >= 3
    assert "LastEvaluatedKey" in pages[0]


def test_revenue_has_no_rounding_error(aws):
    for number in range(10):
        add_processed(aws, f"ORD-{number}", "2026-12-23T10:00:00Z", total="0.10")

    assert aggregate()["totalRevenue"] == "1.00"


def test_counts_by_status_and_adds_only_confirmed_revenue(aws):
    add_processed(aws, "ORD-1", "2026-12-23T10:00:00Z", total="154.90")
    add_processed(aws, "ORD-2", "2026-12-23T10:00:01Z", status="REJECTED", total="99.00")
    add_processed(aws, "UNREGISTERED#exec-9", "2026-12-23T10:00:02Z", status="REJECTED", total=None)
    add_processed(aws, "ORD-3", "2026-12-23T10:00:03Z", status="FAILED", total="500.00")
    # Still being processed: no processedDate, so it is not in the index.
    aws.orders.put_item(Item={"orderId": "ORD-4", "status": "PROCESSING"})

    result = aggregate()

    assert result["successful"] == 1
    assert result["rejected"] == 2
    assert result["technicalFailures"] == 1
    assert result["totalProcessed"] == 3
    assert result["totalRevenue"] == "154.90"
    json.dumps(result)


def test_no_orders_gives_zeros(aws):
    result = aggregate()

    assert result["totalProcessed"] == 0
    assert result["successful"] == 0
    assert result["rejected"] == 0
    assert result["technicalFailures"] == 0
    assert result["totalRevenue"] == "0.00"


@pytest.mark.parametrize(
    "scheduled_time", ["2026-12-23T23:00:00+03:00", "2026-12-23T20:00:00.987654Z"]
)
def test_scheduled_time_is_converted_to_whole_utc_seconds(aws, scheduled_time):
    result = aggregate(scheduled_time)

    assert result["periodStart"] == "2026-12-22T20:00:00Z"
    assert result["periodEnd"] == "2026-12-23T20:00:00Z"


def test_scheduled_time_without_a_time_zone_is_refused(aws):
    with pytest.raises(ValueError):
        aggregate("2026-12-23T20:00:00")
