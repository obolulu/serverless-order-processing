"""Run the real reporting workflow locally. This is not a test result on AWS."""

import json
from decimal import Decimal

import pytest

from asl_runner import load_definition, run

EVENT = {"scheduledTime": "2026-12-23T20:00:00Z"}
KEY = "reports/2026-12-23/report-2026-12-23T20-00-00Z.json"
NO_ORDERS_NOTE = "No orders were processed in this period."
DEFINITION = load_definition(
    "reporting.asl.json",
    {"AggregateOrdersFunctionArn": "AggregateOrders", "WriteReportFunctionArn": "WriteReport"},
)


def add_processed(aws, order_id, status, total=None):
    item = {
        "orderId": order_id,
        "status": status,
        "processedAt": "2026-12-23T10:00:00Z",
        "processedDate": "2026-12-23",
    }
    if total is not None:
        item["totalAmount"] = Decimal(total)
    aws.orders.put_item(Item=item)


def report_keys(aws):
    listed = aws.s3.list_objects_v2(Bucket="reports-bucket")
    return [item["Key"] for item in listed.get("Contents", [])]


def saved_report(aws):
    return json.loads(aws.s3.get_object(Bucket="reports-bucket", Key=KEY)["Body"].read())


def called(result):
    return [function for function, _ in result.calls]


def test_report_with_orders(aws):
    add_processed(aws, "ORD-1", "CONFIRMED", "154.90")
    add_processed(aws, "ORD-2", "REJECTED")

    result = run(DEFINITION, EVENT)

    assert result.status == "SUCCEEDED"
    assert result.states == ["AggregateOrders", "AnyOrders", "WriteReport", "ReportSaved"]
    assert result.output == {"bucket": "reports-bucket", "key": KEY}
    report = saved_report(aws)
    assert report["totalProcessed"] == 2
    assert report["successful"] == 1
    assert report["rejected"] == 1
    assert report["totalRevenue"] == "154.90"
    assert report["note"] is None


def test_report_without_orders(aws):
    result = run(DEFINITION, EVENT)

    assert result.status == "SUCCEEDED"
    assert result.states == ["AggregateOrders", "AnyOrders", "WriteEmptyReport", "ReportSaved"]
    assert result.output == {"bucket": "reports-bucket", "key": KEY}
    report = saved_report(aws)
    assert report["totalProcessed"] == 0
    assert report["successful"] == 0
    assert report["rejected"] == 0
    assert report["technicalFailures"] == 0
    assert report["totalRevenue"] == "0.00"
    assert report["note"] == NO_ORDERS_NOTE


def test_only_a_technical_failure_is_not_an_empty_report(aws):
    add_processed(aws, "ORD-1", "FAILED", "25.00")

    result = run(DEFINITION, EVENT)

    assert "WriteReport" in result.states
    report = saved_report(aws)
    assert report["totalProcessed"] == 0
    assert report["technicalFailures"] == 1
    assert report["note"] is None


@pytest.mark.parametrize(
    "function, state, with_order",
    [
        ("aggregate_orders", "AggregateOrders", True),
        ("write_report", "WriteReport", True),
        ("write_report", "WriteEmptyReport", False),
    ],
)
def test_a_function_that_keeps_failing_fails_the_workflow(aws, function, state, with_order):
    if with_order:
        add_processed(aws, "ORD-1", "CONFIRMED", "25.00")

    result = run(DEFINITION, EVENT, fail={function: "RuntimeError"})

    assert result.status == "FAILED"
    assert result.error == "REPORT_FAILED"
    assert result.cause == f"{state} failed with RuntimeError"
    assert called(result).count(function) == 4
    assert report_keys(aws) == []


@pytest.mark.parametrize("function", ["aggregate_orders", "write_report"])
def test_one_failure_is_retried(aws, function):
    add_processed(aws, "ORD-1", "CONFIRMED", "25.00")

    result = run(DEFINITION, EVENT, fail={function: ["RuntimeError", None]})

    assert result.status == "SUCCEEDED"
    assert called(result).count(function) == 2
    assert saved_report(aws)["totalRevenue"] == "25.00"


def test_lost_replies_leave_one_file(aws):
    add_processed(aws, "ORD-1", "CONFIRMED", "25.00")

    result = run(DEFINITION, EVENT, lose_replies={"write_report"})

    assert result.status == "FAILED"
    assert result.cause == "WriteReport failed with Sandbox.Timedout"
    assert called(result).count("write_report") == 4
    assert report_keys(aws) == [KEY]
