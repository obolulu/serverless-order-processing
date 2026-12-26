"""Run the real order workflow (statemachines/order_processing.asl.json) with the real handlers.

The workflow runs locally on simulated AWS through asl_runner. It is not a test result on AWS.
"""

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import boto3
import pytest

from asl_runner import load_definition, run

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed.py"
spec = importlib.util.spec_from_file_location("seed", SCRIPT)
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)

SEEDED_STOCK = {row["productId"]: row["availableQuantity"] for row in seed.load_rows("products.json")}

LAMBDAS = ("ValidateOrder", "RegisterOrder", "CheckCustomer", "CheckProduct", "CalculateTotal",
           "ReserveInventory", "ProcessPayment", "FinalizeOrder", "CompensateOrder", "RejectOrder",
           "SendNotification")
DEFINITION = load_definition(
    "order_processing.asl.json",
    {**{f"{name}FunctionArn": name for name in LAMBDAS}, "OrdersTableName": "Orders"},
)

FAILED_TAIL = ["CompensateOrder", "AfterCompensation", "RecordFailure", "OrderFailed"]
CONFIRMED_TOTALS = {"subtotal": "139.90", "discount": "0.00",
                    "deliveryCharge": "15.00", "totalAmount": "154.90"}


# ---------------------------------------------------------------- helpers

@pytest.fixture
def shop(aws):
    """The moto tables filled from data/*.json. Stock and money are checked after each test."""
    seed.seed(boto3.resource("dynamodb"), "Customers", "Products")
    yield aws
    check_books(aws)


def check_books(aws):
    """No stock lost or oversold, and only confirmed orders are paid and have items.

    The one exception is an order whose compensation failed: it keeps its held stock, and its
    payment if it had one, until somebody fixes it by hand.
    """
    orders = aws.orders.scan()["Items"]
    confirmed = {o["orderId"] for o in orders if o["status"] == "CONFIRMED"}
    stuck = {o["orderId"] for o in orders if o.get("reason") == "COMPENSATION_FAILED"}
    items = aws.order_items.scan()["Items"]
    paid = {p["orderId"] for p in aws.payments.scan()["Items"] if p["status"] == "SUCCEEDED"}

    assert confirmed <= paid, "an unpaid order was confirmed"
    assert paid - stuck <= confirmed, "money was kept for an order that is not confirmed"
    assert {i["orderId"] for i in items} == confirmed
    for product_id, seeded in SEEDED_STOCK.items():
        available, reserved = stock(aws, product_id)
        sold = sum(i["quantity"] for i in items if i["productId"] == product_id)
        assert available >= 0 and reserved >= 0, product_id
        assert available + reserved + sold == seeded, product_id
        if not stuck:
            assert reserved == 0, product_id


def sample_order(**changes):
    order = {
        "orderId": "ORD-1001",
        "customerId": "CUST-101",
        "items": [{"productId": "P100", "quantity": 2}, {"productId": "P200", "quantity": 1}],
        "paymentMethod": "CREDIT_CARD",
        "deliveryType": "EXPRESS",
    }
    return {**order, **changes}


DECLINED = sample_order(simulation={"permanentPaymentFailure": True})
BLOCKED = sample_order(customerId="CUST-103")


def submit(aws, content=None, key="incoming/order.json", **options):
    """Upload an order file and run the workflow on its S3 event."""
    content = sample_order() if content is None else content
    body = content if isinstance(content, bytes) else json.dumps(content).encode()
    aws.s3.put_object(Bucket="orders-bucket", Key=key, Body=body)
    event = {"source": "aws.s3", "detail-type": "Object Created",
             "detail": {"bucket": {"name": "orders-bucket"}, "object": {"key": key}}}
    return run(DEFINITION, event, **options)


def stock(aws, product_id):
    product = aws.products.get_item(Key={"productId": product_id})["Item"]
    return product["availableQuantity"], product["reservedQuantity"]


