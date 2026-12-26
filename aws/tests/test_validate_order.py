import io
import json

import pytest
from botocore.exceptions import ClientError

from validate_order import app

BUCKET = "orders-bucket"
KEY = "incoming/order.json"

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


@pytest.fixture(autouse=True)
def fresh_client():
    app.s3_client.cache_clear()
    yield
    app.s3_client.cache_clear()


def run_bytes(aws, body, key=KEY):
    aws.s3.put_object(Bucket=BUCKET, Key=key, Body=body)
    result = app.lambda_handler({"bucket": BUCKET, "key": key}, None)
    json.dumps(result)
    assert set(result) == {"valid", "orderId", "customerId", "errors", "order"}
    return result


def run(aws, data):
    return run_bytes(aws, json.dumps(data).encode())


def order_with(**changes):
    return {**SAMPLE, **changes}


def items_of(count):
    return [{"productId": f"P{number}", "quantity": 1} for number in range(count)]


def assert_invalid(result, *fragments):
    assert result["valid"] is False
    assert result["order"] is None
    for fragment in fragments:
        assert any(fragment in error for error in result["errors"]), (fragment, result["errors"])


def test_sample_order(aws):
    result = run(aws, SAMPLE)
    assert result == {
        "valid": True,
        "orderId": "ORD-1001",
        "customerId": "CUST-101",
        "errors": [],
        "order": {**SAMPLE, "simulation": NO_SIMULATION},
    }


def test_same_input_gives_same_output(aws):
    assert run(aws, SAMPLE) == run(aws, SAMPLE)


def test_key_is_used_exactly_as_received(aws):
    result = run_bytes(aws, json.dumps(SAMPLE).encode(), key="incoming/a+b%20 c.json")
    assert result["valid"]


def test_missing_key_raises(aws):
    with pytest.raises(ClientError) as error:
        app.lambda_handler({"bucket": BUCKET, "key": "incoming/nothing.json"}, None)
    assert error.value.response["Error"]["Code"] == "NoSuchKey"


@pytest.mark.parametrize("field", ["orderId", "customerId", "items", "paymentMethod", "deliveryType"])
def test_missing_required_field(aws, field):
    data = dict(SAMPLE)
    del data[field]
    result = run(aws, data)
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
def test_unusable_file_gives_one_error(aws, body):
    result = run_bytes(aws, body)
    assert_invalid(result)
    assert len(result["errors"]) == 1
    assert result["orderId"] is None and result["customerId"] is None


def test_byte_order_mark_is_accepted(aws):
    assert run_bytes(aws, b"\xef\xbb\xbf" + json.dumps(SAMPLE).encode())["valid"]


def test_file_size_limit(aws):
    body = json.dumps(SAMPLE).encode()
    assert run_bytes(aws, body.ljust(262_144))["valid"]
    result = run_bytes(aws, body.ljust(262_145))
    assert_invalid(result, "256 KB")
    assert len(result["errors"]) == 1


def test_oversize_file_is_not_read(monkeypatch):
    class Body(io.BytesIO):
        def read(self, *args):
            raise AssertionError("body was read")

    class Client:
        def get_object(self, **kwargs):
            return {"ContentLength": 262_145, "Body": Body()}

    monkeypatch.setattr(app, "s3_client", Client)
    assert_invalid(app.lambda_handler({"bucket": BUCKET, "key": KEY}, None), "256 KB")


@pytest.mark.parametrize("value", ["", "a" * 65, "ORD 1", "ORD#1", "ORD-1\n", "Ö1", 5, None, ["a"]])
def test_bad_ids(aws, value):
    result = run(aws, order_with(orderId=value))
    assert_invalid(result, "orderId")
    assert result["orderId"] is None
    assert result["customerId"] == "CUST-101"

    result = run(aws, order_with(customerId=value))
    assert_invalid(result, "customerId")
    assert result["customerId"] is None

    result = run(aws, order_with(items=[{"productId": value, "quantity": 1}]))
    assert_invalid(result, "items[0].productId")


