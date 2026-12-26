"""Run the order Lambdas together, in workflow order, on simulated AWS (moto).

run_order() below is a plain-Python stand-in for the Step Functions workflow. It checks that
each function's output has what the next one needs. It is not a test result on AWS.
"""

import importlib
import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import boto3
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed.py"
spec = importlib.util.spec_from_file_location("seed", SCRIPT)
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)

SEEDED_STOCK = {row["productId"]: row["availableQuantity"] for row in seed.load_rows("products.json")}


# ---------------------------------------------------------------- the workflow

class ReplyLost(Exception):
    """The Lambda did its work, but the workflow never got the answer (like a timeout)."""


def as_json(value):
    """Step Functions passes everything between states as JSON."""
    return json.loads(json.dumps(value))


def run_order(aws, key, execution, repeat=(), lose_replies=(), before_reserve=None):
    """Process one uploaded file. Returns (end state, [(function name, input), ...]).

    repeat: functions called twice with the same input, as after a lost reply.
    lose_replies: functions that work but whose every reply is lost.
    before_reserve: something to run just before ReserveInventory, to interleave two orders.
    """
    calls = []

    def call(function, **event):
        handler = importlib.import_module(f"{function}.app").lambda_handler
        calls.append((function, as_json(event)))
        result = as_json(handler(as_json(event), None))
        if function in repeat:
            calls.append((function, as_json(event)))
            assert as_json(handler(as_json(event), None)) == result, f"{function} answered differently"
        if function in lose_replies:
            raise ReplyLost(function)
        return result

    def call_with_retry(function, retried_errors, retries, **event):
        """Like a Retry block: errors are matched by class name."""
        for attempt in range(retries + 1):
            try:
                return call(function, **event)
            except Exception as error:
                if type(error).__name__ not in retried_errors or attempt == retries:
                    raise

    def notify(status):
        try:
            call_with_retry("send_notification", ["NotificationError"], 2, orderId=order_id,
                            customerId=customer_id, status=status, simulation=order["simulation"])
        except Exception as error:
            if type(error).__name__ != "NotificationError":
                raise
            # In AWS, Step Functions writes this to DynamoDB itself.
            aws.orders.update_item(Key={"orderId": order_id},
                                   UpdateExpression="SET notificationStatus = :failed",
                                   ExpressionAttributeValues={":failed": "FAILED"})

    def reject(reason, totals=None, status="REJECTED", detail=None):
        call("reject_order", orderId=order_id, customerId=customer_id, executionName=execution,
             status=status, reason=reason, detail=detail, totals=totals)

    def finish_rejected(reason, totals=None):
        reject(reason, totals)
        notify("REJECTED")
        return "OrderRejected", calls

    checked = call("validate_order", bucket="orders-bucket", key=key)
    order_id, customer_id, order = checked["orderId"], checked["customerId"], checked["order"]
    if not checked["valid"]:
        reject("INVALID_ORDER", detail="; ".join(checked["errors"]))
        return "OrderRejected", calls

    if call("register_order", order=order, executionName=execution)["duplicate"]:
        return "DuplicateIgnored", calls

    customer = call("check_customer", customerId=customer_id)
    products = [call("check_product", productId=item["productId"], quantity=item["quantity"])
                for item in order["items"]]
    if not customer["eligible"]:
        return finish_rejected(customer["reason"])
    for product in products:
        if not product["available"]:
            return finish_rejected(product["reason"])

    priced = call("calculate_total", items=products, deliveryType=order["deliveryType"])
    items, totals = priced["items"], priced["totals"]

    if before_reserve:
        before_reserve()
    reservation = call("reserve_inventory", orderId=order_id, executionName=execution, items=items)
    if not reservation["reserved"]:
        return finish_rejected(reservation["reason"], totals)

    def compensate():
        return call("compensate_order", orderId=order_id, executionName=execution, items=items)

    for retry_count in range(4):
        try:
            call("process_payment", orderId=order_id, amount=totals["totalAmount"],
                 paymentMethod=order["paymentMethod"], retryCount=retry_count,
                 simulation=order["simulation"])
            break
        except Exception as error:
            name = type(error).__name__
            if name == "PermanentPaymentError":
                compensate()
                return finish_rejected("PAYMENT_DECLINED", totals)
            if name != "TemporaryPaymentError":
                raise
    else:
        compensate()
        return finish_rejected("PAYMENT_UNAVAILABLE", totals)

    try:
        call_with_retry("finalize_order", ["FinalizeError", "ReplyLost"], 2, orderId=order_id,
                        executionName=execution, items=items, totals=totals,
                        simulation=order["simulation"])
    except Exception as error:
        if type(error).__name__ not in ("FinalizeError", "ReplyLost"):
            raise
        if not compensate()["orderConfirmed"]:
            reject("TECHNICAL_ERROR", totals, status="FAILED")
            return "OrderFailed", calls

    notify("CONFIRMED")
    return "OrderConfirmed", calls


