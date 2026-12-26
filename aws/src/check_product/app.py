"""Look up a product's price and check that there is enough stock."""

from order_common import log, money_text, table


def lambda_handler(event, context):
    product_id = event["productId"]
    quantity = int(event["quantity"])
    response = table("PRODUCTS_TABLE").get_item(Key={"productId": product_id}, ConsistentRead=True)
    product = response.get("Item")

    name = unit_price = None
    if product is None:
        reason = "PRODUCT_NOT_FOUND"
    else:
        name = product["name"]
        unit_price = money_text(product["unitPrice"])
        # Only an early check: ReserveInventory is what actually holds the stock.
        reason = "INSUFFICIENT_STOCK" if product["availableQuantity"] < quantity else None

    log("Product checked", productId=product_id, quantity=quantity, reason=reason)
    return {
        "productId": product_id,
        "name": name,
        "quantity": quantity,
        "unitPrice": unit_price,
        "available": reason is None,
        "reason": reason,
    }
