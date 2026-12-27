# Serverless Order Processing

SE 4458, Assignment 3. An event-driven system that processes e-commerce orders and writes a scheduled sales report.

An order is submitted by uploading a JSON file. The upload starts a workflow that validates the order, checks the customer and stock, calculates the total, reserves stock, takes a simulated payment, confirms or rejects the order and notifies the customer. A second workflow writes a summary report every night.

The assignment names AWS services. This project uses their Azure equivalents, with the instructor's permission.

> **Status:** deployed to Azure, where all 11 required and 4 extra tests passed on 2026-12-26. See the [test results](docs/test-results.md).

**Contents:** [Architecture](#architecture) | [Workflows](#workflows) | [Database](#database) | [Business assumptions and design decisions](#business-assumptions-and-design-decisions) | [Deployment](#deployment-and-configuration) | [Testing](#testing) | [Monitoring](#monitoring) | [Architecture and scalability questions](#architecture-and-scalability-questions) | [Known limitations](#known-limitations)

## Architecture

```
orders container (incoming/*.json)
  -> Event Grid (filter) -> storage queue -> start_order -> order workflow -> activities -> Azure SQL

timer (report_timer) -> report workflow -> activities -> Azure SQL (read) -> reports container

logs, failures and workflow history -> Application Insights
```

<img width="1165" height="625" alt="image" src="https://github.com/user-attachments/assets/74db3092-2a68-4007-a019-281566fb89b5" />

| In the assignment | Used here | Role |
|---|---|---|
| Amazon S3 | Azure Blob Storage | Incoming orders and finished reports |
| EventBridge rule | Event Grid subscription | Passes on only new `.json` files under `incoming/` in the orders container |
| Amazon SQS (question 4) | Azure Storage queue | Buffers events between the upload and the workflow |
| Step Functions | Durable Functions | Runs the two workflows |
| Lambda | Azure Functions, Python 3.12, Flex Consumption plan | 14 activities, each with one responsibility |
| RDS or DynamoDB | Azure SQL Database, serverless | Customers, products, orders, order items, payments |
| EventBridge Scheduler | Timer trigger | Starts the report |
| CloudWatch | Application Insights | Logs, failures, workflow history |

- **No recursion:** the workflow never writes to the orders container, and the event filter ignores the reports container.
- **No passwords:** the app signs in to storage and the database with its managed identity.
- **Event configuration:** resource `orderUploaded` in [infra/main.bicep](infra/main.bicep).
- **Schedule configuration:** `report_timer` in [app/function_app.py](app/function_app.py), with `REPORT_SCHEDULE` and `REPORT_ENABLED` set in [infra/main.bicep](infra/main.bicep).

### Repository

| Path | Content |
|---|---|
| [app/](app/) | The function app: triggers, [activities](app/activities/), [workflows](app/workflows/) |
| [sql/schema.sql](sql/schema.sql) | Database schema |
| [infra/main.bicep](infra/main.bicep) | All Azure resources and permissions |
| [data/](data/) | Sample customers and products |
| [samples/](samples/) | One order file per test scenario |
| [scripts/](scripts/) | Set up the database, upload orders |
| [tests/](tests/) | Local tests |
| [docs/](docs/) | Plan, deployment checklist, test results |
| [aws/](aws/) | An earlier AWS version with the same business rules, including Step Functions definitions in Amazon States Language. It was tested locally but never deployed, and the Azure version does not use it |

## Workflows

Both are Durable Functions orchestrations: Python functions that call activities and wait for the results. Durable Functions saves every step, so a workflow continues where it stopped after a restart.

### Order processing

Code: [app/workflows/order_processing.py](app/workflows/order_processing.py)

```
validate_order         invalid -> save REJECTED, end
register_order         ID already used -> end as DUPLICATE
in parallel:
  check_customer
  check_product        once for each product
customer blocked, product unknown or stock too low -> save REJECTED, notify, end
calculate_total
reserve_inventory      out of stock -> save REJECTED, notify, end
process_payment        declined or retries used up -> compensate_order, save REJECTED, notify, end
finalize_order         error -> compensate_order, save FAILED, end as Failed
send_notification      error -> mark_notification_failed; the order stays confirmed
```

| Required element | Where it is |
|---|---|
| Task | Every activity call |
| Choice | Conditions after validation, registration, the checks, reservation and compensation |
| Parallel | Customer check and product checks run at the same time |
| Map | One `check_product` per order item |
| Retry | Rules by error type in [app/workflows/steps.py](app/workflows/steps.py) |
| Catch | `StepFailed` is caught; the workflow then compensates and records the result |
| End states | `CONFIRMED`, `REJECTED` and `DUPLICATE` end as Completed; technical errors end as Failed |

| Error | Retries (seconds between attempts) |
|---|---|
| Temporary payment failure | 2, 4, 8 |
| Permanent payment failure | None |
| Order in the wrong state | None in the steps that change an order |
| Database busy or waking up | 1, 2, 4, 8, 15, 30 |
| Any other error | 2, 4, 8 (notification: 2, 4) |

The parallel checks are the exception: any error there is retried three times, every 2 seconds.

### Reporting

Code: [app/workflows/reporting.py](app/workflows/reporting.py)

`report_timer` starts `aggregate_orders`, which counts the orders of the last 24 hours, and then `write_report`, which saves `<date>/report-<time>.json` in the reports container. The report holds the number of processed, successful and rejected orders, the revenue, the time it was generated, the period and the number of technical failures.

It runs every night at 23:00 Istanbul time, or every five minutes for the demonstration.

## Database

| Table | Key | Holds |
|---|---|---|
| Customers | customerId | Name, eligibility status |
| Products | productId | Name, unit price, available quantity, reserved quantity |
| Orders | orderId | Customer, status, reason, amounts, times, inventory and notification status |
| OrderItems | orderId, productId | Quantity, unit price at the time of purchase, line total |
| Payments | orderId | Status, amount, method, transaction ID, refund time |

**Why Azure SQL:** reserving stock and confirming an order change several rows in several tables, and all of them must change together or not at all. A relational transaction does exactly that. [Question 2](#2-database-selection) covers scaling.

The schema itself protects the most important rules:

- An order ID can exist only once, and an order can have only one payment.
- Stock can never be negative.
- Money uses `DECIMAL`, and `Decimal` in Python, never floating point.

## Business assumptions and design decisions

The assignment leaves some rules open. Each entry gives the scenario, the decision, the reason, how it is implemented and its limitation. The names are activities and workflows in [app/](app/).

### Orders

#### 1. What is a valid order?
- **Scenario:** The brief gives a sample order but no validation rules.
- **Decision:** All sample fields are required. An order has 1-25 distinct products and whole quantities of at least 1. Repeated products are merged, with at most 1,000 units of each. IDs have 1-64 letters, digits, `-` or `_`. Payment is `CREDIT_CARD`, `DEBIT_CARD` or `BANK_TRANSFER`; delivery is `STANDARD` or `EXPRESS`. Files are at most 256 KB.
- **Reason:** Bad data is stopped before it reaches stock or payment.
- **Implementation:** `validate_order`, followed by a condition in the workflow.
- **Limitation:** Larger orders must be split.

#### 2. Unknown customer or product
- **Scenario:** An order may refer to an ID that is not in the database.
- **Decision:** Reject the order.
- **Reason:** Eligibility, price and stock cannot be confirmed.
- **Implementation:** `check_customer` and `check_product` return a negative result; the workflow rejects.
- **Limitation:** New customers and products must be added before they can be used.

#### 3. How are invalid orders saved?
- **Scenario:** An invalid file may have no order ID, or a customer may correct and resend it.
- **Decision:** Save the rejection under a generated key and do not claim the `orderId`.
- **Reason:** The rejection is still counted, and the corrected file can reuse its ID.
- **Implementation:** `reject_order` uses a key based on the execution name and stores the submitted ID, if valid, in its own column.
- **Limitation:** Uploading the same invalid file twice counts as two rejections.

#### 4. What is a duplicate?
- **Scenario:** The same order may be uploaded twice, or one storage event may be delivered twice.
- **Decision:** The same `orderId` is a duplicate, even with different content. The first one wins and is not modified.
- **Reason:** The ID is the only stable identifier the customer supplies.
- **Implementation:** The order ID is the primary key, so `register_order` can insert it only once; the workflow then ends with status `DUPLICATE`.
- **Limitation:** An ID reused by mistake for a new order is ignored.

#### 5. Retry or duplicate?
- **Scenario:** An activity may save the order, then time out and be retried.
- **Decision:** A repeat from the same execution continues as normal.
- **Reason:** Otherwise an order could be treated as a duplicate of itself.
- **Implementation:** The order stores `executionName`, which is unique for every workflow run; `register_order` compares it.
- **Limitation:** Starting a new execution by hand for the same order counts as a duplicate.

#### 6. Resubmitting a rejected order
- **Scenario:** A customer may retry after a stock or payment rejection.
- **Decision:** A new `orderId` is required.
- **Reason:** Each ID keeps one final result.
- **Implementation:** `register_order` treats any existing ID as a duplicate.
- **Limitation:** Less convenient for the customer.

#### 7. What is saved for a rejected order?
- **Scenario:** An order may be rejected before its total is known.
- **Decision:** Always save the status and reason; save the total only if it was calculated; save no order items.
- **Reason:** A missing total is more honest than a zero.
- **Implementation:** `reject_order`.
- **Limitation:** The contents of a rejected order are only in the original file in the orders container.

### Pricing

#### 8. Discount and delivery
- **Scenario:** "Above $500" does not say whether delivery is included or what happens at exactly $500.
- **Decision:** The 10% discount applies when the subtotal is strictly above $500. Delivery is added afterwards and is not discounted.
- **Reason:** This follows the wording, and delivery is a service rather than a product.
- **Implementation:** `calculate_total`, using Decimal.
- **Limitation:** An order just above $500 can cost less than one at exactly $500.

#### 9. Price changes
- **Scenario:** A price may change during or after an order.
- **Decision:** The price read during `check_product` applies and is stored with the order.
- **Reason:** Past orders must not change.
- **Implementation:** `finalize_order` saves `unitPrice` in OrderItems and the totals in Orders.
- **Limitation:** A price change in the seconds between check and payment is not applied.

### Inventory

#### 10. When does stock change?
- **Scenario:** Deducting after payment could charge for an item that has just sold out.
- **Decision:** Hold stock before payment, consume it on confirmation, and release it on failure.
- **Reason:** Customers are only charged for stock that is held for them.
- **Implementation:** `reserve_inventory`, `finalize_order` and `compensate_order` move units between `availableQuantity` and `reservedQuantity`.
- **Limitation:** Stock is briefly unavailable to others while a payment is retried. An execution that is stopped manually can leave stock held.

#### 11. Partial availability
- **Scenario:** Some items are in stock and others are not.
- **Decision:** Reject the whole order.
- **Reason:** The brief does not mention split orders.
- **Implementation:** The workflow requires every item; `reserve_inventory` holds all items or none.
- **Limitation:** Some sales are lost.

#### 12. Two buyers, one last unit
- **Scenario:** Concurrent executions may both see the last unit as available.
- **Decision:** The first reservation wins; the other order is rejected before payment.
- **Reason:** Stock must never go below zero.
- **Implementation:** `reserve_inventory` checks the stock again inside the `UPDATE` itself, in one SQL transaction. A CHECK constraint also forbids negative stock.
- **Limitation:** Orders for the same popular product wait for each other's row lock.

### Payment and notification

#### 13. Temporary and permanent payment failures
- **Scenario:** The brief requires different handling but does not define the two types.
- **Decision:** Temporary failures get up to 3 retries with increasing delay, then the order is rejected. Permanent failures are rejected with no retry.
- **Reason:** A timeout may recover; a declined card will not.
- **Implementation:** `process_payment` raises a different named error for each; the retry rules in `workflows/steps.py` match those names.
- **Limitation:** Failures are simulated through a field in the order file.

#### 14. Payment succeeds but a later step fails
- **Scenario:** The order cannot be confirmed after the customer has paid.
- **Decision:** Retry, then refund and release the stock.
- **Reason:** A customer must not pay for an unconfirmed order.
- **Implementation:** `finalize_order` is retried, then the workflow calls `compensate_order`, which is safe to repeat. If the order was in fact confirmed and only the reply was lost, it changes nothing and the order continues as confirmed.
- **Limitation:** The refund is simulated. If compensation itself fails, manual action is needed.

#### 15. Notification failure
- **Scenario:** The order is complete but the message cannot be sent.
- **Decision:** Retry, then mark the notification as failed. The order result stays the same.
- **Reason:** A message problem must not affect payment or stock.
- **Implementation:** `send_notification` runs after the order result is saved, and its errors are handled separately.
- **Limitation:** Failed notifications are not sent again later. A retry can occasionally send the same message twice.

#### 16. Who is notified?
- **Scenario:** The brief does not say which results produce a message.
- **Decision:** Notify for confirmed and rejected orders, but not invalid or duplicate submissions.
- **Reason:** An invalid order may have no known customer, and a duplicate was already handled.
- **Implementation:** Only those paths reach `send_notification`.
- **Limitation:** Someone who sends an invalid file is not told.

### Reporting and monitoring

#### 17. Report period
- **Scenario:** The brief leaves the period open.
- **Decision:** The 24 hours before the scheduled time, nightly at 23:00 Istanbul time. The demo runs every five minutes.
- **Reason:** It gives one full business day per report, and demo reports always have data.
- **Implementation:** `report_timer` passes the time, rounded to the minute; `aggregate_orders` calculates the period.
- **Limitation:** Demo reports overlap and must not be added together. If the timer starts late, the period moves with it.

#### 18. No orders in the period
- **Scenario:** A report may have nothing to count.
- **Decision:** Still write a report, with zero values.
- **Reason:** A missing file would look like a failure.
- **Implementation:** A condition in the report workflow.
- **Limitation:** Quiet periods produce extra small files.

#### 19. What counts as processed?
- **Scenario:** Duplicates and technical failures could distort the totals.
- **Decision:** Processed = confirmed + rejected. Duplicates are excluded and technical failures are shown separately.
- **Reason:** The two required counts then add up to the total.
- **Implementation:** `aggregate_orders` groups by status in SQL.
- **Limitation:** Orders still in progress are not shown.

#### 20. How do rejections appear in monitoring?
- **Scenario:** A rejected order could be shown as a completed or a failed workflow.
- **Decision:** Handled rejections end as Completed; only technical errors end as Failed.
- **Reason:** Failure alarms then point to real problems.
- **Implementation:** The workflow returns a result for rejections and raises `OrderFailed` for technical errors.
- **Limitation:** The execution status alone does not show the business result.

#### 21. The workflow cannot be started
- **Scenario:** A file is uploaded, but the workflow cannot be started.
- **Decision:** Keep the event after all attempts have failed.
- **Reason:** Otherwise the order would be lost without a trace.
- **Implementation:** Undeliverable events go to the `event-dead-letter` container. Messages that fail five times go to the queue `order-events-poison`.
- **Limitation:** Nobody is told automatically, queue messages expire after some days, and the file must be uploaded again by hand.

## Deployment and configuration

The full step-by-step guide, including tests and cleanup, is [docs/azure-checklist.md](docs/azure-checklist.md). In short, in PowerShell, with the Azure CLI, Functions Core Tools v4, ODBC Driver 18 and Python 3.12 installed:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
az login
az group create --name order-lab --location <region>
az deployment group create --resource-group order-lab --name main --template-file infra\main.bicep --parameters prefix=orderlab adminLogin=<sign-in name> adminObjectId=<object ID> clientIp=<your IP>
.venv\Scripts\python scripts\setup_database.py --server <server> --database orderdb --app-name <function app>
cd app
func azure functionapp publish <function app> --python
```

The deployment prints the names of the server, function app and storage account. Submit an order with:

```powershell
.venv\Scripts\python scripts\submit_order.py --account <data storage account> samples\t1-valid.json
```

| Template parameter | Values |
|---|---|
| `reportSchedule` | `nightly` (default) or `demo` (every five minutes) |
| `reportEnabled` | `false` (default) or `true` |

**After the demonstration,** switch the schedule off and delete the resource group.

## Testing

[docs/test-results.md](docs/test-results.md) lists the 11 required scenarios and 4 extra ones, with expected and actual results. A result is recorded only after the test has run on Azure.

The local tests need no Azure account:

```powershell
.venv\Scripts\python -m pytest -n 6
```

They run the real workflows and activities, with SQLite in place of Azure SQL. They also repeat, interrupt and interleave steps to check that no order is paid twice and that stock always adds up.

An optional `simulation` object in an order file forces payment, notification or confirmation failures. It exists only for testing.

## Monitoring

Every workflow run has an instance ID, which is stored on the order. Application Insights shows the history of that instance: each step, each retry and the final state. Failed activities are also logged with their name and order ID. For example, the [history of test X3](docs/evidence/x3-history.txt) shows `finalize_order` failing four times, `compensate_order` running, and the instance ending as Failed. The queries are in the [checklist](docs/azure-checklist.md#12-monitoring-and-finding-a-failure-brief-section-56).

A rejected order is a normal result and ends as Completed. Only technical problems end as Failed, so a failed instance always needs attention. An alert rule, created by hand and not part of the Bicep template, sends an email when that happens ([setup](docs/azure-checklist.md#12-monitoring-and-finding-a-failure-brief-section-56)).

## Architecture and scalability questions

### 1. Workflow selection

*Standard or Express is a choice within AWS Step Functions. On Azure the matching decision was Durable Functions, whose behaviour is closest to Standard.*

- **Reliability:** the workflow handles payments, so it must survive restarts and must not lose its place. Durable Functions saves each step. An activity can still run twice, as with any system that retries, so every activity that writes data is safe to repeat.
- **Duration:** a normal order takes seconds, but retries make some much longer. On Azure, the workflow took 3 seconds for a normal order on its own (T1), 9 seconds for one that ran alongside four others (X1), 10 seconds with two payment retries and 23 seconds when all payment retries were used up (T6). A sleeping database took about 85 seconds to answer (X4), and the workflow waited for it instead of failing. Waiting between retries uses no computing time.
- **Volume and cost:** an order with two products needs 10 activity runs. At 100,000 orders that is one million activity runs, plus the workflow's own runs and the storage operations that save its history. An Express-style workflow without saved history would be cheaper, but it would be harder to show which step failed, and a crash between payment and confirmation would be harder to repair.

### 2. Database selection

Azure SQL was chosen for its transactions: reserving three products and updating the order either all happens or none of it does.

More concurrent functions mean more connections, because each activity opens its own and closes it after one short transaction. Three things keep this under control:

- The app is set to at most 5 instances with 10 activities each, so about 50 connections at once. This is a target rather than a guarantee: users have [reported](https://github.com/Azure/Azure-Functions/issues/2669) the plan going above its limit.
- The database size used here allows [75 concurrent workers](https://learn.microsoft.com/en-us/azure/azure-sql/database/resource-limits-vcore-single-databases), which leaves some room at that target.
- If the database is busy, the step waits and tries again instead of failing the order.

To grow, the database gets more vCores first, and the instance limit is raised to match. A key-value database such as DynamoDB or Cosmos DB would scale further without connection limits, but updating several products in one transaction is more restricted there.

### 3. Parallel processing

**In parallel:** `check_customer` and one `check_product` per item. They only read, and none needs another's result. The parallel checks take about as long as the slowest one, not the sum: in [test T1](docs/evidence/t1-history.txt) the three checks finished together in 0.23 seconds, while their separate times add up to 0.64.

**In sequence**, because each step needs the one before it:

1. `validate_order`: nothing can be checked before the file is known to be usable.
2. `register_order`: a duplicate must be stopped before any other work.
3. The checks, then `calculate_total`, which needs the prices.
4. `reserve_inventory` before `process_payment`, so that nobody pays for stock that is already gone.
5. `process_payment` before `finalize_order`, which confirms only a paid order.
6. `send_notification` last, because it reports the saved result.

Separate orders are independent and run at the same time.

### 4. Scalability

100,000 files in an hour is about 28 orders per second on average, and more in bursts. With two products per order, that means about 280 activity runs and 250 database transactions per second.

| Possible bottleneck | Why |
|---|---|
| Database | 1 vCore is sized for a demonstration. It would most likely be the first limit |
| App instances | The limit of 5 instances and 10 activities each is deliberate, to protect the database and the budget |
| Workflow storage | Durable Functions uses [4 partitions by default, at most 16](https://learn.microsoft.com/en-us/azure/durable-task/durable-functions/durable-functions-perf-and-scale), which limits how many instances can run workflow code |
| Popular products | Orders for the same product wait for each other's row lock, however large the database is |

**How a queue helps:** the assignment asks how Amazon SQS could improve the design. This system already has the equivalent, a storage queue between Event Grid and the workflow. Uploads are accepted at full speed, and waiting events stay in the queue. An event that fails five times moves to a separate poison queue instead of being lost.

**What is still missing:** `start_order` only starts workflows, so it empties the queue quickly and the backlog moves into Durable Functions. A real promotion would need a limit on how many workflows run at once, a larger database, more instances and partitions, and a load test. No load test has been done: the Azure tests ran at most five orders at a time. They also showed a delay before the workflow. In T1 the order was confirmed 25 seconds after the upload, although the workflow itself took 3.

### 5. Data consistency and reliability

**Two customers, one last unit.** Both orders may see the unit as available, because `check_product` only reads. The decision is made in `reserve_inventory`, where one statement checks and reduces the stock:

```sql
UPDATE Products SET availableQuantity = availableQuantity - ?, reservedQuantity = reservedQuantity + ?
WHERE productId = ? AND availableQuantity >= ?
```

The database lets one update finish before the other starts. The second finds too little stock, its whole transaction is undone, and the order is rejected before payment.

In test X1 both orders passed `check_product`. One was then confirmed; the other was refused by `reserve_inventory` and never charged, and the stock ended at 0. The two reservations ran 0.2 seconds apart, so the test shows the second check working, but not two updates waiting for the same row.

**Payment succeeds, a later step fails.** `finalize_order` is retried first. If it still fails, `compensate_order` refunds the payment and releases the stock in one transaction, and the order is saved as `FAILED`. If the order had in fact been confirmed and only the reply was lost, `compensate_order` sees that and changes nothing.

In test X3 `finalize_order` failed four times. The payment was refunded 15 seconds after it was taken, the stock was released, and the order was saved as `FAILED`.

**The same order twice.** The order ID is a primary key, so only one workflow can register it. The payment table also allows one payment per order. In test T8 the second upload started its own workflow, which stopped after `register_order`: there was still one payment, and the stock did not change.

## Known limitations

- **Simulated services:** payments, refunds and notifications are simulated.
- **Not proven under load:** the Azure tests did not make two transactions compete for the same row at the same instant, and the local tests use SQLite. Locking and deadlocks in Azure SQL are therefore not covered.
- **Small by design:** the instance limit and database size suit a demonstration, not 100,000 orders an hour.
- **Slow first order:** an unused database pauses, and took about 85 seconds to wake in test X4.
- **Manual work after a failed compensation:** the order is marked `COMPENSATION_FAILED`, and someone must refund the payment and release the stock.
- **Stopped workflows:** stopping a workflow by hand can leave stock reserved.
- **No automatic alert** for events in the dead-letter container or poison queue.
- **Poison queue not tested on Azure:** no message has failed five times there, so the move to `order-events-poison` is unproven. [Details](docs/azure-plan.md#risks).
- **Event Grid has more access than it needs:** its roles cover the whole data storage account, because the event subscription could not be created with narrower ones. [Details](docs/azure-plan.md#risks).
- **Late timer:** if the report starts late, its 24-hour period moves with it.

Each design decision above also lists its own limitation.
