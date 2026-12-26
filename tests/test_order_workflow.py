"""The order workflow with fake activities, and a replay through the real Durable SDK."""

import json

import azure.durable_functions as df
import pytest

from workflow_runner import run
from workflows.order_processing import OrderFailed, order_processing

FILE = {"container": "orders", "blob": "incoming/order.json"}
ITEMS = [{"productId": "P100", "quantity": 2}, {"productId": "P200", "quantity": 1}]
SIMULATION = {"temporaryPaymentFailures": 0, "permanentPaymentFailure": False,
              "finalizeFailure": False, "notificationFailure": False}
ORDER = {"orderId": "ORD-1", "customerId": "CUST-101", "items": ITEMS, "paymentMethod": "CREDIT_CARD",
         "deliveryType": "EXPRESS", "simulation": SIMULATION}
PRICED = [{**item, "name": "Thing", "unitPrice": "25.00", "lineTotal": "25.00"} for item in ITEMS]
TOTALS = {"subtotal": "139.90", "discount": "0.00", "deliveryCharge": "15.00", "totalAmount": "154.90"}

CONFIRMED = {"orderId": "ORD-1", "status": "CONFIRMED", "totals": TOTALS}
START = ["validate_order", "register_order"]
CHECKS = ["check_customer", "check_product", "check_product"]
TO_PAYMENT = [*START, *CHECKS, "calculate_total", "reserve_inventory", "process_payment"]
TO_FINALIZE = [*TO_PAYMENT, "finalize_order"]
CONFIRM = [*TO_FINALIZE, "send_notification"]


def rejected(reason):
    return {"orderId": "ORD-1", "status": "REJECTED", "reason": reason}


def fakes(**overrides):
    """One fake per activity, giving the happy path; override any of them."""
    return {
        "validate_order": lambda e: {"valid": True, "orderId": "ORD-1", "customerId": "CUST-101",
                                     "errors": [], "order": ORDER},
        "register_order": lambda e: {"orderId": "ORD-1", "duplicate": False},
        "check_customer": lambda e: {"customerId": e["customerId"], "eligible": True, "reason": None},
        "check_product": lambda e: {**e, "name": "Thing", "unitPrice": "25.00",
                                    "available": True, "reason": None},
        "calculate_total": lambda e: {"items": PRICED, "totals": TOTALS},
        "reserve_inventory": lambda e: {"reserved": True, "reason": None},
        "process_payment": lambda e: {"status": "SUCCEEDED", "transactionId": "TXN-1", "amount": e["amount"]},
        "finalize_order": lambda e: {"orderId": "ORD-1", "status": "CONFIRMED",
                                     "processedAt": "2026-12-23T12:00:00Z"},
        "compensate_order": lambda e: {"orderConfirmed": False, "refunded": True, "stockReleased": True},
        "reject_order": lambda e: {"orderId": e["orderId"], "status": e["status"], "reason": e["reason"],
                                   "processedAt": "2026-12-23T12:00:00Z"},
        "send_notification": lambda e: {"orderId": "ORD-1", "notificationStatus": "SENT"},
        "mark_notification_failed": lambda e: {"orderId": "ORD-1", "notificationStatus": "FAILED"},
    } | overrides


def submit(overrides=None, **options):
    return run(order_processing, FILE, activities=fakes(**(overrides or {})), **options)


def names(result):
    return [name for name, _ in result.calls]


def payloads(result, name):
    return [payload for called, payload in result.calls if called == name]


def saved(result):
    """(status, reason, detail) of every attempt to save a result."""
    return [(p["status"], p["reason"], p["detail"]) for p in payloads(result, "reject_order")]


def assert_completed(result, output):
    assert (result.status, result.output) == ("Completed", output), result.error


def assert_failed(result, reason, detail):
    assert (result.status, result.error) == ("Failed", f"{reason}: {detail}")
    assert isinstance(result.exception, OrderFailed)
    assert "send_notification" not in names(result)


# ---------------------------------------------------------------- business results

