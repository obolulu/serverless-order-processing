import json

import pytest

from check_customer import app
from helpers import add_customer


def check(customer_id="CUST-101"):
    return json.loads(json.dumps(app.lambda_handler({"customerId": customer_id}, None)))


def test_eligible_customer(aws):
    add_customer(aws)

    assert check() == {"customerId": "CUST-101", "eligible": True, "reason": None}


def test_missing_customer(aws):
    assert check() == {"customerId": "CUST-101", "eligible": False, "reason": "CUSTOMER_NOT_FOUND"}


@pytest.mark.parametrize("status", ["BLOCKED", "SOMETHING_ELSE"])
def test_customer_not_eligible(aws, status):
    add_customer(aws, status=status)

    assert check() == {"customerId": "CUST-101", "eligible": False, "reason": "CUSTOMER_BLOCKED"}
