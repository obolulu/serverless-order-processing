import pytest

from workflow_runner import run
from workflows.order_processing import NOTIFICATION_RULES, PAYMENT_RULES, READ_RULES, WRITE_RULES
from workflows.steps import StepFailed, call_step

TEMPORARY = "TemporaryPaymentError"


def step(rules, errors, count_retries=False):
    """Run one call_step whose activity fails with `errors` in turn and then works."""
    def workflow(context):
        return (yield from call_step(context, "work", {"a": 1}, rules, count_retries))

    return run(workflow, None, activities={"work": lambda event: {"ok": True}}, fail={"work": errors})


def test_success_needs_no_timer():
    result = step(READ_RULES, [])

    assert (result.status, result.output, result.waits) == ("Completed", {"ok": True}, [])
    assert result.calls == [("work", {"a": 1})]
    assert result.statuses == ["work"]


@pytest.mark.parametrize("rules, error, waits", [
    (READ_RULES, "DatabaseBusyError", [1, 2, 4, 8, 15, 30]),
    (READ_RULES, "RuntimeError", [2, 4, 8]),
    (READ_RULES, "UnknownError", [2, 4, 8]),
    (READ_RULES, "OrderStateError", [2, 4, 8]),  # NEVER is only where the activity can raise it
    (WRITE_RULES, "OrderStateError", []),
    (WRITE_RULES, "DatabaseBusyError", [1, 2, 4, 8, 15, 30]),
    (PAYMENT_RULES, "PermanentPaymentError", []),
    (PAYMENT_RULES, "OrderStateError", []),
    (PAYMENT_RULES, TEMPORARY, [2, 4, 8]),
    (PAYMENT_RULES, "DatabaseBusyError", [1, 2, 4, 8, 15, 30]),
    (PAYMENT_RULES, "RuntimeError", [2, 4, 8]),
    (NOTIFICATION_RULES, "NotificationError", [2, 4]),
    (NOTIFICATION_RULES, "DatabaseBusyError", [1, 2, 4, 8, 15, 30]),
    (NOTIFICATION_RULES, "OrderStateError", []),
])
def test_each_rule_has_its_exact_waits(rules, error, waits):
    result = step(rules, error)

    assert result.waits == waits
    assert len(result.calls) == len(waits) + 1
    assert result.status == "Failed"
    assert isinstance(result.exception, StepFailed)
    assert (result.exception.step, result.exception.error) == ("work", error)
    assert result.error == f"work failed with {error}"


def test_last_retry_can_succeed():
    result = step(READ_RULES, ["RuntimeError"] * 3)

    assert (result.status, result.waits) == ("Completed", [2, 4, 8])


def test_rules_count_separately_and_retry_count_is_the_total():
    errors = [TEMPORARY, "DatabaseBusyError", "RuntimeError", TEMPORARY, "DatabaseBusyError", TEMPORARY]

    result = step(PAYMENT_RULES, errors, count_retries=True)

    assert result.status == "Completed"
    assert result.waits == [2, 1, 2, 4, 2, 8]
    assert [payload["retryCount"] for _, payload in result.calls] == [0, 1, 2, 3, 4, 5, 6]


def test_one_used_up_rule_ends_the_step():
    result = step(PAYMENT_RULES, ["DatabaseBusyError", *[TEMPORARY] * 4])

    assert result.error == f"work failed with {TEMPORARY}"
    assert result.waits == [1, 2, 4, 8]


def test_payload_is_unchanged_without_count_retries():
    result = step(READ_RULES, ["RuntimeError"])

    assert [payload for _, payload in result.calls] == [{"a": 1}, {"a": 1}]


def test_error_text_goes_through_like_in_production():
    def fail(event):
        raise ValueError("bad")

    def workflow(context):
        try:
            yield context.call_activity("work", {})
        except Exception as error:
            return str(error)

    result = run(workflow, None, activities={"work": fail})

    assert "RuntimeError: error_name=ValueError; bad" in result.output


def test_values_that_are_not_json_are_refused():
    def workflow(context):
        yield from call_step(context, "work", {}, READ_RULES)

    with pytest.raises(TypeError):
        run(workflow, None, activities={"work": lambda event: {"when": object()}})
