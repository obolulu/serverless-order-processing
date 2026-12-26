# Phase 2: Order Lambdas, plus the phase 1 files

**Status:** finished 2026-12-23. 227 unit tests pass locally on simulated AWS (moto) and `cfn-lint` reports nothing. Nothing has run on AWS. Git is skipped for now.

**Run the tests:** `.venv\Scripts\python -m pytest`. On a new computer, first run `python -m venv .venv` and `.venv\Scripts\python -m pip install -r requirements-dev.txt`.

**Done when:** the unit tests of the 11 order Lambdas pass locally. The phase 1 files (tables, buckets, seed data) are also written, but phase 1 stays open until the seeded rows are visible on AWS.

**Not in this phase:** workflow definitions, the EventBridge rule and scheduler, AggregateOrders, WriteReport, sample order files.

Lasting contracts are in [design.md](../design.md): data model, Lambda contracts, function settings and test controls. This file adds the exact behaviour, the shared code and the task split.

## Shared code

`layer/python/order_common.py`. Lambdas import from it; it imports none of them.

| Name | Behaviour |
|---|---|
| `dynamodb()` | Cached `boto3.resource("dynamodb")`, created on first use, not at import |
| `table(env_name)` | `dynamodb().Table(os.environ[env_name])`, e.g. `table("ORDERS_TABLE")` |
| `transact(actions)` | `dynamodb().meta.client.transact_write_items(TransactItems=actions)`. Takes plain Python values, because the resource's client converts them. Lets `TransactionCanceledException` through |
| `cancellation_codes(error)` | List of `Code` strings from a `TransactionCanceledException`, in action order |
| `get_order(order_id)` | Strongly consistent read; the item or `None` |
| `money(value)` | Decimal from a string, int or Decimal, rounded half up to cents. Raises `TypeError` for a float |
| `money_text(value)` | `money(value)` as text with two decimals |
| `now_text()` | Current UTC time, `YYYY-MM-DDTHH:MM:SSZ` |
| `log(message, **fields)` | Prints one line of JSON, e.g. `log("order registered", orderId=..., executionName=...)`; values that are not JSON types become text |
| Error classes | `TemporaryPaymentError`, `PermanentPaymentError`, `NotificationError`, `FinalizeError`, `OrderStateError`, each directly under `Exception` |

`tests/conftest.py` provides:

- An `aws` fixture: fake AWS credentials, region `eu-central-1`, the five table variables, `mock_aws()`, the five tables with the keys and index from design.md, and a clear of the `dynamodb()` cache before and after. It yields an object with `customers`, `products`, `orders`, `order_items` and `payments` (Table resources) and `s3` (a client, with a bucket named `orders-bucket`).
- `add_customer(aws, customer_id="CUST-101", status="ELIGIBLE")`, `add_product(aws, product_id="P100", price="25.00", available=10, reserved=0)` and `add_order(aws, order_id="ORD-1", execution="exec-1", **attributes)`, which defaults to status `PROCESSING` and inventoryStatus `NONE`. These are plain functions in `tests/helpers.py`.

Tests import a Lambda with `from validate_order import app`. `pytest.ini` sets `pythonpath = src layer/python tests`; there are no `__init__.py` files.

## Exact behaviour

