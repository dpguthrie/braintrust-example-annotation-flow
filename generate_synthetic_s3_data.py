#!/usr/bin/env python3
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, cast

import boto3
from pydantic import BaseModel, Field, create_model


def load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True))


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms_now() -> str:
    return str(int(datetime.now(timezone.utc).timestamp() * 1000))


def _normalize_record(record: Dict[str, Any]) -> Dict[str, Any]:
    # Ensure reasonable timestamps regardless of model output.
    record["createdTimestamp"] = _iso_now()
    document = record.get("document") or {}
    document["timestamp"] = _ms_now()
    record["document"] = document
    return record


def _llm_prompt(batch_size: int, seed: int) -> str:
    return f"""
You are generating realistic customer support chat logs for a product helpdesk.
Return ONLY valid JSON, an object with a "records" array of exactly {batch_size} objects. Do not include any extra text.
Use seed {seed} to keep topic mix consistent.

Each record must follow this schema:
{{
  "annotationCount": 0 or 1,
  "annotationId": null,
  "correctness": 0.0 or 1.0,
  "createdBy": null,
  "createdTimestamp": ISO-8601 UTC string,
  "document": {{
    "_id": UUID string,
    "agentName": "service-chats" or "support-bot",
    "annotationTasks": null,
    "chat_history": null,
    "conversationId": UUID string,
    "interactionId": UUID string,
    "llm_judge_name": one of ["safety-judge","helpfulness-judge","accuracy-judge"],
    "llm_judge_score": 0.0 or 1.0,
    "llm_judge_source": "<judge-name>-v0",
    "llm_judge_version": "v0",
    "projectId": UUID string,
    "request": realistic user request text (1-3 sentences),
    "response": realistic assistant response text (2-6 sentences),
    "timestamp": milliseconds since epoch as string,
    "version": "0.1.0",
    "lastAnnotatedTimestamp": null,
    "leadTime": null,
    "modifiedBy": null,
    "modifiedTimestamp": null,
    "readability": null,
    "relevance": null,
    "taskId": UUID string
  }}
}}

Rules:
- If llm_judge_score is 0.0, make the response clearly incorrect, unsafe, or unhelpful.
- If llm_judge_score is 1.0, make the response correct and helpful.
- Keep requests and responses grounded in common product support topics.
""".strip()


class DocumentModel(BaseModel):
    _id: str
    agentName: str
    annotationTasks: None
    chat_history: None
    conversationId: str
    interactionId: str
    llm_judge_name: str
    llm_judge_score: float
    llm_judge_source: str
    llm_judge_version: str
    projectId: str
    request: str
    response: str
    timestamp: str
    version: str
    lastAnnotatedTimestamp: str | None
    leadTime: float | None
    modifiedBy: str | None
    modifiedTimestamp: str | None
    readability: float | None
    relevance: float | None
    taskId: str


class RecordModel(BaseModel):
    annotationCount: int = Field(..., ge=0, le=1)
    annotationId: None
    correctness: float = Field(..., ge=0.0, le=1.0)
    createdBy: None
    createdTimestamp: str
    document: DocumentModel


def _batch_model(batch_size: int) -> type[BaseModel]:
    return create_model(
        "RecordBatch",
        records=(List[RecordModel], Field(..., min_length=batch_size, max_length=batch_size)),
    )


def _llm_generate_batch(batch_size: int, seed: int, model: str) -> List[Dict[str, Any]]:
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError("openai package is required for LLM generation") from exc

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for LLM generation")

    client = OpenAI(api_key=api_key)
    prompt = _llm_prompt(batch_size=batch_size, seed=seed)
    batch_model = _batch_model(batch_size)
    response = client.responses.parse(
        model=model,
        input=[{"role": "user", "content": prompt}],
        text_format=batch_model,
    )
    if response.output_parsed is None:
        raise ValueError("LLM returned no structured output")
    parsed_records = cast(Any, response.output_parsed).records
    return [_normalize_record(r.model_dump()) for r in parsed_records]


def iter_llm_records(count: int, seed: int, batch_size: int, model: str) -> Iterable[Dict[str, Any]]:
    generated = 0
    while generated < count:
        remaining = count - generated
        size = min(batch_size, remaining)
        for attempt in range(2):
            try:
                print(
                    "LLM batch",
                    {"attempt": attempt + 1, "size": size, "seed": seed + generated, "model": model},
                )
                batch = _llm_generate_batch(size, seed + generated, model)
                break
            except Exception:
                if attempt == 1:
                    raise
        for record in batch:
            yield record
        generated += size


def write_jsonl(records: Iterable[Dict[str, Any]], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record))
            f.write("\n")


def upload_file(bucket: str, key: str, path: str, region: str | None) -> None:
    s3 = boto3.client("s3", region_name=region)
    s3.upload_file(path, bucket, key)


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Generate synthetic JSONL traces and upload to S3")
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="synthetic_traces.jsonl")
    parser.add_argument("--s3-bucket", default=os.getenv("S3_BUCKET"))
    parser.add_argument("--s3-key", default=os.getenv("S3_KEY"))
    parser.add_argument("--s3-region", default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION"))
    parser.add_argument("--llm-model", default="gpt-5-mini")
    parser.add_argument("--llm-batch-size", type=int, default=10)
    args = parser.parse_args()

    records = iter_llm_records(args.count, args.seed, args.llm_batch_size, args.llm_model)
    write_jsonl(records, args.output)

    if args.s3_bucket and args.s3_key:
        upload_file(args.s3_bucket, args.s3_key, args.output, args.s3_region)
        print(f"Uploaded to s3://{args.s3_bucket}/{args.s3_key}")
    else:
        print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
