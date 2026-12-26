"""Put test rows into the database and read them back. Needs the `database` fixture."""

import db
from common import money, now_utc


def add_customer(customer_id="CUST-101", status="ELIGIBLE", **columns):
    _insert("Customers", {"customerId": customer_id, "name": "Test Customer",
                          "eligibilityStatus": status, **columns})


def add_product(product_id="P100", price="25.00", available=10, reserved=0, **columns):
    _insert("Products", {"productId": product_id, "name": "Test Product", "unitPrice": money(price),
                         "availableQuantity": available, "reservedQuantity": reserved, **columns})


def add_order(order_id="ORD-1", execution="exec-1", **columns):
    _insert("Orders", {"orderId": order_id, "customerId": "CUST-101", "status": "PROCESSING",
                       "inventoryStatus": "NONE", "executionName": execution, "receivedAt": now_utc(),
                       "paymentMethod": "CREDIT_CARD", "deliveryType": "STANDARD", **columns})


def add_payment(order_id="ORD-1", **columns):
    """The order must exist first."""
    _insert("Payments", {"orderId": order_id, "status": "SUCCEEDED", "amount": money("25.00"),
                         "paymentMethod": "CREDIT_CARD", "transactionId": "TXN-1",
                         "createdAt": now_utc(), **columns})


def get_order(order_id="ORD-1"):
    return _get_one("SELECT * FROM Orders WHERE orderId = ?", order_id)


def get_product(product_id="P100"):
    return _get_one("SELECT * FROM Products WHERE productId = ?", product_id)


def get_payment(order_id="ORD-1"):
    return _get_one("SELECT * FROM Payments WHERE orderId = ?", order_id)


def get_items(order_id="ORD-1"):
    with db.transaction() as cursor:
        return db.fetch_all(cursor, "SELECT * FROM OrderItems WHERE orderId = ? ORDER BY productId", order_id)


def _insert(table, row):
    with db.transaction() as cursor:
        marks = ", ".join("?" * len(row))
        cursor.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))


def _get_one(sql, key):
    with db.transaction() as cursor:
        return db.fetch_one(cursor, sql, key)
