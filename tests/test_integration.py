"""Whole-system checks: sample files through the trigger parsing, the real workflows and activities
and the database, and the contracts between the workflows, function_app.py and main.bicep.

Expected money and stock are worked out by hand from data/*.json. Everything runs locally
(SQLite and tests/workflow_runner.py), so none of this is a test result on Azure.
"""

import ast
import importlib.util
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import pytest

import db
import helpers
import starter
from common import money, time_text
from workflow_runner import run
from workflows.order_processing import order_processing
from workflows.reporting import reporting

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
BICEP = ROOT / "infra" / "main.bicep"

SEEDED = {"P100": 100, "P200": 50, "P300": 20, "P400": 1}
# Units each sample asks for.
ONE_MOUSE = {"P100": 1}
T1_ITEMS = {"P100": 2, "P200": 1}
T5_ITEMS = {"P100": 1, "P200": 1, "P300": 2}
HEADSET = {"P400": 1}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Shop:
    """The seeded database and blob store, plus what a test needs to drive and inspect them."""

    def __init__(self, blobs, caplog):
        self.blobs = blobs
        self.caplog = caplog
        self.uploads = 0
        self.runs = 0
        self.saving_may_fail = False
        for customer in read_json(ROOT / "data" / "customers.json"):
            helpers.add_customer(customer["customerId"], customer["eligibilityStatus"], name=customer["name"])
        for product in read_json(ROOT / "data" / "products.json"):
            helpers.add_product(product["productId"], product["unitPrice"], product["availableQuantity"],
                                product["reservedQuantity"], name=product["name"])

    def upload(self, sample, content=None):
        """Store the file and return the Event Grid event that storage would send for it."""
        data = (ROOT / "samples" / sample).read_bytes() if content is None else content
        self.uploads += 1
        blob = f"incoming/{Path(sample).stem}-{self.uploads}.json"
        self.blobs["orders", blob] = data
        return {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, blob)),
            "topic": "/subscriptions/test/resourceGroups/test/providers/Microsoft.Storage/storageAccounts/data",
            "subject": f"/blobServices/default/containers/orders/blobs/{blob}",
            "eventType": "Microsoft.Storage.BlobCreated",
            "eventTime": "2026-12-23T12:00:00Z",
            "data": {"api": "PutBlob", "contentType": "application/json", "contentLength": len(data),
                     "blobType": "BlockBlob", "url": f"https://data.blob.core.windows.net/orders/{blob}"},
            "dataVersion": "",
            "metadataVersion": "1",
        }

    def start(self, event, **options):
        """Run the order workflow as start_order would for this event."""
        # A result that cannot be saved is the one case that may leave an order PROCESSING.
        if "reject_order" in {*options.get("fail", {}), *options.get("lose_replies", ())}:
            self.saving_may_fail = True
        instance_id, payload = starter.parse_event(json.loads(json.dumps(event)))
        self.runs += 1
        return run(order_processing, payload, name=instance_id, run_id=f"run-{self.runs}", **options)

    def submit(self, sample, **options):
        return self.start(self.upload(sample), **options)

    def query(self, sql):
        with db.transaction() as cursor:
            return db.fetch_all(cursor, sql)

    def orders(self):
        return {row["orderId"]: row for row in self.query("SELECT * FROM Orders")}

    def payments(self):
        return {row["orderId"]: (row["status"], row["amount"])
                for row in self.query("SELECT * FROM Payments")}

    def stock(self):
        """{productId: (available, reserved)}"""
        return {row["productId"]: (row["availableQuantity"], row["reservedQuantity"])
                for row in self.query("SELECT * FROM Products")}

    def messages(self):
        """(orderId, status) of every simulated notification that was sent."""
        found = []
        for record in self.caplog.records:
            text = record.getMessage()
            if text.startswith("{") and json.loads(text)["message"] == "Notification sent":
                found.append((json.loads(text)["orderId"], json.loads(text)["status"]))
        return found

    def check_books(self):
        orders, payments, stock = self.orders(), self.payments(), self.stock()
        items = self.query("SELECT * FROM OrderItems")
        confirmed = {key for key, order in orders.items() if order["status"] == "CONFIRMED"}
        # The documented case that needs a person: compensation itself failed.
        stuck = {key for key, order in orders.items()
                 if (order["status"], order["reason"]) == ("FAILED", "COMPENSATION_FAILED")}

        assert {item["orderId"] for item in items} == confirmed
        for product, seeded in SEEDED.items():
            available, reserved = stock[product]
            sold = sum(item["quantity"] for item in items if item["productId"] == product)
            assert available >= 0 and reserved >= 0
            assert available + reserved + sold == seeded, (product, stock[product], sold)

        for key in confirmed:
            assert payments[key] == ("SUCCEEDED", orders[key]["totalAmount"]), key
        charged = {key for key, (status, _) in payments.items() if status == "SUCCEEDED"}
        assert charged - confirmed <= stuck, f"paid but not confirmed: {charged - confirmed - stuck}"

        held = {key for key, order in orders.items() if order["inventoryStatus"] == "RESERVED"}
        assert held <= stuck, f"stock left held by: {held - stuck}"
        if not stuck:
            assert all(reserved == 0 for _, reserved in stock.values()), stock

        if not self.saving_may_fail:
            assert "PROCESSING" not in {order["status"] for order in orders.values()}


