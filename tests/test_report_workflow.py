"""The report workflow with fake activities."""

import pytest

from workflow_runner import run
from workflows.reporting import NO_ORDERS_NOTE, ReportFailed, reporting

INPUT = {"scheduledTime": "2026-12-23T20:00:00Z"}
SAVED = {"container": "reports", "blob": "reports/2026-12-23/report-2026-12-23T20-00-00Z.json"}


def summary(processed=0, failures=0):
    return {"totalProcessed": processed, "technicalFailures": failures, "totalRevenue": "0.00"}


def report(found, **options):
    activities = {"aggregate_orders": lambda e: found, "write_report": lambda e: SAVED}
    return run(reporting, INPUT, activities=activities, **options)


@pytest.mark.parametrize("found, note", [
    (summary(processed=2), None),
    (summary(failures=1), None),
    (summary(), NO_ORDERS_NOTE),
], ids=["orders", "only_failures", "empty"])
def test_report_is_written(found, note):
    result = report(found)

    assert (result.status, result.output) == ("Completed", SAVED)
    assert result.calls == [("aggregate_orders", INPUT), ("write_report", {"summary": found, "note": note})]
    assert result.statuses == ["aggregate_orders", "write_report"]


@pytest.mark.parametrize("function", ["aggregate_orders", "write_report"])
@pytest.mark.parametrize("error, waits", [
    ("RuntimeError", [2, 4, 8]),
    ("DatabaseBusyError", [1, 2, 4, 8, 15, 30]),
])
def test_an_activity_that_keeps_failing_fails_the_workflow(function, error, waits):
    result = report(summary(processed=1), fail={function: error})

    assert result.status == "Failed"
    assert isinstance(result.exception, ReportFailed)
    assert result.error == f"REPORT_FAILED: {function} failed with {error}"
    assert result.waits == waits
    assert [name for name, _ in result.calls].count(function) == len(waits) + 1


@pytest.mark.parametrize("function", ["aggregate_orders", "write_report"])
def test_one_failure_is_retried(function):
    result = report(summary(), fail={function: ["RuntimeError"]})

    assert (result.status, result.output, result.waits) == ("Completed", SAVED, [2])
