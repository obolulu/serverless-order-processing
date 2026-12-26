"""Save the report as a JSON file in the reports container."""

import json

import storage
from common import log, now_utc, time_text

CONTAINER = "reports"
SUMMARY_FIELDS = (
    "periodStart",
    "periodEnd",
    "totalProcessed",
    "successful",
    "rejected",
    "technicalFailures",
    "totalRevenue",
)


def run(event):
    summary = event["summary"]
    report = {
        "generatedAt": time_text(now_utc()),
        **{name: summary[name] for name in SUMMARY_FIELDS},
        "note": event["note"],
    }

    # Named after the period, not the clock, so a retry replaces the same file.
    end = summary["periodEnd"]
    blob = f"{end[:10]}/report-{end.replace(':', '-')}.json"
    data = json.dumps(report, indent=2).encode("utf-8")
    storage.write_blob(CONTAINER, blob, data, "application/json")

    log("Report written", container=CONTAINER, blob=blob)
    return {"container": CONTAINER, "blob": blob}
