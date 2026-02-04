import logging
import os
import time
from typing import Any

import braintrust
import modal
import requests
from fastapi import HTTPException, Request

APP_NAME = "braintrust-poc-webhooks"
DEFAULT_REVIEW_LIST = "__bt_default_review_list"
REVIEW_META_FIELD = "~__bt_review_lists"
ASSIGNMENTS_META_FIELD = "~__bt_assignments"

logger = logging.getLogger("braintrust_poc_webhooks")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True))


image = modal.Image.debian_slim().pip_install("braintrust", "fastapi")
app = modal.App(APP_NAME)


def _extract_span_id(payload: dict[str, Any]) -> str | None:
    for key in ("span_id", "spanId", "row_id", "rowId"):
        value = payload.get(key)
        if value:
            return str(value)
    return None


def _parse_assignees(value: str | None) -> list[str]:
    if not value:
        return []
    return [v.strip() for v in value.split(",") if v.strip()]


def _verify_secret(request: Request, payload: dict[str, Any]) -> None:
    shared_secret = os.getenv("WEBHOOK_SHARED_SECRET")
    if not shared_secret:
        return
    header = request.headers.get("x-webhook-secret") or request.headers.get("x-braintrust-secret")
    query_secret = request.query_params.get("secret")
    body_secret = payload.get("secret")
    if header != shared_secret and query_secret != shared_secret and body_secret != shared_secret:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")


def _log_event(message: str, data: dict[str, Any] | None = None) -> None:
    if data:
        logger.info("%s: %s", message, data)
    else:
        logger.info("%s", message)


def _flag_for_review(
    logger: braintrust.Logger,
    span_id: str,
    assignee_ids: list[str] | None,
) -> None:
    review_list = {DEFAULT_REVIEW_LIST: {"status": "PENDING", "sortOrder": time.time()}}
    metadata: dict[str, Any] = {REVIEW_META_FIELD: review_list}
    merge_paths = [["metadata", REVIEW_META_FIELD]]
    if assignee_ids:
        metadata[ASSIGNMENTS_META_FIELD] = assignee_ids
        merge_paths.append(["metadata", ASSIGNMENTS_META_FIELD])
    logger.update_span(span_id, metadata=metadata, _merge_paths=merge_paths)
    logger.flush()


def _fetch_span_ids(
    project_id: str,
    btql_filter: str | None,
    time_start: str | None,
    time_end: str | None,
) -> list[str]:
    api_key = os.getenv("BRAINTRUST_API_KEY")
    if not api_key:
        raise HTTPException(status_code=400, detail="Missing BRAINTRUST_API_KEY")
    api_url = os.getenv("BRAINTRUST_APP_URL", "https://api.braintrust.dev").rstrip("/")
    filters: list[str] = []
    if btql_filter:
        filters.append(f"({btql_filter})")
    if time_start:
        filters.append(f'created >= "{time_start}"')
    if time_end:
        filters.append(f'created < "{time_end}"')

    query = f"select: id | from: project_logs('{project_id}') spans"
    if filters:
        query += f" | filter: {' and '.join(filters)}"
    query += " | limit: 1000"
    _log_event("BTQL query", {"query": query})

    span_ids: list[str] = []
    cursor: str | None = None
    while True:
        btql_query = query
        if cursor:
            btql_query = f'{query} | cursor: "{cursor}"'
        _log_event("BTQL request", {"cursor": cursor})
        resp = requests.post(
            f"{api_url}/btql",
            json={"query": btql_query},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=30,
        )
        if not resp.ok:
            raise HTTPException(status_code=resp.status_code, detail=resp.text)
        response = resp.json()
        rows = response.get("data", [])
        _log_event("BTQL response", {"rows": len(rows), "has_cursor": bool(response.get("cursor"))})
        for row in rows:
            if isinstance(row, dict) and row.get("id"):
                span_ids.append(str(row["id"]))
        cursor = response.get("cursor")
        if not cursor:
            break
    return span_ids


def _handle_review_payload(
    payload: dict[str, Any], assignee_ids: list[str] | None
) -> dict[str, Any]:
    _log_event("Webhook payload received", {"keys": list(payload.keys())})
    project_payload = payload.get("project") or {}
    project_id = project_payload.get("id")
    project_name = project_payload.get("name")
    if not project_id:
        raise HTTPException(
            status_code=400, detail="Missing span id or project.id in webhook payload"
        )

    project = os.getenv("BRAINTRUST_PROJECT") or project_name
    if not project:
        raise HTTPException(status_code=400, detail="Missing BRAINTRUST_PROJECT")

    # Initialize Braintrust client state before BTQL calls.
    logger = braintrust.init_logger(project=project, async_flush=False)

    automation = payload.get("automation") or {}
    details = payload.get("details") or {}
    btql_filter = automation.get("btql_filter")
    time_start = details.get("time_start")
    time_end = details.get("time_end")
    _log_event(
        "Automation filter window",
        {"btql_filter": btql_filter, "time_start": time_start, "time_end": time_end},
    )

    span_ids = _fetch_span_ids(project_id, btql_filter, time_start, time_end)
    if not span_ids:
        _log_event("No spans matched")
        return {"status": "ok", "span_count": 0}

    for span_id in span_ids:
        _flag_for_review(logger=logger, span_id=span_id, assignee_ids=assignee_ids)

    response = {"status": "ok", "span_count": len(span_ids)}
    if assignee_ids is not None:
        response["assignees"] = assignee_ids
    return response


@app.function(image=image, secrets=[modal.Secret.from_dotenv()])
@modal.fastapi_endpoint(method="POST")
async def score_zero(request: Request) -> dict[str, Any]:
    payload = await request.json()
    _verify_secret(request, payload)
    return _handle_review_payload(payload, assignee_ids=None)


@app.function(image=image, secrets=[modal.Secret.from_dotenv()])
@modal.fastapi_endpoint(method="POST")
async def annotation_bad(request: Request) -> dict[str, Any]:
    payload = await request.json()
    _verify_secret(request, payload)

    assignee_ids = _parse_assignees(os.getenv("ENGINEER_ASSIGNEE_IDS"))
    return _handle_review_payload(payload, assignee_ids=assignee_ids)
