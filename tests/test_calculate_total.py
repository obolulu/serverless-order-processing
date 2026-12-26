import json

import pytest

from activities import calculate_total


def priced(product_id, quantity, unit_price):
    """An item as check_product returns it."""
    return {"productId": product_id, "name": f"Product {product_id}", "quantity": quantity,
            "unitPrice": unit_price, "available": True, "reason": None}


def run(items, delivery_type="STANDARD"):
    result = calculate_total.run({"items": items, "deliveryType": delivery_type})
    json.dumps(result)
    return result


def totals(subtotal, discount, delivery_charge, total_amount):
    return {"subtotal": subtotal, "discount": discount,
            "deliveryCharge": delivery_charge, "totalAmount": total_amount}


def test_sample_order():
    result = run([priced("P100", 2, "25.00"), priced("P200", 1, "89.90")], "EXPRESS")
    assert result == {
        "items": [
            {"productId": "P100", "name": "Product P100", "quantity": 2,
             "unitPrice": "25.00", "lineTotal": "50.00"},
            {"productId": "P200", "name": "Product P200", "quantity": 1,
             "unitPrice": "89.90", "lineTotal": "89.90"},
        ],
        "totals": totals("139.90", "0.00", "15.00", "154.90"),
    }


@pytest.mark.parametrize("price, delivery, expected", [
    ("499.99", "STANDARD", totals("499.99", "0.00", "0.00", "499.99")),
    ("500.00", "STANDARD", totals("500.00", "0.00", "0.00", "500.00")),
    ("500.01", "STANDARD", totals("500.01", "50.00", "0.00", "450.01")),
    # 50.005 rounds up, not to the even 50.00.
    ("500.05", "STANDARD", totals("500.05", "50.01", "0.00", "450.04")),
    ("600.00", "EXPRESS", totals("600.00", "60.00", "15.00", "555.00")),
    # Delivery does not count towards the threshold.
    ("490.00", "EXPRESS", totals("490.00", "0.00", "15.00", "505.00")),
])
def test_discount_and_delivery(price, delivery, expected):
    assert run([priced("P1", 1, price)], delivery)["totals"] == expected


def test_threshold_applies_to_the_whole_subtotal():
    result = run([priced("P1", 3, "100.00"), priced("P2", 1, "200.01")])
    assert result["totals"] == totals("500.01", "50.00", "0.00", "450.01")


def test_many_small_prices_add_exactly():
    result = run([priced("P1", 3, "0.10"), priced("P2", 1, "0.20")])
    assert result["totals"]["subtotal"] == "0.50"


def test_same_input_gives_same_output():
    items = [priced("P100", 2, "25.00")]
    assert run(items, "EXPRESS") == run(items, "EXPRESS")
