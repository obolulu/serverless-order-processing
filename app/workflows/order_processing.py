"""Process one order file: validate, check, reserve stock, take payment, confirm and notify.

Every `yield` waits for an activity or a timer. Durable Functions replays this code from the
start each time, so it may only use `context`: no I/O, clock or random values.
"""

from azure.durable_functions import RetryOptions

from common import error_name
from workflows.steps import BUSY, DEFAULT, NEVER, Rule, StepFailed, call_step

READ_RULES = (BUSY, DEFAULT)
WRITE_RULES = (NEVER, BUSY, DEFAULT)
PAYMENT_RULES = (
    Rule(("PermanentPaymentError",), ()),
    Rule(("TemporaryPaymentError",), (2, 4, 8)),
    *WRITE_RULES,
)
NOTIFICATION_RULES = (NEVER, BUSY, Rule((), (2, 4)))

# A payment that fails for good rejects the order; any other error makes it FAILED.
PAYMENT_REJECTIONS = {
    "PermanentPaymentError": "PAYMENT_DECLINED",
    "TemporaryPaymentError": "PAYMENT_UNAVAILABLE",
}


class OrderFailed(Exception):
    """Ends the workflow as Failed, after the failure has been recorded."""


class Order:
    """What the workflow knows about the order so far."""

    def __init__(self, context):
        self.context = context
        # Unique for every run, so a second run of the same event is a duplicate, not a retry.
        # new_uuid gives the same value on replay.
        self.execution_name = f"{context.instance_id}_{context.new_uuid()}"
        self.order_id = None
        self.customer_id = None
        self.data = None
        self.totals = None

    def call(self, name, payload, rules, count_retries=False):
        return call_step(self.context, name, payload, rules, count_retries)


def order_processing(context):
    order = Order(context)

    # Nothing is held or paid yet, so an error here needs no compensation.
    try:
        finished = yield from validate_and_register(order)
    except StepFailed as failure:
        yield from record_failure(order, "TECHNICAL_ERROR", str(failure))
    if finished:
        return finished

    # A rejection is the reason the order was not confirmed; None means it was confirmed.
    try:
        rejection = yield from fulfil(order)
    except StepFailed as failure:
        rejection = yield from compensate(order, failure)
    else:
        if rejection:
            rejection = yield from reject(order, rejection)

    if rejection:
        yield from notify(order, "REJECTED")
        return {"orderId": order.order_id, "status": "REJECTED", "reason": rejection}
    yield from notify(order, "CONFIRMED")
    return {"orderId": order.order_id, "status": "CONFIRMED", "totals": order.totals}


def validate_and_register(order):
    """Return the result if the workflow is already finished (invalid or duplicate), else None."""
    checked = yield from order.call("validate_order", order.context.get_input(), READ_RULES)
    order.order_id = checked["orderId"]
    order.customer_id = checked["customerId"]
    order.data = checked["order"]

    if not checked["valid"]:
        detail = "; ".join(checked["errors"])
        yield from save_result(order, "REJECTED", "INVALID_ORDER", detail)
        return {"orderId": order.order_id, "status": "REJECTED", "reason": "INVALID_ORDER"}

    registered = yield from order.call(
        "register_order", {"order": order.data, "executionName": order.execution_name}, READ_RULES)
    if registered["duplicate"]:
        return {"orderId": order.order_id, "status": "DUPLICATE"}
    return None


