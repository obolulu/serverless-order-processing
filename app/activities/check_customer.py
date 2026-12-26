"""Check that the customer exists and is allowed to order."""

import db
from common import log


def run(event):
    customer_id = event["customerId"]
    with db.transaction() as cursor:
        customer = db.fetch_one(
            cursor, "SELECT eligibilityStatus FROM Customers WHERE customerId = ?", customer_id)

    if customer is None:
        reason = "CUSTOMER_NOT_FOUND"
    elif customer["eligibilityStatus"] != "ELIGIBLE":
        reason = "CUSTOMER_BLOCKED"
    else:
        reason = None

    log("Customer checked", customerId=customer_id, reason=reason)
    return {"customerId": customer_id, "eligible": reason is None, "reason": reason}