def all_stock(aws):
    return {product_id: stock(aws, product_id) for product_id in SEEDED_STOCK}


UNTOUCHED = {product_id: (seeded, 0) for product_id, seeded in SEEDED_STOCK.items()}
SOLD = {**UNTOUCHED, "P100": (98, 0), "P200": (49, 0)}  # the sample order was confirmed
HELD = {**UNTOUCHED, "P100": (98, 2), "P200": (49, 1)}  # the sample order's stock is still held


def saved_order(aws, order_id="ORD-1001"):
    return aws.orders.get_item(Key={"orderId": order_id}).get("Item")


def order_state(aws, order_id="ORD-1001"):
    """(status, reason, inventoryStatus) of a saved order."""
    order = saved_order(aws, order_id)
    return order["status"], order.get("reason"), order["inventoryStatus"]


def payment_status(aws, order_id="ORD-1001"):
    item = aws.payments.get_item(Key={"orderId": order_id}).get("Item")
    return item and item["status"]


def payloads(result, function):
    return [payload for name, payload in result.calls if name == function]


def times_called(result, function):
    return len(payloads(result, function))


def assert_confirmed(result):
    assert (result.status, result.output) == (
        "SUCCEEDED", {"orderId": "ORD-1001", "status": "CONFIRMED", "totals": CONFIRMED_TOTALS})


def assert_rejected(result, reason, order_id="ORD-1001"):
    assert (result.status, result.output) == (
        "SUCCEEDED", {"orderId": order_id, "status": "REJECTED", "reason": reason})


def assert_failed(result, error, detail):
    assert (result.status, result.error, result.cause) == ("FAILED", error, detail)
    assert result.states[-1] == "OrderFailed"


# ---------------------------------------------------------------- normal results

def test_valid_order_is_confirmed(shop):
    result = submit(shop)

    assert_confirmed(result)
    states = result.states
    assert states[:6] == ["SetDefaults", "ValidateOrder", "IsOrderValid", "RegisterOrder",
                          "IsDuplicate", "CheckCustomerAndProducts"]
    # The two branches run at the same time, so their order can differ.
    assert sorted(states[6:10]) == ["CheckCustomer", "CheckEachProduct", "CheckProduct", "CheckProduct"]
    assert states[10:] == ["IsOrderAllowed", "CalculateTotal", "ReserveInventory", "IsStockReserved",
                           "ProcessPayment", "FinalizeOrder", "SendNotification",
                           "WasOrderConfirmed", "OrderConfirmed"]

    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    order = saved_order(shop)
    assert (order["totalAmount"], order["notificationStatus"]) == (Decimal("154.90"), "SENT")
    assert payment_status(shop) == "SUCCEEDED"
    assert all_stock(shop) == SOLD

    [pay] = payloads(result, "process_payment")
    assert (pay["amount"], pay["retryCount"]) == ("154.90", 0)
    [finalize] = payloads(result, "finalize_order")
    assert finalize["totals"] == CONFIRMED_TOTALS
    assert [(i["productId"], i["lineTotal"]) for i in finalize["items"]] == [
        ("P100", "50.00"), ("P200", "89.90")]
    [notify] = payloads(result, "send_notification")
    assert (notify["customerId"], notify["status"]) == ("CUST-101", "CONFIRMED")


# The input column of the contract table in docs/design.md.
CONTRACT_KEYS = {
    "validate_order": {"bucket", "key"},
    "register_order": {"order", "executionName"},
    "check_customer": {"customerId"},
    "check_product": {"productId", "quantity"},
    "calculate_total": {"items", "deliveryType"},
    "reserve_inventory": {"orderId", "executionName", "items"},
    "process_payment": {"orderId", "amount", "paymentMethod", "retryCount", "simulation"},
    "finalize_order": {"orderId", "executionName", "items", "totals", "simulation"},
    "send_notification": {"orderId", "customerId", "status", "simulation"},
}


