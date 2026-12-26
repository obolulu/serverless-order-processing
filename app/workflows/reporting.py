"""Count the orders of the last 24 hours and save the report."""

from workflows.steps import BUSY, DEFAULT, StepFailed, call_step

RULES = (BUSY, DEFAULT)
NO_ORDERS_NOTE = "No orders were processed in this period."


class ReportFailed(Exception):
    """Ends the workflow as Failed."""


def reporting(context):
    try:
        summary = yield from call_step(context, "aggregate_orders", context.get_input(), RULES)
        has_orders = summary["totalProcessed"] + summary["technicalFailures"] > 0
        note = None if has_orders else NO_ORDERS_NOTE
        return (yield from call_step(context, "write_report", {"summary": summary, "note": note}, RULES))
    except StepFailed as failure:
        raise ReportFailed(f"REPORT_FAILED: {failure}")
