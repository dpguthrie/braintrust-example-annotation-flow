# Braintrust Workflow POC

## Table of contents

- [Overview](#overview)
- [Repository files](#repository-files)
- [Setup](#setup)
- [Environment](#environment)
- [Generate synthetic data](#generate-synthetic-data)
- [Ingest S3 traces](#ingest-s3-traces)
- [Run Modal webhooks](#run-modal-webhooks)
- [Webhook payload requirements](#webhook-payload-requirements)
- [Data model mapping](#data-model-mapping)
- [Architecture and workflow](#architecture-and-workflow)

## Overview

- Ingest external traces from S3 into Braintrust logs
- Run online scoring and human review in Braintrust
- Receive Braintrust webhooks and add spans to review queues

## Repository files

- `ingest_s3_traces.py`: bulk ingestion from S3 JSONL to Braintrust
- `generate_synthetic_s3_data.py`: create synthetic JSONL and upload to S3
- `modal_webhooks.py`: Modal endpoints for webhook handling and review queue updates
- `pyproject.toml`: Python dependencies and dev tooling

## Setup

- `uv venv`
- `uv sync`

## Environment

- Create a `.env` file (see `.env.example`) to store local configuration.
- `BRAINTRUST_API_KEY`: Braintrust API key
- `BRAINTRUST_APP_URL`: optional, defaults to Braintrust cloud
- `BRAINTRUST_PROJECT`: project to update in webhook handlers
- `WEBHOOK_SHARED_SECRET`: optional shared secret for webhook verification (checks header `x-webhook-secret`/`x-braintrust-secret`, query `secret`, or JSON `secret`)
- `ENGINEER_ASSIGNEE_IDS`: optional comma-separated Braintrust user ids to assign
- `AWS_REGION`: S3 region (example: `us-east-2`)
- `S3_BUCKET`: S3 bucket name (example: `braintrust-demo-bucket`)
- `S3_PREFIX`: S3 prefix for ingestion (example: `braintrust-poc`)
- `S3_KEY`: S3 key for uploads (example: `braintrust-poc/synthetic_traces.jsonl`)

## Generate synthetic data

- `OPENAI_API_KEY=... python generate_synthetic_s3_data.py --count 1000 --output synthetic_traces.jsonl`
- Optional upload: `python generate_synthetic_s3_data.py --count 1000 --s3-bucket <bucket> --s3-key <key>`
- If `S3_BUCKET`/`S3_KEY`/`AWS_REGION` are set in `.env`, you can omit the S3 flags

## Ingest S3 traces

- `python ingest_s3_traces.py --s3-bucket <bucket> --s3-prefix <prefix> --project <project-name>`
- If `S3_BUCKET`/`S3_PREFIX`/`AWS_REGION` are set in `.env`, you can omit the S3 flags
- Each S3 object is expected to be JSONL with one record per line

## Run Modal webhooks

- `modal_webhooks.py` loads secrets from `.env` via `modal.Secret.from_dotenv()`
- `modal serve modal_webhooks.py`
- Configure Braintrust webhooks to POST to `/webhooks/score-zero` and `/webhooks/annotation-bad`

## Webhook payload requirements

- Must include a span or log id
- `BRAINTRUST_PROJECT` must be set in the environment

## Data model mapping

**Source record shape (top-level fields):** `annotationCount`, `annotationId`, `correctness`, `createdBy`, `createdTimestamp`, `document`

**Nested `document` fields:** `_id`, `agentName`, `annotationTasks`, `chat_history`, `conversationId`, `interactionId`, `llm_judge_name`, `llm_judge_score`, `llm_judge_source`, `llm_judge_version`, `projectId`, `request`, `response`, `timestamp`, `version`, `lastAnnotatedTimestamp`, `leadTime`, `modifiedBy`, `modifiedTimestamp`, `readability`, `relevance`, `taskId`

**Braintrust mapping:**
- `event.id` -> `document.interactionId` or `document._id`
- `input` -> `{ "request": document.request, "chat_history": document.chat_history, "conversationId": document.conversationId, "interactionId": document.interactionId }`
- `output` -> `{ "response": document.response }`
- `scores` -> name→score dict (e.g., `{ document.llm_judge_name: document.llm_judge_score }`, `{ "correctness": correctness }`)
- `metadata.score_details` -> list of `{ "name", "score", "metadata" }` entries for each score
- `tags` -> `agent:<document.agentName>` when present
- `metadata` includes `document.conversationId` plus the source fields from the record and `document`

**Notes:**
- `scores` must always be provided to Braintrust; the ingestion script sends an empty list when no scores are present
- `scores[*].score` must be a value between 0 and 1 (inclusive)
- `createdTimestamp` is used to derive `metrics.start` and `metrics.end` (epoch seconds) when it parses as an ISO-8601 timestamp

## Architecture and workflow

**1) Data ingestion:** external traces land in S3 as JSONL; `ingest_s3_traces.py` maps and logs them into a single Braintrust project.

**2) Online scoring and annotation:** Braintrust online scorers compute scores on incoming spans; human review views are configured for annotators; scores and annotations are stored on the span.

**Suggested Braintrust configuration:** create online scorers for `llm_judge_score` and any additional scoring dimensions; create a view filtered on `scores.<judge_name> = 0`; create a review view for annotation feedback issues.

**3) Webhook-driven review queues:** Braintrust webhooks notify the Modal service when an online score evaluates to 0 or an annotation indicates bad feedback; the service updates span metadata to add it to review queues.

**Review queue mechanics:** review queues are stored in `metadata["~__bt_review_lists"]`; the default queue sets `status = "PENDING"` and `sortOrder = <timestamp>`; assignments are stored in `metadata["~__bt_assignments"]` as user id strings.

**Webhook behavior:** score = 0 adds to review queue without assignment; bad annotation adds to review queue and assigns to `ENGINEER_ASSIGNEE_IDS`.

**Operational notes:** `modal_webhooks.py` uses `logger.update_span` with `_merge_paths` to avoid overwriting existing metadata; `async_flush` is disabled for synchronous handling.
