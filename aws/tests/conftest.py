"""The `aws` fixture: an in-memory AWS (moto) with the project's tables and buckets."""

from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

import order_common
from validate_order import app as validate_order

REGION = "eu-central-1"


def create_table(resource, name, hash_key, range_key=None, **extra):
    keys = [(hash_key, "HASH")] + ([(range_key, "RANGE")] if range_key else [])
    attributes = [key for key, _ in keys] + extra.pop("index_attributes", [])
    return resource.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": key, "KeyType": kind} for key, kind in keys],
        AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in attributes],
        BillingMode="PAY_PER_REQUEST",
        **extra,
    )


@pytest.fixture
def aws(monkeypatch):
    # Fake credentials, so a test can never reach a real account.
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("CUSTOMERS_TABLE", "Customers")
    monkeypatch.setenv("PRODUCTS_TABLE", "Products")
    monkeypatch.setenv("ORDERS_TABLE", "Orders")
    monkeypatch.setenv("ORDER_ITEMS_TABLE", "OrderItems")
    monkeypatch.setenv("PAYMENTS_TABLE", "Payments")
    monkeypatch.setenv("REPORTS_BUCKET", "reports-bucket")

    # Without this setting moto only pretends to run state machines (see asl_runner.py).
    with mock_aws(config={"stepfunctions": {"execute_state_machine": True}}):
        order_common.dynamodb.cache_clear()
        validate_order.s3_client.cache_clear()
        resource = boto3.resource("dynamodb")
        report_index = {
            "IndexName": "processedDate-processedAt-index",
            "KeySchema": [
                {"AttributeName": "processedDate", "KeyType": "HASH"},
                {"AttributeName": "processedAt", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["status", "totalAmount"]},
        }
        s3 = boto3.client("s3", region_name=REGION)
        for bucket in ("orders-bucket", "reports-bucket"):
            s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": REGION})

        yield SimpleNamespace(
            customers=create_table(resource, "Customers", "customerId"),
            products=create_table(resource, "Products", "productId"),
            orders=create_table(
                resource,
                "Orders",
                "orderId",
                index_attributes=["processedDate", "processedAt"],
                GlobalSecondaryIndexes=[report_index],
            ),
            order_items=create_table(resource, "OrderItems", "orderId", "productId"),
            payments=create_table(resource, "Payments", "orderId"),
            s3=s3,
        )
        order_common.dynamodb.cache_clear()
        validate_order.s3_client.cache_clear()