@pytest.fixture
def shop(database, blobs, caplog):
    caplog.set_level(logging.INFO)
    shop = Shop(blobs, caplog)
    yield shop
    shop.check_books()


def assert_stock(shop, items, inventory):
    """The stock after one order for `items` that ended with this inventoryStatus."""
    expected = {product: [seeded, 0] for product, seeded in SEEDED.items()}
    for product, quantity in items.items():
        if inventory in ("CONSUMED", "RESERVED"):
            expected[product][0] -= quantity
        if inventory == "RESERVED":
            expected[product][1] += quantity
    assert shop.stock() == {product: tuple(pair) for product, pair in expected.items()}


def the_order(shop):
    [(order_id, order)] = shop.orders().items()
    return order_id, order


# ---------------------------------------------------------------- the samples

# order ID (None: a generated key), status, reason, inventoryStatus, notificationStatus,
# total, payment status, units asked for
CONFIRMED_T1 = ("ORD-1001", "CONFIRMED", None, "CONSUMED", "SENT", "154.90", "SUCCEEDED", T1_ITEMS)
SAMPLES = {
    "t1-valid.json": CONFIRMED_T1,
    "t2-missing-field.json": (None, "REJECTED", "INVALID_ORDER", "NONE", None, None, None, {}),
    "t2-malformed.json": (None, "REJECTED", "INVALID_ORDER", "NONE", None, None, None, {}),
    "t3-insufficient-stock.json": ("ORD-1003", "REJECTED", "INSUFFICIENT_STOCK", "NONE", "SENT", None, None, {}),
    "t4-blocked-customer.json": ("ORD-1004", "REJECTED", "CUSTOMER_BLOCKED", "NONE", "SENT", None, None, {}),
    # 25.00 + 89.90 + 2 x 320.00 = 754.90, less 10% (75.49), plus 15.00 express.
    "t5-multiple-products.json": ("ORD-1005", "CONFIRMED", None, "CONSUMED", "SENT", "694.41", "SUCCEEDED",
                                  T5_ITEMS),
    "t6-temporary-payment-failure.json": ("ORD-1006", "CONFIRMED", None, "CONSUMED", "SENT", "25.00",
                                          "SUCCEEDED", ONE_MOUSE),
    "t6-retries-used-up.json": ("ORD-1016", "REJECTED", "PAYMENT_UNAVAILABLE", "RELEASED", "SENT", "25.00",
                                None, ONE_MOUSE),
    "t7-permanent-payment-failure.json": ("ORD-1007", "REJECTED", "PAYMENT_DECLINED", "RELEASED", "SENT",
                                          "25.00", None, ONE_MOUSE),
    "t8-duplicate.json": CONFIRMED_T1,
    "x1-last-unit-a.json": ("ORD-2001", "CONFIRMED", None, "CONSUMED", "SENT", "150.00", "SUCCEEDED", HEADSET),
    "x1-last-unit-b.json": ("ORD-2002", "CONFIRMED", None, "CONSUMED", "SENT", "150.00", "SUCCEEDED", HEADSET),
    "x2-notification-failure.json": ("ORD-2003", "CONFIRMED", None, "CONSUMED", "FAILED", "25.00",
                                     "SUCCEEDED", ONE_MOUSE),
    "x3-finalize-failure.json": ("ORD-2004", "FAILED", "TECHNICAL_ERROR", "RELEASED", None, "25.00",
                                 "REFUNDED", ONE_MOUSE),
}


