import json

import pytest
from azure.core.exceptions import ResourceNotFoundError

from activities import validate_order

CONTAINER = "orders"
BLOB = "incoming/order.json"

SAMPLE = {
    "orderId": "ORD-1001",
    "customerId": "CUST-101",
    "items": [{"productId": "P100", "quantity": 2}, {"productId": "P200", "quantity": 1}],
    "paymentMethod": "CREDIT_CARD",
    "deliveryType": "EXPRESS",
}
NO_SIMULATION = {
    "temporaryPaymentFailures": 0,
    "permanentPaymentFailure": False,
    "finalizeFailure": False,
    "notificationFailure": False,
}


def run_bytes(blobs, body, blob=BLOB):
    blobs[CONTAINER, blob] = body
    result = validate_order.run({"container": CONTAINER, "blob": blob})
    json.dumps(result)
    assert set(result) == {"valid", "orderId", "customerId", "errors", "order"}
    return result


def run(blobs, data):
    return run_bytes(blobs, json.dumps(data).encode())


def order_with(**changes):
    return {**SAMPLE, **changes}


def items_of(count):
    return [{"productId": f"P{number}", "quantity": 1} for number in range(count)]


def assert_invalid(result, *fragments):
    assert result["valid"] is False
    assert result["order"] is None
    for fragment in fragments:
        assert any(fragment in error for error in result["errors"]), (fragment, result["errors"])


def test_sample_order(blobs):
    result = run(blobs, SAMPLE)
    assert result == {
        "valid": True,
        "orderId": "ORD-1001",
        "customerId": "CUST-101",
        "errors": [],
        "order": {**SAMPLE, "simulation": NO_SIMULATION},
    }


def test_same_input_gives_same_output(blobs):
    assert run(blobs, SAMPLE) == run(blobs, SAMPLE)


def test_blob_name_is_used_exactly_as_received(blobs):
    result = run_bytes(blobs, json.dumps(SAMPLE).encode(), blob="incoming/a+b%20 c.json")
    assert result["valid"]


def test_storage_error_is_not_an_invalid_order(blobs):
    with pytest.raises(ResourceNotFoundError):
        validate_order.run({"container": CONTAINER, "blob": "incoming/nothing.json"})


@pytest.mark.parametrize("field", ["orderId", "customerId", "items", "paymentMethod", "deliveryType"])
def test_missing_required_field(blobs, field):
    data = dict(SAMPLE)
    del data[field]
    result = run(blobs, data)
    assert_invalid(result, field)
    assert len(result["errors"]) == 1


@pytest.mark.parametrize("body", [
    b"{not json",
    b"",
    b'{"orderId": "\xff"}',
    json.dumps(SAMPLE).encode("utf-16"),
    b"[" * 100_000 + b"]" * 100_000,
    b'{"quantity": ' + b"9" * 5000 + b"}",
    b"[]",
    b'"text"',
    b"null",
])
def test_unusable_file_gives_one_error(blobs, body):
    result = run_bytes(blobs, body)
    assert_invalid(result)
    assert len(result["errors"]) == 1
    assert result["orderId"] is None and result["customerId"] is None


def test_byte_order_mark_is_accepted(blobs):
    assert run_bytes(blobs, b"\xef\xbb\xbf" + json.dumps(SAMPLE).encode())["valid"]


def test_file_size_limit(blobs):
    body = json.dumps(SAMPLE).encode()
    assert run_bytes(blobs, body.ljust(262_144))["valid"]
    result = run_bytes(blobs, body.ljust(262_145))
    assert_invalid(result, "256 KB")
    assert len(result["errors"]) == 1


@pytest.mark.parametrize("value", ["", "a" * 65, "ORD 1", "ORD#1", "ORD-1\n", "Ö1", 5, None, ["a"]])
def test_bad_ids(blobs, value):
    result = run(blobs, order_with(orderId=value))
    assert_invalid(result, "orderId")
    assert result["orderId"] is None
    assert result["customerId"] == "CUST-101"

    result = run(blobs, order_with(customerId=value))
    assert_invalid(result, "customerId")
    assert result["customerId"] is None

    result = run(blobs, order_with(items=[{"productId": value, "quantity": 1}]))
    assert_invalid(result, "items[0].productId")


def test_longest_id(blobs):
    assert run(blobs, order_with(orderId="a" * 64))["valid"]