def test_payloads_have_exactly_the_contract_keys(shop):
    result = submit(shop)

    assert {name for name, _ in result.calls} == set(CONTRACT_KEYS)
    for name, payload in result.calls:
        assert set(payload) == CONTRACT_KEYS[name], name


@pytest.mark.parametrize("declined", [False, True], ids=["confirmed", "declined"])
def test_one_product_order_keeps_its_lists(shop, declined):
    """JSONata can turn a list of one into the item itself; the Lambdas need the list."""
    one = [{"productId": "P100", "quantity": 1}]

    result = submit(shop, sample_order(items=one, simulation={"permanentPaymentFailure": declined}))

    lists = [payloads(result, name)[0]["items"] for name in ("calculate_total", "reserve_inventory")]
    lists.append(payloads(result, "compensate_order" if declined else "finalize_order")[0]["items"])
    for items in lists:
        assert isinstance(items, list) and [i["productId"] for i in items] == ["P100"]
    if declined:
        assert_rejected(result, "PAYMENT_DECLINED")
        assert order_state(shop) == ("REJECTED", "PAYMENT_DECLINED", "RELEASED")
        assert (payment_status(shop), all_stock(shop)) == (None, UNTOUCHED)
    else:
        assert (result.status, result.output["totals"]["totalAmount"]) == ("SUCCEEDED", "40.00")
        assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
        assert (payment_status(shop), stock(shop, "P100")) == ("SUCCEEDED", (99, 0))


@pytest.mark.parametrize("changes, reason", [
    ({"customerId": "CUST-999"}, "CUSTOMER_NOT_FOUND"),
    ({"customerId": "CUST-103"}, "CUSTOMER_BLOCKED"),
    ({"items": [{"productId": "P999", "quantity": 1}]}, "PRODUCT_NOT_FOUND"),
    # With two unavailable products, the reason is that of the first one.
    ({"items": [{"productId": "P100", "quantity": 1}, {"productId": "P200", "quantity": 51},
                {"productId": "P999", "quantity": 1}]}, "INSUFFICIENT_STOCK"),
    ({"items": [{"productId": "P999", "quantity": 1},
                {"productId": "P200", "quantity": 51}]}, "PRODUCT_NOT_FOUND"),
], ids=["unknown_customer", "blocked_customer", "unknown_product", "short_stock", "first_reason"])
def test_failed_check_rejects_the_order(shop, changes, reason):
    result = submit(shop, sample_order(**changes))

    assert_rejected(result, reason)
    assert order_state(shop) == ("REJECTED", reason, "NONE")
    assert saved_order(shop)["notificationStatus"] == "SENT"
    assert (payment_status(shop), all_stock(shop)) == (None, UNTOUCHED)
    assert not payloads(result, "reserve_inventory")
    [reject] = payloads(result, "reject_order")
    assert (reject["status"], reject["reason"], reject["detail"], reject["totals"]) == (
        "REJECTED", reason, None, None)
    assert payloads(result, "send_notification")[0]["status"] == "REJECTED"


@pytest.mark.parametrize("content, order_id", [
    ({k: v for k, v in sample_order().items() if k != "paymentMethod"}, "ORD-1001"),
    (b'{"orderId": "ORD-1001", ', None),
], ids=["invalid", "malformed"])
def test_bad_file_is_rejected_and_order_id_stays_free(shop, content, order_id):
    result = submit(shop, content, name="exec-bad")

    assert_rejected(result, "INVALID_ORDER", order_id)
    assert [name for name, _ in result.calls] == ["validate_order", "reject_order"]
    assert order_state(shop, "UNREGISTERED#exec-bad") == ("REJECTED", "INVALID_ORDER", "NONE")
    [reject] = payloads(result, "reject_order")
    assert reject["orderId"] == order_id and reject["detail"] and reject["totals"] is None
    assert saved_order(shop) is None
    assert (payment_status(shop), all_stock(shop)) == (None, UNTOUCHED)

    assert_confirmed(submit(shop, name="exec-fixed"))