def test_valid_order_is_confirmed():
    result = submit()

    assert_completed(result, CONFIRMED)
    assert names(result) == CONFIRM
    assert result.waits == []
    assert result.statuses == ["validate_order", "register_order", "check_customer_and_products",
                               "calculate_total", "reserve_inventory", "process_payment",
                               "finalize_order", "send_notification"]
    assert dict(result.calls) == {
        "validate_order": FILE,
        "register_order": {"order": ORDER, "executionName": "exec-1_run-1"},
        "check_customer": {"customerId": "CUST-101"},
        "check_product": ITEMS[1],
        "calculate_total": {"items": [fakes()["check_product"](i) for i in ITEMS], "deliveryType": "EXPRESS"},
        "reserve_inventory": {"orderId": "ORD-1", "executionName": "exec-1_run-1", "items": PRICED},
        "process_payment": {"orderId": "ORD-1", "amount": "154.90", "paymentMethod": "CREDIT_CARD",
                            "retryCount": 0, "simulation": SIMULATION},
        "finalize_order": {"orderId": "ORD-1", "executionName": "exec-1_run-1", "items": PRICED,
                           "totals": TOTALS, "simulation": SIMULATION},
        "send_notification": {"orderId": "ORD-1", "customerId": "CUST-101", "status": "CONFIRMED",
                              "simulation": SIMULATION},
    }


def test_invalid_order_is_recorded_without_notification():
    invalid = {"valid": False, "orderId": None, "customerId": None, "errors": ["a", "b"], "order": None}

    result = submit({"validate_order": lambda e: invalid})

    assert_completed(result, {"orderId": None, "status": "REJECTED", "reason": "INVALID_ORDER"})
    assert names(result) == ["validate_order", "reject_order"]
    assert payloads(result, "reject_order") == [{
        "orderId": None, "customerId": None, "executionName": "exec-1_run-1", "status": "REJECTED",
        "reason": "INVALID_ORDER", "detail": "a; b", "totals": None}]


def test_duplicate_is_ignored():
    result = submit({"register_order": lambda e: {"orderId": "ORD-1", "duplicate": True}})

    assert_completed(result, {"orderId": "ORD-1", "status": "DUPLICATE"})
    assert names(result) == START


def unavailable(**reasons):
    return lambda e: {**e, "available": e["productId"] not in reasons, "reason": reasons.get(e["productId"])}


@pytest.mark.parametrize("overrides, reason", [
    ({"check_customer": lambda e: {"eligible": False, "reason": "CUSTOMER_BLOCKED"},
      "check_product": unavailable(P100="PRODUCT_NOT_FOUND")}, "CUSTOMER_BLOCKED"),
    ({"check_product": unavailable(P200="INSUFFICIENT_STOCK")}, "INSUFFICIENT_STOCK"),
    ({"check_product": unavailable(P100="PRODUCT_NOT_FOUND", P200="INSUFFICIENT_STOCK")},
     "PRODUCT_NOT_FOUND"),
], ids=["customer_first", "one_product", "first_product"])
def test_failed_check_rejects_the_order(overrides, reason):
    result = submit(overrides)

    assert_completed(result, rejected(reason))
    assert names(result) == [*START, *CHECKS, "reject_order", "send_notification"]
    assert saved(result) == [("REJECTED", reason, None)]
    assert payloads(result, "reject_order")[0]["totals"] is None
    assert payloads(result, "send_notification")[0]["status"] == "REJECTED"


def test_stock_lost_before_reservation_rejects_without_compensation():
    result = submit({"reserve_inventory": lambda e: {"reserved": False, "reason": "INSUFFICIENT_STOCK"}})

    assert_completed(result, rejected("INSUFFICIENT_STOCK"))
    assert names(result) == [*TO_PAYMENT[:-1], "reject_order", "send_notification"]
    assert payloads(result, "reject_order")[0]["totals"] == TOTALS


# ---------------------------------------------------------------- payment

def test_temporary_payment_failure_recovers():
    result = submit(fail={"process_payment": ["TemporaryPaymentError"] * 2})

    assert_completed(result, CONFIRMED)
    assert [p["retryCount"] for p in payloads(result, "process_payment")] == [0, 1, 2]
    assert result.waits == [2, 4]


