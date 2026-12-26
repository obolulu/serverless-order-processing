import json
import os
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

import order_common
from helpers import add_order, add_product

LAYER = Path(__file__).parents[1] / "layer" / "python"


@pytest.mark.parametrize(
    "value, expected",
    [("0.005", "0.01"), ("2.675", "2.68"), ("0.004", "0.00"), (7, "7.00"), (Decimal("10.125"), "10.13")],
)
def test_money_rounds_half_up_to_cents(value, expected):
    result = order_common.money(value)
    assert isinstance(result, Decimal)
    assert str(result) == expected


@pytest.mark.parametrize("value", [1.5, True, None])
def test_money_rejects_other_types(value):
    with pytest.raises(TypeError):
        order_common.money(value)


@pytest.mark.parametrize(
    "value, expected",
    [(Decimal("1000"), "1000.00"), (Decimal("1E+3"), "1000.00"), ("15", "15.00"), (0, "0.00")],
)
def test_money_text_has_two_decimals(value, expected):
    assert order_common.money_text(value) == expected


def test_now_text_format():
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", order_common.now_text())


def test_error_classes_are_direct_exceptions():
    for name in (
        "TemporaryPaymentError",
        "PermanentPaymentError",
        "NotificationError",
        "FinalizeError",
        "OrderStateError",
    ):
        assert getattr(order_common, name).__bases__ == (Exception,)


def test_get_order_missing_and_found(aws):
    assert order_common.get_order("ORD-1") is None
    add_order(aws)
    assert order_common.get_order("ORD-1")["executionName"] == "exec-1"


def reserve_actions():
    """Claim the stock of an order and take 2 units, each only once."""
    return [
        {
            "Put": {
                "TableName": "OrderItems",
                "Item": {"orderId": "ORD-1", "productId": "P100", "lineTotal": Decimal("50.00")},
            }
        },
        {
            "Update": {
                "TableName": "Orders",
                "Key": {"orderId": "ORD-1"},
                "UpdateExpression": "SET inventoryStatus = :reserved",
                "ConditionExpression": "inventoryStatus = :none",
                "ExpressionAttributeValues": {":reserved": "RESERVED", ":none": "NONE"},
            }
        },
        {
            "Update": {
                "TableName": "Products",
                "Key": {"productId": "P100"},
                "UpdateExpression": "SET availableQuantity = availableQuantity - :q",
                "ConditionExpression": "availableQuantity >= :q",
                "ExpressionAttributeValues": {":q": 2},
            }
        },
    ]


def available(aws):
    return aws.products.get_item(Key={"productId": "P100"})["Item"]["availableQuantity"]


def test_transact_writes_plain_python_values(aws):
    add_order(aws)
    add_product(aws, available=10)
    order_common.transact(reserve_actions())

    saved = aws.order_items.get_item(Key={"orderId": "ORD-1", "productId": "P100"})["Item"]
    assert saved["lineTotal"] == Decimal("50.00")
    assert order_common.get_order("ORD-1")["inventoryStatus"] == "RESERVED"
    assert available(aws) == 8


def test_failed_condition_cancels_everything(aws):
    add_order(aws)
    add_product(aws, available=1)
    with pytest.raises(ClientError) as raised:
        order_common.transact(reserve_actions())

    assert type(raised.value).__name__ == "TransactionCanceledException"
    assert order_common.cancellation_codes(raised.value) == ["None", "None", "ConditionalCheckFailed"]
    assert "Item" not in aws.order_items.get_item(Key={"orderId": "ORD-1", "productId": "P100"})
    assert order_common.get_order("ORD-1")["inventoryStatus"] == "NONE"
    assert available(aws) == 1


def test_retried_transaction_changes_data_once(aws):
    add_order(aws)
    add_product(aws, available=10)
    order_common.transact(reserve_actions())
    with pytest.raises(ClientError) as raised:
        order_common.transact(reserve_actions())

    assert order_common.cancellation_codes(raised.value) == ["None", "ConditionalCheckFailed", "None"]
    assert available(aws) == 8


def test_log_prints_one_json_line(capsys):
    order_common.log("priced", orderId="ORD-1", total=Decimal("154.90"), reason=None)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "message": "priced",
        "orderId": "ORD-1",
        "total": "154.90",
        "reason": None,
    }


def test_import_needs_no_region_or_credentials(tmp_path):
    env = {name: value for name, value in os.environ.items() if not name.startswith("AWS_")}
    env.update(
        PYTHONPATH=str(LAYER),
        AWS_CONFIG_FILE=str(tmp_path / "none"),
        AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "none"),
    )
    code = "import order_common; assert order_common.dynamodb.cache_info().currsize == 0"
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
