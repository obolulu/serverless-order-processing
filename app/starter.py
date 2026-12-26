"""What the triggers start: reading storage events and naming report slots."""

import re
from datetime import timedelta

from common import time_text

CONTAINER_PATH = "/blobServices/default/containers/orders/blobs/"
# Characters that fit a storage key. The length leaves room in Orders.executionName (100)
# for the 37 characters the workflow adds.
INSTANCE_ID = re.compile(r"[^/\\#?\x00-\x1f\x7f-\x9f]{1,60}")


def parse_event(event):
    """Return (instance_id, {container, blob}), or None if this is not a new order file."""
    if not isinstance(event, dict) or event.get("eventType") != "Microsoft.Storage.BlobCreated":
        return None
    event_id, subject = event.get("id"), event.get("subject")
    if not isinstance(event_id, str) or not INSTANCE_ID.fullmatch(event_id):
        return None
    if not isinstance(subject, str):
        return None
    if not subject.startswith(CONTAINER_PATH + "incoming/") or not subject.endswith(".json"):
        return None
    return event_id, {"container": "orders", "blob": subject.removeprefix(CONTAINER_PATH)}


def report_time(now):
    """The schedule slot: `now` (UTC) rounded to the nearest minute, as text."""
    return time_text((now + timedelta(seconds=30)).replace(second=0, microsecond=0))
