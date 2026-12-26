"""Code shared by the order Lambdas, deployed as a Lambda layer."""

import json
import os
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache

import boto3


# Step Functions matches errors on these class names.
class TemporaryPaymentError(Exception):
    """Payment failed for now; retry it."""


class PermanentPaymentError(Exception):
    """Payment was declined; do not retry."""


class NotificationError(Exception):
    """Simulated notification failure."""


class FinalizeError(Exception):
    """Simulated finalize failure."""


class OrderStateError(Exception):
    """The order or payment is not in a state that allows this step; do not retry."""


# Created on first use, so importing this file needs no region or credentials.
@lru_cache
def dynamodb():
    return boto3.resource("dynamodb")


def table(env_name):
    return dynamodb().Table(os.environ[env_name])


def transact(actions):
    # The resource's client accepts plain Python values, unlike boto3.client().
    return dynamodb().meta.client.transact_write_items(TransactItems=actions)


def cancellation_codes(error):
    """One code per action, in order; "None" means that action was not the problem."""
    return [reason["Code"] for reason in error.response["CancellationReasons"]]


def get_order(order_id):
    response = table("ORDERS_TABLE").get_item(Key={"orderId": order_id}, ConsistentRead=True)
    return response.get("Item")


def money(value):
    # bool is a subclass of int, so it has to be rejected by name.
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise TypeError(f"money needs str, int or Decimal, not {type(value).__name__}")
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_text(value):
    return f"{money(value):f}"


def now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message, **fields):
    print(json.dumps({"message": message, **fields}, default=str))
