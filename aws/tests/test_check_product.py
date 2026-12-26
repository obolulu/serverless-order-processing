import json

import pytest

from check_product import app
from helpers import add_product


def check(quantity):
    result = app.lambda_handler({"productId": "P100", "quantity": quantity}, None)
    return json.loads(json.dumps(result))


@pytest.mark.parametrize("quantity", [1, 10])
def test_enough_stock(aws, quantity):
    add_product(aws, price="25.5", available=10)

    assert check(quantity) == {
        "productId": "P100",
        "name": "Test Product",
        "quantity": quantity,
        "unitPrice": "25.50",
        "available": True,
        "reason": None,
    }


def test_not_enough_stock(aws):
    add_product(aws, available=10)

    assert check(11) == {
        "productId": "P100",
        "name": "Test Product",
        "quantity": 11,
        "unitPrice": "25.00",
        "available": False,
        "reason": "INSUFFICIENT_STOCK",
    }


def test_missing_product(aws):
    assert check(1) == {
        "productId": "P100",
        "name": None,
        "quantity": 1,
        "unitPrice": None,
        "available": False,
        "reason": "PRODUCT_NOT_FOUND",
    }
