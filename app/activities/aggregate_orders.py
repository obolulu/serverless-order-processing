"""Count the orders processed in the 24 hours before the scheduled report time."""

from datetime import datetime, timedelta, timezone

import db
from common import log, money_text, time_text


def run(event):
    start, end = report_period(event["scheduledTime"])
    with db.transaction() as cursor:
        rows = db.fetch_all(
            cursor,
            "SELECT status, COUNT(*) AS orderCount, SUM(totalAmount) AS amount FROM Orders "
            "WHERE processedAt >= ? AND processedAt < ? GROUP BY status",
            start,
            end,
        )
    counts = {row["status"]: row["orderCount"] for row in rows}
    amounts = {row["status"]: row["amount"] for row in rows}

    successful = counts.get("CONFIRMED", 0)
    rejected = counts.get("REJECTED", 0)
    result = {
        "periodStart": time_text(start),
        "periodEnd": time_text(end),
        "totalProcessed": successful + rejected,
        "successful": successful,
        "rejected": rejected,
        "technicalFailures": counts.get("FAILED", 0),
        "totalRevenue": money_text(amounts.get("CONFIRMED") or 0),
    }
    log("Orders aggregated", **result)
    return result


def report_period(scheduled_time):
    """Return (start, end) as naive UTC in whole seconds, like the stored times."""
    scheduled = datetime.fromisoformat(scheduled_time)
    if scheduled.tzinfo is None:
        raise ValueError(f"scheduledTime needs a time zone: {scheduled_time}")
    end = scheduled.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    return end - timedelta(hours=24), end
