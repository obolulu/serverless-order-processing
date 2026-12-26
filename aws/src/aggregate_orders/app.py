"""Count the orders processed in the 24 hours before the scheduled report time."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from order_common import log, money_text, table

INDEX_NAME = "processedDate-processedAt-index"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def lambda_handler(event, context):
    start, end = report_period(event["scheduledTime"])
    orders = processed_orders(start, end)

    statuses = [order["status"] for order in orders]
    successful = statuses.count("CONFIRMED")
    rejected = statuses.count("REJECTED")
    revenue = sum(
        (order["totalAmount"] for order in orders if order["status"] == "CONFIRMED"), Decimal(0)
    )
    result = {
        "periodStart": start.strftime(TIME_FORMAT),
        "periodEnd": end.strftime(TIME_FORMAT),
        "totalProcessed": successful + rejected,
        "successful": successful,
        "rejected": rejected,
        "technicalFailures": statuses.count("FAILED"),
        "totalRevenue": money_text(revenue),
    }
    log("Orders aggregated", **result)
    return result


def report_period(scheduled_time):
    """Return (start, end) in UTC, in whole seconds like the stored times."""
    scheduled = datetime.fromisoformat(scheduled_time)
    if scheduled.tzinfo is None:
        raise ValueError(f"scheduledTime needs a time zone: {scheduled_time}")
    end = scheduled.astimezone(timezone.utc).replace(microsecond=0)
    return end - timedelta(hours=24), end


def processed_orders(start, end):
    """Status and total of every order with start <= processedAt < end."""
    # BETWEEN includes both ends, so stop one second early; the next report starts at `end`.
    last = end - timedelta(seconds=1)
    orders = []
    # The index is partitioned by date, and the period can touch two dates.
    for date in sorted({start.date(), last.date()}):
        query = {
            "IndexName": INDEX_NAME,
            "KeyConditionExpression": "processedDate = :date AND processedAt BETWEEN :start AND :last",
            "ProjectionExpression": "#status, totalAmount",
            # "status" is a reserved word in DynamoDB.
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":date": date.isoformat(),
                ":start": start.strftime(TIME_FORMAT),
                ":last": last.strftime(TIME_FORMAT),
            },
        }
        while True:
            page = table("ORDERS_TABLE").query(**query)
            orders += page["Items"]
            if "LastEvaluatedKey" not in page:
                break
            query["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return orders