def test_duplicate_is_ignored(shop):
    submit(shop)
    first = saved_order(shop)

    result = submit(shop, sample_order(items=[{"productId": "P300", "quantity": 3}]), name="exec-2")

    assert (result.status, result.output) == ("SUCCEEDED", {"orderId": "ORD-1001", "status": "DUPLICATE"})
    assert [name for name, _ in result.calls] == ["validate_order", "register_order"]
    assert saved_order(shop) == first
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)


def test_stock_lost_between_check_and_reservation(shop):
    last_unit = [{"productId": "P400", "quantity": 1}]
    second = []

    def other_order_takes_the_unit():
        second.append(submit(shop, sample_order(orderId="ORD-B", items=last_unit),
                             key="incoming/b.json", name="exec-B"))

    result = submit(shop, sample_order(items=last_unit), before={"reserve_inventory": other_order_takes_the_unit})

    assert second[0].output["status"] == "CONFIRMED"
    assert_rejected(result, "INSUFFICIENT_STOCK")
    assert order_state(shop) == ("REJECTED", "INSUFFICIENT_STOCK", "NONE")
    assert order_state(shop, "ORD-B") == ("CONFIRMED", None, "CONSUMED")
    assert (payment_status(shop), payment_status(shop, "ORD-B")) == (None, "SUCCEEDED")
    assert stock(shop, "P400") == (0, 0)
    assert payloads(result, "reject_order")[0]["totals"]["subtotal"] == "150.00"
    assert not payloads(result, "process_payment")


# ---------------------------------------------------------------- payment

def test_temporary_payment_failure_recovers(shop):
    result = submit(shop, sample_order(simulation={"temporaryPaymentFailures": 2}))

    assert_confirmed(result)
    assert [p["retryCount"] for p in payloads(result, "process_payment")] == [0, 1, 2]
    assert result.waits == [2, 4]
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert len(shop.payments.scan()["Items"]) == 1
    assert all_stock(shop) == SOLD


@pytest.mark.parametrize("simulation, reason, attempts, waits", [
    ({"temporaryPaymentFailures": 4}, "PAYMENT_UNAVAILABLE", 4, [2, 4, 8]),
    ({"permanentPaymentFailure": True}, "PAYMENT_DECLINED", 1, []),
], ids=["retries_used_up", "declined"])
def test_payment_failure_releases_stock_and_rejects(shop, simulation, reason, attempts, waits):
    result = submit(shop, sample_order(simulation=simulation))

    assert_rejected(result, reason)
    assert times_called(result, "process_payment") == attempts
    assert result.waits == waits
    assert order_state(shop) == ("REJECTED", reason, "RELEASED")
    assert saved_order(shop)["totalAmount"] == Decimal("154.90")
    assert (payment_status(shop), all_stock(shop)) == (None, UNTOUCHED)
    assert [i["productId"] for i in payloads(result, "compensate_order")[0]["items"]] == ["P100", "P200"]
    assert payloads(result, "reject_order")[0]["totals"] == CONFIRMED_TOTALS


# ---------------------------------------------------------------- finalize and lost replies

def test_finalize_failure_refunds_and_releases(shop):
    result = submit(shop, sample_order(simulation={"finalizeFailure": True}))

    assert_failed(result, "TECHNICAL_ERROR", "FinalizeOrder failed with FinalizeError")
    assert times_called(result, "finalize_order") == 4
    assert order_state(shop) == ("FAILED", "TECHNICAL_ERROR", "RELEASED")
    assert (payment_status(shop), all_stock(shop)) == ("REFUNDED", UNTOUCHED)
    assert not payloads(result, "send_notification")
    [record] = payloads(result, "reject_order")
    assert (record["status"], record["detail"]) == ("FAILED", "FinalizeOrder failed with FinalizeError")