def assert_saved(shop, sample):
    """The database and the messages hold exactly what one delivery of this sample should leave."""
    order_id, status, reason, inventory, notification, total, paid, items = SAMPLES[sample]
    total = None if total is None else Decimal(total)
    key, order = the_order(shop)
    if order_id is None:
        assert key.startswith("UNREGISTERED#")
    else:
        assert key == order_id
    assert (order["status"], order["reason"], order["inventoryStatus"], order["notificationStatus"],
            order["totalAmount"]) == (status, reason, inventory, notification, total)
    assert shop.payments() == ({} if paid is None else {key: (paid, total)})
    assert shop.messages() == ([(key, status)] if notification == "SENT" else [])
    assert_stock(shop, items, inventory)


def test_data_files_hold_the_seed_the_expectations_use(shop):
    assert shop.stock() == {product: (quantity, 0) for product, quantity in SEEDED.items()}
    assert set(SAMPLES) == {path.name for path in (ROOT / "samples").glob("*.json")}


@pytest.mark.parametrize("sample", SAMPLES)
def test_sample(shop, sample):
    result = shop.submit(sample)

    _, status, reason, *_ = SAMPLES[sample]
    if status == "FAILED":
        assert (result.status, result.error) == (
            "Failed", "TECHNICAL_ERROR: finalize_order failed with FinalizeError")
    else:
        assert result.status == "Completed", result.error
        assert (result.output["status"], result.output.get("reason")) == (status, reason)
    assert_saved(shop, sample)


@pytest.mark.parametrize("sample, attempts, waits", [
    ("t6-temporary-payment-failure.json", 3, [2, 4]),
    ("t6-retries-used-up.json", 4, [2, 4, 8]),
    ("t7-permanent-payment-failure.json", 1, []),
])
def test_t6_t7_payment_attempts(shop, sample, attempts, waits):
    result = shop.submit(sample)

    assert [name for name, _ in result.calls].count("process_payment") == attempts
    assert result.waits == waits


def test_t5_checks_every_product(shop):
    result = shop.submit("t5-multiple-products.json")

    checked = sorted(payload["productId"] for name, payload in result.calls if name == "check_product")
    assert checked == ["P100", "P200", "P300"]
    assert result.output["totals"] == {
        "subtotal": "754.90", "discount": "75.49", "deliveryCharge": "15.00", "totalAmount": "694.41"}


def test_t9_stock_drops_by_the_ordered_quantity(shop):
    assert shop.stock() == {"P100": (100, 0), "P200": (50, 0), "P300": (20, 0), "P400": (1, 0)}

    shop.submit("t1-valid.json")

    assert shop.stock() == {"P100": (98, 0), "P200": (49, 0), "P300": (20, 0), "P400": (1, 0)}


def test_t10_price_change_leaves_the_stored_order(shop):
    shop.submit("t1-valid.json")
    order, items = helpers.get_order("ORD-1001"), helpers.get_items("ORD-1001")

    with db.transaction() as cursor:
        cursor.execute("UPDATE Products SET unitPrice = ? WHERE productId = 'P100'", (money("99.00"),))

    assert (helpers.get_order("ORD-1001"), helpers.get_items("ORD-1001")) == (order, items)
    assert [(i["productId"], i["unitPrice"], i["lineTotal"]) for i in items] == [
        ("P100", Decimal("25.00"), Decimal("50.00")), ("P200", Decimal("89.90"), Decimal("89.90"))]


# ---------------------------------------------------------------- the report

