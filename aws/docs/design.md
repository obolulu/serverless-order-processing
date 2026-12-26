# Design

How the system is built. The reasons behind business rules are in [decisions.md](decisions.md).

## Main choices

| Area | Choice | Why |
|---|---|---|
| Database | DynamoDB, on-demand | No connection limits with many concurrent Lambdas; conditional writes and transactions solve duplicates and overselling |
| Workflow type | Standard, for both workflows | Execution history for the monitoring demo; exactly-once workflow execution suits payments. Trade-off: costs more per order than Express |
| Language | Python 3.12 | Already installed; boto3 is included in Lambda |
| Deployment | AWS SAM (`template.yaml`) | One command to deploy and one to remove everything |
| Workflow definitions | Separate ASL `.json` files | Required deliverable; SAM references them directly |
| Workflow expressions | JSONata with workflow variables | One Choice can test every Map result, and later states can read earlier results without passing them along |
| Shared code | One small Lambda layer, `order_common` | Each function's package holds only its own logic |
| Logs | One log group for all functions, 14-day retention | One search on an order ID shows its whole path; the group is deleted with the stack |
| Buckets | Two: orders and reports | A report can never trigger the order workflow |

## Architecture

```
orders bucket (incoming/*.json)
  -> EventBridge rule -> Order workflow -> Lambdas -> DynamoDB
       (cannot start) -> SQS queue FailedTriggers
EventBridge Scheduler -> Report workflow -> Lambdas -> DynamoDB (read) -> reports bucket
Logs, metrics and execution history -> CloudWatch / Step Functions console
```

**Rule filter:** use one wildcard, `incoming/*.json`, together with the bucket name. Listing a prefix and a suffix as separate matchers means OR, not AND. The orders bucket must also have EventBridge notifications switched on.

## Order workflow

```
ValidateOrder (reads the S3 file)
  invalid -> RecordInvalidOrder -> OrderRejected (Succeed)
RegisterOrder (conditional write claims the orderId)
  duplicate -> DuplicateIgnored (Succeed)
Parallel
  A: CheckCustomer
  B: Map over items -> CheckProduct (price and availability)
Choice: customer eligible and all items available?
  no -> RejectOrder -> notify -> OrderRejected
CalculateTotal
ReserveInventory (transaction)
  insufficient stock -> RejectOrder -> notify -> OrderRejected
ProcessPayment (Retry on temporary failure)
  permanent failure or retries exhausted -> CompensateOrder -> RejectOrder -> notify -> OrderRejected
FinalizeOrder (transaction: confirm order, save items, consume reservation)
  error -> CompensateOrder -> already confirmed? yes -> SendNotification
                                                 no  -> RejectOrder (status FAILED) -> OrderFailed (Fail)
SendNotification
  error -> MarkNotificationFailed (DynamoDB updateItem called directly by Step Functions), order result unchanged
OrderConfirmed (Succeed)
```

Unexpected errors in any step, including non-payment errors in ProcessPayment, are caught, compensated if needed, recorded as `FAILED` by RejectOrder, and end in `OrderFailed`.

- **Retry:** every Lambda task retries any unexpected error, not only temporary AWS ones. This is safe because every write can be repeated. `PermanentPaymentError` and `OrderStateError` are never retried.
- **Already confirmed:** if FinalizeOrder saved the order but its reply was lost, CompensateOrder reports `orderConfirmed: true` and changes nothing. The workflow must then continue as confirmed.
- **Timeouts:** each task's `TimeoutSeconds` is 30, longer than a cold start plus the 10-second Lambda timeout. Otherwise an old attempt could still be writing while a new one runs.
- **Compensation fails:** record the order as `FAILED` with reason `COMPENSATION_FAILED`. Its `inventoryStatus` stays `RESERVED`, which marks it for manual action.

