# Test Scenarios and Results

Fill in the actual result only after running the test on Azure, with a screenshot or instance history as evidence.

Screenshots of the deployed system: [resources](evidence/screenshots/1-resource-group.png), [functions](evidence/screenshots/2-functions.png), [event filter](evidence/screenshots/3-event-filter.png), [orders](evidence/screenshots/4-database-orders.png), [products](evidence/screenshots/5-database-products.png).

## Required tests

| Test | Input | Expected result | Actual result | Evidence |
|---|---|---|---|---|
| T1 | Valid order | `CONFIRMED`, saved with the correct total | **Passed** (2026-12-26). The upload alone started the workflow; `CONFIRMED`, total 154.90, 2 items, 1 payment, notification `SENT`. Confirmed 25 s after the upload, of which the workflow took 3 s | [Database](evidence/t1-t9-database.txt), [instance history](evidence/t1-history.txt) |
| T2 | Missing field; malformed JSON | `REJECTED`, no payment | **Passed** (2026-12-26). Both `REJECTED` with `INVALID_ORDER` and a detail that names the problem; no payment | [Database](evidence/order-tests-database.txt), [history 1](evidence/t2-1-history.txt), [history 2](evidence/t2-2-history.txt) |
| T3 | Quantity above stock | `REJECTED`, stock unchanged | **Passed** (2026-12-26). `INSUFFICIENT_STOCK`; P200 still 49; no payment | [Database](evidence/order-tests-database.txt), [history](evidence/t3-history.txt) |
| T4 | Blocked customer | `REJECTED`, no payment | **Passed** (2026-12-26). `CUSTOMER_BLOCKED`; no payment | [Database](evidence/order-tests-database.txt), [history](evidence/t4-history.txt) |
| T5 | Three products, total above $500, express | One `check_product` run per product; discount and $15 applied | **Passed** (2026-12-26). Three `check_product` runs; subtotal 754.90, discount 75.49, delivery 15.00, total 694.41 | [Database](evidence/order-tests-database.txt), [history](evidence/t5-history.txt) |
| T6 | Temporary payment failure | Retries visible, then `CONFIRMED`, one payment | **Passed** (2026-12-26). `process_payment` failed twice, then succeeded: `CONFIRMED`, one payment. With four failures all 4 attempts were used: `PAYMENT_UNAVAILABLE`, stock `RELEASED`, no payment | [Database](evidence/order-tests-database.txt), [history](evidence/t6-temporary-failure-history.txt), [history, retries used up](evidence/t6-retries-used-up-history.txt) |
| T7 | Permanent payment failure | `REJECTED`, held stock released | **Passed** (2026-12-26). One attempt; `PAYMENT_DECLINED`, stock `RELEASED`, P100 back to 98 | [Database](evidence/order-tests-database.txt), [history](evidence/t7-history.txt) |
| T8 | T1 uploaded again under another file name | Duplicate path; one payment; stock deducted once | **Passed** (2026-12-26). A second instance ran and stopped after `register_order`; still one payment; stock and the order unchanged | [Database](evidence/order-tests-database.txt), [history](evidence/t8-history.txt) |
| T9 | Stock before and after T1 | Reduced by exactly the ordered quantity | **Passed** (2026-12-26). P100 100 to 98, P200 50 to 49; reserved 0; P300 and P400 unchanged | [Database](evidence/t1-t9-database.txt) |
| T10 | Change a price after T1 | Stored order amounts unchanged | **Passed** (2026-12-26). With P100 at 99.00 the order still showed 25.00 and 154.90. Price set back to 25.00 | [Database](evidence/order-tests-database.txt) |
| T11 | Wait for the schedule | Report appears in the `reports` container; totals match the database | **Passed** (2026-12-26). The timer started the workflow at 19:45 UTC; 12 processed, 5 successful, 7 rejected, 1 technical failure, revenue 1049.31, all equal to the database for the same period | [Report](evidence/t11-report.json), [database and settings](evidence/t11-database.txt), [history](evidence/t11-history.txt) |

## Extra tests

| Test | Input | Expected result | Actual result | Evidence |
|---|---|---|---|---|
| X1 | Two simultaneous orders for the last unit | One `CONFIRMED`, one `REJECTED`, stock at 0 | **Passed** (2026-12-26). ORD-2001 `CONFIRMED`, ORD-2002 `INSUFFICIENT_STOCK`, P400 at 0. Both passed the stock check; `reserve_inventory` stopped the second. The two reservations ran 0.2 s apart, not at the same instant | [Database](evidence/order-tests-database.txt), [history a](evidence/x1-a-history.txt), [history b](evidence/x1-b-history.txt) |
| X2 | Notification failure | Order stays `CONFIRMED`, notification marked `FAILED`, one payment | **Passed** (2026-12-26). As expected, after 3 notification attempts | [Database](evidence/order-tests-database.txt), [history](evidence/x2-history.txt) |
| X3 | Finalize failure | Refund, stock released, order `FAILED`, workflow instance Failed | **Passed** (2026-12-26). `finalize_order` failed 4 times, then `compensate_order` ran: payment `REFUNDED`, stock `RELEASED`, order `FAILED`, instance Failed. Run again as ORD-3004 with the failure alert on: same result, and the alert `orderlab-workflow-failed` fired at 20:31:25 UTC, 3 min 21 s after the instance failed. The email arrived | [Database](evidence/order-tests-database.txt), [history](evidence/x3-history.txt), [history of the second run](evidence/x3-alert-history.txt), [failed steps](evidence/screenshots/6-x3-failed-steps.png), [alert](evidence/screenshots/7-alert-fired.png) |
| X4 | Report period with no orders | Report with zero values | **Passed** (2026-12-26). The timer started the workflow; all counts 0, revenue `0.00`, note present. The database was paused: `aggregate_orders` failed four times with `DatabaseBusyError`, then succeeded | [Report](evidence/x4-report.json), [instance history](evidence/x4-history.txt) |
