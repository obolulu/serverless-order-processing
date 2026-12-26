# SE 4458 Assignment 3

Serverless order processing on AWS: S3 upload -> EventBridge -> Step Functions -> Lambda -> DynamoDB, plus a scheduled report.

Stack: Python 3.12, AWS SAM, DynamoDB, Step Functions Standard. Region: eu-central-1 (suggested; the user has not confirmed it).

## Where to look

- `PLAN.md`: phases and current status. Read it first, and update it when a phase is done.
- `docs/design.md`: workflows, Lambdas, data model, repository layout. Read before writing code.
- `docs/decisions.md`: business rules and their reasons. Read before writing business logic.
- `docs/test-results.md`: test scenarios and results.
- `docs/aws-checklist.md`: steps for deploying, testing on AWS and cleaning up.
- `docs/submission.md`: README, video and repository checklists.
- The assignment `.docx` is the source of truth if anything conflicts.

Keep each fact in one file and link to it from the others. If the code has to differ from a doc, update the doc in the same change.

## Rules

- Use Decimal for money, never float.
- Step Functions does the orchestration; Lambdas do not call each other.
- Every step that writes data must be safe to retry.
- Customers, products and prices come from DynamoDB, never from code.
- Never commit credentials or account-specific secrets.
- Record a test as passed only after it has run on AWS.
- Keep the five-minute schedule disabled except while testing or recording.
- The student prepares the architecture diagram; do not generate the final one.
