import json

import pytest

from activities import check_customer
from helpers import add_customer


def check(customer_id="CUST-101"):
    return json.loads(json.dumps(check_customer.run({"customerId": customer_id})))


def test_eligible_customer(database):
    add_customer()

    assert check() == {"customerId": "CUST-101", "eligible": True, "reason": None}


def test_missing_customer(database):
    assert check() == {"customerId": "CUST-101", "eligible": False, "reason": "CUSTOMER_NOT_FOUND"}


def test_customer_not_eligible(database):
    add_customer(status="BLOCKED")

    assert check() == {"customerId": "CUST-101", "eligible": False, "reason": "CUSTOMER_BLOCKED"}


def test_ids_are_case_sensitive(database):
    add_customer()

    assert check("cust-101")["reason"] == "CUSTOMER_NOT_FOUND"
