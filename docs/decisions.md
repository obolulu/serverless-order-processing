# Business Assumptions and Design Decisions

Each entry has the five points the brief requires. In phase A7 this content moves into the README, where the brief wants it, and this file becomes a link.

Names in the implementation notes are the activities and workflows in `app/`.

## Orders

### 1. What is a valid order?
- **Scenario:** The brief gives a sample order but no validation rules.
- **Decision:** All sample fields are required. An order has 1-25 distinct products and whole quantities of at least 1. Repeated products are merged, with at most 1,000 units of each. IDs have 1-64 letters, digits, `-` or `_`. Payment is `CREDIT_CARD`, `DEBIT_CARD` or `BANK_TRANSFER`; delivery is `STANDARD` or `EXPRESS`. Files are at most 256 KB.
- **Reason:** Bad data is stopped before it reaches stock or payment.
- **Implementation:** `validate_order`, followed by a condition in the workflow.
- **Limitation:** Larger orders must be split.

### 2. Unknown customer or product
- **Scenario:** An order may refer to an ID that is not in the database.
- **Decision:** Reject the order.
- **Reason:** Eligibility, price and stock cannot be confirmed.
- **Implementation:** `check_customer` and `check_product` return a negative result; the workflow rejects.
- **Limitation:** New customers and products must be added before they can be used.

### 3. How are invalid orders saved?
- **Scenario:** An invalid file may have no order ID, or a customer may correct and resend it.
- **Decision:** Save the rejection under a generated key and do not claim the `orderId`.
- **Reason:** The rejection is still counted, and the corrected file can reuse its ID.
- **Implementation:** `reject_order` uses a key based on the execution name and stores the submitted ID, if valid, in its own column.
- **Limitation:** Uploading the same invalid file twice counts as two rejections.

### 4. What is a duplicate?
- **Scenario:** The same order may be uploaded twice, or one storage event may be delivered twice.
- **Decision:** The same `orderId` is a duplicate, even with different content. The first one wins and is not modified.
- **Reason:** The ID is the only stable identifier the customer supplies.
- **Implementation:** The order ID is the primary key, so `register_order` can insert it only once; the workflow then ends with status `DUPLICATE`.
- **Limitation:** An ID reused by mistake for a new order is ignored.

### 5. Retry or duplicate?
- **Scenario:** An activity may save the order, then time out and be retried.
- **Decision:** A repeat from the same execution continues as normal.
- **Reason:** Otherwise an order could be treated as a duplicate of itself.
- **Implementation:** The order stores `executionName`, which is unique for every workflow run; `register_order` compares it.
- **Limitation:** Starting a new execution by hand for the same order counts as a duplicate.

### 6. Resubmitting a rejected order
- **Scenario:** A customer may retry after a stock or payment rejection.
- **Decision:** A new `orderId` is required.
- **Reason:** Each ID keeps one final result.
- **Implementation:** `register_order` treats any existing ID as a duplicate.
- **Limitation:** Less convenient for the customer.

### 7. What is saved for a rejected order?
- **Scenario:** An order may be rejected before its total is known.
- **Decision:** Always save the status and reason; save the total only if it was calculated; save no order items.
- **Reason:** A missing total is more honest than a zero.
- **Implementation:** `reject_order`.
- **Limitation:** The contents of a rejected order are only in the original file in the orders container.

## Pricing

### 8. Discount and delivery
- **Scenario:** "Above $500" does not say whether delivery is included or what happens at exactly $500.
- **Decision:** The 10% discount applies when the subtotal is strictly above $500. Delivery is added afterwards and is not discounted.
- **Reason:** This follows the wording, and delivery is a service rather than a product.
- **Implementation:** `calculate_total`, using Decimal.
- **Limitation:** An order just above $500 can cost less than one at exactly $500.

### 9. Price changes
- **Scenario:** A price may change during or after an order.
- **Decision:** The price read during `check_product` applies and is stored with the order.
- **Reason:** Past orders must not change.
- **Implementation:** `finalize_order` saves `unitPrice` in OrderItems and the totals in Orders.
- **Limitation:** A price change in the seconds between check and payment is not applied.

## Inventory

### 10. When does stock change?
- **Scenario:** Deducting after payment could charge for an item that has just sold out.
- **Decision:** Hold stock before payment, consume it on confirmation, and release it on failure.
- **Reason:** Customers are only charged for stock that is held for them.
- **Implementation:** `reserve_inventory`, `finalize_order` and `compensate_order` move units between `availableQuantity` and `reservedQuantity`.
- **Limitation:** Stock is briefly unavailable to others while a payment is retried. An execution that is stopped manually can leave stock held.

