# Phase 5: Reporting

**Status:** written 2026-12-24, not verified on AWS. The tests pass locally.

**Done when (local part):** the files exist and their tests pass locally. Phase 5 stays open until T11 and X4 pass on AWS.

The function contracts are in [design.md](../design.md#report-contracts). The retriers BUSY and DEFAULT, the test runner and the task list are in [phase-3.md](phase-3.md); reporting is task C, and `template.yaml` belongs to task D.

## AggregateOrders (`aggregate_orders`)

1. Read `scheduledTime` with `datetime.fromisoformat`. It must include a time zone, else `ValueError`. Convert it to UTC and drop fractions of a second.
2. `periodEnd` is that time and `periodStart` is 24 hours earlier. An order belongs to the period if `periodStart <= processedAt < periodEnd`, so two nightly reports never count an order twice or miss one.
3. Query `processedDate-processedAt-index` once per UTC date in the period, from `periodStart` to `periodEnd` minus one second. That is two dates, or one if the period starts at midnight UTC.
   - Key condition: `processedDate = :date AND processedAt BETWEEN :start AND :last`, where `:last` is `periodEnd` minus one second. Times are whole seconds, so this is exact.
   - Read only `status` and `totalAmount`. Follow `LastEvaluatedKey` until there are no more pages.
4. Count `CONFIRMED`, `REJECTED` and `FAILED`. Revenue is the Decimal sum of `totalAmount` of the `CONFIRMED` orders.
5. No orders gives zeros and `"0.00"`, not an error.

The function only reads, so a retry is safe.

## WriteReport (`write_report`)

- Key: `reports/<date>/report-<periodEnd with ":" replaced by "-">.json`, for example `reports/2026-12-23/report-2026-12-23T20-00-00Z.json`. The date is the UTC date of `periodEnd`.
- The name depends only on the scheduled time, so a retry or a second delivery replaces the same report. Only `generatedAt` can differ.
- The body is indented JSON, content type `application/json`.

```json
{
  "generatedAt": "2026-12-23T20:00:04Z",
  "periodStart": "2026-12-22T20:00:00Z",
  "periodEnd": "2026-12-23T20:00:00Z",
  "totalProcessed": 7,
  "successful": 3,
  "rejected": 4,
  "technicalFailures": 1,
  "totalRevenue": "874.31",
  "note": null
}
```

## Report workflow

`statemachines/reporting.asl.json`: JSONata, with the same common settings as the order workflow. `FAILED(X)` is a Catch on `States.ALL` to ReportFailed that assigns `detail`: `'X failed with ' & $states.errorOutput.Error`.

| State | Type | Payload or condition | Assign / Output | Retry | Catch | Next |
|---|---|---|---|---|---|---|
| AggregateOrders | Task | `{scheduledTime: $states.input.scheduledTime}` | Assign `summary`: Payload. Output Payload | BUSY, DEFAULT | FAILED(AggregateOrders) | AnyOrders |
| AnyOrders | Choice | `$summary.totalProcessed + $summary.technicalFailures > 0` -> WriteReport | | | | Default WriteEmptyReport |
| WriteReport | Task | `{summary: $summary, note: null}` | Output Payload | BUSY, DEFAULT | FAILED(WriteReport) | ReportSaved |
| WriteEmptyReport | Task, WriteReport Lambda | `{summary: $summary, note: "No orders were processed in this period."}` | Output Payload | BUSY, DEFAULT | FAILED(WriteEmptyReport) | ReportSaved |
| ReportSaved | Succeed | | | | | |
| ReportFailed | Fail | | Error `"REPORT_FAILED"`, Cause `$detail` | | | |

## template.yaml

- **Parameters**
  - `ReportSchedule`: `nightly` (default) or `demo`. The condition `UseDemoSchedule` picks `rate(5 minutes)`; otherwise `cron(0 23 * * ? *)`. The time zone is always `Europe/Istanbul`; it has no effect on a rate.
  - `ReportScheduleState`: `DISABLED` (default) or `ENABLED`.
- **ReportingStateMachine:** name `${AWS::StackName}-Reporting`, STANDARD, same log group and logging actions. Substitutions `AggregateOrdersFunctionArn` and `WriteReportFunctionArn`; may invoke only those two functions.
- **Schedule:** a `ScheduleV2` event named `ReportSchedule`.
  - Name `${AWS::StackName}-report`, flexible window `OFF`
  - Input `{"scheduledTime": "<aws.scheduler.scheduled-time>"}`; Scheduler replaces the keyword with, for example, `2026-12-23T20:00:00Z`
  - RetryPolicy: 3 attempts, maximum age 3600 seconds
  - SAM creates its role, which may only start this workflow.
- **Functions:** settings as in design.md. AggregateOrders may only `dynamodb:Query` the index. WriteReport may only `s3:PutObject` on `reports/*` in the reports bucket, and has the extra variable `REPORTS_BUCKET`.

A new or newly enabled `rate` schedule runs at once, then every five minutes.

**Turning it on and off** is another `sam deploy` with different parameter values, so the template always matches what is deployed.

## Test cases

- **AggregateOrders:** orders exactly at `periodStart` (counted), one second before it, one second before `periodEnd` (counted) and exactly at `periodEnd`; both UTC dates; a period starting at midnight UTC; several pages; revenue without rounding errors; unfinished orders ignored; invalid files saved as `UNREGISTERED#...` counted as rejected; no orders; a scheduled time with another offset, with fractions, and without a time zone.
- **WriteReport:** exact key and body; called twice gives one file; zero values.
- **Workflow:** with orders; without orders; each function failing for good; a failure that recovers.
- **`tests/conftest.py`** (task A) gains a `reports-bucket` and the variable `REPORTS_BUCKET`.

## Notes for the AWS tests

- **Run X4 first**, straight after seeding. A demo report covers the last 24 hours, so once any order has been processed, the next empty period is a day away.
- To compare T11 with the database, stop uploading, wait for the next report, then count the orders in its period.
- The index is eventually consistent, so an order that finishes seconds before the cutoff can be missing from that report (decision 17).