def report_after(shop, scheduled_time, **options):
    result = run(reporting, {"scheduledTime": scheduled_time}, name=f"report-{scheduled_time}", **options)
    reports = [key for key in shop.blobs if key[0] == "reports"]
    return result, [json.loads(shop.blobs[key]) for key in reports]


def soon():
    return time_text(datetime.now(timezone.utc) + timedelta(minutes=1))


def counts(report):
    names = ("totalProcessed", "successful", "rejected", "technicalFailures", "totalRevenue")
    return tuple(report[name] for name in names)


def test_x4_report_without_orders(shop):
    result, [report] = report_after(shop, "2026-12-23T20:00:00Z")

    assert result.status == "Completed", result.error
    assert result.output == {"container": "reports", "blob": "2026-12-23/report-2026-12-23T20-00-00Z.json"}
    assert counts(report) == (0, 0, 0, 0, "0.00")
    assert report["note"] == "No orders were processed in this period."


def test_t11_report_matches_the_orders(shop):
    # Without t8 (a duplicate) and the two x1 files, as in the AWS test.
    for sample in SAMPLES:
        if not sample.startswith(("t8", "x1")):
            shop.submit(sample)

    result, [report] = report_after(shop, soon())

    assert result.status == "Completed", result.error
    # Confirmed: T1 154.90, T5 694.41, T6 25.00, X2 25.00. Rejected: both T2 files, T3, T4,
    # T6 with the retries used up and T7. Failed: X3.
    assert counts(report) == (10, 4, 6, 1, "899.31")
    assert report["note"] is None
    statuses = [order["status"] for order in shop.orders().values()]
    assert [statuses.count(s) for s in ("CONFIRMED", "REJECTED", "FAILED")] == [4, 6, 1]


@pytest.mark.parametrize("step, how, written", [
    ("aggregate_orders", "fail", 0),
    ("aggregate_orders", "lose", 0),
    ("write_report", "fail", 0),
    ("write_report", "lose", 1),
])
def test_report_step_that_never_succeeds(shop, step, how, written):
    shop.submit("t1-valid.json")
    options = {"fail": {step: "SimulatedError"}} if how == "fail" else {"lose_replies": [step]}

    result, reports = report_after(shop, soon(), **options)

    assert result.status == "Failed" and result.error.startswith(f"REPORT_FAILED: {step} failed with ")
    assert [counts(report) for report in reports] == [(1, 1, 0, 0, "154.90")] * written
    assert_saved(shop, "t1-valid.json")


# ---------------------------------------------------------------- a step that never succeeds

T1, T2, T3 = "t1-valid.json", "t2-missing-field.json", "t3-insufficient-stock.json"
T7 = "t7-permanent-payment-failure.json"
X2, X3 = "x2-notification-failure.json", "x3-finalize-failure.json"
CHECKS = ("check_customer", "check_product", "calculate_total")

# sample, step -> run status, then the saved order (None: no row): status, reason,
# inventoryStatus, notificationStatus; then the payment status.
FAILED_EARLY = ("Failed", ("FAILED", "TECHNICAL_ERROR", "NONE", None), None)
FAILED_HELD = ("Failed", ("FAILED", "TECHNICAL_ERROR", "RELEASED", None), None)
LEFT_PROCESSING = ("Failed", ("PROCESSING", None, "NONE", None), None)

BROKEN = {
    # validate_order and register_order fail before a row exists: saved under a generated key.
    **{(T1, step): FAILED_EARLY for step in ("validate_order", "register_order", *CHECKS, "reserve_inventory")},
    (T1, "process_payment"): FAILED_HELD,
    (T1, "finalize_order"): ("Failed", ("FAILED", "TECHNICAL_ERROR", "RELEASED", None), "REFUNDED"),
    (T1, "send_notification"): ("Completed", ("CONFIRMED", None, "CONSUMED", "FAILED"), "SUCCEEDED"),
    (T2, "reject_order"): ("Failed", None, None),
    (T3, "reject_order"): LEFT_PROCESSING,
    (T3, "send_notification"): ("Completed", ("REJECTED", "INSUFFICIENT_STOCK", "NONE", "FAILED"), None),
    (T7, "compensate_order"): ("Failed", ("FAILED", "COMPENSATION_FAILED", "RESERVED", None), None),
    (T7, "reject_order"): ("Failed", ("PROCESSING", None, "RELEASED", None), None),
    (X2, "mark_notification_failed"): ("Completed", ("CONFIRMED", None, "CONSUMED", None), "SUCCEEDED"),
    (X3, "compensate_order"): ("Failed", ("FAILED", "COMPENSATION_FAILED", "RESERVED", None), "SUCCEEDED"),
    (X3, "reject_order"): ("Failed", ("PROCESSING", None, "RELEASED", None), "REFUNDED"),
}