### 11. Partial availability
- **Scenario:** Some items are in stock and others are not.
- **Decision:** Reject the whole order.
- **Reason:** The brief does not mention split orders.
- **Implementation:** The workflow requires every item; `reserve_inventory` holds all items or none.
- **Limitation:** Some sales are lost.

### 12. Two buyers, one last unit
- **Scenario:** Concurrent executions may both see the last unit as available.
- **Decision:** The first reservation wins; the other order is rejected before payment.
- **Reason:** Stock must never go below zero.
- **Implementation:** `reserve_inventory` checks the stock again inside the `UPDATE` itself, in one SQL transaction. A CHECK constraint also forbids negative stock.
- **Limitation:** Orders for the same popular product wait for each other's row lock.

## Payment and notification

### 13. Temporary and permanent payment failures
- **Scenario:** The brief requires different handling but does not define the two types.
- **Decision:** Temporary failures get up to 3 retries with increasing delay, then the order is rejected. Permanent failures are rejected with no retry.
- **Reason:** A timeout may recover; a declined card will not.
- **Implementation:** `process_payment` raises a different named error for each; the retry rules in `workflows/steps.py` match those names.
- **Limitation:** Failures are simulated through a field in the order file.

### 14. Payment succeeds but a later step fails
- **Scenario:** The order cannot be confirmed after the customer has paid.
- **Decision:** Retry, then refund and release the stock.
- **Reason:** A customer must not pay for an unconfirmed order.
- **Implementation:** `finalize_order` is retried, then the workflow calls `compensate_order`, which is safe to repeat. If the order was in fact confirmed and only the reply was lost, it changes nothing and the order continues as confirmed.
- **Limitation:** The refund is simulated. If compensation itself fails, manual action is needed.

### 15. Notification failure
- **Scenario:** The order is complete but the message cannot be sent.
- **Decision:** Retry, then mark the notification as failed. The order result stays the same.
- **Reason:** A message problem must not affect payment or stock.
- **Implementation:** `send_notification` runs after the order result is saved, and its errors are handled separately.
- **Limitation:** Failed notifications are not sent again later. A retry can occasionally send the same message twice.

### 16. Who is notified?
- **Scenario:** The brief does not say which results produce a message.
- **Decision:** Notify for confirmed and rejected orders, but not invalid or duplicate submissions.
- **Reason:** An invalid order may have no known customer, and a duplicate was already handled.
- **Implementation:** Only those paths reach `send_notification`.
- **Limitation:** Someone who sends an invalid file is not told.

## Reporting and monitoring

### 17. Report period
- **Scenario:** The brief leaves the period open.
- **Decision:** The 24 hours before the scheduled time, nightly at 23:00 Istanbul time. The demo runs every five minutes.
- **Reason:** It gives one full business day per report, and demo reports always have data.
- **Implementation:** `report_timer` passes the time, rounded to the minute; `aggregate_orders` calculates the period.
- **Limitation:** Demo reports overlap and must not be added together. If the timer starts late, the period moves with it.

### 18. No orders in the period
- **Scenario:** A report may have nothing to count.
- **Decision:** Still write a report, with zero values.
- **Reason:** A missing file would look like a failure.
- **Implementation:** A condition in the report workflow.
- **Limitation:** Quiet periods produce extra small files.

### 19. What counts as processed?
- **Scenario:** Duplicates and technical failures could distort the totals.
- **Decision:** Processed = confirmed + rejected. Duplicates are excluded and technical failures are shown separately.
- **Reason:** The two required counts then add up to the total.
- **Implementation:** `aggregate_orders` groups by status in SQL.
- **Limitation:** Orders still in progress are not shown.

### 20. How do rejections appear in monitoring?
- **Scenario:** A rejected order could be shown as a completed or a failed workflow.
- **Decision:** Handled rejections end as Completed; only technical errors end as Failed.
- **Reason:** Failure alarms then point to real problems.
- **Implementation:** The workflow returns a result for rejections and raises `OrderFailed` for technical errors.
- **Limitation:** The execution status alone does not show the business result.

### 21. The workflow cannot be started
- **Scenario:** A file is uploaded, but the workflow cannot be started.
- **Decision:** Keep the event after all attempts have failed.
- **Reason:** Otherwise the order would be lost without a trace.
- **Implementation:** Undeliverable events go to the `event-dead-letter` container. Messages that fail five times go to the queue `order-events-poison`.
- **Limitation:** Nobody is told automatically, queue messages expire after some days, and the file must be uploaded again by hand.
