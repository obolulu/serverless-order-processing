# Azure Checklist

What to do, in order. Run the commands in PowerShell, in the project folder (`D:\git\aws`). Phases are in [azure-plan.md](azure-plan.md) and what each test must show is in [test-results.md](test-results.md). Record a result there only after it has run on Azure.

Never put passwords, keys, subscription IDs or email addresses in the repository. Hide them in screenshots and in the video.

## 0. Permission

- [ ] Get the instructor's permission to use Azure instead of AWS **in writing** (email or course page), and keep it. The assignment text still names AWS services.

## 1. Account and budget

- [ ] Create an Azure account. If you have a university email address, try [Azure for Students](https://azure.microsoft.com/free/students) first; check its current credit and terms there.
- [ ] Switch on multi-factor authentication if you are not asked to.
- [ ] Portal > **Cost Management** > **Budgets** > **Add**: a small monthly budget (for example 5 USD) with alerts at 50% and 90% to your email. A budget only warns; it does not stop spending.

## 2. Tools

- [ ] Azure CLI: `winget install --exact --id Microsoft.AzureCLI`
- [ ] Azure Functions Core Tools v4: the [64-bit installer](https://go.microsoft.com/fwlink/?linkid=2174087)
- [ ] ODBC Driver 18 for SQL Server: the [64-bit installer](https://go.microsoft.com/fwlink/?linkid=2378279)
- [ ] Open a **new** PowerShell window and check:

```powershell
az version
func --version
Get-OdbcDriver -Name "ODBC Driver 18 for SQL Server"
az bicep install
```

- [ ] The git repository exists (see [submission.md](submission.md)).

## 3. Sign in

```powershell
az login
az account show --query "{subscription:name, user:user.name}" -o table
```

- [ ] The right subscription is shown. If not: `az account set --subscription "<name>"`.

Switch on the services the template uses (needed once per subscription):

```powershell
foreach ($p in "Microsoft.Web","Microsoft.Storage","Microsoft.Sql","Microsoft.EventGrid","Microsoft.Insights","Microsoft.OperationalInsights") { az provider register --namespace $p }
```

## 4. Resource group

The project uses France Central. The student subscription allows only `francecentral`, `spaincentral`, `swedencentral`, `uaenorth` and `switzerlandnorth`; all five are in this list of Flex Consumption regions:

```powershell
az functionapp list-flexconsumption-locations --output table
```

```powershell
$Rg = "order-lab"
$Location = "francecentral"
az group create --name $Rg --location $Location
```

## 5. Deploy the resources

```powershell
.venv\Scripts\python -m pytest -q -n 4
az bicep build --file infra\main.bicep --stdout | Out-Null
```

- [ ] The tests pass and the build prints no error.

Set the values for the template:

```powershell
$Me = az ad signed-in-user show --query id -o tsv
$Login = az ad signed-in-user show --query userPrincipalName -o tsv
$MyIp = Invoke-RestMethod https://api.ipify.org
$Params = "prefix=orderlab", "location=$Location", "adminLogin=$Login", "adminObjectId=$Me", "clientIp=$MyIp", "reportSchedule=demo", "reportEnabled=false"
```

`demo` makes the report timer fire every five minutes, but it does nothing until `reportEnabled` is true. `prefix` may only have lowercase letters and digits, at most 10.

Preview, then deploy:

```powershell
az deployment group what-if --resource-group $Rg --template-file infra\main.bicep --parameters $Params
az deployment group create --resource-group $Rg --name main --template-file infra\main.bicep --parameters $Params
```

- [ ] The preview shows only new resources.
- [ ] The deployment ends with `"provisioningState": "Succeeded"`.
  - If Event Grid fails with an access or authorization error, the new role had not taken effect. Wait five minutes and run the `create` command again.
  - If the region has no room for SQL or Flex Consumption, delete the group (section 14) and start again in another region.

Save the names. Run this block again in **every new PowerShell window**:

```powershell
$Rg = "order-lab"
$Out = az deployment group show --resource-group $Rg --name main --query properties.outputs -o json | ConvertFrom-Json
$App = $Out.functionAppName.value
$Data = $Out.dataStorageAccountName.value
$Sql = $Out.sqlServerName.value
$Db = $Out.databaseName.value
$App, $Data, $Sql, $Db
```

- [ ] Screenshot: the resource group's list of resources.

## 6. Set up the database

```powershell
.venv\Scripts\python scripts\setup_database.py --server $Sql --database $Db --app-name $App
```

- [ ] It ends with `Database is ready.` A paused database takes about a minute; the script waits.

Running it again resets prices and stock. Do that only while no order is running. It never touches orders or payments.

**To run SQL queries:** Portal > your SQL database > **Query editor** > sign in with Microsoft Entra. Close the tab when you are done: an open connection keeps the database awake and uses the free allowance. If the editor or a script refuses your IP address, your address has changed: update the `client` rule to the address in the message (server > **Networking**).

- [ ] `SELECT * FROM Customers; SELECT * FROM Products;` shows 3 customers and 4 products.

## 7. Publish the code

```powershell
Push-Location app
func azure functionapp publish $App --python
Pop-Location
```

- [ ] It finishes without errors.

## 8. First checks

```powershell
az functionapp function list --resource-group $Rg --name $App --query "[].name" -o table
```

- [ ] 18 functions: 14 activities, `order_processing`, `reporting`, `start_order` and `report_timer`. The list can be a few minutes late.
- [ ] Portal > storage account `$Data` > **Events**: the subscription `order-uploaded` exists.
- [ ] The **ODBC driver on the app** is proven by X4 below, the first run that uses the database. If it fails, run this in section 12's log window. `Can't open lib 'ODBC Driver 18 for SQL Server'` means the driver is missing on the app; stop and get help.

```kusto
exceptions | where timestamp > ago(1h) | project timestamp, outerMessage, innermostMessage | order by timestamp desc
```

## 9. X4 first: a report with no orders

Do this **before uploading any order**: a report covers the last 24 hours.

```powershell
az functionapp config appsettings set --resource-group $Rg --name $App --settings REPORT_ENABLED=true -o none
```

Wait for the next five-minute mark (up to six minutes), then:

```powershell
az storage blob list --account-name $Data --container-name reports --auth-mode login --query "[].name" -o table
```

A report is named `<date>/report-<time, with - instead of :>.json`. Download one with the name from the list, and look at it:

```powershell
az storage blob download --account-name $Data --container-name reports --auth-mode login --name "<name>" --file "$env:TEMP\report.json" -o none
Get-Content "$env:TEMP\report.json"
```

- [ ] All counts are 0, `totalRevenue` is `0.00` and `note` says no orders were processed.
- [ ] Query (no rows): `SELECT status, COUNT(*) FROM Orders WHERE processedAt >= DATEADD(hour, -24, SYSUTCDATETIME()) GROUP BY status;`
- [ ] Evidence: the report and the instance history (section 12, instance ID `report-<time>`).

Then switch it off:

```powershell
az functionapp config appsettings set --resource-group $Rg --name $App --settings REPORT_ENABLED=false -o none
```

## 10. Order tests

Upload a file. The upload alone must start the workflow.

```powershell
.venv\Scripts\python scripts\submit_order.py --account $Data samples\t1-valid.json
```

Wait about a minute, then run the query. For each test save the query result and the instance history (section 12). The instance ID is the part of the order's `executionName` before the `_`.

| Test | Upload | Query | Must show |
|---|---|---|---|
| T9 before | none | `SELECT productId, availableQuantity, reservedQuantity FROM Products;` | P100 100, P200 50 |
| T1 | `t1-valid.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-1001';` and `SELECT * FROM OrderItems WHERE orderId = 'ORD-1001';` and `SELECT * FROM Payments WHERE orderId = 'ORD-1001';` | `CONFIRMED`, 154.90; 2 items; 1 payment |
| T9 after | none | same as T9 before | P100 98, P200 49, reserved 0 |
| T8 | `t8-duplicate.json` | `SELECT COUNT(*) FROM Payments WHERE orderId = 'ORD-1001';` and the T9 query | 1 payment, stock unchanged; a second instance ran and changed nothing |
| T10 | none | `UPDATE Products SET unitPrice = 99 WHERE productId = 'P100';` then `SELECT * FROM OrderItems WHERE orderId = 'ORD-1001';` then `UPDATE Products SET unitPrice = 25 WHERE productId = 'P100';` | The stored price is still 25.00 and the total 154.90 |
| T2 | `t2-missing-field.json`, then `t2-malformed.json` | `SELECT * FROM Orders WHERE orderId LIKE 'UNREGISTERED#%';` | 2 rows, `INVALID_ORDER`, no payments |
| T3 | `t3-insufficient-stock.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-1003';` and the T9 query | `INSUFFICIENT_STOCK`, P200 still 49 |
| T4 | `t4-blocked-customer.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-1004';` and `SELECT * FROM Payments WHERE orderId = 'ORD-1004';` | `CUSTOMER_BLOCKED`, no payment |
| T5 | `t5-multiple-products.json` | `SELECT subtotal, discount, deliveryCharge, totalAmount FROM Orders WHERE orderId = 'ORD-1005';` | discount 75.49, delivery 15.00, total 694.41; three `check_product` runs in the history |
| T6 | `t6-temporary-payment-failure.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-1006';` and `SELECT * FROM Payments WHERE orderId = 'ORD-1006';` | `process_payment` fails twice, then succeeds; `CONFIRMED`; 1 payment. **Most important check** |
| T6 | `t6-retries-used-up.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-1016';` | 4 attempts with growing delays; `PAYMENT_UNAVAILABLE`, `RELEASED` |
| T7 | `t7-permanent-payment-failure.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-1007';` and the T9 query | 1 attempt; `PAYMENT_DECLINED`, `RELEASED`; stock is back |
| X1 | `x1-last-unit-a.json` and `x1-last-unit-b.json` in **one** command | `SELECT * FROM Orders WHERE orderId IN ('ORD-2001', 'ORD-2002');` and the T9 query | One `CONFIRMED`, one `REJECTED`; P400 0 |
| X2 | `x2-notification-failure.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-2003';` and `SELECT * FROM Payments WHERE orderId = 'ORD-2003';` | `CONFIRMED`, notification `FAILED`, 1 payment |
| X3 | `x3-finalize-failure.json` | `SELECT * FROM Orders WHERE orderId = 'ORD-2004';` and `SELECT status, refundedAt FROM Payments WHERE orderId = 'ORD-2004';` and the T9 query | Order `FAILED`, `RELEASED`; payment `REFUNDED`; instance Failed |

**To repeat a test,** use a new order ID, because a used one counts as a duplicate:

```powershell
.venv\Scripts\python scripts\submit_order.py --account $Data --order-id ORD-3001 samples\t1-valid.json
```

To repeat X1, run `setup_database.py` again first and give each file a new ID in two commands.

**If an upload starts nothing** (no row after five minutes):

1. Wait: the first run after a pause is slow.
2. Look at the log window (section 12): `traces | where timestamp > ago(30m) and severityLevel >= 2`.
3. Undelivered events: `az storage blob list --account-name $Data --container-name event-dead-letter --auth-mode login --query "[].name" -o table`
4. Messages that failed 5 times are in `order-events-poison`. To read the queue, give yourself the role once, wait a few minutes, then peek:

```powershell
az role assignment create --assignee-object-id $Me --assignee-principal-type User --role "Storage Queue Data Reader" --scope (az storage account show --name $Data --resource-group $Rg --query id -o tsv)
az storage message peek --queue-name order-events-poison --account-name $Data --auth-mode login --num-messages 5
```

(In a new window, set `$Me` again as in section 5.)

## 11. T11: the scheduled report

- [ ] Stop uploading. Switch the timer on (section 9) and wait for a new report.
- [ ] Compare it with the database:

```sql
SELECT status, COUNT(*) AS orders, SUM(totalAmount) AS amount FROM Orders
WHERE processedAt >= DATEADD(hour, -24, SYSUTCDATETIME()) GROUP BY status;
```

If every file above was uploaded exactly once, all within 24 hours and nothing else, the report shows:

- successful 5 (T1, T5, T6, X1, X2), rejected 7 (T2 twice, T3, T4, T6, T7, X1), processed 12
- technical failures 1 (X3)
- revenue 1049.31 (154.90 + 694.41 + 25.00 + 150.00 + 25.00); revenue counts `CONFIRMED` orders only

- [ ] Evidence: the report, the instance history, and the function app's settings `REPORT_SCHEDULE` and `REPORT_ENABLED`.
- [ ] **Switch the timer off again** (section 9).

**Nightly (23:00 Istanbul):** repeat section 5's parameters with `"reportSchedule=nightly"` and `"reportEnabled=true"` and run `az deployment group create` again. A new deployment always sets both settings back to the parameter values. Check the function list afterwards (section 8); if it is empty, publish again.

## 12. Monitoring and finding a failure (brief section 5.6)

Portal > the Application Insights resource > **Logs**. Data appears a few minutes late.

Status of every workflow instance:

```kusto
traces
| where timestamp > ago(24h) and isnotempty(customDimensions["prop__state"])
| extend functionName = tostring(customDimensions["prop__functionName"]), instanceId = tostring(customDimensions["prop__instanceId"]), state = tostring(customDimensions["prop__state"])
| where functionName in ("order_processing", "reporting") and tostring(customDimensions["prop__isReplay"]) != "True"
| summarize arg_max(timestamp, state) by instanceId, functionName
| order by timestamp desc
```

History of one instance (its steps, failures and retries):

```kusto
let id = "<executionName of the order, up to the _>";
traces
| where timestamp > ago(24h) and isnotempty(customDimensions["prop__state"])
| where tostring(customDimensions["prop__instanceId"]) == id and tostring(customDimensions["prop__isReplay"]) != "True"
| project timestamp, step = tostring(customDimensions["prop__functionName"]), state = tostring(customDimensions["prop__state"]), reason = tostring(customDimensions["prop__reason"])
| order by timestamp asc
```

Failed steps, and everything logged about one order:

```kusto
exceptions | where timestamp > ago(24h) | project timestamp, operation_Name, outerMessage, innermostMessage | order by timestamp desc
```

```kusto
traces | where timestamp > ago(24h) and message has "ORD-2004" | project timestamp, message | order by timestamp asc
```

- [ ] For X3, the history shows `finalize_order` as failed, then `compensate_order`, and the instance as `Failed`.
- [x] Alert: run the query below, choose **New alert rule**, threshold more than 0 over 15 minutes, checked every 5 minutes, with an email action group. Run X3 again with a new ID and check that the mail arrives. The rule costs a little while it exists; section 14 deletes it with the resource group.

```kusto
exceptions | where operation_Name in ("order_processing", "reporting")
```

It matches only workflows that ended as Failed. The general `exceptions` query would also send mail for retries that later succeed, such as when the database wakes up. The period is 15 minutes because logs can arrive almost 3 minutes late.

## 13. Evidence

Save these before deleting anything:

- [x] Screenshots: resource group, function list, database tables, the `order-uploaded` subscription and its filter. Saved in [evidence/screenshots](evidence/screenshots/).
- [ ] For every test: query result and instance history.
- [ ] The reports for X4 and T11.
- [x] The failure queries for X3 and the alert.
- [ ] The items in the video list of [submission.md](submission.md), with its AWS names read as their Azure equivalents from [azure-plan.md](azure-plan.md).

Before recording, run one query to wake the database, and switch the timer on so that a report happens in time.

## 14. Cleanup

After the video is recorded, the links are submitted and you no longer need to show the system (keep it until the grade is final if you might):

- [ ] Switch the timer off (section 9).
- [ ] Delete everything. This cannot be undone and removes the database, reports and logs:

```powershell
az group delete --name $Rg
```

- [ ] `az group exists --name $Rg` shows `false`.
- [ ] Portal > **Resource groups** and **All resources**: nothing from the project is left.
- [ ] Look at **Cost Management** again a day or two later.
- [ ] `az logout`