# ---------------------------------------------------------------- test helpers

@pytest.fixture
def shop(aws):
    """The moto tables filled from data/*.json. Stock and money are checked after each test."""
    seed_tables(aws)
    yield aws
    check_books(aws)


def seed_tables(aws):
    seed.seed(boto3.resource("dynamodb"), "Customers", "Products")


def check_books(aws):
    """No stock lost or oversold, nothing left held, and only confirmed orders are paid."""
    orders = aws.orders.scan()["Items"]
    confirmed = {o["orderId"] for o in orders if o["status"] == "CONFIRMED"}
    saved_items = aws.order_items.scan()["Items"]
    paid = {p["orderId"] for p in aws.payments.scan()["Items"] if p["status"] == "SUCCEEDED"}

    assert not [o for o in orders if o["status"] == "PROCESSING"]
    assert paid == confirmed
    assert {i["orderId"] for i in saved_items} == confirmed
    for product_id, seeded in SEEDED_STOCK.items():
        available, reserved = stock(aws, product_id)
        sold = sum(i["quantity"] for i in saved_items if i["productId"] == product_id)
        assert available >= 0 and reserved == 0, product_id
        assert available + reserved + sold == seeded, product_id


def sample_order(**changes):
    order = {
        "orderId": "ORD-1001",
        "customerId": "CUST-101",
        "items": [{"productId": "P100", "quantity": 2}, {"productId": "P200", "quantity": 1}],
        "paymentMethod": "CREDIT_CARD",
        "deliveryType": "EXPRESS",
    }
    return {**order, **changes}


def upload(aws, content, key="incoming/order.json"):
    body = content if isinstance(content, bytes) else json.dumps(content).encode()
    aws.s3.put_object(Bucket="orders-bucket", Key=key, Body=body)
    return key


def submit(aws, content, execution="exec-1", key="incoming/order.json", **options):
    return run_order(aws, upload(aws, content, key), execution, **options)


def stock(aws, product_id):
    product = aws.products.get_item(Key={"productId": product_id})["Item"]
    return product["availableQuantity"], product["reservedQuantity"]


def saved_order(aws, order_id="ORD-1001"):
    return aws.orders.get_item(Key={"orderId": order_id}).get("Item")


def payment(aws, order_id="ORD-1001"):
    return aws.payments.get_item(Key={"orderId": order_id}).get("Item")


def saved_items(aws, order_id="ORD-1001"):
    rows = aws.order_items.scan()["Items"]
    return sorted((r for r in rows if r["orderId"] == order_id), key=lambda r: r["productId"])


def inputs_of(calls, function):
    return [event for name, event in calls if name == function]


# ---------------------------------------------------------------- scenarios

def test_T1_valid_order_is_confirmed(shop):
    end, calls = submit(shop, sample_order())

    assert end == "OrderConfirmed"
    order = saved_order(shop)
    assert (order["status"], order["totalAmount"]) == ("CONFIRMED", Decimal("154.90"))
    assert order["notificationStatus"] == "SENT"
    assert [(i["productId"], i["quantity"]) for i in saved_items(shop)] == [("P100", 2), ("P200", 1)]
    assert len(shop.payments.scan()["Items"]) == 1
    assert payment(shop)["amount"] == Decimal("154.90")


@pytest.mark.parametrize("bad_file", [
    json.dumps({k: v for k, v in sample_order().items() if k != "paymentMethod"}).encode(),
    b'{"orderId": "ORD-1001", ',
], ids=["missing_field", "malformed_json"])
def test_T2_invalid_file_is_rejected_and_order_id_stays_free(shop, bad_file):
    end, calls = submit(shop, bad_file, execution="exec-bad")

    assert end == "OrderRejected"
    assert [name for name, _ in calls] == ["validate_order", "reject_order"]
    record = saved_order(shop, "UNREGISTERED#exec-bad")
    assert (record["status"], record["reason"]) == ("REJECTED", "INVALID_ORDER")
    assert record["reasonDetail"]
    assert saved_order(shop) is None
    assert shop.payments.scan()["Items"] == []

    assert submit(shop, sample_order(), execution="exec-fixed")[0] == "OrderConfirmed"
    assert saved_order(shop)["status"] == "CONFIRMED"