@pytest.mark.parametrize("items", [None, [], {}, "P100"])
def test_bad_items(blobs, items):
    assert_invalid(run(blobs, order_with(items=items)), "items must be")


def test_item_that_is_not_an_object(blobs):
    assert_invalid(run(blobs, order_with(items=["P100"])), "items[0] must be an object")


@pytest.mark.parametrize("quantity", [0, -1, True, 2.0, 1.5, "2", None, [1]])
def test_bad_quantity(blobs, quantity):
    result = run(blobs, order_with(items=[{"productId": "P100", "quantity": quantity}]))
    assert_invalid(result, "quantity")


def test_repeated_products_are_merged_in_first_seen_order(blobs):
    items = [{"productId": p, "quantity": q} for p, q in [("P2", 1), ("P1", 2), ("P2", 3)]]
    result = run(blobs, order_with(items=items))
    assert result["order"]["items"] == [
        {"productId": "P2", "quantity": 4},
        {"productId": "P1", "quantity": 2},
    ]


def test_product_count_limit(blobs):
    assert run(blobs, order_with(items=items_of(25)))["valid"]
    assert_invalid(run(blobs, order_with(items=items_of(26))), "at most 25")
    # 26 lines but only 25 products after merging.
    assert run(blobs, order_with(items=items_of(25) + items_of(1)))["valid"]


@pytest.mark.parametrize("quantities, valid", [
    ([1000], True),
    ([1001], False),
    ([600, 400], True),
    ([600, 401], False),
])
def test_unit_limit(blobs, quantities, valid):
    items = [{"productId": "P100", "quantity": q} for q in quantities]
    assert run(blobs, order_with(items=items))["valid"] is valid


@pytest.mark.parametrize("field", ["paymentMethod", "deliveryType"])
@pytest.mark.parametrize("value", ["CASH", "express", None, 1, [], {}])
def test_bad_choice(blobs, field, value):
    assert_invalid(run(blobs, order_with(**{field: value})), field)


@pytest.mark.parametrize("method", ["CREDIT_CARD", "DEBIT_CARD", "BANK_TRANSFER"])
def test_payment_methods(blobs, method):
    assert run(blobs, order_with(paymentMethod=method, deliveryType="STANDARD"))["valid"]


def test_simulation_is_filled_with_defaults(blobs):
    result = run(blobs, order_with(simulation={"temporaryPaymentFailures": 10, "finalizeFailure": True}))
    assert result["order"]["simulation"] == {
        **NO_SIMULATION, "temporaryPaymentFailures": 10, "finalizeFailure": True,
    }


@pytest.mark.parametrize("simulation", [
    None,
    [],
    "yes",
    {"temporaryPaymentFailures": -1},
    {"temporaryPaymentFailures": 11},
    {"temporaryPaymentFailures": True},
    {"temporaryPaymentFailures": 2.0},
    {"permanentPaymentFailure": 1},
    {"finalizeFailure": "true"},
    {"notificationFailure": None},
    {"somethingElse": True},
])
def test_bad_simulation(blobs, simulation):
    assert_invalid(run(blobs, order_with(simulation=simulation)), "simulation")


def test_unknown_fields_are_ignored(blobs):
    items = [{"productId": "P100", "quantity": 1, "unitPrice": "0.01"}]
    result = run(blobs, order_with(items=items, total="0.01"))
    assert result["order"]["items"] == [{"productId": "P100", "quantity": 1}]
    assert "total" not in result["order"]


def test_all_errors_are_collected_and_order_id_is_kept(blobs):
    result = run(blobs, order_with(items=[{"productId": "P 1", "quantity": 0}], paymentMethod="CASH",
                                 deliveryType="DRONE", customerId=None))
    assert_invalid(result, "customerId", "productId", "quantity", "paymentMethod", "deliveryType")
    assert result["orderId"] == "ORD-1001"
    assert result["customerId"] is None


def test_errors_are_limited(blobs):
    result = run(blobs, order_with(items=[1] * 100, simulation={"x" * 500: 1}))
    assert len(result["errors"]) == 20
    result = run(blobs, order_with(simulation={"x" * 500: 1}))
    assert len(result["errors"][0]) == 200


def test_odd_characters_in_errors_can_be_encoded(blobs):
    result = run(blobs, order_with(simulation={"\ud800": 1}))
    json.dumps(result, ensure_ascii=False).encode("utf-8")
