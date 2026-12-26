# Test Scenarios and Results

Fill in the actual result only after running the test on Azure, with a screenshot or instance history as evidence.

## Required tests

| Test | Input | Expected result | Actual result | Evidence |
|---|---|---|---|---|
| T1 | Valid order | `CONFIRMED`, saved with the correct total | Not run | |
| T2 | Missing field; malformed JSON | `REJECTED`, no payment | Not run | |
| T3 | Quantity above stock | `REJECTED`, stock unchanged | Not run | |
| T4 | Blocked customer | `REJECTED`, no payment | Not run | |
| T5 | Three products, total above $500, express | One `check_product` run per product; discount and $15 applied | Not run | |
| T6 | Temporary payment failure | Retries visible, then `CONFIRMED`, one payment | Not run | |
| T7 | Permanent payment failure | `REJECTED`, held stock released | Not run | |
| T8 | T1 uploaded again under another file name | Duplicate path; one payment; stock deducted once | Not run | |
| T9 | Stock before and after T1 | Reduced by exactly the ordered quantity | Not run | |
| T10 | Change a price after T1 | Stored order amounts unchanged | Not run | |
| T11 | Wait for the schedule | Report appears in the `reports` container; totals match the database | Not run | |

## Extra tests

| Test | Input | Expected result | Actual result | Evidence |
|---|---|---|---|---|
| X1 | Two simultaneous orders for the last unit | One `CONFIRMED`, one `REJECTED`, stock at 0 | Not run | |
| X2 | Notification failure | Order stays `CONFIRMED`, notification marked `FAILED`, one payment | Not run | |
| X3 | Finalize failure | Refund, stock released, order `FAILED`, workflow instance Failed | Not run | |
| X4 | Report period with no orders | Report with zero values | Not run | |