def test_T3_quantity_above_stock_is_rejected(shop):
    end, calls = submit(shop, sample_order(items=[{"productId": "P200", "quantity": 51}]))

    assert end == "OrderRejected"
    assert saved_order(shop)["reason"] == "INSUFFICIENT_STOCK"
    assert stock(shop, "P200") == (50, 0)
    assert payment(shop) is None
    assert not inputs_of(calls, "reserve_inventory")


def test_T4_blocked_customer_is_rejected(shop):
    end, calls = submit(shop, sample_order(customerId="CUST-103"))

    assert end == "OrderRejected"
    assert saved_order(shop)["reason"] == "CUSTOMER_BLOCKED"
    assert saved_order(shop)["notificationStatus"] == "SENT"
    assert payment(shop) is None
    assert not inputs_of(calls, "process_payment")


def test_T5_three_products_get_discount_and_express_charge(shop):
    items = [{"productId": "P100", "quantity": 1}, {"productId": "P200", "quantity": 1},
             {"productId": "P300", "quantity": 2}]

    end, calls = submit(shop, sample_order(items=items))

    assert end == "OrderConfirmed"
    assert inputs_of(calls, "check_product") == items
    order = saved_order(shop)
    amounts = [order[n] for n in ("subtotal", "discount", "deliveryCharge", "totalAmount")]
    assert amounts == [Decimal(a) for a in ("754.90", "75.49", "15.00", "694.41")]
    assert payment(shop)["amount"] == Decimal("694.41")


def test_T6_temporary_payment_failure_recovers(shop):
    end, calls = submit(shop, sample_order(simulation={"temporaryPaymentFailures": 2}))

    assert end == "OrderConfirmed"
    assert [e["retryCount"] for e in inputs_of(calls, "process_payment")] == [0, 1, 2]
    assert len(shop.payments.scan()["Items"]) == 1


def test_T6_payment_retries_used_up(shop):
    end, calls = submit(shop, sample_order(simulation={"temporaryPaymentFailures": 4}))

    assert end == "OrderRejected"
    assert len(inputs_of(calls, "process_payment")) == 4
    assert saved_order(shop)["reason"] == "PAYMENT_UNAVAILABLE"
    assert saved_order(shop)["inventoryStatus"] == "RELEASED"
    assert stock(shop, "P100") == (100, 0)
    assert payment(shop) is None


def test_T7_permanent_payment_failure_releases_stock(shop):
    end, calls = submit(shop, sample_order(simulation={"permanentPaymentFailure": True}))

    assert end == "OrderRejected"
    assert len(inputs_of(calls, "process_payment")) == 1
    assert saved_order(shop)["reason"] == "PAYMENT_DECLINED"
    assert saved_order(shop)["inventoryStatus"] == "RELEASED"
    assert payment(shop) is None
    assert (stock(shop, "P100"), stock(shop, "P200")) == ((100, 0), (50, 0))


@pytest.mark.parametrize("second", [
    sample_order(),
    sample_order(customerId="CUST-102", items=[{"productId": "P300", "quantity": 3}]),
], ids=["same_content", "different_content"])
def test_T8_same_order_id_again_is_ignored(shop, second):
    submit(shop, sample_order())
    first_order, first_payment = saved_order(shop), payment(shop)

    end, calls = submit(shop, second, execution="exec-2", key="incoming/again.json")

    assert end == "DuplicateIgnored"
    assert [name for name, _ in calls] == ["validate_order", "register_order"]
    assert saved_order(shop) == first_order
    assert payment(shop) == first_payment
    assert len(shop.payments.scan()["Items"]) == 1
    assert (stock(shop, "P100"), stock(shop, "P300")) == ((98, 0), (20, 0))


def test_T9_stock_drops_by_the_ordered_quantity(shop):
    before = {p: stock(shop, p)[0] for p in SEEDED_STOCK}

    submit(shop, sample_order())

    dropped = {p: before[p] - stock(shop, p)[0] for p in SEEDED_STOCK}
    assert dropped == {"P100": 2, "P200": 1, "P300": 0, "P400": 0}


def test_T10_price_change_does_not_change_stored_order(shop):
    submit(shop, sample_order())
    order, items = saved_order(shop), saved_items(shop)

    shop.products.update_item(Key={"productId": "P100"}, UpdateExpression="SET unitPrice = :p",
                              ExpressionAttributeValues={":p": Decimal("99.00")})

    assert saved_order(shop) == order
    assert saved_items(shop) == items
    assert items[0]["unitPrice"] == Decimal("25.00")


