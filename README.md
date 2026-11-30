# iac-serverless-data-pipeline

A serverless data pipeline on AWS, defined entirely as code with **OpenTofu** (the open-source Terraform fork; the same HCL works with Terraform). It is tested without an AWS account: CI applies the real infrastructure code to an AWS emulator, pushes data through the resources it created, checks for drift, and tears everything down.

![CI](https://github.com/kazirezwan/iac-serverless-data-pipeline/actions/workflows/ci.yml/badge.svg)

```mermaid
flowchart LR
  SRC[order files<br/>incoming/*.jsonl] --> RAW[(S3 raw<br/>versioned, expires)]
  RAW -- ObjectCreated --> ING[Lambda ingest<br/>validate + normalise]
  ING --> CUR[(S3 curated<br/>orders/date=YYYY-MM-DD/)]
  ING --> QUA[(S3 quarantine<br/>bad rows + reason)]
  ING <--> DDB[(DynamoDB<br/>idempotency claims)]
  ING -. retries exhausted .-> DLQ[(SQS DLQ)]
  EB[EventBridge<br/>daily cron] --> SUM[Lambda summary] --> CUR
  DLQ --> AL[CloudWatch alarms] --> SNS[SNS alerts]
```

## What the code defines

30 resources in `infra/`:

| Area | Resources and decisions |
|---|---|
| Storage | 3 S3 buckets with public access blocked and AES256 encryption. Raw is versioned, expires after N days, and aborts incomplete uploads. |
| Compute | 2 Lambda functions (Python 3.12), X-Ray tracing, reserved concurrency (10 for ingest, 1 for summary), dead-letter queue, log groups with per-environment retention. |
| Idempotency | DynamoDB claim per (object key, ETag), with a conditional write and a TTL. A crashed attempt's claim expires and can be taken over. |
| Triggers | S3 → ingest (prefix `incoming/`, suffix `.jsonl`); EventBridge cron → summary. |
| Security | One IAM role per function with least privilege: ingest can only read `raw/*` and write `curated/orders/*` and `quarantine/orders/*`. |
| Operations | Alarms on Lambda errors and on a non-empty DLQ, sent to an SNS topic (KMS-encrypted) with an optional e-mail subscription. |
| Environments | `envs/dev.tfvars` and `envs/prod.tfvars`. Prod keeps buckets on destroy and turns on DynamoDB point-in-time recovery. A remote S3 backend with lockfile is included, commented out. |
| Packaging | `scripts/build_lambda.py` builds a deterministic zip (fixed timestamps), so the hash changes only when the code changes and OpenTofu redeploys only then. |

## Quick start

```bash
pip install -r requirements.txt
pytest -q                              # handler unit tests on moto
python scripts/e2e_moto.py             # tofu apply on moto -> data -> drift check -> destroy

# real AWS (needs credentials):
python scripts/build_lambda.py
cd infra && tofu init && tofu apply -var-file=envs/dev.tfvars
```

## Results (real runs, OpenTofu 1.10.7, AWS provider 6.30.0, moto 5.2.6)

### Deploy, use, check, destroy on the emulator

| Step | Result |
|---|---|
| Plan of the full configuration | 30 to add, 0 to change, 0 to destroy |
| Apply on moto (alarms excluded, see below) | **27 added** in 64.6 s |
| Deployed Lambda environment | Points at the buckets and table OpenTofu created |
| S3 → Lambda trigger | Configured on the raw bucket |
| Data: 3 files × 2,000 records | **5,884 valid** in curated, **116 invalid** in quarantine, exactly as generated |
| Quarantine reasons | invalid JSON 34, negative amount 28, no timezone 32, unknown currency 22 |
| Same S3 event delivered again | Skipped by the DynamoDB claim (0 records reprocessed) |
| Daily summary | 5,884 orders |
| Drift check (re-plan after apply) | Only `dead_letter_config` on both Lambdas: moto accepts it but does not return it on read. Listed as a known emulator gap; any other drift fails CI. |
| Destroy | 27 destroyed in 20.4 s |

### Security scan (checkov 3.4.12)

**81 passed, 0 failed, 17 skipped.** Every skip carries a written reason in a `#checkov:skip` comment next to the resource, for example:
- VPC placement adds NAT cost and no isolation gain for a function that only calls public AWS APIs;
- customer-managed KMS keys aren't needed when AWS-managed encryption is on and there is no stated requirement.

The scan first found 22 failures. Five were fixed instead of skipped:
- abort incomplete multipart uploads;
- encrypt the SNS topic;
- reserved concurrency on both functions;
- a dead-letter queue on the summary Lambda.

## What the emulator cannot cover, and how that is handled

- **Invoking Lambda.** moto creates functions but needs Docker to run them. The e2e script runs the same handler code in-process, with the environment variables read back from the deployed function, against the emulated S3 and DynamoDB.
- **CloudWatch alarms.** AWS provider 6.x calls CloudWatch with a newer wire protocol that moto 5.2.6 does not implement (it returns HTTP 404). The alarms are in the full plan but behind `create_alarms`, which is turned off only for the emulator apply.
- **Default tags.** moto does not store provider default tags on S3 buckets and SQS queues, so they are switched off when `aws_endpoint` is set. Otherwise every re-plan would show false drift.
- **Not deployed to real AWS.** No AWS account was used, so costs and IAM evaluation were not exercised against the real service.

## Licence

MIT, © 2026 Kazi Rezwan Rashid.