def test_finalize_worked_but_every_reply_was_lost(shop):
    result = submit(shop, lose_replies=["finalize_order"])

    assert_confirmed(result)
    assert times_called(result, "compensate_order") == 1
    assert not payloads(result, "reject_order")
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert saved_order(shop)["notificationStatus"] == "SENT"
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)


@pytest.mark.parametrize("function, state, payment", [
    ("process_payment", "ProcessPayment", "REFUNDED"),
    ("reserve_inventory", "ReserveInventory", None),
])
def test_every_reply_lost_is_compensated(shop, function, state, payment):
    result = submit(shop, lose_replies=[function])

    assert_failed(result, "TECHNICAL_ERROR", f"{state} failed with Sandbox.Timedout")
    assert result.states[-5:] == [state, *FAILED_TAIL]
    assert order_state(shop) == ("FAILED", "TECHNICAL_ERROR", "RELEASED")
    assert (payment_status(shop), all_stock(shop)) == (payment, UNTOUCHED)


# ---------------------------------------------------------------- unexpected errors

# function: the order file that makes the workflow call it
REACHES = {name: sample_order() for name in CONTRACT_KEYS} | {
    "compensate_order": DECLINED,
    "reject_order": BLOCKED,
}


@pytest.mark.parametrize("function, tail, saved, payment, stock_after", [
    ("validate_order", ["ValidateOrder", "RecordFailure", "OrderFailed"], None, None, UNTOUCHED),
    ("register_order", ["RegisterOrder", "RecordFailure", "OrderFailed"], None, None, UNTOUCHED),
    ("check_customer", FAILED_TAIL, "NONE", None, UNTOUCHED),
    ("check_product", FAILED_TAIL, "NONE", None, UNTOUCHED),
    ("calculate_total", ["CalculateTotal", *FAILED_TAIL], "NONE", None, UNTOUCHED),
    ("reserve_inventory", ["ReserveInventory", *FAILED_TAIL], "NONE", None, UNTOUCHED),
    ("process_payment", ["ProcessPayment", *FAILED_TAIL], "RELEASED", None, UNTOUCHED),
    ("finalize_order", ["FinalizeOrder", *FAILED_TAIL], "RELEASED", "REFUNDED", UNTOUCHED),
])
def test_unexpected_error_is_recorded_as_failed(shop, function, tail, saved, payment, stock_after):
    result = submit(shop, fail={function: "RuntimeError"})

    state = {"check_customer": "CheckCustomerAndProducts", "check_product": "CheckCustomerAndProducts"}.get(
        function, tail[0])
    assert_failed(result, "TECHNICAL_ERROR", f"{state} failed with RuntimeError")
    assert result.states[-len(tail):] == tail
    if saved is None:
        # Not registered yet, so it is saved under a generated key.
        assert saved_order(shop) is None
        assert order_state(shop, "UNREGISTERED#exec-1") == ("FAILED", "TECHNICAL_ERROR", "NONE")
        assert not payloads(result, "compensate_order")
    else:
        assert order_state(shop) == ("FAILED", "TECHNICAL_ERROR", saved)
        names = [name for name, _ in result.calls]
        assert names.index("compensate_order") < names.index("reject_order")
    assert (payment_status(shop), all_stock(shop)) == (payment, stock_after)
    assert not payloads(result, "send_notification")


def test_unexpected_error_in_compensate_order(shop):
    result = submit(shop, DECLINED, fail={"compensate_order": "RuntimeError"})

    assert result.states[-4:] == ["ProcessPayment", "CompensateOrder", "RecordFailure", "OrderFailed"]
    assert times_called(result, "compensate_order") == 4
    assert_failed(result, "COMPENSATION_FAILED",
                  "ProcessPayment failed with PermanentPaymentError; CompensateOrder failed with RuntimeError")
    assert order_state(shop) == ("FAILED", "COMPENSATION_FAILED", "RESERVED")
    assert (payment_status(shop), all_stock(shop)) == (None, HELD)


