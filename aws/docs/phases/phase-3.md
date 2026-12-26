# Phase 3: Order workflow, S3 trigger and failure paths

**Status:** written 2026-12-24, not verified on AWS. The full suite (436 tests) passes locally and `cfn-lint` reports nothing. Includes the failure paths that phase 4 tests on AWS.

**Done when (local part):** the files below exist, the full test suite passes and `cfn-lint` reports nothing. Phases 3 and 4 stay open until their tests pass on AWS.

The Lambda contracts and the general workflow rules are in [design.md](../design.md). This file defines the exact states, the trigger, the tests and the tasks. Reporting is in [phase-5.md](phase-5.md); the task list here covers both phases.

## Files

| File | Content |
|---|---|
| `statemachines/order_processing.asl.json` | The order workflow |
| `template.yaml` | Both workflows, the rule, the schedule, roles, logs, outputs |
| `samples/*.json` | One order file per test |
| `scripts/submit_order.py` | Uploads order files |
| `tests/asl_runner.py` | Runs the real ASL files locally |

## Order workflow

Top level: `QueryLanguage` is `JSONata`, `StartAt` is `SetDefaults`, plus a one-line `Comment`. Expressions are written without the `{% %}` marks below.

### Common settings

- **Lambda tasks:** `Resource` is `arn:aws:states:::lambda:invoke`; `Arguments` is `{"FunctionName": "${<FunctionName>FunctionArn}", "Payload": {...}}`, for example `${ValidateOrderFunctionArn}`. The function's answer is `$states.result.Payload`, called `Payload` below.
- **`executionName`** is always `$states.context.Execution.Name`.
- **`TimeoutSeconds`** is 30 on every task. It must cover a cold start (up to 10 seconds) plus the 10-second Lambda timeout.
- **Retry:** retriers are listed in this order. The first match is used, and each has its own counter.

| Retrier | ErrorEquals | Interval | Backoff | MaxAttempts | Other |
|---|---|---|---|---|---|
| NEVER | `OrderStateError` | - | - | 0 | Only where the Lambda can raise it |
| BUSY | `Lambda.TooManyRequestsException`, `TransactionCanceledException` | 1 | 2 | 6 | MaxDelaySeconds 10, JitterStrategy FULL |
| DEFAULT | `States.ALL` | 2 | 2 | 3 | JitterStrategy FULL |

- **CATCH(X)** means: `ErrorEquals: ["States.ALL"]`, next state X, and `Assign`:
  - `outcome`: `"FAILED"`
  - `reason`: `"TECHNICAL_ERROR"`
  - `detail`: `'<state name> failed with ' & $states.errorOutput.Error`

### Variables

`Assign` and `Output` of one state are evaluated together, so `Output` cannot use a variable assigned in the same state.

| Variable | Meaning |
|---|---|
| `orderId`, `customerId`, `order` | From ValidateOrder; null until then |
| `customer`, `products` | Results of the two checks |
| `pricedItems`, `totals` | From CalculateTotal; `totals` is null until then |
| `outcome` | `CONFIRMED`, `REJECTED` or `FAILED`: the result the workflow is heading for |
| `reason`, `detail` | Why the order was not confirmed |

### States

