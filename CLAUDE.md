# SE 4458 Assignment 3

Serverless order processing on Azure: blob upload -> Event Grid -> storage queue -> Durable Functions -> activities -> Azure SQL, plus a scheduled report.

Stack: Python 3.12, Azure Functions (Flex Consumption), Durable Functions, Azure SQL, Bicep. Region: France Central (`francecentral`).

The brief asks for AWS. The student reported on 2026-12-25 that Azure is allowed. The finished AWS version is in `aws/`: use it as a reference and do not change it.

## Where to look

- `PLAN.md`: current status. Read it first, and update it when a phase is done.
- `docs/azure-plan.md`: architecture, phases, module contracts. Read before writing code.
- `README.md`: overview, business rules and their reasons ("Business assumptions and design decisions"), answers to the brief's questions. Read before writing business logic, and keep it correct when the code changes.
- `docs/test-results.md`: test scenarios and results.
- `docs/azure-checklist.md`: steps for deploying, testing on Azure and cleaning up.
- `docs/submission.md`: README, video and repository checklists.
- The assignment `.docx` is the source of truth for business requirements; its AWS services are replaced as listed in `docs/azure-plan.md`.

Keep each fact in one file and link to it from the others. If the code has to differ from a doc, update the doc in the same change.

## Rules

- Use Decimal for money, never float.
- Durable Functions does the orchestration; activities do not call each other.
- Workflow code must be deterministic: no I/O, clock or random values.
- Every step that writes data must be safe to retry.
- Customers, products and prices come from the database, never from code.
- Never commit credentials or account-specific secrets.
- Record a test as passed only after it has run on Azure.
- Keep the five-minute schedule disabled except while testing or recording.
- The student prepares the architecture diagram; do not generate the final one.