# The same steps do their work, but no reply ever arrives.
LOST = {
    (T1, "validate_order"): FAILED_EARLY,
    **{(T1, step): FAILED_EARLY for step in ("register_order", *CHECKS)},
    (T1, "reserve_inventory"): FAILED_HELD,
    (T1, "process_payment"): ("Failed", ("FAILED", "TECHNICAL_ERROR", "RELEASED", None), "REFUNDED"),
    # compensate_order finds the order confirmed.
    (T1, "finalize_order"): ("Completed", ("CONFIRMED", None, "CONSUMED", "SENT"), "SUCCEEDED"),
    (T1, "send_notification"): ("Completed", ("CONFIRMED", None, "CONSUMED", "SENT"), "SUCCEEDED"),
    (T2, "reject_order"): ("Failed", ("REJECTED", "INVALID_ORDER", "NONE", None), None),
    (T3, "reject_order"): ("Failed", ("REJECTED", "INSUFFICIENT_STOCK", "NONE", None), None),
    (T3, "send_notification"): ("Completed", ("REJECTED", "INSUFFICIENT_STOCK", "NONE", "SENT"), None),
    (T7, "compensate_order"): ("Failed", ("FAILED", "COMPENSATION_FAILED", "RELEASED", None), None),
    (T7, "reject_order"): ("Failed", ("REJECTED", "PAYMENT_DECLINED", "RELEASED", None), None),
    (X2, "mark_notification_failed"): ("Completed", ("CONFIRMED", None, "CONSUMED", "FAILED"), "SUCCEEDED"),
    (X3, "compensate_order"): ("Failed", ("FAILED", "COMPENSATION_FAILED", "RELEASED", None), "REFUNDED"),
    (X3, "reject_order"): ("Failed", ("FAILED", "TECHNICAL_ERROR", "RELEASED", None), "REFUNDED"),
}

ORDER_STEPS = {
    "validate_order", "register_order", "check_customer", "check_product", "calculate_total",
    "reserve_inventory", "process_payment", "finalize_order", "compensate_order", "reject_order",
    "send_notification", "mark_notification_failed",
}


def check_outcome(shop, result, sample, expected):
    run_status, row, paid = expected
    *_, total, _, items = SAMPLES[sample]
    assert result.status == run_status, result.error
    if row is None:
        assert shop.orders() == {} and shop.payments() == {}
        assert shop.messages() == []
        return
    key, order = the_order(shop)
    assert (order["status"], order["reason"], order["inventoryStatus"],
            order["notificationStatus"]) == row
    assert shop.payments() == ({} if paid is None else {key: (paid, Decimal(total))})
    assert shop.messages() == ([(key, row[0])] if row[3] == "SENT" else [])
    assert_stock(shop, items, row[2])


def test_every_order_step_is_broken_in_turn():
    assert {step for _, step in BROKEN} == {step for _, step in LOST} == ORDER_STEPS


@pytest.mark.parametrize("sample, step", BROKEN)
def test_step_fails_for_good(shop, sample, step):
    result = shop.submit(sample, fail={step: "SimulatedError"})

    check_outcome(shop, result, sample, BROKEN[sample, step])


@pytest.mark.parametrize("sample, step", LOST)
def test_step_loses_every_reply(shop, sample, step):
    result = shop.submit(sample, lose_replies=[step])

    check_outcome(shop, result, sample, LOST[sample, step])