def test_compensation_fails_after_finalize_failure(shop):
    result = submit(shop, sample_order(simulation={"finalizeFailure": True}),
                    fail={"compensate_order": "RuntimeError"})

    assert_failed(result, "COMPENSATION_FAILED",
                  "FinalizeOrder failed with FinalizeError; CompensateOrder failed with RuntimeError")
    assert order_state(shop) == ("FAILED", "COMPENSATION_FAILED", "RESERVED")
    # The refund is part of the compensation that failed: somebody has to do it by hand.
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", HELD)
    assert not payloads(result, "send_notification")


def test_compensation_failure_never_unconfirms_an_order(shop):
    result = submit(shop, lose_replies=["finalize_order"], fail={"compensate_order": "RuntimeError"})

    assert_failed(result, "COMPENSATION_FAILED",
                  "FinalizeOrder failed with Sandbox.Timedout; CompensateOrder failed with RuntimeError"
                  "; RecordFailure failed with OrderStateError")
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)


def test_reject_order_failing_for_good_ends_without_a_loop(shop):
    result = submit(shop, BLOCKED, fail={"reject_order": "RuntimeError"})

    assert result.states[-6:] == ["IsOrderAllowed", "RejectOrder", *FAILED_TAIL]
    assert result.states.count("RejectOrder") == 1
    assert times_called(result, "reject_order") == 8  # RejectOrder and RecordFailure, 4 each
    assert_failed(result, "TECHNICAL_ERROR",
                  "RejectOrder failed with RuntimeError; RecordFailure failed with RuntimeError")
    # Nothing could be saved, but nothing is held or paid either.
    assert order_state(shop) == ("PROCESSING", None, "NONE")
    assert (payment_status(shop), all_stock(shop)) == (None, UNTOUCHED)


@pytest.mark.parametrize("content, state, order_id", [
    (BLOCKED, "RejectOrder", "ORD-1001"),
    (sample_order(paymentMethod="CASH"), "RecordInvalidOrder", "UNREGISTERED#exec-1"),
], ids=["rejected", "invalid"])
def test_rejection_that_cannot_be_saved_is_recorded_as_failed(shop, content, state, order_id):
    result = submit(shop, content, fail={"reject_order": ["RuntimeError"] * 4})

    assert_failed(result, "TECHNICAL_ERROR", f"{state} failed with RuntimeError")
    assert order_state(shop, order_id) == ("FAILED", "TECHNICAL_ERROR", "NONE")
    assert (payment_status(shop), all_stock(shop)) == (None, UNTOUCHED)


def test_notification_that_always_errors_leaves_the_order_confirmed(shop):
    result = submit(shop, fail={"send_notification": "RuntimeError"})

    assert_confirmed(result)
    assert result.states[-4:] == ["SendNotification", "MarkNotificationFailed",
                                  "WasOrderConfirmed", "OrderConfirmed"]
    assert times_called(result, "send_notification") == 3
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert saved_order(shop)["notificationStatus"] == "FAILED"
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)


CHANGES_EVERY_RUN = {"receivedAt", "processedAt", "processedDate", "createdAt", "refundedAt", "transactionId"}


def snapshot(aws):
    """All stored data, without times and transaction IDs."""
    return [sorted(({k: v for k, v in row.items() if k not in CHANGES_EVERY_RUN}
                    for row in table.scan()["Items"]), key=repr)
            for table in (aws.products, aws.orders, aws.order_items, aws.payments)]


def reset(aws):
    for table in (aws.orders, aws.order_items, aws.payments):
        names = [part["AttributeName"] for part in table.key_schema]
        for row in table.scan()["Items"]:
            table.delete_item(Key={name: row[name] for name in names})
    seed.seed(boto3.resource("dynamodb"), "Customers", "Products")


