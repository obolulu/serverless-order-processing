"""CalculateTotal: line totals, subtotal, discount, delivery and total. No AWS calls."""

from decimal import Decimal

from order_common import log, money, money_text

DISCOUNT_THRESHOLD = Decimal("500.00")
DISCOUNT_RATE = Decimal("0.10")
EXPRESS_CHARGE = Decimal("15.00")


def lambda_handler(event, context):
    items = []
    subtotal = money(0)
    for item in event["items"]:
        unit_price = money(item["unitPrice"])
        line_total = unit_price * item["quantity"]
        subtotal += line_total
        items.append({
            "productId": item["productId"],
            "name": item["name"],
            "quantity": item["quantity"],
            "unitPrice": money_text(unit_price),
            "lineTotal": money_text(line_total),
        })

    # Strictly above the threshold; money() rounds half up to cents.
    discount = money(subtotal * DISCOUNT_RATE) if subtotal > DISCOUNT_THRESHOLD else money(0)
    # Delivery is added after the discount, so it is never discounted.
    delivery_charge = EXPRESS_CHARGE if event["deliveryType"] == "EXPRESS" else money(0)

    totals = {
        "subtotal": money_text(subtotal),
        "discount": money_text(discount),
        "deliveryCharge": money_text(delivery_charge),
        "totalAmount": money_text(subtotal - discount + delivery_charge),
    }
    log("total calculated", **totals)
    return {"items": items, "totals": totals}
