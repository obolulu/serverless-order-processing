"""Put test rows into the tables of the `aws` fixture."""

from order_common import money, now_text


def add_customer(aws, customer_id="CUST-101", status="ELIGIBLE"):
    aws.customers.put_item(
        Item={"customerId": customer_id, "name": "Test Customer", "eligibilityStatus": status}
    )


def add_product(aws, product_id="P100", price="25.00", available=10, reserved=0):
    aws.products.put_item(
        Item={
            "productId": product_id,
            "name": "Test Product",
            "unitPrice": money(price),
            "availableQuantity": available,
            "reservedQuantity": reserved,
        }
    )


def add_order(aws, order_id="ORD-1", execution="exec-1", **attributes):
    item = {
        "orderId": order_id,
        "customerId": "CUST-101",
        "status": "PROCESSING",
        "inventoryStatus": "NONE",
        "executionName": execution,
        "receivedAt": now_text(),
        "paymentMethod": "CREDIT_CARD",
        "deliveryType": "STANDARD",
    }
    aws.orders.put_item(Item={**item, **attributes})
