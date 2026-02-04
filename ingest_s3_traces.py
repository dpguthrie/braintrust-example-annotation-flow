#!/usr/bin/env python3
import argparse
import gzip
import json
import os
import random
import time
from datetime import datetime
from typing import Any, Dict, Iterator

import boto3
import braintrust


def load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True))


def iter_s3_keys(bucket: str, prefix: str, region: str | None) -> Iterator[str]:
    s3 = boto3.client("s3", region_name=region)
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj.get("Key")
            if not key or key.endswith("/"):
                continue
            yield key


def iter_s3_jsonl_records(bucket: str, prefix: str, region: str | None) -> Iterator[Dict[str, Any]]:
    s3 = boto3.client("s3", region_name=region)
    for key in iter_s3_keys(bucket, prefix, region):
        obj = s3.get_object(Bucket=bucket, Key=key)
        body = obj["Body"].read()
        if key.endswith(".gz"):
            body = gzip.decompress(body)
        text = body.decode("utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            yield json.loads(line)


def drop_nones(value: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in value.items() if v is not None}


def normalize_score(value: Any) -> float | None:
    if value is None:
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return min(max(score, 0.0), 1.0)


def parse_iso_to_seconds(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        return numeric / 1000 if numeric >= 1e12 else numeric
    if isinstance(value, str):
        try:
            numeric = float(value)
            return numeric / 1000 if numeric >= 1e12 else numeric
        except ValueError:
            pass
        try:
            ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return ts.timestamp()
        except ValueError:
            return None
    return None


def build_event(record: Dict[str, Any]) -> Dict[str, Any]:
    doc = record.get("document") or {}
    event_id = doc.get("interactionId") or doc.get("_id") or record.get("annotationId")

    input_payload = drop_nones(
        {
            "request": doc.get("request"),
            "chat_history": doc.get("chat_history"),
            "conversationId": doc.get("conversationId"),
            "interactionId": doc.get("interactionId"),
        }
    )

    output_payload = {"response": doc.get("response")}

    score_entries: list[Dict[str, Any]] = []
    judge_name = doc.get("llm_judge_name")
    judge_score = normalize_score(doc.get("llm_judge_score"))
    if judge_name and judge_score is not None:
        score_entries.append(
            {
                "name": judge_name,
                "score": judge_score,
                "metadata": drop_nones(
                    {
                        "llm_judge_source": doc.get("llm_judge_source"),
                        "llm_judge_version": doc.get("llm_judge_version"),
                    }
                ),
            }
        )
    correctness_score = normalize_score(record.get("correctness"))
    if correctness_score is not None:
        score_entries.append({"name": "correctness", "score": correctness_score, "metadata": {}})

    scores = {entry["name"]: entry["score"] for entry in score_entries}

    tags = []
    agent_name = doc.get("agentName")
    if agent_name:
        tags.append(f"agent:{agent_name}")

    metadata = drop_nones(
        {
            "annotationCount": record.get("annotationCount"),
            "annotationId": record.get("annotationId"),
            "createdBy": record.get("createdBy"),
            "createdTimestamp": record.get("createdTimestamp"),
            "agentName": doc.get("agentName"),
            "annotationTasks": doc.get("annotationTasks"),
            "chat_history": doc.get("chat_history"),
            "conversationId": doc.get("conversationId"),
            "interactionId": doc.get("interactionId"),
            "llm_judge_source": doc.get("llm_judge_source"),
            "llm_judge_version": doc.get("llm_judge_version"),
            "projectId": doc.get("projectId"),
            "timestamp": doc.get("timestamp"),
            "version": doc.get("version"),
            "lastAnnotatedTimestamp": doc.get("lastAnnotatedTimestamp"),
            "leadTime": doc.get("leadTime"),
            "modifiedBy": doc.get("modifiedBy"),
            "modifiedTimestamp": doc.get("modifiedTimestamp"),
            "readability": doc.get("readability"),
            "relevance": doc.get("relevance"),
            "taskId": doc.get("taskId"),
        }
    )
    if score_entries:
        metadata["score_details"] = score_entries

    created_seconds = parse_iso_to_seconds(record.get("createdTimestamp"))
    start_seconds = created_seconds if created_seconds is not None else time.time()
    end_seconds = start_seconds + random.uniform(0.5, 3.0)
    metrics = {"start": start_seconds, "end": end_seconds}

    event: Dict[str, Any] = {
        "input": input_payload,
        "output": output_payload,
        "scores": scores,
        "metadata": metadata,
        "tags": tags,
    }
    if event_id:
        event["id"] = event_id
    if metrics:
        event["metrics"] = metrics
    return event


def ingest_s3(
    bucket: str,
    prefix: str,
    region: str | None,
    project: str,
    limit: int | None,
) -> None:
    logger = braintrust.init_logger(project=project)
    count = 0
    start_time = time.time()

    for record in iter_s3_jsonl_records(bucket, prefix, region):
        event = build_event(record)
        logger.log(**event)
        count += 1
        if limit and count >= limit:
            break
        if count % 1000 == 0:
            elapsed = time.time() - start_time
            rate = count / elapsed if elapsed > 0 else 0
            print(f"Logged {count} records ({rate:.1f} records/sec)")

    logger.flush()
    elapsed = time.time() - start_time
    print(f"Complete: {count} records in {elapsed:.1f}s")


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Ingest S3 JSONL traces into Braintrust")
    parser.add_argument("--s3-bucket", default=os.getenv("S3_BUCKET"))
    parser.add_argument("--s3-prefix", default=os.getenv("S3_PREFIX"))
    parser.add_argument(
        "--s3-region", default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
    )
    parser.add_argument("--project", default=os.getenv("BRAINTRUST_PROJECT"))
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    if not args.s3_bucket or not args.s3_prefix:
        raise ValueError("Provide --s3-bucket and --s3-prefix (or set S3_BUCKET/S3_PREFIX)")
    if not args.project:
        raise ValueError("Provide --project (or set BRAINTRUST_PROJECT)")

    ingest_s3(args.s3_bucket, args.s3_prefix, args.s3_region, args.project, args.limit)


if __name__ == "__main__":
    main()
