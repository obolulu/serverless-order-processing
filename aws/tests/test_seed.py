import importlib.util
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed.py"
spec = importlib.util.spec_from_file_location("seed", SCRIPT)
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)

OUTPUTS = {"CustomersTableName": "Customers", "ProductsTableName": "Products"}


class FakeCloudFormation:
    def __init__(self, outputs):
        self.outputs = outputs
        self.asked_for = None

    def describe_stacks(self, StackName):
        self.asked_for = StackName
        outputs = [{"OutputKey": k, "OutputValue": v} for k, v in self.outputs.items()]
        return {"Stacks": [{"Outputs": outputs}]}


def run_seed():
    seed.seed(boto3.resource("dynamodb"), "Customers", "Products")


def rows(table, key):
    return sorted(table.scan()["Items"], key=lambda row: row[key])


def test_writes_rows_with_decimal_prices(aws):
    run_seed()

    assert [r["eligibilityStatus"] for r in rows(aws.customers, "customerId")] == ["ELIGIBLE", "ELIGIBLE", "BLOCKED"]
    products = rows(aws.products, "productId")
    assert [r["unitPrice"] for r in products] == [Decimal("25.00"), Decimal("89.90"), Decimal("320.00"), Decimal("150.00")]
    assert all(isinstance(r["unitPrice"], Decimal) for r in products)
    assert [r["availableQuantity"] for r in products] == [100, 50, 20, 1]
    assert [r["reservedQuantity"] for r in products] == [0, 0, 0, 0]


def test_seeding_twice_gives_the_same_rows(aws):
    run_seed()
    first = rows(aws.customers, "customerId"), rows(aws.products, "productId")
    run_seed()

    assert (rows(aws.customers, "customerId"), rows(aws.products, "productId")) == first


def test_seeding_again_resets_stock_and_price(aws):
    run_seed()
    aws.products.update_item(
        Key={"productId": "P400"},
        UpdateExpression="SET availableQuantity = :a, reservedQuantity = :r, unitPrice = :p",
        ExpressionAttributeValues={":a": 0, ":r": 1, ":p": Decimal("1.00")},
    )
    run_seed()

    product = aws.products.get_item(Key={"productId": "P400"})["Item"]
    assert (product["availableQuantity"], product["reservedQuantity"], product["unitPrice"]) == (1, 0, Decimal("150.00"))


def test_leaves_orders_and_payments_alone(aws):
    aws.orders.put_item(Item={"orderId": "ORD-1"})
    aws.payments.put_item(Item={"orderId": "ORD-1"})
    run_seed()

    assert aws.orders.scan()["Items"] == [{"orderId": "ORD-1"}]
    assert aws.payments.scan()["Items"] == [{"orderId": "ORD-1"}]


def test_table_names_come_from_stack_outputs():
    cloudformation = FakeCloudFormation({**OUTPUTS, "OrdersTableName": "Orders"})

    assert seed.table_names(cloudformation, "my-stack") == ("Customers", "Products")
    assert cloudformation.asked_for == "my-stack"


@pytest.mark.parametrize("missing", sorted(OUTPUTS))
def test_missing_output_gives_clear_error(missing):
    outputs = {k: v for k, v in OUTPUTS.items() if k != missing}

    with pytest.raises(SystemExit) as error:
        seed.table_names(FakeCloudFormation(outputs), "my-stack")

    assert "my-stack" in str(error.value.code) and missing in str(error.value.code)


def test_aws_error_exits_with_message(aws, monkeypatch):
    def fail(cloudformation, stack_name):
        raise ClientError({"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}, "DescribeStacks")

    monkeypatch.setattr(seed, "table_names", fail)

    with pytest.raises(SystemExit) as error:
        seed.main(["--stack-name", "nope"])

    assert "Stack does not exist" in str(error.value.code)


def test_data_files_hold_exactly_the_test_data():
    customers = seed.load_rows("customers.json")
    products = seed.load_rows("products.json")

    assert [(c["customerId"], c["eligibilityStatus"]) for c in customers] == [
        ("CUST-101", "ELIGIBLE"),
        ("CUST-102", "ELIGIBLE"),
        ("CUST-103", "BLOCKED"),
    ]
    assert all(set(c) == {"customerId", "name", "eligibilityStatus"} and c["name"] for c in customers)
    assert [tuple(p.values()) for p in products] == [
        ("P100", "Wireless Mouse", "25.00", 100, 0),
        ("P200", "Mechanical Keyboard", "89.90", 50, 0),
        ("P300", "27-inch Monitor", "320.00", 20, 0),
        ("P400", "Limited Edition Headset", "150.00", 1, 0),
    ]