@pytest.mark.parametrize("function", REACHES)
def test_one_unexpected_error_changes_nothing(shop, function):
    expected = submit(shop, REACHES[function])
    expected_data = snapshot(shop)
    check_books(shop)
    reset(shop)

    result = submit(shop, REACHES[function], fail={function: ["RuntimeError"]})

    assert times_called(result, function) == times_called(expected, function) + 1
    assert (result.status, result.output) == (expected.status, expected.output)
    assert snapshot(shop) == expected_data


# ---------------------------------------------------------------- special retriers

@pytest.mark.parametrize("function, calls", [
    ("reserve_inventory", 1),
    ("process_payment", 1),
    ("finalize_order", 1),
    ("reject_order", 2),  # once in RejectOrder and once in RecordFailure
    ("send_notification", 1),
])
def test_order_state_error_is_not_retried(shop, function, calls):
    result = submit(shop, REACHES[function], fail={function: "OrderStateError"})

    assert times_called(result, function) == calls
    assert result.waits == []
    if function == "send_notification":
        assert_confirmed(result)
        assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    elif function == "reject_order":
        assert result.status == "FAILED"
        assert order_state(shop) == ("PROCESSING", None, "NONE")
    else:
        assert result.status == "FAILED"
        assert order_state(shop)[:2] == ("FAILED", "TECHNICAL_ERROR")
        assert all_stock(shop) == UNTOUCHED


def test_busy_transaction_is_retried_longer(shop):
    result = submit(shop, fail={"reserve_inventory": ["TransactionCanceledException"] * 5})

    assert_confirmed(result)
    assert times_called(result, "reserve_inventory") == 6
    assert result.waits == [1, 2, 4, 8, 10]  # before jitter, capped at 10 seconds
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)


# ---------------------------------------------------------------- notification

@pytest.mark.parametrize("changes, status", [
    ({}, "CONFIRMED"),
    ({"customerId": "CUST-103"}, "REJECTED"),
], ids=["confirmed", "rejected"])
def test_notification_failure_is_marked_and_keeps_the_result(shop, changes, status):
    result = submit(shop, sample_order(simulation={"notificationFailure": True}, **changes))

    assert (result.status, result.output["status"]) == ("SUCCEEDED", status)
    assert times_called(result, "send_notification") == 3
    [mark] = payloads(result, "dynamodb:updateItem")
    assert mark["Key"] == {"orderId": {"S": "ORD-1001"}}
    order = saved_order(shop)
    assert (order["status"], order["notificationStatus"]) == (status, "FAILED")
    if status == "CONFIRMED":
        assert (order["inventoryStatus"], payment_status(shop), all_stock(shop)) == (
            "CONSUMED", "SUCCEEDED", SOLD)
    else:
        assert (order["reason"], payment_status(shop), all_stock(shop)) == (
            "CUSTOMER_BLOCKED", None, UNTOUCHED)
    assert not payloads(result, "compensate_order")


def test_sent_notification_with_lost_replies_stays_sent(shop):
    result = submit(shop, lose_replies=["send_notification"])

    assert_confirmed(result)
    assert times_called(result, "dynamodb:updateItem") == 1  # the condition failed: no retry
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert saved_order(shop)["notificationStatus"] == "SENT"
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)


def test_failing_to_mark_the_notification_keeps_the_result(shop):
    result = submit(shop, sample_order(simulation={"notificationFailure": True}),
                    fail={"dynamodb:updateItem": "DynamoDB.InternalServerErrorException"})

    assert_confirmed(result)
    assert times_called(result, "dynamodb:updateItem") == 4
    assert order_state(shop) == ("CONFIRMED", None, "CONSUMED")
    assert "notificationStatus" not in saved_order(shop)
    assert (payment_status(shop), all_stock(shop)) == ("SUCCEEDED", SOLD)
