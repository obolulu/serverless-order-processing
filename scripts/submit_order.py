"""Upload order files to the deployed orders container, which starts the order workflow.

    python scripts/submit_order.py --account <data storage account> [--order-id <id>] <file> [<file> ...]

Several files are uploaded one after another without a pause. --order-id replaces
the orderId of a single file, so that a test can be repeated.
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from azure.core.exceptions import AzureError
from azure.storage.blob import BlobServiceClient, ContentSettings

CONTAINER = "orders"


def read_files(paths):
    """Return [(path, bytes)]. All files are read before anything is uploaded."""
    files = []
    for path in map(Path, paths):
        try:
            files.append((path, path.read_bytes()))
        except OSError as error:
            sys.exit(f"Cannot read {path}: {error.strerror}. Nothing was uploaded.")
    return files


def replace_order_id(path, body, order_id):
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        sys.exit(f"--order-id needs a file with a JSON object, and {path} is not one. Nothing was uploaded.")
    data["orderId"] = order_id
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def blob_service(account):
    from azure.identity import AzureCliCredential

    return BlobServiceClient(f"https://{account}.blob.core.windows.net", credential=AzureCliCredential())


def upload(service, account, files):
    for path, body in files:
        uploaded_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"incoming/{path.stem}-{uploaded_at}.json"
        service.get_blob_client(CONTAINER, name).upload_blob(
            body, overwrite=True, content_settings=ContentSettings(content_type="application/json")
        )
        print(f"Uploaded {path} to {account}/{CONTAINER}/{name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Upload order files to the orders container.")
    parser.add_argument("--account", required=True, help="name of the data storage account")
    parser.add_argument("--order-id", help="replace the orderId (one file only)")
    parser.add_argument("files", nargs="+", metavar="file")
    args = parser.parse_args(argv)

    if not re.fullmatch(r"[a-z0-9]{3,24}", args.account):
        sys.exit("--account is the storage account name only (3-24 lowercase letters and digits).")
    if args.order_id is not None and len(args.files) > 1:
        sys.exit("--order-id works with one file only. Nothing was uploaded.")
    files = read_files(args.files)
    if args.order_id is not None:
        path, body = files[0]
        files = [(path, replace_order_id(path, body, args.order_id))]

    try:
        upload(blob_service(args.account), args.account, files)
    except AzureError as error:
        sys.exit(f"Upload failed: {error}")


if __name__ == "__main__":
    main()