| State | Type | Payload or condition | Assign / Output | Retry | Catch | Next |
|---|---|---|---|---|---|---|
| SetDefaults | Pass | | Assign `orderId`, `customerId`, `order`, `totals`, `detail`: null; `outcome`: `"FAILED"`; `reason`: `"TECHNICAL_ERROR"` | | | ValidateOrder |
| ValidateOrder | Task | `{bucket: $states.input.detail.bucket.name, key: $states.input.detail.object.key}` | Assign `orderId`, `customerId`, `order` from Payload. Output Payload | BUSY, DEFAULT | CATCH(RecordFailure) | IsOrderValid |
| IsOrderValid | Choice | `$states.input.valid` -> RegisterOrder | | | | Default RecordInvalidOrder |
| RecordInvalidOrder | Task, RejectOrder Lambda | `{orderId, customerId, executionName, status: "REJECTED", reason: "INVALID_ORDER", detail: $join($states.input.errors, '; '), totals: null}` | Assign `outcome`: `"REJECTED"`, `reason`: `"INVALID_ORDER"` | NEVER, BUSY, DEFAULT | CATCH(RecordFailure) | OrderRejected |
| RegisterOrder | Task | `{order, executionName}` | Output Payload | BUSY, DEFAULT | CATCH(RecordFailure) | IsDuplicate |
| IsDuplicate | Choice | `$states.input.duplicate` -> DuplicateIgnored | | | | Default CheckCustomerAndProducts |
| CheckCustomerAndProducts | Parallel | Branches below | Assign `customer`: `$states.result[0]`, `products`: `$states.result[1]` | none, see below | CATCH(CompensateOrder) | IsOrderAllowed |
| IsOrderAllowed | Choice | 1. `$not($customer.eligible)` -> RejectOrder. 2. `$count($products[available = false]) > 0` -> RejectOrder | Rule 1 assigns `outcome`: `"REJECTED"`, `reason`: `$customer.reason`. Rule 2 assigns `outcome`: `"REJECTED"`, `reason`: `$products[available = false][0].reason` | | | Default CalculateTotal |
| CalculateTotal | Task | `{items: $products, deliveryType: $order.deliveryType}` | Assign `pricedItems`: Payload.items, `totals`: Payload.totals | BUSY, DEFAULT | CATCH(CompensateOrder) | ReserveInventory |
| ReserveInventory | Task | `{orderId, executionName, items: $pricedItems}` | Output Payload | NEVER, BUSY, DEFAULT | CATCH(CompensateOrder) | IsStockReserved |
| IsStockReserved | Choice | `$not($states.input.reserved)` -> RejectOrder | The rule assigns `outcome`: `"REJECTED"`, `reason`: `$states.input.reason` | | | Default ProcessPayment |
| ProcessPayment | Task | `{orderId, amount: $totals.totalAmount, paymentMethod: $order.paymentMethod, retryCount: $states.context.State.RetryCount, simulation: $order.simulation}` | | see below | see below | FinalizeOrder |
| FinalizeOrder | Task | `{orderId, executionName, items: $pricedItems, totals, simulation: $order.simulation}` | Assign `outcome`: `"CONFIRMED"` | NEVER, BUSY, DEFAULT | CATCH(CompensateOrder) | SendNotification |
| CompensateOrder | Task | `{orderId, executionName, items: $order.items}` | Output Payload | BUSY, DEFAULT | see below | AfterCompensation |
| AfterCompensation | Choice | 1. `$states.input.orderConfirmed` -> SendNotification. 2. `$outcome = 'REJECTED'` -> RejectOrder | Rule 1 assigns `outcome`: `"CONFIRMED"` | | | Default RecordFailure |
| RejectOrder | Task | `{orderId, customerId, executionName, status: "REJECTED", reason, detail: null, totals}` | | NEVER, BUSY, DEFAULT | CATCH(CompensateOrder) | SendNotification |
| RecordFailure | Task, RejectOrder Lambda | `{orderId, customerId, executionName, status: "FAILED", reason, detail, totals}` | | NEVER, BUSY, DEFAULT | `States.ALL`, assigns `detail`: `$detail & '; RecordFailure failed with ' & $states.errorOutput.Error` -> OrderFailed | OrderFailed |
| SendNotification | Task | `{orderId, customerId, status: $outcome, simulation: $order.simulation}` | | NEVER, BUSY, DEFAULT with MaxAttempts 2 | `States.ALL` -> MarkNotificationFailed, no Assign | WasOrderConfirmed |
| MarkNotificationFailed | Task, DynamoDB | see below | | see below | `States.ALL` -> WasOrderConfirmed, no Assign | WasOrderConfirmed |
| WasOrderConfirmed | Choice | `$outcome = 'CONFIRMED'` -> OrderConfirmed | | | | Default OrderRejected |
| OrderConfirmed | Succeed | | Output `{orderId, status: "CONFIRMED", totals}` | | | |
| OrderRejected | Succeed | | Output `{orderId, status: "REJECTED", reason}` | | | |
| DuplicateIgnored | Succeed | | Output `{orderId, status: "DUPLICATE"}` | | | |
| OrderFailed | Fail | | Error `$reason`, Cause `$detail` | | | |

### Details

**CheckCustomerAndProducts**
- Branch A: CheckCustomer (Task, end), payload `{customerId: $customerId}`, Output Payload.
- Branch B: CheckEachProduct (Map, end), `Items` is `$order.items`, `MaxConcurrency` 5, inline processor. Its one state is CheckProduct (Task, end), payload `{productId: $states.input.productId, quantity: $states.input.quantity}`, Output Payload.
- Both inner tasks have BUSY and DEFAULT. They have no Catch, because a Catch can only go to a state in the same branch. The Parallel's Catch handles their errors.
- The Parallel and the Map have no Retry: it would repeat the checks that already worked.
- MaxConcurrency 5 stops one large order from using a new account's low Lambda limit.

