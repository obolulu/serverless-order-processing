import importlib.util
import json
import re
from decimal import Decimal
from pathlib import Path

import boto3
import pytest

from calculate_total import app as calculate_total
from validate_order import app as validate_order

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("submit_order", ROOT / "scripts" / "submit_order.py")
submit_order = importlib.util.module_from_spec(spec)
spec.loader.exec_module(submit_order)

SAMPLES = ROOT / "samples"
BUCKET = "orders-bucket"

# file name (without .json) -> (order ID, is valid)
EXPECTED = {
    "t1-valid": ("ORD-1001", True),
    "t2-missing-field": ("ORD-1002", False),
    "t2-malformed": (None, False),
    "t3-insufficient-stock": ("ORD-1003", True),
    "t4-blocked-customer": ("ORD-1004", True),
    "t5-multiple-products": ("ORD-1005", True),
    "t6-temporary-payment-failure": ("ORD-1006", True),
    "t6-retries-used-up": ("ORD-1016", True),
    "t7-permanent-payment-failure": ("ORD-1007", True),
    "t8-duplicate": ("ORD-1001", True),
    "x1-last-unit-a": ("ORD-2001", True),
    "x1-last-unit-b": ("ORD-2002", True),
    "x2-notification-failure": ("ORD-2003", True),
    "x3-finalize-failure": ("ORD-2004", True),
}
SIMULATIONS = {
    "t6-temporary-payment-failure": {"temporaryPaymentFailures": 2},
    "t6-retries-used-up": {"temporaryPaymentFailures": 4},
    "t7-permanent-payment-failure": {"permanentPaymentFailure": True},
    "x2-notification-failure": {"notificationFailure": True},
    "x3-finalize-failure": {"finalizeFailure": True},
}


def sample(name):
    return SAMPLES / f"{name}.json"


def load(name):
    return json.loads(sample(name).read_text(encoding="utf-8"))


class FakeCloudFormation:
    def __init__(self, outputs):
        self.outputs = outputs

    def describe_stacks(self, StackName):
        outputs = [{"OutputKey": k, "OutputValue": v} for k, v in self.outputs.items()]
        return {"Stacks": [{"Outputs": outputs}]}


@pytest.fixture
def stack(aws, monkeypatch):
    """A deployed stack: fake CloudFormation outputs, S3 from moto."""
    cloudformation = FakeCloudFormation({"OrdersBucketName": BUCKET})

    class FakeSession:
        def __init__(self, region_name=None):
            pass

        def client(self, name):
            return {"cloudformation": cloudformation, "s3": aws.s3}[name]

    monkeypatch.setattr(submit_order.boto3, "Session", FakeSession)
    return cloudformation


def submit(*args):
    submit_order.main(["--stack-name", "my-stack", *map(str, args)])


def uploaded_keys(aws):
    return [o["Key"] for o in aws.s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]


def printed_keys(capsys):
    return re.findall(rf"s3://{BUCKET}/(\S+)", capsys.readouterr().out)


def stored(aws, key):
    response = aws.s3.get_object(Bucket=BUCKET, Key=key)
    return response["Body"].read(), response["ContentType"]


def exit_message(*args):
    with pytest.raises(SystemExit) as error:
        submit(*args)
    return str(error.value.code)


@pytest.mark.parametrize("name", ["t1-valid", "t2-malformed"])
def test_uploads_unchanged_bytes_under_a_timestamped_key(aws, stack, capsys, name):
    submit(sample(name))

    [key] = uploaded_keys(aws)
    assert re.fullmatch(rf"incoming/{name}-\d{{8}}T\d{{6}}Z\.json", key)
    assert stored(aws, key) == (sample(name).read_bytes(), "application/json")
    assert printed_keys(capsys) == [key]


def test_uploads_several_files_in_order(aws, stack, capsys):
    submit(sample("x1-last-unit-b"), sample("x1-last-unit-a"))

    keys = printed_keys(capsys)
    assert [key.rsplit("-", 1)[0] for key in keys] == ["incoming/x1-last-unit-b", "incoming/x1-last-unit-a"]
    assert sorted(keys) == uploaded_keys(aws)


def test_order_id_replaces_only_the_id(aws, stack, capsys):
    submit("--order-id", "ORD-9999", sample("t1-valid"))

    [key] = printed_keys(capsys)
    assert json.loads(stored(aws, key)[0]) == {**load("t1-valid"), "orderId": "ORD-9999"}


def test_order_id_with_two_files_uploads_nothing(aws, stack):
    message = exit_message("--order-id", "ORD-9999", sample("t1-valid"), sample("t5-multiple-products"))

    assert "one file" in message
    assert uploaded_keys(aws) == []


