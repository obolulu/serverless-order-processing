"""Upload order files to the deployed orders bucket, which starts the order workflow.

    python scripts/submit_order.py --stack-name <name> [--region <region>] [--order-id <id>] <file> [<file> ...]

Several files are uploaded one after another without a pause. --order-id replaces
the orderId of a single file, so that a test can be repeated.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError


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


def bucket_name(cloudformation, stack_name):
    stack = cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    if "OrdersBucketName" not in outputs:
        sys.exit(f"Stack {stack_name} has no output OrdersBucketName. Is it deployed from template.yaml?")
    return outputs["OrdersBucketName"]


def upload(s3, bucket, files):
    for path, body in files:
        uploaded_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        key = f"incoming/{path.stem}-{uploaded_at}.json"
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
        print(f"Uploaded {path} to s3://{bucket}/{key}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Upload order files to the orders bucket.")
    parser.add_argument("--stack-name", required=True)
    parser.add_argument("--region")
    parser.add_argument("--order-id", help="replace the orderId (one file only)")
    parser.add_argument("files", nargs="+", metavar="file")
    args = parser.parse_args(argv)

    if args.order_id is not None and len(args.files) > 1:
        sys.exit("--order-id works with one file only. Nothing was uploaded.")
    files = read_files(args.files)
    if args.order_id is not None:
        path, body = files[0]
        files = [(path, replace_order_id(path, body, args.order_id))]

    try:
        session = boto3.Session(region_name=args.region)
        bucket = bucket_name(session.client("cloudformation"), args.stack_name)
        upload(session.client("s3"), bucket, files)
    except (BotoCoreError, ClientError) as error:
        sys.exit(f"Upload failed: {error}")


if __name__ == "__main__":
    main()
