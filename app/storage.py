"""Blob Storage access with the app's managed identity."""

import os
from functools import lru_cache


# Created on first use, so importing this file needs no settings or credentials.
@lru_cache
def client():
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobServiceClient

    return BlobServiceClient(os.environ["DATA_STORAGE_URL"], credential=DefaultAzureCredential())


def read_blob(container, blob, max_bytes):
    """Return the content, or None if the blob is larger than max_bytes."""
    blob_client = client().get_blob_client(container, blob)
    # Checked before downloading, so a huge file is never loaded into memory.
    if blob_client.get_blob_properties().size > max_bytes:
        return None
    return blob_client.download_blob().readall()


def write_blob(container, blob, data, content_type):
    from azure.storage.blob import ContentSettings

    client().get_blob_client(container, blob).upload_blob(
        data, overwrite=True, content_settings=ContentSettings(content_type=content_type)
    )
