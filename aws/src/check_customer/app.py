"""Check that the customer exists and is allowed to order."""

from order_common import log, table


def lambda_handler(event, context):
    customer_id = event["customerId"]
    response = table("CUSTOMERS_TABLE").get_item(Key={"customerId": customer_id}, ConsistentRead=True)
    customer = response.get("Item")

    if customer is None:
        reason = "CUSTOMER_NOT_FOUND"
    elif customer.get("eligibilityStatus") != "ELIGIBLE":
        reason = "CUSTOMER_BLOCKED"
    else:
        reason = None

    log("Customer checked", customerId=customer_id, reason=reason)
    return {"customerId": customer_id, "eligible": reason is None, "reason": reason}
