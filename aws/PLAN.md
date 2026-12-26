# Project Plan

**Status:** phase 2 finished on 2026-12-23. The files for phases 1, 3, 4 and 5 are **written, not verified on AWS** (2026-12-24): 436 local tests pass, but nothing has been deployed. Next: phase 0, which needs the student. From there, follow the [AWS checklist](docs/aws-checklist.md). Git is not set up yet.

Phase plans and notes: [2](docs/phases/phase-2.md) | [3 and 4](docs/phases/phase-3.md) | [5](docs/phases/phase-5.md)

Details: [design](docs/design.md) | [decisions](docs/decisions.md) | [tests](docs/test-results.md) | [AWS checklist](docs/aws-checklist.md) | [submission](docs/submission.md)

## Phases

| Done | # | Phase | Done when |
|---|---|---|---|
| [ ] | 0 | **Setup:** AWS account, budget alert, AWS CLI, SAM CLI, sign-in, git repo with `.gitignore` | `aws sts get-caller-identity` works |
| [ ] | 1 | **Foundation:** tables, buckets, seed data | Seeded rows are visible in DynamoDB |
| [x] | 2 | **Order Lambdas** with unit tests | Tests pass locally |
| [ ] | 3 | **Order workflow** and S3 trigger | Uploading T1 confirms an order with no manual start |
| [ ] | 4 | **Failure paths:** retry, compensation, duplicates, notification | T2-T10 and X1-X3 pass on AWS |
| [ ] | 5 | **Reporting** workflow and scheduler | T11 and X4 pass: reports appear by themselves |
| [ ] | 6 | **Monitoring:** logs, failed-execution alarm, screenshots | A failed step can be traced to its cause |
| [ ] | 7 | **Documentation:** README, decisions, five answers, diagram, results | Repository and README checklists are complete |
| [ ] | 8 | **Video**, then submission | Both links open in a private browser window |
| [ ] | 9 | **Cleanup:** disable the schedule, empty the buckets, delete the stack | No project resources remain |

A phase is ticked only when its "done when" is met. For phases 1, 3, 4 and 5 that means on AWS.

## Only the student can do

- Create the AWS account, enter payment details and sign in.
- Prepare the architecture diagram.
- Record the video and be able to explain every design decision.
- Submit the two links.

## Risks

- **Lambda concurrency:** new AWS accounts may have a very low limit. Check it in phase 0; increases can take time.
- **Running costs:** the five-minute schedule keeps running until disabled.
- **Deadline:** the brief gives no due date. Confirm it separately.
