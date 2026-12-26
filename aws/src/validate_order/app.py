"""ValidateOrder: read the uploaded file and check its structure before anything else happens."""

import json
import re
from functools import lru_cache

import boto3

from order_common import log

MAX_FILE_BYTES = 256 * 1024
MAX_PRODUCTS = 25
MAX_UNITS = 1000
MAX_ERRORS = 20
MAX_ERROR_LENGTH = 200

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
PAYMENT_METHODS = ("CREDIT_CARD", "DEBIT_CARD", "BANK_TRANSFER")
DELIVERY_TYPES = ("STANDARD", "EXPRESS")
SIMULATION_FLAGS = ("permanentPaymentFailure", "finalizeFailure", "notificationFailure")


@lru_cache
def s3_client():
    return boto3.client("s3")


def lambda_handler(event, context):
    # S3 errors are not caught: a read problem is not the customer's invalid order.
    response = s3_client().get_object(Bucket=event["bucket"], Key=event["key"])
    data, file_error = read_order(response)

    if file_error:
        result = build_result(None, None, [file_error], None)
    else:
        result = check_order(data)

    log("order validated", key=event["key"], orderId=result["orderId"],
        valid=result["valid"], errors=result["errors"])
    return result


def read_order(response):
    """Return (data, None), or (None, error) if the file cannot be used at all."""
    # Checked before reading, so a huge file is never loaded into memory.
    if response["ContentLength"] > MAX_FILE_BYTES:
        return None, "file is larger than 256 KB"
    try:
        # utf-8-sig also accepts the byte order mark that Windows editors add.
        data = json.loads(response["Body"].read().decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None, "file is not valid UTF-8 JSON"
    if not isinstance(data, dict):
        return None, "file must contain a JSON object"
    return data, None


def check_order(data):
    errors = []

    order_id = check_id(data.get("orderId"), "orderId", errors)
    customer_id = check_id(data.get("customerId"), "customerId", errors)
    items = check_items(data.get("items"), errors)

    payment_method = data.get("paymentMethod")
    if payment_method not in PAYMENT_METHODS:
        errors.append("paymentMethod must be one of " + ", ".join(PAYMENT_METHODS))

    delivery_type = data.get("deliveryType")
    if delivery_type not in DELIVERY_TYPES:
        errors.append("deliveryType must be one of " + ", ".join(DELIVERY_TYPES))

    simulation = check_simulation(data.get("simulation", {}), errors)

    order = None
    if not errors:
        order = {
            "orderId": order_id,
            "customerId": customer_id,
            "items": items,
            "paymentMethod": payment_method,
            "deliveryType": delivery_type,
            "simulation": simulation,
        }
    return build_result(order_id, customer_id, errors, order)


def build_result(order_id, customer_id, errors, order):
    return {
        "valid": not errors,
        "orderId": order_id,
        "customerId": customer_id,
        # Capped so a bad file cannot exceed the Step Functions data limit.
        "errors": [error[:MAX_ERROR_LENGTH] for error in errors[:MAX_ERRORS]],
        "order": order,
    }


def check_id(value, label, errors):
    """Return the ID if it is valid, otherwise record an error and return None."""
    if isinstance(value, str) and ID_PATTERN.fullmatch(value):
        return value
    errors.append(f"{label} must be 1-64 letters, digits, '-' or '_'")
    return None


def is_whole_number(value):
    # type() instead of isinstance(), because True and False are also ints.
    return type(value) is int


def check_items(items, errors):
    """Check every item and merge repeated products, keeping first-seen order."""
    if not isinstance(items, list) or not items:
        errors.append("items must be a non-empty list")
        return []

    quantities = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"items[{index}] must be an object")
            continue
        product_id = check_id(item.get("productId"), f"items[{index}].productId", errors)
        quantity = item.get("quantity")
        if not is_whole_number(quantity) or quantity < 1:
            errors.append(f"items[{index}].quantity must be a whole number of at least 1")
        elif product_id:
            quantities[product_id] = quantities.get(product_id, 0) + quantity

    if len(quantities) > MAX_PRODUCTS:
        errors.append(f"an order can have at most {MAX_PRODUCTS} different products")
    for product_id, quantity in quantities.items():
        if quantity > MAX_UNITS:
            errors.append(f"product {product_id} has more than {MAX_UNITS} units")

    return [{"productId": product_id, "quantity": quantity}
            for product_id, quantity in quantities.items()]


def check_simulation(simulation, errors):
    """Test controls: return all four fields, using defaults for the missing ones."""
    result = {"temporaryPaymentFailures": 0, **{name: False for name in SIMULATION_FLAGS}}
    if not isinstance(simulation, dict):
        errors.append("simulation must be an object")
        return result

    for name, value in simulation.items():
        if name == "temporaryPaymentFailures":
            valid = is_whole_number(value) and 0 <= value <= 10
        elif name in SIMULATION_FLAGS:
            valid = isinstance(value, bool)
        else:
            # !r escapes odd characters that could not be returned as UTF-8.
            errors.append(f"unknown simulation field {name!r}")
            continue
        if valid:
            result[name] = value
        else:
            errors.append(f"simulation.{name} has a wrong type or value")
    return result