**ProcessPayment**
- Retry: `["PermanentPaymentError", "OrderStateError"]` with MaxAttempts 0; `["TemporaryPaymentError"]` with IntervalSeconds 2, BackoffRate 2, MaxAttempts 3 and no jitter, so the waits are 2, 4 and 8 seconds; BUSY; DEFAULT.
- Catch, all to CompensateOrder with the usual `detail`:
  - `PermanentPaymentError`: `outcome` `"REJECTED"`, `reason` `"PAYMENT_DECLINED"`
  - `TemporaryPaymentError`: `outcome` `"REJECTED"`, `reason` `"PAYMENT_UNAVAILABLE"`
  - `States.ALL`: as in CATCH

**CompensateOrder catch:** `States.ALL` -> RecordFailure. Assign `outcome`: `"FAILED"`, `reason`: `"COMPENSATION_FAILED"`, `detail`: `$detail & '; CompensateOrder failed with ' & $states.errorOutput.Error`. Every way into this state sets `detail` first.

**MarkNotificationFailed**
- `Resource`: `arn:aws:states:::dynamodb:updateItem`
- `TableName` `${OrdersTableName}`; `Key` `{"orderId": {"S": $orderId}}`; `UpdateExpression` `SET notificationStatus = :failed`
- `ConditionExpression`: `attribute_exists(orderId) AND (attribute_not_exists(notificationStatus) OR notificationStatus <> :sent)`. A message that was sent, but whose reply was lost, stays `SENT`.
- `ExpressionAttributeValues`: `{":failed": {"S": "FAILED"}, ":sent": {"S": "SENT"}}`
- Retry: `DynamoDB.ConditionalCheckFailedException` with MaxAttempts 0, then DEFAULT.

### Why the error paths are safe

- **Before registration** (ValidateOrder, RegisterOrder, RecordInvalidOrder): no stock is held and nothing is paid, so errors go straight to RecordFailure. RejectOrder chooses the right key itself.
- **After registration:** every unexpected error up to the saved result goes through CompensateOrder, including errors in RejectOrder. This cannot loop, because CATCH sets `outcome` to `FAILED`, which leads to RecordFailure.
- **No unpaid order is confirmed:** only FinalizeOrder writes `CONFIRMED`, and its transaction requires a `SUCCEEDED` payment.
- **No confirmed order is marked as failed:** RejectOrder only changes a `PROCESSING` order. If compensation keeps failing on an order that is in fact confirmed, the order stays `CONFIRMED` and only the execution shows Failed.
- **Not covered:** an execution that is stopped by hand, or that fails with `States.Runtime` or `States.DataLimitExceeded`, which cannot be caught. Stock can stay held (decision 10).

## Trigger

An `EventBridgeRule` event named `OrderUploaded` on the order state machine in `template.yaml`:

```yaml
Pattern:
  source: [aws.s3]
  detail-type: [Object Created]
  detail:
    bucket:
      name: [!Ref OrdersBucket]
    object:
      key: [{wildcard: "incoming/*.json"}]
```

- The workflow receives the whole event; there is no input transformer.
- SAM creates the rule's role, which may only call `states:StartExecution` on this workflow.
- **If starting fails:** EventBridge retries for up to 24 hours and 185 times. Permission errors and a missing target are not retried. After that the event would be lost, so the rule sends it to `FailedTriggersQueue`, which keeps it for 4 days. The rule has the fixed name `${AWS::StackName}-OrderUploaded`, so the queue's policy can allow this rule and nothing else. Output: `FailedTriggersQueueUrl`.
- **If an event is delivered twice:** RegisterOrder treats the second execution as a duplicate.
- No recursion: the workflow never writes to the orders bucket, and the reports bucket sends no events.

## template.yaml

One task owns this file, for both phases.

- **OrderProcessingStateMachine:** `AWS::Serverless::StateMachine`, name `${AWS::StackName}-OrderProcessing`, type STANDARD, `DefinitionUri: statemachines/order_processing.asl.json`.
  - `DefinitionSubstitutions`: `<Name>FunctionArn` for each of the 11 order functions, and `OrdersTableName`.
  - Permissions: `lambda:InvokeFunction` on exactly those 11 functions, `dynamodb:UpdateItem` on the Orders table, and the logging actions.
