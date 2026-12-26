"""Save the report as a JSON file in the reports bucket."""

import json
import os
from functools import lru_cache

import boto3

from order_common import log, now_text

SUMMARY_FIELDS = (
    "periodStart",
    "periodEnd",
    "totalProcessed",
    "successful",
    "rejected",
    "technicalFailures",
    "totalRevenue",
)


@lru_cache
def s3_client():
    return boto3.client("s3")


def lambda_handler(event, context):
    summary = event["summary"]
    report = {
        "generatedAt": now_text(),
        **{name: summary[name] for name in SUMMARY_FIELDS},
        "note": event["note"],
    }

    # Named after the period, not the clock, so a retry replaces the same file.
    end = summary["periodEnd"]
    bucket = os.environ["REPORTS_BUCKET"]
    key = f"reports/{end[:10]}/report-{end.replace(':', '-')}.json"
    s3_client().put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(report, indent=2).encode("utf-8"),
        ContentType="application/json",
    )

    log("Report written", bucket=bucket, key=key)
    return {"bucket": bucket, "key": key}