@pytest.mark.parametrize("error, reason, waits", [
    ("TemporaryPaymentError", "PAYMENT_UNAVAILABLE", [2, 4, 8]),
    ("PermanentPaymentError", "PAYMENT_DECLINED", []),
])
def test_payment_failure_is_compensated_and_rejected(error, reason, waits):
    result = submit(fail={"process_payment": error})

    assert_completed(result, rejected(reason))
    assert result.waits == waits
    attempts = ["process_payment"] * (len(waits) + 1)
    assert names(result) == [*TO_PAYMENT[:-1], *attempts,
                             "compensate_order", "reject_order", "send_notification"]
    assert payloads(result, "compensate_order") == [
        {"orderId": "ORD-1", "executionName": "exec-1_run-1", "items": ITEMS}]
    assert saved(result) == [("REJECTED", reason, None)]
    assert payloads(result, "reject_order")[0]["totals"] == TOTALS


@pytest.mark.parametrize("step, error", [
    ("process_payment", "RuntimeError"),
    ("process_payment", "OrderStateError"),
    ("finalize_order", "FinalizeError"),
    # Payment error names only mean a rejection when process_payment raises them.
    ("finalize_order", "PermanentPaymentError"),
])
def test_other_errors_after_payment_end_as_failed(step, error):
    result = submit(fail={step: error})

    assert_failed(result, "TECHNICAL_ERROR", f"{step} failed with {error}")
    assert names(result)[-2:] == ["compensate_order", "reject_order"]
    assert saved(result) == [("FAILED", "TECHNICAL_ERROR", f"{step} failed with {error}")]


# ---------------------------------------------------------------- unexpected errors

@pytest.mark.parametrize("function", ["validate_order", "register_order"])
def test_error_before_registration_is_recorded_without_compensation(function):
    result = submit(fail={function: "RuntimeError"})

    detail = f"{function} failed with RuntimeError"
    assert_failed(result, "TECHNICAL_ERROR", detail)
    assert "compensate_order" not in names(result)
    assert saved(result) == [("FAILED", "TECHNICAL_ERROR", detail)]
    assert result.waits == [2, 4, 8]
    if function == "validate_order":
        assert payloads(result, "reject_order")[0]["orderId"] is None


@pytest.mark.parametrize("function, step", [
    ("check_customer", "check_customer_and_products"),
    ("check_product", "check_customer_and_products"),
    ("calculate_total", "calculate_total"),
    ("reserve_inventory", "reserve_inventory"),
])
def test_error_after_registration_is_compensated(function, step):
    result = submit(fail={function: "RuntimeError"})

    detail = f"{step} failed with RuntimeError"
    assert_failed(result, "TECHNICAL_ERROR", detail)
    assert names(result)[-2:] == ["compensate_order", "reject_order"]
    assert saved(result) == [("FAILED", "TECHNICAL_ERROR", detail)]


@pytest.mark.parametrize("error", ["RuntimeError", "DatabaseBusyError", "OrderStateError"])
def test_checks_use_the_built_in_retry(error):
    result = submit(fail={"check_customer": error})

    assert names(result).count("check_customer") == 4
    assert names(result).count("check_product") == 2
    assert result.waits == [2, 2, 2]
    assert_failed(result, "TECHNICAL_ERROR", f"check_customer_and_products failed with {error}")


def test_compensation_that_reports_confirmed_continues_as_confirmed():
    result = submit({"compensate_order": lambda e: {"orderConfirmed": True}},
                    lose_replies=["finalize_order"])

    assert_completed(result, CONFIRMED)
    assert names(result) == [*TO_PAYMENT, *["finalize_order"] * 4, "compensate_order", "send_notification"]
    assert payloads(result, "send_notification")[0]["status"] == "CONFIRMED"


def test_compensation_failing_is_recorded():
    result = submit(fail={"process_payment": "PermanentPaymentError", "compensate_order": "RuntimeError"})

    detail = ("process_payment failed with PermanentPaymentError"
              "; compensate_order failed with RuntimeError")
    assert_failed(result, "COMPENSATION_FAILED", detail)
    assert names(result).count("compensate_order") == 4
    assert saved(result) == [("FAILED", "COMPENSATION_FAILED", detail)]


def test_compensation_failure_on_a_confirmed_order_only_fails_the_workflow():
    result = submit(lose_replies=["finalize_order"],
                    fail={"compensate_order": "RuntimeError", "reject_order": "OrderStateError"})

    assert_failed(result, "COMPENSATION_FAILED",
                  "finalize_order failed with UnknownError; compensate_order failed with RuntimeError"
                  "; reject_order failed with OrderStateError")
    assert names(result).count("reject_order") == 1


