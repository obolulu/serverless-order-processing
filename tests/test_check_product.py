import json

import pytest

from activities import check_product
from helpers import add_product


def check(quantity):
    return json.loads(json.dumps(check_product.run({"productId": "P100", "quantity": quantity})))


@pytest.mark.parametrize("quantity", [1, 10])
def test_enough_stock(database, quantity):
    add_product(price="25.5", available=10)

    assert check(quantity) == {
        "productId": "P100",
        "name": "Test Product",
        "quantity": quantity,
        "unitPrice": "25.50",
        "available": True,
        "reason": None,
    }


def test_not_enough_stock(database):
    add_product(available=10)

    assert check(11) == {
        "productId": "P100",
        "name": "Test Product",
        "quantity": 11,
        "unitPrice": "25.00",
        "available": False,
        "reason": "INSUFFICIENT_STOCK",
    }


def test_held_stock_is_not_available(database):
    add_product(available=1, reserved=9)

    assert check(2)["reason"] == "INSUFFICIENT_STOCK"


def test_missing_product(database):
    assert check(1) == {
        "productId": "P100",
        "name": None,
        "quantity": 1,
        "unitPrice": None,
        "available": False,
        "reason": "PRODUCT_NOT_FOUND",
    }
