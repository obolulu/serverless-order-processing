import json
from contextlib import contextmanager

import pytest

import db
from activities import check_product, reserve_inventory
from common import DatabaseBusyError, OrderStateError
from helpers import add_order, add_product, get_order, get_product


def event(order_id="ORD-1", execution="exec-1", **quantities):
    quantities = quantities or {"P100": 2}
    items = [{"productId": key, "quantity": value} for key, value in quantities.items()]
    return {"orderId": order_id, "executionName": execution, "items": items}


def call(payload):
    result = reserve_inventory.run(payload)
    json.dumps(result)
    return result


def stock(product_id="P100"):
    product = get_product(product_id)
    return product["availableQuantity"], product["reservedQuantity"]


def test_holds_every_item_once(database):
    add_order()
    add_product("P100", available=10)
    add_product("P200", available=5)

    first = call(event(P100=2, P200=5))
    second = call(event(P100=2, P200=5))

    assert first == second == {"reserved": True, "reason": None}
    assert stock("P100") == (8, 2)
    assert stock("P200") == (0, 5)
    assert get_order()["inventoryStatus"] == "RESERVED"


def test_one_short_item_changes_nothing(database):
    add_order()
    add_product("P100", available=10)
    add_product("P200", available=1)
    add_product("P300", available=10)
    before = get_order()

    first = call(event(P100=2, P200=2, P300=1))
    second = call(event(P100=2, P200=2, P300=1))

    assert first == second == {"reserved": False, "reason": "INSUFFICIENT_STOCK"}
    assert [stock(p) for p in ("P100", "P200", "P300")] == [(10, 0), (1, 0), (10, 0)]
    assert get_order() == before


def test_unknown_product_counts_as_no_stock(database):
    add_order()

    assert call(event(P999=1)) == {"reserved": False, "reason": "INSUFFICIENT_STOCK"}
    assert get_product("P999") is None
    assert get_order()["inventoryStatus"] == "NONE"


def test_two_orders_for_the_last_unit(database):
    add_order("ORD-1", "exec-1")
    add_order("ORD-2", "exec-2")
    add_product(available=1)

    assert call(event("ORD-1", "exec-1", P100=1))["reserved"] is True
    assert check_product.run({"productId": "P100", "quantity": 1})["available"] is False
    assert call(event("ORD-2", "exec-2", P100=1))["reserved"] is False
    assert stock() == (0, 1)
    assert get_order("ORD-2")["inventoryStatus"] == "NONE"


def test_retry_after_taking_the_last_unit_still_succeeds(database):
    add_order()
    add_product(available=1)
    call(event(P100=1))

    assert call(event(P100=1)) == {"reserved": True, "reason": None}
    assert stock() == (0, 1)


@pytest.mark.parametrize(
    "columns",
    [
        {"execution": "someone-else"},
        {"status": "REJECTED"},
        {"status": "CONFIRMED", "inventoryStatus": "CONSUMED"},
        {"inventoryStatus": "RELEASED"},
        {"execution": "someone-else", "inventoryStatus": "RESERVED"},
    ],
)
def test_order_in_the_wrong_state(database, columns):
    add_order(**columns)
    add_product()

    for _ in range(2):
        with pytest.raises(OrderStateError):
            call(event())
    assert stock() == (10, 0)


def test_missing_order(database):
    add_product()

    with pytest.raises(OrderStateError):
        call(event())
    assert stock() == (10, 0)
    assert get_order() is None


def test_retry_after_lost_reply(database, monkeypatch):
    add_order()
    add_product()

    with broken_transaction(monkeypatch, committed=True):
        with pytest.raises(ConnectionError):
            call(event())

    assert call(event()) == {"reserved": True, "reason": None}
    assert stock() == (8, 2)


def test_database_failure_is_raised_and_nothing_changes(database, monkeypatch):
    add_order()
    add_product()
    before = get_order()

    with broken_transaction(monkeypatch, committed=False):
        with pytest.raises(DatabaseBusyError):
            call(event())

    assert stock() == (10, 0)
    assert get_order() == before


@contextmanager
def broken_transaction(monkeypatch, committed):
    """Fail at the end of a transaction: after the commit (a lost reply) or just before it."""
    real = db.transaction

    @contextmanager
    def transaction():
        with real() as cursor:
            yield cursor
            if not committed:
                raise DatabaseBusyError("failed before the commit")
        raise ConnectionError("reply lost")

    with monkeypatch.context() as patch:
        patch.setattr(db, "transaction", transaction)
        yield