Inputs and outputs are in [design.md](../design.md#lambda-contracts). Every function logs its result with `orderId` and, where it has one, `executionName`.

### ValidateOrder (`validate_order`)

1. Read the object. S3 errors are raised, not turned into an invalid order. Use the key exactly as received.
2. If the file is over 256 KB, or is not valid UTF-8 JSON, or its top level is not an object, return one error. Accept a UTF-8 byte order mark, which Windows editors add. Nesting too deep for the parser counts as malformed.
3. Collect all field errors:
   - `orderId`, `customerId`, `productId`: strings matching `[A-Za-z0-9_-]{1,64}` in full.
   - `items`: a non-empty list of objects. `quantity` is a whole number of at least 1; `true`, `2.0` and `"2"` are invalid.
   - Repeated products are merged, keeping first-seen order. After merging: at most 25 products, at most 1,000 units of each.
   - `paymentMethod`: `CREDIT_CARD`, `DEBIT_CARD` or `BANK_TRANSFER`. `deliveryType`: `STANDARD` or `EXPRESS`.
   - `simulation`: optional object with only the four known fields and correct types (a boolean is not a number).
4. Unknown fields elsewhere are ignored and not returned. Return at most 20 errors, each at most 200 characters.

### RegisterOrder (`register_order`)

- Put the order if `orderId` does not exist: customerId, paymentMethod, deliveryType, status `PROCESSING`, inventoryStatus `NONE`, executionName, receivedAt.
- If it exists: same `executionName` -> `duplicate: false`; different -> `duplicate: true`. Never change the existing item.

### CheckCustomer, CheckProduct (`check_customer`, `check_product`)

- Strongly consistent reads, no writes.
- Customer: missing -> `CUSTOMER_NOT_FOUND`. Any status other than `ELIGIBLE` -> `CUSTOMER_BLOCKED`.
- Product: missing -> `available: false`, `name` and `unitPrice` null, `PRODUCT_NOT_FOUND`. `availableQuantity` below the quantity -> `INSUFFICIENT_STOCK`, still with name and price.

### CalculateTotal (`calculate_total`)

- No AWS calls. `lineTotal = unitPrice x quantity`; subtotal is their sum.
- Discount is 10% if subtotal is strictly above 500.00, rounded half up to cents, else `"0.00"`. Delivery is `"15.00"` for `EXPRESS`, else `"0.00"`.
- `totalAmount = subtotal - discount + deliveryCharge`.
- Output items contain exactly the five priced-item fields.

### ReserveInventory (`reserve_inventory`)

One transaction:

- Order: `inventoryStatus` `NONE` -> `RESERVED`, only if status is `PROCESSING` and `executionName` matches.
- Each product: `availableQuantity - q`, `reservedQuantity + q`, only if `availableQuantity >= q`.

If it is cancelled, handle these in order:

1. Read the order again. Already `RESERVED`, `PROCESSING` and owned by this execution -> `reserved: true` (an earlier attempt worked).
2. Order missing, not owned, or in any state other than `PROCESSING` with `NONE` -> `OrderStateError`.
3. Any product has code `ConditionalCheckFailed` -> `reserved: false`, `INSUFFICIENT_STOCK`.
4. Anything else, such as a conflict -> raise the original error, so Step Functions retries.

### ProcessPayment (`process_payment`)

1. Read the payment. `SUCCEEDED` -> return it, even if a failure is simulated. `REFUNDED` -> `OrderStateError`.
2. `permanentPaymentFailure` -> `PermanentPaymentError`. `retryCount < temporaryPaymentFailures` -> `TemporaryPaymentError`.
3. Put the payment if none exists: status `SUCCEEDED`, amount, paymentMethod, transactionId `TXN-<uuid4>`, createdAt. If another attempt was first, read and handle it as in step 1.

### FinalizeOrder (`finalize_order`)

1. Read the order. `CONFIRMED` and owned -> return the stored result, even if a failure is simulated.
2. `finalizeFailure` -> `FinalizeError`.
3. One transaction:
   - Order: `CONFIRMED`, inventoryStatus `CONSUMED`, the four totals, processedAt, processedDate; only if `PROCESSING`, `RESERVED` and owned.
   - Payment: condition check that status is `SUCCEEDED`.
   - Each product: `reservedQuantity - q`, only if `reservedQuantity >= q`.
   - Each order item: put quantity, unitPrice, lineTotal.
4. If cancelled: read the order again. Confirmed and owned -> return the stored result. Any `ConditionalCheckFailed` -> `OrderStateError`. Otherwise raise the original error.

### CompensateOrder (`compensate_order`)

1. Read the order. Missing or not owned -> all three outputs false, no change. `CONFIRMED` -> `orderConfirmed: true`, no change.
2. Read the payment (strongly consistent).
3. One transaction, containing only what is needed:
   - If inventoryStatus is `RESERVED`: order -> `RELEASED` (if `PROCESSING`, `RESERVED` and owned), and each product `availableQuantity + q`, `reservedQuantity - q` (if `reservedQuantity >= q`). Otherwise a condition check that the order is `PROCESSING` and owned.
   - If the payment is `SUCCEEDED`: payment -> `REFUNDED` with refundedAt.
   - If neither applies, write nothing.
4. `refunded` and `stockReleased` describe the final state, so a repeat returns the same answer. If cancelled, raise the original error; the retry reads everything again.

### RejectOrder (`reject_order`)

1. `status` must be `REJECTED` or `FAILED`, else `ValueError`.
2. Read the order if `orderId` is not null.
3. **Exists and owned by this execution:** update to the given status with reason, reasonDetail (at most 500 characters), processedAt, processedDate, and totals if given; only if `PROCESSING`. Already `REJECTED` or `FAILED` -> return the stored result unchanged. `CONFIRMED` -> `OrderStateError`.
4. **Otherwise:** put `UNREGISTERED#<executionName>` if it does not exist, with the same fields plus executionName, inventoryStatus `NONE`, and submittedOrderId and customerId if not null. If it exists, return the stored result.
5. Null values are left out of the item, never stored. The returned `orderId` is the key actually used.

### SendNotification (`send_notification`)

1. Read the order; missing -> `OrderStateError`. Already `SENT` -> return without sending again.
2. `notificationFailure` -> `NotificationError`.
3. Log the message, then set `notificationStatus` to `SENT`. If the function stops between the two, a retry can send a second message; the order and payment are not affected.

## Phase 1 files

- **`template.yaml`:** the five on-demand tables; the orders bucket (EventBridge notifications on) and the reports bucket, both with public access blocked and generated names; one log group; the layer; the 11 functions with the settings and permissions in design.md. Tables and functions are named `${AWS::StackName}-<Name>`. Outputs: `OrdersBucketName`, `ReportsBucketName`, and `CustomersTableName`, `ProductsTableName`, `OrdersTableName`, `OrderItemsTableName`, `PaymentsTableName`.
- **`data/customers.json`:** CUST-101 and CUST-102 `ELIGIBLE`, CUST-103 `BLOCKED`.
- **`data/products.json`:** prices as strings.

| Product | Name | Price | Stock | Used for |
|---|---|---|---|---|
| P100 | Wireless Mouse | 25.00 | 100 | T1 |
| P200 | Mechanical Keyboard | 89.90 | 50 | T1, T5 |
| P300 | 27-inch Monitor | 320.00 | 20 | T5 |
| P400 | Limited Edition Headset | 150.00 | 1 | X1, the last unit |

- **`scripts/seed.py --stack-name <name> [--region <region>]`:** reads table names from the stack outputs and puts every row. Running it again resets prices and stock, so do not run it while orders are being processed. It does not touch orders or payments.

## Tasks

| Task | Owns | Depends on | Verify |
|---|---|---|---|
| A. Shared code | `layer/`, `tests/conftest.py`, `tests/helpers.py`, `tests/test_order_common.py`, `pytest.ini`, `requirements-dev.txt`, `.gitignore` | approval | `pytest tests/test_order_common.py` |
| B. Input and pricing | `src/validate_order`, `src/calculate_total` and their tests | A | their two test files |
| C. Order record and checks | `src/register_order`, `src/check_customer`, `src/check_product`, `src/reject_order`, `src/send_notification` and their tests | A | their five test files |
| D. Stock and payment | `src/reserve_inventory`, `src/process_payment`, `src/finalize_order`, `src/compensate_order` and their tests | A | their four test files |
| E. Infrastructure and seed | `template.yaml`, `data/`, `scripts/seed.py`, `tests/test_seed.py` | A | `cfn-lint template.yaml`, `pytest tests/test_seed.py` |
| F. Whole-order test | `tests/test_order_flow.py` | B, C, D | full `pytest` |

B, C, D and E run in parallel. Each Lambda's test file is `tests/test_<function_name>.py`. The lead creates the virtual environment, reviews all code and runs the full suite after B-E and again after F.

Tools, installed only in `.venv`: pytest, moto (simulates AWS in memory), boto3, cfn-lint.

**Required test cases**

- Every function that writes: called twice with the same input gives the same output and changes data once.
- ReserveInventory: one short item leaves all stock unchanged; two orders for the last unit; a transaction conflict is raised, not reported as missing stock.
- ProcessPayment: fails twice, then succeeds, with one payment row; no row after a permanent failure.
- FinalizeOrder: no payment means nothing changes; a repeat after success.
- CompensateOrder: every combination of paid/unpaid and held/not held; a confirmed order is untouched; another execution's order is untouched.
- RejectOrder: an invalid file that reuses an existing ID does not change that order.
- Whole order (F): the functions called in workflow order for T1-T10 and X1-X3, passing outputs through `json.dumps`/`loads` as Step Functions would. This checks that the contracts fit together. It does not count as a result in test-results.md.

## Notes for phase 3

- After RegisterOrder, send every unexpected error through CompensateOrder. It does nothing if nothing is held or paid.
- Confirm on AWS that `$states.context.State.RetryCount` changes between attempts. The AWS docs list the field but do not show this use.
- Retry ReserveInventory and FinalizeOrder more often on `TransactionCanceledException`, with jitter.

- Not covered by the local tests: the catch-all path for unexpected errors, `COMPENSATION_FAILED`, real transaction conflicts, IAM permissions, and Lambda timeouts.
- `tests/test_order_flow.py` contains a plain-Python version of the workflow. Use it as the reference for the inputs of each state.
- ValidateOrder may read objects but not list the bucket, so AWS reports a missing file as `AccessDenied`, not `NoSuchKey`.

## Needs the student

- For phases 0 and 1, not this phase: AWS account, AWS CLI, SAM CLI and sign-in. Neither CLI is installed on this computer. `cfn-lint` checks the template, but only a deployment proves that it and the permissions work.