def test_longest_id(aws):
    assert run(aws, order_with(orderId="a" * 64))["valid"]


@pytest.mark.parametrize("items", [None, [], {}, "P100"])
def test_bad_items(aws, items):
    assert_invalid(run(aws, order_with(items=items)), "items must be")


def test_item_that_is_not_an_object(aws):
    assert_invalid(run(aws, order_with(items=["P100"])), "items[0] must be an object")


@pytest.mark.parametrize("quantity", [0, -1, True, 2.0, 1.5, "2", None, [1]])
def test_bad_quantity(aws, quantity):
    result = run(aws, order_with(items=[{"productId": "P100", "quantity": quantity}]))
    assert_invalid(result, "quantity")


def test_repeated_products_are_merged_in_first_seen_order(aws):
    items = [{"productId": p, "quantity": q} for p, q in [("P2", 1), ("P1", 2), ("P2", 3)]]
    result = run(aws, order_with(items=items))
    assert result["order"]["items"] == [
        {"productId": "P2", "quantity": 4},
        {"productId": "P1", "quantity": 2},
    ]


def test_product_count_limit(aws):
    assert run(aws, order_with(items=items_of(25)))["valid"]
    assert_invalid(run(aws, order_with(items=items_of(26))), "at most 25")
    # 26 lines but only 25 products after merging.
    assert run(aws, order_with(items=items_of(25) + items_of(1)))["valid"]


@pytest.mark.parametrize("quantities, valid", [
    ([1000], True),
    ([1001], False),
    ([600, 400], True),
    ([600, 401], False),
])
def test_unit_limit(aws, quantities, valid):
    items = [{"productId": "P100", "quantity": q} for q in quantities]
    assert run(aws, order_with(items=items))["valid"] is valid


@pytest.mark.parametrize("field", ["paymentMethod", "deliveryType"])
@pytest.mark.parametrize("value", ["CASH", "express", None, 1, [], {}])
def test_bad_choice(aws, field, value):
    assert_invalid(run(aws, order_with(**{field: value})), field)


@pytest.mark.parametrize("method", ["CREDIT_CARD", "DEBIT_CARD", "BANK_TRANSFER"])
def test_payment_methods(aws, method):
    assert run(aws, order_with(paymentMethod=method, deliveryType="STANDARD"))["valid"]


def test_simulation_is_filled_with_defaults(aws):
    result = run(aws, order_with(simulation={"temporaryPaymentFailures": 10, "finalizeFailure": True}))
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
def test_bad_simulation(aws, simulation):
    assert_invalid(run(aws, order_with(simulation=simulation)), "simulation")


def test_unknown_fields_are_ignored(aws):
    items = [{"productId": "P100", "quantity": 1, "unitPrice": "0.01"}]
    result = run(aws, order_with(items=items, total="0.01"))
    assert result["order"]["items"] == [{"productId": "P100", "quantity": 1}]
    assert "total" not in result["order"]


def test_all_errors_are_collected_and_order_id_is_kept(aws):
    result = run(aws, order_with(items=[{"productId": "P 1", "quantity": 0}], paymentMethod="CASH",
                                 deliveryType="DRONE", customerId=None))
    assert_invalid(result, "customerId", "productId", "quantity", "paymentMethod", "deliveryType")
    assert result["orderId"] == "ORD-1001"
    assert result["customerId"] is None


def test_errors_are_limited(aws):
    result = run(aws, order_with(items=[1] * 100, simulation={"x" * 500: 1}))
    assert len(result["errors"]) == 20
    result = run(aws, order_with(simulation={"x" * 500: 1}))
    assert len(result["errors"][0]) == 200


def test_odd_characters_in_errors_can_be_encoded(aws):
    result = run(aws, order_with(simulation={"\ud800": 1}))
    json.dumps(result, ensure_ascii=False).encode("utf-8")
