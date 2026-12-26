# AWS Checklist

What to do once you have an AWS account, in order. Run the commands in PowerShell, in the project folder. What each test must show is in [test-results.md](test-results.md); record results there only after they have run on AWS.

Never put passwords, access keys or your account number in the repository. Hide the account number in screenshots.

## 1. Account and budget

- [ ] Create the account and switch on MFA for the root user.
- [ ] Console > Billing and Cost Management > Budgets: create a **Zero spend budget** and a **Monthly cost budget** (for example $5) with your email address.
- [ ] In IAM, create a user for yourself with console access, MFA and the policy `AdministratorAccess`. That is broad, but this account is only for the assignment. Use this user from now on, not root.
- [ ] Choose the region. The commands below use `eu-central-1` (Frankfurt). Select the same region in the console.

## 2. Tools

- [ ] AWS CLI, version 2.32.0 or later: `msiexec.exe /i https://awscli.amazonaws.com/AWSCLIV2.msi`
- [ ] SAM CLI: [download the 64-bit installer](https://github.com/aws/aws-sam-cli/releases/latest/download/AWS_SAM_CLI_64_PY3.msi)
- [ ] Open a new PowerShell window and check: `aws --version`, `sam --version`

## 3. Sign in

`aws login` signs in through the browser, so no access key is stored. The second profile passes that sign-in on to SAM and to the Python scripts, which may not support it directly.

One time only:

```powershell
aws login --profile signin --region eu-central-1
aws configure set credential_process "aws configure export-credentials --profile signin --format process" --profile order-lab
aws configure set region eu-central-1 --profile order-lab
```

In every new PowerShell window:

```powershell
$env:AWS_PROFILE = "order-lab"
$Stack = "order-lab"
```

- [ ] `aws sts get-caller-identity` shows your user. If the sign-in has expired (12 hours at most), run `aws login --profile signin` again.

## 4. Lambda limit

```powershell
aws lambda get-account-settings --query "AccountLimit.ConcurrentExecutions"
```

- [ ] Write the number down; it is also useful for architecture question 4. New accounts often have a low limit such as 10. That is enough for these tests: one order uses at most 6 Lambdas at once, and throttled calls are retried.

## 5. Deploy

```powershell
.venv\Scripts\python -m pytest -n 8
sam deploy --stack-name $Stack --region eu-central-1 --resolve-s3 --capabilities CAPABILITY_IAM --parameter-overrides ReportSchedule=demo ReportScheduleState=DISABLED
```

- [ ] The tests pass first.
- [ ] The stack ends as `CREATE_COMPLETE`. If it fails, the first failed line in the output is the cause. Fix it, delete the failed stack with `sam delete --stack-name $Stack`, and deploy again.
  An error that a workflow's role may not access the log destination is usually timing: AWS had not finished creating the role. Deploying again should solve it.
- [ ] Note the bucket and table names from the outputs.
- [ ] Screenshots: the stack's resources, the Lambda list, both workflow graphs.

`sam build` is not needed.

## 6. Seed

```powershell
.venv\Scripts\python scripts\seed.py --stack-name $Stack --region eu-central-1
```

- [ ] DynamoDB > Explore items shows 3 customers and 4 products. This completes phase 1.

Seeding again resets prices and stock. Do it only while no order is running.

## 7. X4 first: a report with no orders

Do this **before uploading any order**. A report covers the last 24 hours, so after the first order the next empty period is a day away.

Switch the schedule on:

```powershell
sam deploy --stack-name $Stack --region eu-central-1 --resolve-s3 --capabilities CAPABILITY_IAM --parameter-overrides ReportSchedule=demo ReportScheduleState=ENABLED
```

- [ ] An execution of `order-lab-Reporting` appears by itself, at once or within five minutes, and takes the `WriteEmptyReport` path.
- [ ] The reports bucket has a file under `reports/` with zeros and the note.
- [ ] Evidence for X4: the execution graph and the report.

Then switch it off: the same command with `ReportScheduleState=DISABLED`.

## 8. Order tests

Upload a file like this, then open Step Functions > `order-lab-OrderProcessing` and select the newest execution:

```powershell
.venv\Scripts\python scripts\submit_order.py --stack-name $Stack --region eu-central-1 samples\t1-valid.json
```

Never start an execution by hand; the upload must start it. For every test, save the execution graph and the row in the Orders table.

| Step | Upload | Also check and capture |
|---|---|---|
| T9, before | - | Products table: P100 has 100, P200 has 50 |
| T1 | `t1-valid.json` | `CONFIRMED`, 154.90; rows in Orders, OrderItems and Payments. **If nothing starts,** see section 11 |
| T9, after | - | P100 has 98, P200 has 49, `reservedQuantity` is 0 |
| T8 | `t8-duplicate.json` | Ends in `DuplicateIgnored`; still one payment; stock unchanged since T9 |
| T10 | - | Change P100's price to 99 in the Products table. ORD-1001 and its items still show the old amounts. Change it back to 25 |
| T2 | `t2-missing-field.json`, then `t2-malformed.json` | Rows under `UNREGISTERED#...`, `INVALID_ORDER`; no payment |
| T3 | `t3-insufficient-stock.json` | `INSUFFICIENT_STOCK`; P200 unchanged |
| T4 | `t4-blocked-customer.json` | `CUSTOMER_BLOCKED`; no payment |
| T5 | `t5-multiple-products.json` | Three Map iterations; discount 75.49, delivery 15.00, total 694.41 |
| T6 | `t6-temporary-payment-failure.json` | **Most important check.** ProcessPayment fails twice and then succeeds; `retryCount` in its input is 0, 1, 2; one payment |
| T6 | `t6-retries-used-up.json` | Four attempts with growing delays; `PAYMENT_UNAVAILABLE` |
| T7 | `t7-permanent-payment-failure.json` | One attempt; `PAYMENT_DECLINED`; `RELEASED`; stock is back |
| X1 | `x1-last-unit-a.json x1-last-unit-b.json` in one command | One `CONFIRMED`, one `REJECTED`; P400 has 0 |
| X2 | `x2-notification-failure.json` | `CONFIRMED`, `notificationStatus` `FAILED`, one payment |
| X3 | `x3-finalize-failure.json` | Execution Failed; order `FAILED`, payment `REFUNDED`, stock is back |

**To repeat a test,** use a new order ID, because a used one counts as a duplicate. For X1, seed again first and upload the two files one after the other with new IDs.

```powershell
.venv\Scripts\python scripts\submit_order.py --stack-name $Stack --region eu-central-1 --order-id ORD-3001 samples\t1-valid.json
```

**If T6 ends as `PAYMENT_UNAVAILABLE` and `retryCount` is always 0,** Step Functions does not update that value between attempts. AWS does not document this. ProcessPayment must then count its attempts in DynamoDB; ask Claude to change it.

## 9. T11: the scheduled report

- [ ] Stop uploading. Switch the schedule on as in section 7 and wait for a run.
- [ ] Compare the report with the Orders table. If every file above was uploaded exactly once and nothing else, it shows:
  - successful 5 (T1, T5, T6, X1, X2), rejected 7 (T2 twice, T3, T4, T6, T7, X1), processed 12
  - technical failures 1 (X3)
  - revenue 1049.31 (154.90 + 694.41 + 25.00 + 150.00 + 25.00)
- [ ] Evidence: the execution, the report, and Scheduler > Schedules showing the schedule.
- [ ] **Switch the schedule off again.**

For the nightly setting, deploy with `ReportSchedule=nightly ReportScheduleState=ENABLED`.

## 10. Find a failure (brief section 5.6)

- [ ] Open the X3 execution: FinalizeOrder is marked as caught, and the execution's error and cause name it.
- [ ] CloudWatch > Logs Insights, log group `/aws/lambda/order-lab`: `filter @message like "ORD-2004" | sort @timestamp`. It shows every step of that order.
- [ ] The log group `/aws/vendedlogs/states/order-lab` holds the workflow events.

## 11. If an upload starts nothing

1. The file must be under `incoming/` and end in `.json`.
2. EventBridge > Rules > `order-lab-OrderUploaded` > Monitoring: were there invocations, and did any fail?
3. SQS > the queue from the output `FailedTriggersQueueUrl`: a message there holds the event and the reason.

## 12. Cleanup

After the video is recorded and the evidence is saved:

- [ ] Switch the schedule off.
- [ ] Empty both buckets, because CloudFormation cannot delete a bucket with files. Use the names from the outputs:

```powershell
aws s3 rm s3://<orders bucket> --recursive
aws s3 rm s3://<reports bucket> --recursive
sam delete --stack-name $Stack --region eu-central-1
```

- [ ] CloudFormation shows no `order-lab` stack. The stack `aws-sam-cli-managed-default` holds SAM's upload bucket. If nothing else uses it, empty that bucket in the console with "show versions" on, then delete the stack.
- [ ] Look at the bill again a day or two later.
- [ ] `aws logout --profile signin`

Keep the stack until the grade is final if you may have to show it again. With the schedule off and no uploads it costs close to nothing.
