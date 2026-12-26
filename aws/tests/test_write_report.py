import json

from write_report import app

SUMMARY = {
    "periodStart": "2026-12-22T20:00:00Z",
    "periodEnd": "2026-12-23T20:00:00Z",
    "totalProcessed": 7,
    "successful": 3,
    "rejected": 4,
    "technicalFailures": 1,
    "totalRevenue": "874.31",
}
KEY = "reports/2026-12-23/report-2026-12-23T20-00-00Z.json"


def saved_report(s3):
    response = s3.get_object(Bucket="reports-bucket", Key=KEY)
    return response["ContentType"], response["Body"].read().decode("utf-8")


def test_writes_the_report_under_a_name_from_the_period_end(aws, monkeypatch):
    monkeypatch.setattr(app, "now_text", lambda: "2026-12-23T20:00:04Z")

    result = app.lambda_handler({"summary": SUMMARY, "note": None}, None)

    assert result == {"bucket": "reports-bucket", "key": KEY}
    content_type, text = saved_report(aws.s3)
    assert content_type == "application/json"
    expected = {"generatedAt": "2026-12-23T20:00:04Z", **SUMMARY, "note": None}
    # Comparing the text also checks the key order and the indentation.
    assert text == json.dumps(expected, indent=2)


def test_writing_twice_leaves_one_file(aws):
    app.lambda_handler({"summary": SUMMARY, "note": None}, None)
    app.lambda_handler({"summary": SUMMARY, "note": None}, None)

    listed = aws.s3.list_objects_v2(Bucket="reports-bucket")["Contents"]
    assert [item["Key"] for item in listed] == [KEY]


def test_keeps_zeros_and_the_note(aws):
    summary = {**SUMMARY, "totalProcessed": 0, "successful": 0, "rejected": 0,
               "technicalFailures": 0, "totalRevenue": "0.00"}
    note = "No orders were processed in this period."

    app.lambda_handler({"summary": summary, "note": note}, None)

    report = json.loads(saved_report(aws.s3)[1])
    assert report["totalProcessed"] == 0
    assert report["totalRevenue"] == "0.00"
    assert report["note"] == note
