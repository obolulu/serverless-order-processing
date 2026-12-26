# Azure Port: Plan and Task Details

**Why:** the instructor allows Azure instead of AWS (reported by the student on 2026-12-25; keep the written confirmation). The brief still names AWS services, so each one is replaced by its closest Azure equivalent. Business rules do not change: the [design decisions](../README.md#business-assumptions-and-design-decisions) still apply.

The finished AWS version is kept unchanged in `aws/` as the reference. Nothing in it is imported by the Azure version.

## Target architecture

```
orders container (incoming/*.json)
  -> Event Grid (filter) -> storage queue order-events -> start_order -> order_processing -> activities -> Azure SQL
       (undeliverable) -> dead-letter container      (fails 5 times) -> order-events-poison
timer report_timer -> reporting -> activities -> Azure SQL (read) -> reports container
Logs, failures, metrics -> Application Insights
```

| AWS | Azure | Notes |
|---|---|---|
| S3 | Blob Storage | Containers `orders` and `reports` |
| EventBridge rule | Event Grid subscription | Filter: `BlobCreated`, subject begins with `.../containers/orders/blobs/incoming/` **and** ends with `.json` |
| (SQS, proposed only) | Storage queue between Event Grid and the workflow | Buffers bursts, and can be deployed before the code exists |
| Step Functions | Durable Functions, Python | Workflow is code; there is no ASL file |
| Lambda | Azure Functions activities, Flex Consumption, Python 3.12 | One module per activity |
| DynamoDB | Azure SQL Database, serverless | Real transactions over several products |
| EventBridge Scheduler | Timer trigger | |
| CloudWatch | Application Insights | |
| SAM | Bicep | |
| IAM roles | Managed identity and role assignments | No passwords or keys anywhere |

### Choices that need explaining

- **Retries** are written in the workflow (`workflows/steps.py`), because Python's `RetryOptions` cannot choose by error type or increase the delay. The parallel checks use the built-in `call_activity_with_retry`.
- **Error names:** only text survives between an activity and the workflow. The activity wrapper puts `error_name=<Class>;` in the message, and the workflow reads it back.
- **Instance ID = Event Grid event ID.** An event delivered twice normally starts one workflow. Two deliveries at the same instant can both pass the check; `host.json` then refuses to replace the running one. As a last defence, `executionName` is the instance ID plus `context.new_uuid()`, which differs for every run but not on replay, so a second run is treated as a duplicate order.
- **Durable storage:** the default Azure Storage provider. Durable Task Scheduler has a visual dashboard and could replace it later by changing `host.json` and adding one resource. Decide in phase 6.
- **Time zone:** timers run in UTC. 23:00 in Istanbul is always 20:00 UTC, as Turkey has no daylight saving time.
- **Late reports:** the report time is the timer's real start, rounded to the minute. If the app was down at the scheduled time, the 24-hour period shifts with it.
- **IDs are case-sensitive** in SQL through a binary collation, as they were in DynamoDB.

## Phases

| Done | # | Phase | Done when |
|---|---|---|---|
| [x] | A1 | **Code:** tasks 1-6 below | All local tests pass |
| [ ] | A2 | **Setup** (student): Azure account, budget alert, Azure CLI, Functions Core Tools, ODBC Driver 18, git repository | `az account show` works |
| [x] | A3 | **Deploy:** Bicep, database setup, code (from here, follow [azure-checklist.md](azure-checklist.md)) | Seeded rows are visible; all functions are listed |
| [x] | A4 | **Order workflow and failure paths** | T1-T10 and X1-X3 pass on Azure |
| [x] | A5 | **Reporting** | T11 and X4 pass on Azure |
| [x] | A6 | **Monitoring:** failure query, alert, screenshots | A failed step can be traced to its cause |
| [ ] | A7 | **README**, five answers in Azure terms, diagram (student) | Checklists in submission.md are complete |
| [ ] | A8 | **Video**, submission, then delete the resource group | Links open in a private window; no resources remain |

## Risks

- **Local tests use SQLite** with the same SQL text. The A4 tests ran on Azure SQL, but no two of their transactions were seen competing for the same row at the same instant. Set `TEST_SQL_CONNECTION` to run the database tests on a real, empty database.
- **Auto-pause:** a paused database refuses the first connections. The busy retries wait 60 seconds in total, plus about 15 seconds for each failed attempt. In X4 the database took about 85 seconds to wake and the fifth of seven attempts succeeded. Before the video, wake it with a query.
- **Poison queue not proven yet:** T1 showed that Event Grid's messages can be read as `host.json` expects and that the app's roles on `order-events` are enough. Its role on `order-events-poison` has not been used; if it is not enough, messages that keep failing do not reach that queue.
- **Instance limit:** `maximumInstanceCount` is 5, but [users report](https://github.com/Azure/Azure-Functions/issues/2669) apps going above it. Watch the instance count and database connections during the tests.
- **Role assignments** can take minutes to work after deployment.
- **Event Grid's roles are on the whole data storage account.** With roles on only the `order-events` queue and the `event-dead-letter` container, creating the subscription failed three times (2026-12-26); it worked at once with the [account-level roles Microsoft documents](https://learn.microsoft.com/en-us/azure/event-grid/managed-service-identity). The cost is that its identity could also write to the other containers and queue.
- **Region:** the student subscription allows five regions (listed in the [checklist](azure-checklist.md)). France Central had room for SQL and Flex Consumption.

---

# Task details

## Repository layout

```
app/                       deployed folder
  function_app.py          triggers and registrations only
  host.json  requirements.txt  .funcignore
  common.py  db.py  storage.py
  activities/<name>.py     one module per activity: run(event) -> dict
  workflows/steps.py  order_processing.py  reporting.py
sql/schema.sql
infra/main.bicep
scripts/setup_database.py  submit_order.py
data/  samples/            unchanged
tests/                     conftest.py, helpers.py, workflow_runner.py, test_*.py
pytest.ini  requirements-dev.txt
```

`pytest.ini`: `pythonpath = app tests scripts`, `testpaths = tests`.

## Shared rules

- Activity input and output are exactly the contracts in `aws/docs/design.md` ("Lambda contracts" and "Report contracts"), with these changes: ValidateOrder takes `{container, blob}`; WriteReport returns `{container, blob}`; a new activity `mark_notification_failed` takes `{orderId}` and returns `{orderId, notificationStatus}`.
- Port behaviour from `aws/src/<name>/app.py`. Keep money as Decimal, passed as text with two decimals. Keep each error meaning.
- Activities never call each other. Workflows never do I/O, read the clock or use random values; they use only `context`.
- Every write is safe to repeat.
- `DuplicateKeyError` and `DatabaseBusyError` appear only when leaving `db.transaction()`, so catch them outside the `with`.
- Call helpers through their module (`db.transaction()`, `storage.read_blob()`), so the test fixtures take effect.
- Code is short and plain; comments only where the reason is not obvious.

## Task 1. Foundation

Owns `app/common.py`, `app/db.py`, `app/storage.py`, `sql/schema.sql`, `app/requirements.txt`, `requirements-dev.txt`, `pytest.ini`, `tests/conftest.py`, `tests/helpers.py`, `tests/test_common.py`, `tests/test_db.py`, `tests/test_storage.py`.

**common.py:** the five errors from `order_common.py`, plus `DatabaseBusyError` and `DuplicateKeyError`; `money`, `money_text`, `log` (through `logging.info`, one JSON line); `now_utc()` (naive UTC datetime, whole seconds); `time_text(dt)` (`2026-12-23T20:00:00Z`).

**db.py**
- `connect()`: imports pyodbc inside the function; `pyodbc.connect(os.environ["SQL_CONNECTION_STRING"], autocommit=False, timeout=30)`; sets the connection's query timeout to 30.
- `transaction()`: context manager that yields a cursor; commits, or rolls back on any error; always closes. Driver errors, including those from connecting and committing, become `DuplicateKeyError` (2627, 2601) or `DatabaseBusyError` (1205, 40613, 40197, 40501, 49918, 49919, 49920, 10928, 10929, SQLSTATE 40001, 08xxx, HYT00, HYT01); others pass unchanged. Recognise errors by content, without importing pyodbc at module level.
- `fetch_one(cursor, sql, *params)` returns a dict or None; `fetch_all` returns a list of dicts.

**SQL style:** `?` parameters. Use only statements that SQLite also accepts, plus the hint ` WITH (UPDLOCK)`, which the test connection removes. No `MERGE`, `OUTPUT`, `TOP` or SQL date functions.

**schema.sql:** plain `CREATE TABLE`/`CREATE INDEX` statements separated by `;`, no `GO`. Columns are the attributes of the data model in `aws/docs/design.md`, without `processedDate`. ID columns are `NVARCHAR(n) COLLATE Latin1_General_100_BIN2` (64; every `orderId` column 120, because of `UNREGISTERED#<id>` and because foreign key columns must match), money `DECIMAL(18,2)`, quantities `INT`, times `DATETIME2(0)`.
- Primary keys as in the data model. Foreign keys: OrderItems to Orders and Products, Payments to Orders. None on `Orders.customerId`, since unknown customers are recorded.
- CHECK: both product quantities `>= 0`, price `>= 0`, item quantity `> 0`, and the allowed values of every status column.
- Index on `Orders(processedAt) INCLUDE (status, totalAmount)`.

**storage.py:** `read_blob(container, blob, max_bytes)` returns bytes, or None if the blob is larger (checked before downloading); `write_blob(container, blob, data, content_type)` overwrites. Client is cached, from `DATA_STORAGE_URL` and `DefaultAzureCredential`, imported inside the function.

**conftest.py:** fixture `database` replaces `db.connect` with an in-memory SQLite connection that lives for the test: loads `sql/schema.sql`, removes `WITH (UPDLOCK)` and `INCLUDE (...)`, registers the collation, Decimal and datetime conversion, an exact Decimal `SUM`, and turns on foreign keys. If `TEST_SQL_CONNECTION` is set, it uses that database instead, refusing to start unless its name contains `test`, and clears the tables around each test; run it without `-n`, since all tests share it. Fixture `blobs` replaces the storage functions with a dict.

## Task 2. Order activities

Owns `app/activities/` except the two report modules, and one test file per activity. Modules: `validate_order`, `register_order`, `check_customer`, `check_product`, `calculate_total`, `reserve_inventory`, `process_payment`, `finalize_order`, `compensate_order`, `reject_order`, `send_notification`, `mark_notification_failed`.

- **Pattern for writes:** in one transaction, read the order `WITH (UPDLOCK)`, decide from its state, then write. This replaces the DynamoDB conditions. Update products in `productId` order, so two orders cannot deadlock on them.
- **reserve_inventory:** already `RESERVED` by this execution returns reserved; not `PROCESSING`/`NONE` or another execution raises `OrderStateError`; each product `UPDATE ... WHERE productId = ? AND availableQuantity >= ?` must change one row, else roll everything back and return `INSUFFICIENT_STOCK`.
- **process_payment:** a saved payment wins; `DuplicateKeyError` on insert means use the saved one.
- **finalize_order:** requires a `SUCCEEDED` payment; writes order, stock and items in one transaction. Already confirmed by this execution returns the saved result.
- **compensate_order:** refund and stock release in one transaction. A confirmed order is left alone and returns `orderConfirmed: true`.
- **mark_notification_failed:** never replaces `SENT`; returns the stored status.

## Task 3. Workflows

Owns `app/workflows/`, `tests/workflow_runner.py`, `tests/test_steps.py`, `tests/test_order_workflow.py`, `tests/test_report_workflow.py`.

**steps.py:** `call_step(context, name, payload, rules, count_retries=False)`, used with `yield from`. It calls the activity; on an error it finds the first matching rule, waits with `context.create_timer`, and tries again. Each rule has its own counter. When used up, it raises `StepFailed(step, error)`. With `count_retries`, the payload gets `retryCount`, the total retries so far. An error without a name is `UnknownError`.

| Rule | Errors | Waits (seconds) |
|---|---|---|
| NEVER | `OrderStateError` | none |
| BUSY | `DatabaseBusyError` | 1, 2, 4, 8, 15, 30 |
| DEFAULT | any | 2, 4, 8 |
| Payment | `PermanentPaymentError`: none; `TemporaryPaymentError`: 2, 4, 8 | first in the list |
| Notification DEFAULT | any | 2, 4 |

**order_processing(context):** a generator with the same behaviour as the state table in `aws/docs/phases/phase-3.md`, including every catch, reason and `detail` text (`'<step> failed with <error>'`). Input `{container, blob}`; `executionName` is `<instance ID>_<context.new_uuid()>`.
- Customer check and all product checks run together in one `context.task_all`, each through `call_activity_with_retry` (2 seconds, 4 attempts). This is the Parallel and the Map. If one check fails, the workflow still waits for the others before going on: `task_all` raises at the first failure, but the host waits for all, and continuing early would break the replay.
- Sets `context.set_custom_status` to the current step.
- Returns `{orderId, status, ...}` for `CONFIRMED`, `REJECTED` and `DUPLICATE`. Technical failures raise `OrderFailed("<reason>: <detail>")` after they are recorded, so the instance shows Failed.

**reporting(context):** aggregate, then write with note null or `"No orders were processed in this period."`; failures raise `ReportFailed`.

**workflow_runner.py:** runs a workflow generator against the real activities with a fake context, with the options of `aws/tests/asl_runner.py` (`fail`, `lose_replies`, `before`) and results `status`, `output`, `error`, `calls`, `waits`. Activity errors pass through the same text conversion as production.

## Task 4. Triggers and reporting

Owns `app/function_app.py`, `app/host.json`, `app/.funcignore`, `app/starter.py`, `app/activities/aggregate_orders.py`, `app/activities/write_report.py` and their tests.

- **function_app.py:** `df.DFApp`; registers both workflows and all 14 activities by module name through one wrapper that raises `RuntimeError("error_name=<Class>; <message>")` and logs the failure with its order ID. The wrapper's text conversion lives in `common.py` as `error_text(error)`.
- **start_order:** queue trigger on `order-events`, connection `DataStorage`. `starter.parse_event(event)` returns `(instance_id, {container, blob})`, or None for anything that is not a `BlobCreated` for `orders/incoming/*.json`. If the instance exists, do nothing.
- **report_timer:** schedule `%REPORT_SCHEDULE%`; returns at once unless `REPORT_ENABLED` is `true`. `starter.report_time(now)` rounds to the nearest minute. Instance ID `report-<time>`, so one slot runs once.
- **aggregate_orders:** one query grouped by status over `processedAt >= start AND processedAt < end`.
- **host.json:** version 2.0, extension bundle `[4.32.0, 5.0.0)`, function timeout 5 minutes, queue `maxDequeueCount` 5, 10 activities and 10 orchestrations at once per instance, no sampling of exceptions or requests.

## Task 5. Infrastructure and scripts

Owns `infra/main.bicep`, `scripts/`, `docs/azure-checklist.md`, `tests/test_scripts.py`, `tests/test_infra.py`.

- **main.bicep** (resource group scope), parameters: `prefix`, `location`, `adminLogin`, `adminObjectId`, `clientIp`, `reportSchedule` (`nightly` default, `demo`), `reportEnabled` (false). Creates Log Analytics, Application Insights, a host storage account, a data storage account (containers `orders`, `reports`, `event-dead-letter`; queues `order-events`, `order-events-poison`), Flex Consumption plan and app with a system identity, Azure SQL server with Entra-only sign-in, serverless database with the free limit and auto-pause, firewall rules for Azure services and `clientIp`, and the Event Grid system topic and subscription.
- Shared-key access is off on both storage accounts. The app gets only the roles it needs; the student gets blob contributor on the data account; Event Grid sends with its own identity.
- App settings: `AzureWebJobsStorage__accountName`, `DataStorage__queueServiceUri`, `DATA_STORAGE_URL`, `SQL_CONNECTION_STRING` (Driver 18, `ActiveDirectoryMsi`, no password), `REPORT_SCHEDULE`, `REPORT_ENABLED`, `APPLICATIONINSIGHTS_CONNECTION_STRING`.
- **setup_database.py** `--server --database --app-name`: signs in through the Azure CLI; creates missing tables, the app's database user with read and write roles, and resets seed customers and products. Never touches orders or payments.
- **submit_order.py** `--account <name> [--order-id <id>] <file>...`: as the AWS script, uploading to `orders/incoming/`.
- **azure-checklist.md:** replaces `aws/docs/aws-checklist.md`: account, budget, tools, deploy, seed, run every test, schedule on and off, evidence, cleanup.

## Task 6. Whole-system tests

Owns `tests/test_integration.py`: every sample file through trigger parsing, workflow, activities and database, with the results in the phase-3 samples table; T9-T11 and X1-X4; errors in every step in turn; lost replies; event delivered twice. After each: stock adds up, only confirmed orders are paid, no order is left `PROCESSING` unless every way to record it failed. Also: activity names used by workflows match those registered in `function_app.py`, and app settings used by the code are defined in Bicep.

## Order of work

Task 1 first. Then 2, 3, 4 and 5 in parallel; each touches only its own files. Then 6. The lead reviews each task and updates the other docs.
