from datetime import datetime
from decimal import Decimal

import pytest

import db
from common import DatabaseBusyError, DuplicateKeyError, OrderStateError
from helpers import add_customer, add_order, add_payment, add_product, get_items, get_order, get_payment, get_product

pytestmark = pytest.mark.usefixtures("database")


def run(sql, *params):
    with db.transaction() as cursor:
        cursor.execute(sql, params)
        return cursor.rowcount


def test_commit_and_row_count():
    add_product()
    assert run("UPDATE Products SET availableQuantity = availableQuantity - ? "
               "WHERE productId = ? AND availableQuantity >= ?", 3, "P100", 3) == 1
    assert get_product()["availableQuantity"] == 7
    assert get_product("missing") is None


def test_error_rolls_back_the_whole_transaction():
    add_product()
    with pytest.raises(OrderStateError):
        with db.transaction() as cursor:
            cursor.execute("UPDATE Products SET availableQuantity = ?", (0,))
            raise OrderStateError("stop")
    assert get_product()["availableQuantity"] == 10


def test_update_lock_hint_is_accepted():
    add_order()
    with db.transaction() as cursor:
        row = db.fetch_one(cursor, "SELECT status FROM Orders WITH (UPDLOCK) WHERE orderId = ?", "ORD-1")
    assert row == {"status": "PROCESSING"}


def test_duplicate_key():
    add_order()
    with pytest.raises(DuplicateKeyError):
        add_order()
    add_payment()
    with pytest.raises(DuplicateKeyError):
        add_payment()


def test_foreign_keys():
    with pytest.raises(Exception, match="547"):
        add_payment("no-such-order")
    add_order(customerId="unknown")
    with pytest.raises(Exception, match="547"):
        run("INSERT INTO OrderItems (orderId, productId, quantity, unitPrice, lineTotal) VALUES (?, ?, ?, ?, ?)",
            "ORD-1", "no-such-product", 1, Decimal("1.00"), Decimal("1.00"))
    assert get_items() == []


@pytest.mark.parametrize("add", [
    lambda: add_product(available=-1),
    lambda: add_product(reserved=-1),
    lambda: add_product(price="-0.01"),
    lambda: add_customer(status="OTHER"),
    lambda: add_order(status="OTHER"),
    lambda: add_order(inventoryStatus="OTHER"),
    lambda: add_order(notificationStatus="OTHER"),
])
def test_check_constraints(add):
    with pytest.raises(Exception, match="547"):
        add()


def test_item_quantity_must_be_positive():
    add_product()
    add_order()
    with pytest.raises(Exception, match="547"):
        run("INSERT INTO OrderItems (orderId, productId, quantity, unitPrice, lineTotal) VALUES (?, ?, ?, ?, ?)",
            "ORD-1", "P100", 0, Decimal("1.00"), Decimal("0.00"))


def test_ids_are_case_sensitive():
    add_order("abc")
    add_order("ABC")
    assert get_order("Abc") is None
    assert get_order("abc")["orderId"] == "abc"


def test_decimal_and_datetime_round_trip():
    when = datetime(2026, 12, 23, 20, 0, 5)
    add_order(totalAmount=Decimal("25.00"), receivedAt=when)
    order = get_order()
    assert str(order["totalAmount"]) == "25.00"
    assert order["receivedAt"] == when
    assert order["processedAt"] is None


def test_sum_is_exact_and_times_compare():
    for number, amount in enumerate(("0.10", "0.20", "25.00")):
        add_order(f"ORD-{number}", totalAmount=Decimal(amount), processedAt=datetime(2026, 12, 23, number))
    with db.transaction() as cursor:
        row = db.fetch_one(
            cursor,
            "SELECT SUM(totalAmount) AS total, COUNT(*) AS orders FROM Orders "
            "WHERE processedAt >= ? AND processedAt < ?",
            datetime(2026, 12, 23, 0), datetime(2026, 12, 23, 2),
        )
    assert row == {"total": Decimal("0.30"), "orders": 2}
    assert isinstance(row["total"], Decimal)


def test_get_payment_round_trip():
    add_order()
    add_payment()
    assert get_payment()["amount"] == Decimal("25.00")


class Failing:
    """A connection whose commit fails, and whose rollback fails as on a lost link."""

    def __init__(self, error):
        self.error = error
        self.closed = False

    def cursor(self):
        return None

    def commit(self):
        raise self.error

    def rollback(self):
        raise RuntimeError("link is gone")

    def close(self):
        self.closed = True


def driver_error(state, code):
    return Exception(state, f"[{state}] [Microsoft][SQL Server]message ({code}) (SQLExecDirectW)")


@pytest.mark.parametrize("error, expected", [
    (driver_error("23000", 2627), DuplicateKeyError),
    (driver_error("23000", 2601), DuplicateKeyError),
    (Exception("23000", "The duplicate key value is (1205). (2627)"), DuplicateKeyError),
    (driver_error("40001", 1205), DatabaseBusyError),
    (driver_error("42000", 1205), DatabaseBusyError),
    (driver_error("42000", 40613), DatabaseBusyError),
    (driver_error("42000", 10928), DatabaseBusyError),
    (driver_error("08S01", 10054), DatabaseBusyError),
    (driver_error("08001", 53), DatabaseBusyError),
    (driver_error("HYT00", 0), DatabaseBusyError),
])
def test_errors_from_commit_are_translated(monkeypatch, error, expected):
    connection = Failing(error)
    monkeypatch.setattr(db, "connect", lambda: connection)
    with pytest.raises(expected) as raised:
        with db.transaction():
            pass
    assert raised.value.__cause__ is error
    assert connection.closed


@pytest.mark.parametrize("error", [driver_error("23000", 547), driver_error("28000", 18456), ValueError("x", "y")])
def test_other_errors_pass_unchanged(monkeypatch, error):
    monkeypatch.setattr(db, "connect", lambda: Failing(error))
    with pytest.raises(type(error)) as raised:
        with db.transaction():
            pass
    assert raised.value is error


def test_errors_from_connecting_are_translated(monkeypatch):
    def refuse():
        raise driver_error("08001", 40613)

    monkeypatch.setattr(db, "connect", refuse)
    with pytest.raises(DatabaseBusyError):
        with db.transaction():
            pass
