Braintrust workflow POC

Overview
- Ingest external traces from S3 into Braintrust logs
- Run online scoring and human review in Braintrust
- Receive Braintrust webhooks and add spans to review queues

Files
- `ingest_s3_traces.py`: bulk ingestion from S3 JSONL to Braintrust
- `generate_synthetic_s3_data.py`: create synthetic JSONL and upload to S3
- `modal_webhooks.py`: Modal endpoints for webhook handling and review queue updates
- `pyproject.toml`: Python dependencies and dev tooling

Setup
- `python -m venv .venv && source .venv/bin/activate`
- `uv sync` (or `uv pip install -e .` if you prefer pip-style installs)

Environment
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

Ingest S3 traces
- `python ingest_s3_traces.py --s3-bucket <bucket> --s3-prefix <prefix> --project <project-name>`
- If `S3_BUCKET`/`S3_PREFIX`/`AWS_REGION` are set in `.env`, you can omit the S3 flags
- Each S3 object is expected to be JSONL with one record per line
- See `data_model_mapping.md` for field expectations and mapping

Generate synthetic data (LLM only)
- `OPENAI_API_KEY=... python generate_synthetic_s3_data.py --count 1000 --output synthetic_traces.jsonl`
- Optional upload: `python generate_synthetic_s3_data.py --count 1000 --s3-bucket <bucket> --s3-key <key>`
- If `S3_BUCKET`/`S3_KEY`/`AWS_REGION` are set in `.env`, you can omit the S3 flags

Run Modal webhooks
- Create a Modal secret named `braintrust-secrets` containing `BRAINTRUST_API_KEY` and optional fields above
- If a local `.env` exists, `modal_webhooks.py` will also load it into Modal secrets on deploy
- `modal serve modal_webhooks.py`
- Configure Braintrust webhooks to POST to:
  - `/webhooks/score-zero` for online scorer score = 0
  - `/webhooks/annotation-bad` for bad human feedback annotations

Webhook payload requirements
- Must include a span or log id
- `BRAINTRUST_PROJECT` must be set in the environment

Data model mapping

Source record shape (from screenshots)
Top-level fields
- `annotationCount`
- `annotationId`
- `correctness`
- `createdBy`
- `createdTimestamp`
- `document` (nested object)

Nested `document` fields
- `_id`
- `agentName`
- `annotationTasks`
- `chat_history`
- `conversationId`
- `interactionId`
- `llm_judge_name`
- `llm_judge_score`
- `llm_judge_source`
- `llm_judge_version`
- `projectId`
- `request`
- `response`
- `timestamp`
- `version`
- `lastAnnotatedTimestamp`
- `leadTime`
- `modifiedBy`
- `modifiedTimestamp`
- `readability`
- `relevance`
- `taskId`

Braintrust mapping
- `event.id` -> `document.interactionId` or `document._id`
- `input` -> `{ "request": document.request, "chat_history": document.chat_history, "conversationId": document.conversationId, "interactionId": document.interactionId }`
- `output` -> `{ "response": document.response }`
- `scores` (SDK expects a name->score dict)
  - `{ document.llm_judge_name: document.llm_judge_score }` when present
  - `{ "correctness": correctness }` when present
- `metadata.score_details`
  - `{ "name": document.llm_judge_name, "score": document.llm_judge_score, "metadata": { "llm_judge_source": document.llm_judge_source, "llm_judge_version": document.llm_judge_version } }` when present
  - `{ "name": "correctness", "score": correctness, "metadata": {} }` when present
- `tags`
  - `agent:<document.agentName>` when present
- `metadata` (includes `document.conversationId`, plus `score_details` when present)
  - `annotationCount`, `annotationId`, `createdBy`, `createdTimestamp`
  - `agentName`, `annotationTasks`, `chat_history`
  - `conversationId`, `interactionId`, `projectId`, `taskId`
  - `llm_judge_source`, `llm_judge_version`
  - `timestamp`, `version`, `lastAnnotatedTimestamp`, `leadTime`
  - `modifiedBy`, `modifiedTimestamp`
  - `readability`, `relevance`

Notes
- `scores` must always be provided to Braintrust; the ingestion script sends an empty list when no scores are present
- `scores[*].score` must be a value between 0 and 1 (inclusive)
- `createdTimestamp` is used to derive `metrics.start` and `metrics.end` (epoch seconds) when it parses as an ISO-8601 timestamp

Architecture and workflow

1) Data ingestion
- External traces land in S3 as JSONL files
- `ingest_s3_traces.py` reads each record and maps it to a Braintrust log event
- Records are logged into a single Braintrust project with trace-friendly ids

2) Online scoring and annotation
- Braintrust online scorers compute scores on incoming spans
- Human review views are configured for annotators
- Scores and annotations are stored on the span as standard Braintrust fields

Suggested Braintrust configuration
- Create online scorers for `llm_judge_score` and any additional scoring dimensions
- Create a view filtered on `scores.<judge_name> = 0` for quick inspection
- Create a review view for annotation feedback issues

3) Webhook-driven review queues
- Braintrust webhooks notify the Modal service when:
  - an online score evaluates to 0
  - an annotation indicates bad feedback
- The Modal service updates span metadata to add it to review queues

Review queue mechanics
- Braintrust review queues are stored in span metadata at `~__bt_review_lists`
- Adding a span to the default review queue sets:
  - `metadata["~__bt_review_lists"]["__bt_default_review_list"].status = "PENDING"`
  - `metadata["~__bt_review_lists"]["__bt_default_review_list"].sortOrder = <timestamp>`
- Assignments are stored in `metadata["~__bt_assignments"]` as user id strings

Webhook behavior
- Score = 0 webhook:
  - Add span to review queue without assignment
- Bad annotation webhook:
  - Add span to review queue and assign to engineer ids from `ENGINEER_ASSIGNEE_IDS`

Operational notes
- `modal_webhooks.py` uses `logger.update_span` with `_merge_paths` to avoid overwriting existing metadata
- `async_flush` is disabled to keep webhook handling synchronous and reliable