@pytest.mark.parametrize("overrides, fail", [
    ({"check_customer": lambda e: {"eligible": False, "reason": "CUSTOMER_BLOCKED"}}, {}),
    ({"reserve_inventory": lambda e: {"reserved": False, "reason": "INSUFFICIENT_STOCK"}}, {}),
    ({}, {"process_payment": "PermanentPaymentError"}),
], ids=["check", "stock", "payment"])
def test_rejection_that_cannot_be_saved_is_compensated_and_recorded_as_failed(overrides, fail):
    result = submit(overrides, fail={**fail, "reject_order": ["RuntimeError"] * 4})

    detail = "reject_order failed with RuntimeError"
    assert_failed(result, "TECHNICAL_ERROR", detail)
    assert names(result)[-6:] == [*["reject_order"] * 4, "compensate_order", "reject_order"]
    assert saved(result)[-1] == ("FAILED", "TECHNICAL_ERROR", detail)


def test_reject_order_failing_for_good_ends_without_a_loop():
    result = submit({"check_customer": lambda e: {"eligible": False, "reason": "CUSTOMER_BLOCKED"}},
                    fail={"reject_order": "RuntimeError"})

    assert_failed(result, "TECHNICAL_ERROR",
                  "reject_order failed with RuntimeError; reject_order failed with RuntimeError")
    assert names(result).count("reject_order") == 8
    assert names(result).count("compensate_order") == 1


def test_invalid_order_that_cannot_be_saved():
    invalid = {"valid": False, "orderId": "ORD-1", "customerId": None, "errors": ["a"], "order": None}

    result = submit({"validate_order": lambda e: invalid}, fail={"reject_order": "RuntimeError"})

    assert_failed(result, "TECHNICAL_ERROR",
                  "reject_order failed with RuntimeError; reject_order failed with RuntimeError")
    assert "compensate_order" not in names(result)


@pytest.mark.parametrize("mark_fails", [False, True])
@pytest.mark.parametrize("payment_fails", [False, True])
def test_notification_failure_does_not_change_the_result(payment_fails, mark_fails):
    fail = {"send_notification": "NotificationError"}
    if payment_fails:
        fail["process_payment"] = "PermanentPaymentError"
    if mark_fails:
        fail["mark_notification_failed"] = "RuntimeError"

    result = submit(fail=fail)

    assert_completed(result, rejected("PAYMENT_DECLINED") if payment_fails else CONFIRMED)
    assert names(result).count("send_notification") == 3
    assert names(result).count("mark_notification_failed") == (4 if mark_fails else 1)
    assert payloads(result, "mark_notification_failed")[0] == {"orderId": "ORD-1"}


ALL_ACTIVITIES = list(fakes())


@pytest.mark.parametrize("first", ALL_ACTIVITIES)
@pytest.mark.parametrize("second", ALL_ACTIVITIES)
def test_no_route_loops(first, second):
    """Any two activities failing for good still end; the runner stops a loop."""
    for rejecting in ({}, {"check_customer": lambda e: {"eligible": False, "reason": "CUSTOMER_BLOCKED"}}):
        result = submit(rejecting, fail={first: "DatabaseBusyError", second: "DatabaseBusyError"})

        assert result.status in ("Completed", "Failed")
        assert result.status == "Completed" or isinstance(result.exception, OrderFailed)


# ---------------------------------------------------------------- replay with the real SDK

def done(task_id, value):
    return {"EventType": 5, "TaskScheduledId": task_id, "Result": json.dumps(value)}


def failed(task_id, error):
    return {"EventType": 6, "TaskScheduledId": task_id, "Details": "(stack trace)",
            "Reason": f"Activity function failed: RuntimeError: error_name={error}; simulated"}


def fired(task_id):
    return {"EventType": 11, "TimerId": task_id}


def invoke(history):
    """One orchestrator invocation, as the Functions host makes it."""
    context = {"history": history, "instanceId": "exec-1", "isReplaying": len(history) > 2,
               "parentInstanceId": "", "input": json.dumps(FILE), "upperSchemaVersion": 1}
    handle = df.Orchestrator.create(order_processing)
    try:
        return json.loads(handle(json.dumps(context)))
    except Exception as error:
        _, _, state = str(error).partition("$OutOfProcData$:")
        assert state, error
        return json.loads(state)


