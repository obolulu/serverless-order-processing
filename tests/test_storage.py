import pytest
from azure.core.exceptions import ResourceNotFoundError

import storage


class FakeClient:
    """Stands in for both the service client and the blob client."""

    def __init__(self, size=3):
        self.size = size
        self.downloaded = False
        self.uploaded = None

    def get_blob_client(self, container, blob):
        self.name = (container, blob)
        return self

    def get_blob_properties(self):
        return self

    def download_blob(self):
        self.downloaded = True
        return self

    def readall(self):
        return b"abc"

    def upload_blob(self, data, **options):
        self.uploaded = (data, options)


@pytest.mark.parametrize("size, expected", [(3, b"abc"), (4, None)])
def test_read_blob_checks_size_first(monkeypatch, size, expected):
    fake = FakeClient(size)
    monkeypatch.setattr(storage, "client", lambda: fake)
    assert storage.read_blob("orders", "incoming/a.json", 3) == expected
    assert fake.downloaded == (expected is not None)
    assert fake.name == ("orders", "incoming/a.json")


def test_write_blob_overwrites(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(storage, "client", lambda: fake)
    storage.write_blob("reports", "r.json", b"{}", "application/json")
    data, options = fake.uploaded
    assert data == b"{}" and options["overwrite"] is True
    assert options["content_settings"].content_type == "application/json"


def test_blobs_fixture(blobs):
    storage.write_blob("reports", "r.json", "{}", "application/json")
    assert blobs == {("reports", "r.json"): b"{}"}
    assert storage.read_blob("reports", "r.json", 2) == b"{}"
    assert storage.read_blob("reports", "r.json", 1) is None
    with pytest.raises(ResourceNotFoundError):
        storage.read_blob("reports", "missing", 1)