- **ReportingStateMachine**, its two functions, parameters and schedule: see [phase-5.md](phase-5.md#templateyaml).
- **WorkflowLogGroup:** `/aws/vendedlogs/states/${AWS::StackName}`, 14 days, deleted with the stack. Both workflows log to it with level ALL and `IncludeExecutionData: true`.
- **Logging actions**, which AWS requires on resource `*`: `logs:CreateLogDelivery`, `CreateLogStream`, `GetLogDelivery`, `UpdateLogDelivery`, `DeleteLogDelivery`, `ListLogDeliveries`, `PutLogEvents`, `PutResourcePolicy`, `DescribeResourcePolicies`, `DescribeLogGroups`.
- **New outputs:** `OrderProcessingStateMachineArn`, `ReportingStateMachineArn`, `FailedTriggersQueueUrl`.
- **One source of truth:** the rule and the schedule exist only in `template.yaml`. There is no `config/` folder; the README will link to the two sections.
- The template needs no `sam build`: no function has dependencies of its own, so `sam deploy` uploads the folders as they are.

## Samples

Customers and products come from the seed data. Delivery is `STANDARD` and the customer is `CUST-101` unless noted; payment is `CREDIT_CARD`.

| File | Order ID | Content | Expected |
|---|---|---|---|
| `t1-valid.json` | ORD-1001 | The brief's sample: 2 x P100, 1 x P200, EXPRESS | `CONFIRMED`, 154.90 |
| `t2-missing-field.json` | ORD-1002 | No `paymentMethod` | `REJECTED`, `INVALID_ORDER` |
| `t2-malformed.json` | - | JSON cut off in the middle | `REJECTED`, `INVALID_ORDER` |
| `t3-insufficient-stock.json` | ORD-1003 | 51 x P200 | `REJECTED`, `INSUFFICIENT_STOCK` |
| `t4-blocked-customer.json` | ORD-1004 | CUST-103, 1 x P100 | `REJECTED`, `CUSTOMER_BLOCKED` |
| `t5-multiple-products.json` | ORD-1005 | 1 x P100, 1 x P200, 2 x P300, EXPRESS | `CONFIRMED`, 694.41 |
| `t6-temporary-payment-failure.json` | ORD-1006 | 1 x P100, `temporaryPaymentFailures: 2` | `CONFIRMED` after 2 retries, 25.00 |
| `t6-retries-used-up.json` | ORD-1016 | 1 x P100, `temporaryPaymentFailures: 4` | `REJECTED`, `PAYMENT_UNAVAILABLE` |
| `t7-permanent-payment-failure.json` | ORD-1007 | 1 x P100, `permanentPaymentFailure: true` | `REJECTED`, `PAYMENT_DECLINED` |
| `t8-duplicate.json` | ORD-1001 | Same content as T1 | Duplicate ignored |
| `x1-last-unit-a.json`, `x1-last-unit-b.json` | ORD-2001, ORD-2002 | 1 x P400 each; CUST-101 and CUST-102 | One `CONFIRMED`, one `REJECTED` |
| `x2-notification-failure.json` | ORD-2003 | 1 x P100, `notificationFailure: true` | `CONFIRMED`, notification `FAILED` |
| `x3-finalize-failure.json` | ORD-2004 | 1 x P100, `finalizeFailure: true` | `FAILED`, refunded |

T9 and T10 use T1.

**`scripts/submit_order.py --stack-name <name> [--region <region>] [--order-id <id>] <file> [<file> ...]`**
- Reads `OrdersBucketName` from the stack outputs and uploads each file to `incoming/<file name>-<UTC time as YYYYMMDDTHHMMSSZ>.json`. Prints the bucket and key.
- Uploads the bytes unchanged. With `--order-id` (one file only, must be valid JSON) it replaces the order ID, so a test can be repeated for the video.
- Several files are uploaded one after another without a pause, for X1.
- Errors end with a clear message, as in `seed.py`.

## Local verification

**What can run the real ASL files here:** moto, already installed, contains a Step Functions interpreter taken from LocalStack. Its JSONata part is missing, but the pure-Python package `jsonata-python` can fill that gap. I tested this with a small workflow that has a Parallel, a Map with one item, Choice assignments, retries with `RetryCount`, and a Catch. It ran correctly in under 0.1 seconds. The key expressions gave the same results in the reference JSONata library.

Everything installs inside `.venv`; nothing else is needed. Docker is not used.

`tests/asl_runner.py` provides:

- `load_definition(file_name, substitutions)`: reads `statemachines/<file_name>` and replaces the `${...}` placeholders.
- `run(definition, event, name="exec-1", fail=None, lose_replies=(), before=None)`: runs one execution and returns an object with `status`, `output`, `error`, `cause`, `states` (names entered, in order), `calls` (list of `(function name, payload)`) and `waits` (retry delays, not really waited for).
  - Lambda calls go to the real handlers in `src/`. The function name is taken from the placeholder, so `${CheckProductFunctionArn}` becomes `check_product`.
  - `fail`: `{function: error name}` makes every call to that function fail without running it, or `{function: [name or None, ...]}` for each attempt in turn.
  - `lose_replies`: functions that do their work but whose replies are all lost, reported as `Sandbox.Timedout`.
  - `before`: `{function: callable}`, run once just before that function's first call, to interleave two orders.

### Tests

- **Structure**, for both ASL files: every state is reachable; every target exists; every path can end; every task has Retry, a Catch of its own or on an enclosing state, and a timeout above the Lambda timeout in `template.yaml`; `States.ALL` is alone and last; the error routes match "Why the error paths are safe"; `cfn-lint` accepts the definition inside a temporary template.
- **Contracts:** every payload has exactly the keys in design.md; every placeholder is defined in `template.yaml` and none is unused; the role may invoke exactly the functions the workflow calls.
- **Scenarios:** T1-T8 and X1-X3 from the sample files, plus:
  - an unexpected error in each task in turn; compensation failing; RejectOrder failing; RecordFailure failing
  - FinalizeOrder working but every reply lost, which must end as confirmed
  - SendNotification working but every reply lost, which must stay `SENT`
  - MarkNotificationFailed failing
  - After each: stock adds up, only confirmed orders are paid, and no execution is stuck.
- **Trigger:** the pattern has exactly the four conditions above.

### Known results of rare failures

- If compensation fails for good after payment, the order is `FAILED` with `COMPENSATION_FAILED`, the payment stays `SUCCEEDED` and the stock stays held. Somebody must refund it by hand (decision 14).
- If RejectOrder keeps failing, also in RecordFailure, the order stays `PROCESSING` and the execution shows Failed. Compensation has already run, so nothing is held or paid.
- If RejectOrder saved `REJECTED` but every reply was lost, the order stays `REJECTED`, the execution shows Failed and no message is sent.

### What this does not prove

- Two known differences: the runner records retry delays without jitter, and an error in a state's `Output` expression is not caught locally, while AWS would catch it.
- That AWS behaves like the interpreter. In particular, the AWS docs do not say that `RetryCount` is read again on each attempt; T6 depends on it. If it is not, T6 ends as `PAYMENT_UNAVAILABLE`, and ProcessPayment must count attempts in DynamoDB instead.
- That Step Functions reports a Python exception by its class name, or which name a Parallel's Catch receives. The design does not depend on the second.
- IAM permissions, the event pattern, SAM's generated roles and queue policy, Lambda timeouts, throttling and real transaction conflicts.

## Tasks for phases 3 and 5

| Task | Owns | Depends on | Verify |
|---|---|---|---|
| A. Test tools | `requirements-dev.txt`, `tests/conftest.py`, `tests/asl_runner.py`, `tests/test_asl_runner.py` | approval | `pytest tests/test_asl_runner.py`, then the full suite |
| B. Order workflow | `statemachines/order_processing.asl.json`, `tests/test_order_workflow.py` | A | its test file |
| C. Reporting | `src/aggregate_orders/`, `src/write_report/`, `statemachines/reporting.asl.json`, `tests/test_aggregate_orders.py`, `tests/test_write_report.py`, `tests/test_report_workflow.py` | A | its three test files |
| D. Infrastructure | `template.yaml`, `tests/test_template.py` | approval | `cfn-lint template.yaml`, its test file |
| E. Samples and upload | `samples/`, `scripts/submit_order.py`, `tests/test_submit_order.py` | approval | its test file |
| F. Whole-system tests | `tests/test_integration.py`: contracts between the ASL files and the template, and the sample scenarios | B, C, D, E | full suite |

A goes first. B, C, D and E then run in parallel; F comes last. The lead installs packages, reviews everything and updates the docs.

- **Packages, in `.venv` only:** `jsonata-python`, moto's `stepfunctions` extra, and `pytest-xdist`, which cuts the suite from 52 to 17 seconds. moto is pinned to 5.2.7, because the runner replaces some of its internal functions.
- **Run the tests:** `.venv\Scripts\python -m pytest -n 8`