def fulfil(order):
    """Check, price, reserve, pay and confirm. Return a rejection reason, or None if confirmed."""
    customer, products = yield from check_customer_and_products(order)
    if not customer["eligible"]:
        return customer["reason"]
    for product in products:
        if not product["available"]:
            return product["reason"]

    priced = yield from order.call(
        "calculate_total", {"items": products, "deliveryType": order.data["deliveryType"]}, READ_RULES)
    order.totals = priced["totals"]
    mine = {"orderId": order.order_id, "executionName": order.execution_name, "items": priced["items"]}

    # Stock is held before payment, so a customer only pays for stock that is held for them.
    stock = yield from order.call("reserve_inventory", mine, WRITE_RULES)
    if not stock["reserved"]:
        return stock["reason"]

    payment = {
        "orderId": order.order_id,
        "amount": order.totals["totalAmount"],
        "paymentMethod": order.data["paymentMethod"],
        "simulation": order.data["simulation"],
    }
    yield from order.call("process_payment", payment, PAYMENT_RULES, count_retries=True)

    confirmation = {**mine, "totals": order.totals, "simulation": order.data["simulation"]}
    yield from order.call("finalize_order", confirmation, WRITE_RULES)
    return None


def check_customer_and_products(order):
    """Run the customer check and one check per product at the same time."""
    context = order.context
    context.set_custom_status("check_customer_and_products")
    retry = RetryOptions(first_retry_interval_in_milliseconds=2000, max_number_of_attempts=4)
    checks = [context.call_activity_with_retry("check_customer", retry, {"customerId": order.customer_id})]
    for item in order.data["items"]:
        payload = {"productId": item["productId"], "quantity": item["quantity"]}
        checks.append(context.call_activity_with_retry("check_product", retry, payload))

    try:
        customer, *products = yield context.task_all(checks)
    except Exception as failure:
        # task_all raises at the first failure, but the Durable host waits for every task.
        # Going on before the others finish would break the replay.
        for check in checks:
            try:
                yield check
            except Exception:
                pass
        raise StepFailed("check_customer_and_products", error_name(failure))
    return customer, products


def compensate(order, failure):
    """Undo the payment and reservation. Return a rejection reason, or None if confirmed."""
    payload = {
        "orderId": order.order_id,
        "executionName": order.execution_name,
        "items": order.data["items"],
    }
    try:
        undone = yield from order.call("compensate_order", payload, WRITE_RULES)
    except StepFailed as second:
        yield from record_failure(order, "COMPENSATION_FAILED", f"{failure}; {second}")

    # finalize_order had saved the order and only its reply was lost.
    if undone["orderConfirmed"]:
        return None
    reason = PAYMENT_REJECTIONS.get(failure.error) if failure.step == "process_payment" else None
    if reason is None:
        yield from record_failure(order, "TECHNICAL_ERROR", str(failure))
    return (yield from reject(order, reason))


def reject(order, reason):
    """Save REJECTED. Return the reason, or None if the order turns out to be confirmed."""
    try:
        yield from save_result(order, "REJECTED", reason, None)
    except StepFailed as failure:
        # Cannot loop: a failed reject_order is not a payment error, so compensate ends as FAILED.
        return (yield from compensate(order, failure))
    return reason


def record_failure(order, reason, detail):
    """Save FAILED and end the workflow. It ends as Failed even if saving does not work."""
    try:
        yield from save_result(order, "FAILED", reason, detail)
    except StepFailed as failure:
        detail = f"{detail}; {failure}"
    raise OrderFailed(f"{reason}: {detail}")


def save_result(order, status, reason, detail):
    payload = {
        "orderId": order.order_id,
        "customerId": order.customer_id,
        "executionName": order.execution_name,
        "status": status,
        "reason": reason,
        "detail": detail,
        "totals": order.totals,
    }
    return (yield from order.call("reject_order", payload, WRITE_RULES))


def notify(order, status):
    # The order result is already saved, so an error here must not change it.
    payload = {
        "orderId": order.order_id,
        "customerId": order.customer_id,
        "status": status,
        "simulation": order.data["simulation"],
    }
    try:
        yield from order.call("send_notification", payload, NOTIFICATION_RULES)
    except StepFailed:
        try:
            yield from order.call("mark_notification_failed", {"orderId": order.order_id}, READ_RULES)
        except StepFailed:
            pass
