"""Code shared by the activities: errors, money, time and logging."""

import json
import logging
import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal


# The workflows match errors on these class names.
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


class DatabaseBusyError(Exception):
    """The database could not do the work right now; retry it."""


class DuplicateKeyError(Exception):
    """A row with this key already exists."""


def money(value):
    # bool is a subclass of int, so it has to be rejected by name.
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise TypeError(f"money needs str, int or Decimal, not {type(value).__name__}")
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_text(value):
    return f"{money(value):f}"


def now_utc():
    # Naive, because DATETIME2 columns hold no time zone.
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def time_text(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message, **fields):
    logging.info(json.dumps({"message": message, **fields}, default=str))


# Only text survives between an activity and the workflow, so the class name goes into it.
def error_text(error):
    return f"error_name={type(error).__name__}; {error}"


def error_name(text):
    match = re.search(r"error_name=(\w+);", str(text))
    return match.group(1) if match else "UnknownError"
