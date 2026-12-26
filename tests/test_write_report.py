import json
from datetime import datetime

import pytest

from activities import write_report

SUMMARY = {
    "periodStart": "2026-12-22T20:00:00Z",
    "periodEnd": "2026-12-23T20:00:00Z",
    "totalProcessed": 7,
    "successful": 3,
    "rejected": 4,
    "technicalFailures": 1,
    "totalRevenue": "874.31",
}
BLOB = "2026-12-23/report-2026-12-23T20-00-00Z.json"


def test_writes_the_report_under_a_name_from_the_period_end(blobs, monkeypatch):
    monkeypatch.setattr(write_report, "now_utc", lambda: datetime(2026, 12, 23, 20, 0, 4))

    result = write_report.run({"summary": SUMMARY, "note": None})

    assert result == {"container": "reports", "blob": BLOB}
    assert blobs.content_types["reports", BLOB] == "application/json"
    expected = {"generatedAt": "2026-12-23T20:00:04Z", **SUMMARY, "note": None}
    # Comparing the text also checks the key order and the indentation.
    assert blobs["reports", BLOB].decode("utf-8") == json.dumps(expected, indent=2)


def test_writing_twice_leaves_one_file(blobs):
    write_report.run({"summary": SUMMARY, "note": None})
    write_report.run({"summary": SUMMARY, "note": None})

    assert list(blobs) == [("reports", BLOB)]


def test_keeps_zeros_and_the_note(blobs):
    summary = {**SUMMARY, "totalProcessed": 0, "successful": 0, "rejected": 0,
               "technicalFailures": 0, "totalRevenue": "0.00"}
    note = "No orders were processed in this period."

    write_report.run({"summary": summary, "note": note})

    report = json.loads(blobs["reports", BLOB])
    assert report["totalProcessed"] == 0
    assert report["totalRevenue"] == "0.00"
    assert report["note"] == note


def test_a_summary_with_a_missing_field_is_not_written(blobs):
    with pytest.raises(KeyError):
        write_report.run({"summary": {"periodEnd": SUMMARY["periodEnd"]}, "note": None})

    assert not blobs