The exact states, retries and catches are in [phase-3.md](phases/phase-3.md#order-workflow).

## Lambda functions

| Function | Responsibility |
|---|---|
| ValidateOrder | Read the file, check structure, merge repeated products |
| RegisterOrder | Claim the order ID, detect duplicates |
| CheckCustomer | Eligibility from the database |
| CheckProduct | Price and availability for one item |
| CalculateTotal | Subtotal, discount, delivery, total |
| ReserveInventory | Hold stock for all items, or none |
| ProcessPayment | Simulated payment, recorded once per order |
| FinalizeOrder | Confirm the order and save item prices |
| CompensateOrder | Refund if paid, release held stock |
| RejectOrder | Save the final result of an order that was not confirmed, `REJECTED` or `FAILED`, with its reason (also used by RecordInvalidOrder) |
| SendNotification | Simulated notification |
| AggregateOrders | Query orders for the report period |
| WriteReport | Save the summary to S3 |

## Report workflow

`AggregateOrders -> Choice (any orders?) -> WriteReport (full or zero-value report) -> Succeed`, with Retry and Catch.

- **Schedule:** `rate(5 minutes)` for the demo, `cron(0 23 * * ? *)` in Europe/Istanbul for production, chosen by a deploy parameter.
- **Contents:** total processed, successful, rejected, revenue, generated-at time, plus period start/end and technical failures.
- **File name:** comes from the scheduled time, so a retry overwrites the same report.

The exact states and queries are in [phase-5.md](phases/phase-5.md).

## Data model

| Table | Key | Main attributes |
|---|---|---|
| Customers | customerId | name, eligibilityStatus |
| Products | productId | name, unitPrice, availableQuantity, reservedQuantity |
| Orders | orderId | customerId, status, reason, reasonDetail, subtotal, discount, deliveryCharge, totalAmount, paymentMethod, deliveryType, receivedAt, processedAt, processedDate, inventoryStatus, notificationStatus, executionName, submittedOrderId |
| OrderItems | orderId + productId | quantity, unitPrice at purchase, lineTotal |
| Payments | orderId | status, amount, paymentMethod, transactionId, createdAt, refundedAt |

All keys are strings. Money and quantities are DynamoDB numbers.

| Attribute | Values |
|---|---|
| Customers.eligibilityStatus | `ELIGIBLE`, `BLOCKED` |
| Orders.status | `PROCESSING`, `CONFIRMED`, `REJECTED`, `FAILED`; the last three are final |
| Orders.inventoryStatus | `NONE` -> `RESERVED` -> `CONSUMED` or `RELEASED` |
| Orders.notificationStatus | absent, `SENT`, `FAILED` |
| Payments.status | `SUCCEEDED`, `REFUNDED`; a declined payment creates no row |

- **Times** are UTC in the form `2026-12-23T20:00:00Z`, always in whole seconds, so they sort correctly as text. `processedDate` is the first 10 characters of `processedAt`.
- **Report index:** `processedDate-processedAt-index` on Orders, projecting `status` and `totalAmount`. Unfinished orders have no `processedDate`, so they are not in it.
- **Unregistered orders:** an order that fails before it is registered is saved under `UNREGISTERED#<executionName>`, with any valid submitted ID in `submittedOrderId`. IDs in order files cannot contain `#`, so the two never clash.

## Lambda contracts

General rules:

- The handler is `lambda_handler(event, context)` in `src/<function_name>/app.py`.
- Money is passed between states as a string with two decimals, such as `"154.90"`. The Lambda runtime would turn a Decimal into a float.
- Every output contains every listed key, with `null` where a value does not apply. A missing key makes a JSONata expression fail.
- Expected business results are returned. Errors are raised only for payment failures and technical problems, so Lambda error metrics show real problems.
- `executionName` is the Step Functions execution name. A function only changes an order whose stored `executionName` matches.
- "Item" below means `{productId, quantity}`; "priced item" means `{productId, name, quantity, unitPrice, lineTotal}`; "totals" means `{subtotal, discount, deliveryCharge, totalAmount}`, all strings.

| Function | Input | Output |
|---|---|---|
| ValidateOrder | `{bucket, key}` | `{valid, orderId, customerId, errors, order}` |
| RegisterOrder | `{order, executionName}` | `{orderId, duplicate}` |
| CheckCustomer | `{customerId}` | `{customerId, eligible, reason}` |
| CheckProduct | `{productId, quantity}` | `{productId, name, quantity, unitPrice, available, reason}` |
| CalculateTotal | `{items: [CheckProduct output], deliveryType}` | `{items: [priced item], totals}` |
| ReserveInventory | `{orderId, executionName, items}` | `{reserved, reason}` |
| ProcessPayment | `{orderId, amount, paymentMethod, retryCount, simulation}` | `{status, transactionId, amount}` |
| FinalizeOrder | `{orderId, executionName, items: [priced item], totals, simulation}` | `{orderId, status, processedAt}` |
| CompensateOrder | `{orderId, executionName, items}` | `{orderConfirmed, refunded, stockReleased}` |
| RejectOrder | `{orderId, customerId, executionName, status, reason, detail, totals}` | `{orderId, status, reason, processedAt}` |
| SendNotification | `{orderId, customerId, status, simulation}` | `{orderId, notificationStatus}` |

**ValidateOrder** returns `order` as `{orderId, customerId, items, paymentMethod, deliveryType, simulation}`, or `null` if invalid. `orderId` and `customerId` at the top level are filled in even for an invalid order if they are valid themselves. `errors` is a list of strings. The rules are in [decision 1](decisions.md).

**Reasons:** `INVALID_ORDER`, `CUSTOMER_NOT_FOUND`, `CUSTOMER_BLOCKED`, `PRODUCT_NOT_FOUND`, `INSUFFICIENT_STOCK`, `PAYMENT_DECLINED`, `PAYMENT_UNAVAILABLE` (retries used up), `TECHNICAL_ERROR`, `COMPENSATION_FAILED`.

**Named errors:** Step Functions sees the Python class name.

| Error | Raised by | Meaning |
|---|---|---|
| TemporaryPaymentError | ProcessPayment | Retry with increasing delay |
| PermanentPaymentError | ProcessPayment | Do not retry; compensate and reject |
| NotificationError | SendNotification | Simulated notification failure |
| FinalizeError | FinalizeOrder | Simulated finalize failure |
| OrderStateError | Functions that write to an order or payment | The record is not in a state that allows this step; do not retry |

Other AWS errors keep their own class name. The most likely is `TransactionCanceledException`, when two orders write the same product at once.

### Report contracts

| Function | Input | Output |
|---|---|---|
| AggregateOrders | `{scheduledTime}` | `{periodStart, periodEnd, totalProcessed, successful, rejected, technicalFailures, totalRevenue}` |
| WriteReport | `{summary: AggregateOrders output, note}` | `{bucket, key}` |

- `scheduledTime` is ISO 8601 with a time zone, such as `2026-12-23T20:00:00Z`. The period is the 24 hours before it: the start is included, the end is not.
- `totalProcessed` is `successful` + `rejected`. The four counts are whole numbers; `totalRevenue` is a string with two decimals.
- `note` is null, or a sentence saying there were no orders.
- The report file contains `generatedAt`, the seven summary fields and `note`.

## Function settings

Runtime `python3.12`, 256 MB, 10-second timeout. All functions get the variables `CUSTOMERS_TABLE`, `PRODUCTS_TABLE`, `ORDERS_TABLE`, `ORDER_ITEMS_TABLE` and `PAYMENTS_TABLE`. Each has only the permissions it uses:

| Function | Permissions |
|---|---|
| ValidateOrder | `s3:GetObject` on `incoming/*` in the orders bucket |
| RegisterOrder | Orders: Put, Get |
| CheckCustomer | Customers: Get |
| CheckProduct | Products: Get |
| CalculateTotal | none |
| ReserveInventory | Orders: Get, Update. Products: Update |
| ProcessPayment | Payments: Get, Put |
| FinalizeOrder | Orders: Get, Update. Products: Update. OrderItems: Put. Payments: ConditionCheck |
| CompensateOrder | Orders: Get, Update, ConditionCheck. Products: Update. Payments: Get, Update |
| RejectOrder | Orders: Get, Put, Update |
| SendNotification | Orders: Get, Update |
| AggregateOrders | `dynamodb:Query` on the report index |
| WriteReport | `s3:PutObject` on `reports/*` in the reports bucket |

Get, Put, Update and ConditionCheck mean `dynamodb:GetItem`, `PutItem`, `UpdateItem` and `ConditionCheckItem`. Transactions need these same permissions.

## Test controls

An optional `simulation` object in the order file forces failures. It exists only for testing and must be documented as such. ValidateOrder always returns all four fields, using the defaults for any that are missing.

| Field | Default | Effect |
|---|---|---|
| temporaryPaymentFailures | 0 | The first N payment attempts fail (0-10). 2 recovers; 4 or more uses up the 3 retries |
| permanentPaymentFailure | false | Payment is declined |
| finalizeFailure | false | FinalizeOrder always fails |
| notificationFailure | false | SendNotification always fails |

ProcessPayment knows which attempt it is from `retryCount`, which the workflow fills from `$states.context.State.RetryCount`.

## Repository layout

```
README.md
template.yaml                   all resources, including the event rule and the schedule
src/<function_name>/app.py      one folder per Lambda, in snake_case
layer/python/order_common.py    code shared by the Lambdas
statemachines/                  order_processing.asl.json, reporting.asl.json
data/                           seed data
scripts/                        seed, submit order
samples/                        one order file per test
tests/                          unit tests, and tests that run both workflows locally
docs/                           these documents, architecture diagram, screenshots
```