def test_X1_two_orders_for_the_last_unit(shop):
    last_unit = [{"productId": "P400", "quantity": 1}]
    second_key = upload(shop, sample_order(orderId="ORD-B", items=last_unit), "incoming/b.json")
    second = {}

    # Order A has passed CheckProduct; order B now runs completely before A reserves.
    end, calls = submit(shop, sample_order(orderId="ORD-A", items=last_unit),
                        before_reserve=lambda: second.update(end=run_order(shop, second_key, "exec-B")[0]))

    assert inputs_of(calls, "reserve_inventory")  # A also passed the early stock check
    assert (second["end"], end) == ("OrderConfirmed", "OrderRejected")
    assert saved_order(shop, "ORD-A")["reason"] == "INSUFFICIENT_STOCK"
    assert payment(shop, "ORD-A") is None
    assert stock(shop, "P400") == (0, 0)


def test_X2_notification_failure_keeps_order_confirmed(shop):
    end, calls = submit(shop, sample_order(simulation={"notificationFailure": True}))

    assert end == "OrderConfirmed"
    assert len(inputs_of(calls, "send_notification")) == 3
    assert saved_order(shop)["status"] == "CONFIRMED"
    assert saved_order(shop)["notificationStatus"] == "FAILED"
    assert len(shop.payments.scan()["Items"]) == 1
    assert payment(shop)["status"] == "SUCCEEDED"


def test_X3_finalize_failure_refunds_and_releases(shop):
    end, calls = submit(shop, sample_order(simulation={"finalizeFailure": True}))

    assert end == "OrderFailed"
    assert len(inputs_of(calls, "finalize_order")) == 3
    assert not inputs_of(calls, "send_notification")
    order = saved_order(shop)
    assert (order["status"], order["reason"]) == ("FAILED", "TECHNICAL_ERROR")
    assert order["inventoryStatus"] == "RELEASED"
    assert payment(shop)["status"] == "REFUNDED"
    assert saved_items(shop) == []
    assert (stock(shop, "P100"), stock(shop, "P200")) == ((100, 0), (50, 0))


# ---------------------------------------------------------------- lost replies

CHANGES_EVERY_RUN = {"receivedAt", "processedAt", "processedDate", "createdAt", "refundedAt", "transactionId"}


def snapshot(aws):
    """All stored data, without times and transaction IDs."""
    tables = [aws.products, aws.orders, aws.order_items, aws.payments]
    return [sorted(({k: v for k, v in row.items() if k not in CHANGES_EVERY_RUN}
                    for row in table.scan()["Items"]), key=repr)
            for table in tables]


def reset(aws):
    for table in (aws.orders, aws.order_items, aws.payments):
        names = [part["AttributeName"] for part in table.key_schema]
        for row in table.scan()["Items"]:
            table.delete_item(Key={name: row[name] for name in names})
    seed_tables(aws)


@pytest.mark.parametrize("function, simulation", [
    ("register_order", {}),
    ("reserve_inventory", {}),
    ("process_payment", {}),
    ("finalize_order", {}),
    ("send_notification", {}),
    ("compensate_order", {"permanentPaymentFailure": True}),
    ("reject_order", {"permanentPaymentFailure": True}),
    ("compensate_order", {"finalizeFailure": True}),
    ("reject_order", {"finalizeFailure": True}),
])
def test_lost_reply_and_retry_changes_nothing(shop, function, simulation):
    order = sample_order(simulation=simulation)
    expected_end, _ = submit(shop, order)
    expected_data = snapshot(shop)
    check_books(shop)
    reset(shop)

    end, calls = submit(shop, order, repeat=[function])

    assert len(inputs_of(calls, function)) == 2
    assert end == expected_end
    assert snapshot(shop) == expected_data


def test_finalize_worked_but_every_reply_was_lost(shop):
    end, calls = submit(shop, sample_order(), lose_replies=["finalize_order"])

    assert end == "OrderConfirmed"
    assert len(inputs_of(calls, "finalize_order")) == 3
    assert inputs_of(calls, "compensate_order")  # it answered orderConfirmed and changed nothing
    assert not inputs_of(calls, "reject_order")
    assert saved_order(shop)["status"] == "CONFIRMED"
    assert payment(shop)["status"] == "SUCCEEDED"
    assert stock(shop, "P100") == (98, 0)
