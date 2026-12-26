# Submission

Two links are submitted: the GitHub repository and the video. Both must open for the instructor.

## Repository checklist

- [ ] All activity source code: `app/activities/`
- [ ] Both workflow definitions: `app/workflows/`. The brief asks for Amazon States Language (JSON); ask the instructor whether the Python code is accepted
- [ ] Event rule: `orderUploaded` in `infra/main.bicep`, linked from the README
- [ ] Schedule: `report_timer` in `app/function_app.py` and `REPORT_SCHEDULE` in `infra/main.bicep`, linked from the README
- [ ] Database schema: `sql/schema.sql`
- [ ] Decide whether the unused AWS version in `aws/` is submitted; if so, explain it in the README
- [ ] Seed data or scripts
- [ ] Sample order files and test data
- [ ] Architecture diagram, prepared by the student
- [ ] Test scenarios and results
- [ ] README
- [ ] No credentials or other secrets

## README checklist

- [ ] Application overview
- [ ] System architecture description and diagram
- [ ] Workflow descriptions
- [ ] Database design and selection
- [ ] "Business Assumptions and Design Decisions" section, moved from [decisions.md](decisions.md)
- [ ] Deployment and configuration instructions
- [ ] Answers to the five architecture questions
- [ ] Known limitations: the ones in decisions.md, plus simulated payments and notifications

## Evidence for the architecture questions

Answers must relate to this system. Check current Azure quotas and prices when writing them. The brief's questions name AWS choices; answer with the Azure equivalents.

1. **Workflow type (Standard or Express):** why Durable Functions: saved history, long waits, replay. Count the activity runs and storage operations per order and use them to price 100,000 orders.
2. **Database:** why Azure SQL: transactions over several products. Limits: vCores, sessions and workers, contention on popular products, no connection pool; the instance limit caps connections.
3. **Parallelism:** customer and product checks are independent; reserve -> pay -> finalize depend on each other.
4. **100,000 orders/hour:** about 28 per second on average, so bursts are the problem. The storage queue already does what the brief proposes for SQS: it buffers bursts and keeps failures in a poison queue. Remaining bottlenecks are the database, the limit of 5 app instances and popular products.
5. **Consistency:** use the results of tests X1 and X3.

## Video checklist (5-10 minutes)

Host on YouTube (unlisted) or Google Drive, **not in GitHub**. Turn the schedule on before recording so a run happens in time.

- [ ] Overall architecture, main decisions and assumptions
- [ ] Deployed functions
- [ ] Database structure and stored data
- [ ] Both workflows: code and instance history
- [ ] Workflow starting by itself after a file upload
- [ ] Conditions, parallel checks and one check per product running
- [ ] A successful and an unsuccessful order
- [ ] Database changes after a successful order
- [ ] Retry and error handling, including finding the failed step in Application Insights
- [ ] Duplicate order
- [ ] The timer starting the report by itself
- [ ] The report in Blob Storage

## Coverage of the brief

| Brief section | Requirement | Covered in |
|---|---|---|
| 2, 4 | Processing steps and business rules | azure-plan.md, decisions.md |
| 5.1 | At least five functions with separate responsibilities (14 activities) | azure-plan.md |
| 5.2 | Two workflows; Task, Choice, Parallel, Map, Retry, Catch, end states; type justified | azure-plan.md, question 1 above |
| 5.3 | Blob upload to Event Grid to workflow, filtered, no recursion | azure-plan.md |
| 5.4 | Scheduled report with five required fields, stored in Blob Storage | azure-plan.md, decisions 17-19 |
| 5.5 | Four entities, database checks, no duplicates, price history | azure-plan.md, decisions 4, 9 and 10 |
| 5.6 | Successful and failed executions, failed step identified | azure-plan.md phase A6, test X3 |
| 6 | Nine listed questions, five points each | decisions.md |
| 7 | T1-T11 with input, expected and actual results | test-results.md |
| 8 | Five architecture answers | Evidence section above |
| 9.1 | Repository contents and README | Checklists above |
| 9.2 | Video contents | Checklist above |
| 11 | Deployed (on Azure, with permission), resources removed afterwards | azure-plan.md phases A3-A6 and A8 |
