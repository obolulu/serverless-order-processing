from datetime import datetime

import pytest

import starter

SUBJECT = "/blobServices/default/containers/orders/blobs/incoming/order.json"


def event(**changes):
    return {"id": "831e1650-001e-001b", "eventType": "Microsoft.Storage.BlobCreated",
            "subject": SUBJECT, "data": {}, **changes}


def test_an_order_file_gives_the_event_id_and_the_blob():
    assert starter.parse_event(event()) == (
        "831e1650-001e-001b", {"container": "orders", "blob": "incoming/order.json"})


def test_sub_folders_and_special_characters_are_kept():
    subject = SUBJECT.replace("order.json", "2026 12/a #1?/sipariş %20.json")

    _, payload = starter.parse_event(event(subject=subject))

    assert payload["blob"] == "incoming/2026 12/a #1?/sipariş %20.json"


@pytest.mark.parametrize("message", [
    None,
    "text",
    [],
    {},
    event(eventType="Microsoft.Storage.BlobDeleted"),
    event(id=None),
    event(id=""),
    event(id=7),
    event(id="a/b"),
    event(id="a\\b"),
    event(id="a#b"),
    event(id="a?b"),
    event(id="a\nb"),
    event(id="x" * 61),
    event(subject=None),
    event(subject=SUBJECT.replace("/orders/", "/reports/")),
    event(subject=SUBJECT.replace("incoming/", "archive/")),
    event(subject=SUBJECT.replace(".json", ".txt")),
])
def test_anything_else_is_ignored(message):
    assert starter.parse_event(message) is None


@pytest.mark.parametrize("now, expected", [
    (datetime(2026, 12, 23, 20, 0, 0), "2026-12-23T20:00:00Z"),
    (datetime(2026, 12, 23, 20, 0, 29, 999999), "2026-12-23T20:00:00Z"),
    (datetime(2026, 12, 23, 19, 59, 30), "2026-12-23T20:00:00Z"),
    (datetime(2026, 12, 23, 20, 0, 30), "2026-12-23T20:01:00Z"),
    (datetime(2026, 12, 31, 23, 59, 59), "2027-01-01T00:00:00Z"),
])
def test_report_time_is_the_nearest_minute(now, expected):
    assert starter.report_time(now) == expected