@pytest.mark.parametrize("sample, step, key", [
    (T1, "validate_order", "UNREGISTERED#"),
    (T1, "register_order", "UNREGISTERED#"),
    (T1, "check_product", "ORD-1001"),
])
def test_where_an_early_failure_is_saved(shop, sample, step, key):
    shop.submit(sample, fail={step: "SimulatedError"})

    saved_key, order = the_order(shop)
    assert saved_key.startswith(key)
    assert order["reasonDetail"].startswith(
        "check_customer_and_products" if step == "check_product" else step)


# ---------------------------------------------------------------- the same event twice

# The steps one delivery of each sample goes through: the points where a second delivery can cut in.
TO_PAYMENT = ("validate_order", "register_order", "check_customer", "check_product", "calculate_total",
              "reserve_inventory", "process_payment")
TO_CONFIRM = (*TO_PAYMENT, "finalize_order", "send_notification")
STEPS = {
    T1: TO_CONFIRM,
    "t5-multiple-products.json": TO_CONFIRM,
    "t6-temporary-payment-failure.json": TO_CONFIRM,
    "x1-last-unit-a.json": TO_CONFIRM,
    T2: ("validate_order", "reject_order"),
    T3: (*TO_PAYMENT[:4], "reject_order", "send_notification"),
    T7: (*TO_PAYMENT, "compensate_order", "reject_order", "send_notification"),
    X2: (*TO_CONFIRM, "mark_notification_failed"),
    X3: (*TO_PAYMENT, "finalize_order", "compensate_order", "reject_order"),
}
INTERLEAVINGS = [(sample, step) for sample, steps in STEPS.items() for step in steps]


def assert_saved_once(shop, sample):
    """An invalid file has no order ID to recognise, so each run records it (decision 3).

    In production the instance check and host.json stop the second run before this.
    """
    if SAMPLES[sample][2] != "INVALID_ORDER":
        assert_saved(shop, sample)
        return
    orders = shop.orders()
    assert len(orders) == 2
    assert all(key.startswith("UNREGISTERED#") for key in orders)
    assert {(order["status"], order["reason"]) for order in orders.values()} == {("REJECTED", "INVALID_ORDER")}
    assert shop.payments() == {}
    assert shop.messages() == []


@pytest.mark.parametrize("sample", SAMPLES)
def test_event_delivered_again_afterwards(shop, sample):
    event = shop.upload(sample)
    assert starter.parse_event(event) == starter.parse_event(dict(event))
    shop.start(event)

    shop.start(event)

    assert_saved_once(shop, sample)


@pytest.mark.parametrize("sample, step", INTERLEAVINGS)
def test_event_delivered_again_while_running(shop, sample, step):
    """Both deliveries got past the instance check, so both run with the same instance ID."""
    event = shop.upload(sample)
    second = []

    shop.start(event, before={step: lambda: second.append(shop.start(event))})

    assert second, f"{step} was never called"
    assert_saved_once(shop, sample)


# ---------------------------------------------------------------- the same order ID in another file

def test_t8_duplicate_is_ignored(shop):
    shop.submit(T1)

    result = shop.submit("t8-duplicate.json")

    assert (result.status, result.output) == ("Completed", {"orderId": "ORD-1001", "status": "DUPLICATE"})
    assert_saved(shop, T1)


def test_other_content_under_a_used_id_is_ignored(shop):
    shop.submit(T1)
    other = read_json(ROOT / "samples" / "t4-blocked-customer.json") | {"orderId": "ORD-1001"}

    result = shop.start(shop.upload("other.json", json.dumps(other).encode()))

    assert result.output == {"orderId": "ORD-1001", "status": "DUPLICATE"}
    assert_saved(shop, T1)


@pytest.mark.parametrize("step", TO_CONFIRM)
def test_duplicate_file_while_the_first_is_running(shop, step):
    other = []

    result = shop.submit(T1, before={step: lambda: other.append(shop.submit("t8-duplicate.json"))})

    # Whichever registers first wins.
    winner, loser = (other[0], result) if step in ("validate_order", "register_order") else (result, other[0])
    assert (winner.status, winner.output["status"]) == ("Completed", "CONFIRMED")
    assert (loser.status, loser.output["status"]) == ("Completed", "DUPLICATE")
    assert_saved(shop, T1)


# ---------------------------------------------------------------- two orders, one last unit