@pytest.mark.parametrize("body", [b'{"orderId": "ORD-1', b"[1, 2]", b"\xff\xfe"])
def test_order_id_needs_a_json_object(aws, stack, tmp_path, body):
    path = tmp_path / "bad.json"
    path.write_bytes(body)

    assert "JSON object" in exit_message("--order-id", "ORD-9999", path)
    assert uploaded_keys(aws) == []


def test_missing_file_uploads_nothing(aws, stack, tmp_path):
    message = exit_message(sample("t1-valid"), tmp_path / "nope.json")

    assert "nope.json" in message
    assert uploaded_keys(aws) == []


def test_missing_stack_output(aws, stack):
    stack.outputs = {}

    message = exit_message(sample("t1-valid"))

    assert "my-stack" in message and "OrdersBucketName" in message
    assert uploaded_keys(aws) == []


def test_aws_error_exits_with_message(aws, stack):
    stack.outputs = {"OrdersBucketName": "no-such-bucket"}

    assert "NoSuchBucket" in exit_message(sample("t1-valid"))


def test_there_is_exactly_one_file_per_test():
    assert sorted(path.name for path in SAMPLES.iterdir()) == sorted(f"{name}.json" for name in EXPECTED)


@pytest.mark.parametrize("name", EXPECTED)
def test_sample_passes_or_fails_validation_as_intended(aws, name):
    validate_order.s3_client.cache_clear()
    aws.s3.put_object(Bucket=BUCKET, Key="incoming/order.json", Body=sample(name).read_bytes())

    result = validate_order.lambda_handler({"bucket": BUCKET, "key": "incoming/order.json"}, None)
    validate_order.s3_client.cache_clear()

    assert (result["orderId"], result["valid"]) == EXPECTED[name]
    if name == "t2-missing-field":
        assert len(result["errors"]) == 1 and result["errors"][0].startswith("paymentMethod")
    if name == "t2-malformed":
        assert result["errors"] == ["file is not valid UTF-8 JSON"]


@pytest.mark.parametrize("name, total", [
    ("t1-valid", "154.90"),
    ("t5-multiple-products", "694.41"),
    ("t6-temporary-payment-failure", "25.00"),
])
def test_sample_totals_with_seeded_prices(name, total):
    products = json.loads((ROOT / "data" / "products.json").read_text(encoding="utf-8"))
    prices = {p["productId"]: p["unitPrice"] for p in products}
    order = load(name)
    items = [{**item, "name": "n", "unitPrice": prices[item["productId"]]} for item in order["items"]]

    result = calculate_total.lambda_handler({"items": items, "deliveryType": order["deliveryType"]}, None)

    assert Decimal(result["totals"]["totalAmount"]) == Decimal(total)


def test_sample_contents():
    def content(oid):
        return [(i["productId"], i["quantity"]) for i in load(oid)["items"]]

    one_mouse = [("P100", 1)]
    items = {
        "t1-valid": [("P100", 2), ("P200", 1)],
        "t2-missing-field": one_mouse,
        "t3-insufficient-stock": [("P200", 51)],
        "t4-blocked-customer": one_mouse,
        "t5-multiple-products": [("P100", 1), ("P200", 1), ("P300", 2)],
        "t6-temporary-payment-failure": one_mouse,
        "t6-retries-used-up": one_mouse,
        "t7-permanent-payment-failure": one_mouse,
        "t8-duplicate": [("P100", 2), ("P200", 1)],
        "x1-last-unit-a": [("P400", 1)],
        "x1-last-unit-b": [("P400", 1)],
        "x2-notification-failure": one_mouse,
        "x3-finalize-failure": one_mouse,
    }
    customers = {"t4-blocked-customer": "CUST-103", "x1-last-unit-b": "CUST-102"}
    express = {"t1-valid", "t5-multiple-products", "t8-duplicate"}

    for name, expected in items.items():
        order = load(name)
        assert content(name) == expected, name
        assert order["customerId"] == customers.get(name, "CUST-101"), name
        assert order["deliveryType"] == ("EXPRESS" if name in express else "STANDARD"), name
        assert order.get("paymentMethod") == (None if name == "t2-missing-field" else "CREDIT_CARD"), name
        assert order.get("simulation") == SIMULATIONS.get(name), name


def test_only_the_duplicate_reuses_an_order_id():
    assert load("t8-duplicate") == load("t1-valid")
    ids = [load(name)["orderId"] for name in EXPECTED if name not in ("t2-malformed", "t8-duplicate")]
    # The malformed file cannot be parsed, but its text must not reuse an ID either.
    ids += re.findall(r"ORD-\d+", sample("t2-malformed").read_text(encoding="utf-8"))
    assert len(ids) == len(set(ids))