def replay(completions):
    """Feed the completions one at a time, replaying from the start each time, as on Azure."""
    def event(second, **fields):
        return {"EventId": -1, "IsPlayed": False, "Timestamp": f"2026-12-23T12:00:{second:02}.000Z", **fields}

    history = [event(0, EventType=12), event(0, EventType=0, Version=None)]
    states = [invoke(history)]
    for second, completion in enumerate(completions, 1):
        assert not states[-1]["isDone"] and "error" not in states[-1], states[-1]
        history += [event(second, EventType=13), event(second, EventType=12), event(second, **completion)]
        states.append(invoke(history))
    return states


def scheduled(state):
    """Names of the activities and timers the orchestrator has asked for, in order."""
    found = []

    def walk(action):
        if "compoundActions" in action:
            for child in action["compoundActions"]:
                walk(child)
        else:
            found.append(action.get("functionName") or "timer")

    for action in state["actions"][0]:
        walk(action)
    return found


FAKE = fakes()
# Task IDs are given in the order the tasks are scheduled.
CHECKED = [
    done(0, FAKE["validate_order"](FILE)),
    done(1, FAKE["register_order"]({})),
]
ALL_CHECKS_PASS = [
    done(2, FAKE["check_customer"]({"customerId": "CUST-101"})),
    done(3, FAKE["check_product"](ITEMS[0])),
    done(4, FAKE["check_product"](ITEMS[1])),
]


def test_replay_of_a_confirmed_order():
    states = replay([
        *CHECKED, *ALL_CHECKS_PASS,
        done(5, FAKE["calculate_total"]({})),
        done(6, FAKE["reserve_inventory"]({})),
        failed(7, "TemporaryPaymentError"),
        fired(8),
        done(9, {"status": "SUCCEEDED", "transactionId": "TXN-1", "amount": "154.90"}),
        done(10, FAKE["finalize_order"]({})),
        done(11, FAKE["send_notification"]({})),
    ])

    assert states[-1]["isDone"] and states[-1]["output"] == CONFIRMED
    assert scheduled(states[-1]) == [
        *START, *CHECKS, "calculate_total", "reserve_inventory",
        "process_payment", "timer", "process_payment", "finalize_order", "send_notification"]


def test_replay_of_a_failed_activity():
    states = replay([
        *CHECKED, *ALL_CHECKS_PASS,
        done(5, FAKE["calculate_total"]({})),
        done(6, FAKE["reserve_inventory"]({})),
        done(7, {"status": "SUCCEEDED", "transactionId": "TXN-1", "amount": "154.90"}),
        failed(8, "OrderStateError"),
        done(9, FAKE["compensate_order"]({})),
        done(10, {"orderId": "ORD-1", "status": "FAILED"}),
    ])

    assert states[-1]["error"] == "TECHNICAL_ERROR: finalize_order failed with OrderStateError"
    assert scheduled(states[-1])[-3:] == ["finalize_order", "compensate_order", "reject_order"]


def test_replay_when_one_check_fails_while_another_is_still_retrying():
    customer_fails = [failed(2, "RuntimeError"), fired(5), failed(6, "RuntimeError"), fired(7),
                      failed(8, "RuntimeError"), fired(9), failed(10, "RuntimeError"), fired(11)]
    product_retries = [failed(3, "RuntimeError"), fired(12), done(13, FAKE["check_product"](ITEMS[0]))]

    states = replay([
        *CHECKED, *customer_fails, *product_retries,
        done(4, FAKE["check_product"](ITEMS[1])),
        done(14, FAKE["compensate_order"]({})),
        done(15, {"orderId": "ORD-1", "status": "FAILED"}),
    ])

    assert states[-1]["error"] == (
        "TECHNICAL_ERROR: check_customer_and_products failed with RuntimeError")
    # Nothing new is scheduled until every check has finished.
    assert scheduled(states[-4]) == [*START, *CHECKS]
    assert scheduled(states[-1]) == [*START, *CHECKS, "compensate_order", "reject_order"]


def test_compensation_does_not_retry_an_order_state_error():
    result = submit(fail={"finalize_order": "FinalizeError", "compensate_order": "OrderStateError"})
    assert names(result).count("compensate_order") == 1
    assert result.error.startswith("COMPENSATION_FAILED")