# Where order B runs, completely, while order A is at this step -> who gets the headset.
LAST_UNIT = {step: "B" for step in TO_PAYMENT[:6]} | {
    step: "A" for step in ("process_payment", "finalize_order", "send_notification")}


@pytest.mark.parametrize("step, winner", LAST_UNIT.items())
def test_x1_two_orders_for_the_last_unit(shop, step, winner):
    first, second = shop.upload("x1-last-unit-a.json"), shop.upload("x1-last-unit-b.json")
    other = []

    result = shop.start(first, before={step: lambda: other.append(shop.start(second))})

    results = {"A": result, "B": other[0]}
    ids = {"A": "ORD-2001", "B": "ORD-2002"}
    loser = "B" if winner == "A" else "A"
    assert [r.status for r in results.values()] == ["Completed", "Completed"]
    assert (results[winner].output["status"], results[loser].output["status"],
            results[loser].output["reason"]) == ("CONFIRMED", "REJECTED", "INSUFFICIENT_STOCK")
    orders = shop.orders()
    assert {key: order["status"] for key, order in orders.items()} == {
        ids[winner]: "CONFIRMED", ids[loser]: "REJECTED"}
    assert orders[ids[loser]]["reason"] == "INSUFFICIENT_STOCK"
    assert shop.payments() == {ids[winner]: ("SUCCEEDED", Decimal("150.00"))}
    assert shop.stock()["P400"] == (0, 0)
    assert sorted(shop.messages()) == sorted([(ids[winner], "CONFIRMED"), (ids[loser], "REJECTED")])


# ---------------------------------------------------------------- contracts

@lru_cache
def registered():
    """{function name: trigger type}. A private copy of function_app, because the SDK allows
    get_functions() only once per app."""
    spec = importlib.util.spec_from_file_location("function_app_contracts", APP / "function_app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {function.get_function_name(): function.get_trigger().get_dict_repr()["type"]
            for function in module.app.get_functions()}


def called_activities():
    """The activity names written in the workflows."""
    position = {"call": 0, "call_activity": 0, "call_activity_with_retry": 0, "call_step": 1}
    names = set()
    for path in (APP / "workflows").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            function = getattr(node.func, "attr", getattr(node.func, "id", None))
            if function in position and len(node.args) > position[function]:
                argument = node.args[position[function]]
                # steps.py and Order.call pass on a name they were given.
                if isinstance(argument, ast.Constant):
                    names.add(argument.value)
    return names


def test_workflows_call_exactly_the_registered_activities():
    activities = {name for name, trigger in registered().items() if trigger == "activityTrigger"}

    assert called_activities() == activities
    assert {name for name, trigger in registered().items() if trigger == "orchestrationTrigger"} == {
        "order_processing", "reporting"}


def settings_read_by_the_app():
    # The runtime reads AzureWebJobsStorage itself, so no code mentions it.
    names = {"AzureWebJobsStorage"}
    patterns = (r'os\.environ(?:\.get\(|\[)\s*"(\w+)"', r'os\.getenv\(\s*"(\w+)"', r'"%(\w+)%"',
                r'connection="(\w+)"')
    for path in (*APP.rglob("*.py"), APP / "host.json"):
        text = path.read_text(encoding="utf-8")
        names.update(name for pattern in patterns for name in re.findall(pattern, text))
    return names


def test_the_settings_search_finds_the_settings():
    assert settings_read_by_the_app() == {
        "AzureWebJobsStorage", "DataStorage", "DATA_STORAGE_URL", "SQL_CONNECTION_STRING",
        "REPORT_SCHEDULE", "REPORT_ENABLED"}


def test_every_app_setting_is_defined_in_bicep():
    if not BICEP.exists():
        pytest.skip("infra/main.bicep does not exist yet")
    text = BICEP.read_text(encoding="utf-8")

    # A setting is `name: 'X'` in appSettings, or a key `X:`. An identity-based connection
    # is defined by its X__... settings.
    missing = [name for name in sorted(settings_read_by_the_app())
               if not re.search(rf"(\bname:\s*'{name}(__\w+)?'|^\s*'?{name}(__\w+)?'?\s*:)", text, re.M)]

    assert not missing, missing
