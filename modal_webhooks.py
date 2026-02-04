import os
import time
from typing import Any, Iterable

import braintrust
import modal
from fastapi import HTTPException, Request

APP_NAME = "braintrust-poc-webhooks"
DEFAULT_REVIEW_LIST = "__bt_default_review_list"
REVIEW_META_FIELD = "~__bt_review_lists"
ASSIGNMENTS_META_FIELD = "~__bt_assignments"


def load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True))


def modal_secrets() -> list[modal.Secret]:
    secrets = [modal.Secret.from_name("braintrust-secrets")]
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        secrets.append(modal.Secret.from_dotenv(env_path))
    return secrets


load_env()

image = modal.Image.debian_slim().pip_install("braintrust", "fastapi")
app = modal.App(APP_NAME)


def _find_first_key(obj: Any, keys: Iterable[str]) -> Any:
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        for value in obj.values():
            found = _find_first_key(value, keys)
            if found is not None:
                return found
    if isinstance(obj, list):
        for item in obj:
            found = _find_first_key(item, keys)
            if found is not None:
                return found
    return None


def _extract_span_id(payload: dict[str, Any]) -> str | None:
    return _find_first_key(payload, ["span_id", "spanId", "row_id", "rowId", "id"])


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


def _flag_for_review(
    span_id: str,
    project: str,
    assignee_ids: list[str] | None,
) -> None:
    logger = braintrust.init_logger(project=project, async_flush=False)
    review_list = {
        DEFAULT_REVIEW_LIST: {"status": "PENDING", "sortOrder": time.time()}
    }
    metadata: dict[str, Any] = {REVIEW_META_FIELD: review_list}
    merge_paths = [["metadata", REVIEW_META_FIELD]]
    if assignee_ids:
        metadata[ASSIGNMENTS_META_FIELD] = assignee_ids
        merge_paths.append(["metadata", ASSIGNMENTS_META_FIELD])
    logger.update_span(span_id, metadata=metadata, _merge_paths=merge_paths)
    logger.flush()


@app.function(image=image, secrets=modal_secrets())
@modal.web_endpoint(method="POST")
async def score_zero(request: Request) -> dict[str, Any]:
    payload = await request.json()
    _verify_secret(request, payload)

    span_id = _extract_span_id(payload)
    if not span_id:
        raise HTTPException(status_code=400, detail="Missing span id in webhook payload")

    project = os.getenv("BRAINTRUST_PROJECT")
    if not project:
        raise HTTPException(status_code=400, detail="Missing BRAINTRUST_PROJECT")
    _flag_for_review(span_id=span_id, project=project, assignee_ids=None)
    return {"status": "ok", "span_id": span_id}


@app.function(image=image, secrets=modal_secrets())
@modal.web_endpoint(method="POST")
async def annotation_bad(request: Request) -> dict[str, Any]:
    payload = await request.json()
    _verify_secret(request, payload)

    span_id = _extract_span_id(payload)
    if not span_id:
        raise HTTPException(status_code=400, detail="Missing span id in webhook payload")

    project = os.getenv("BRAINTRUST_PROJECT")
    if not project:
        raise HTTPException(status_code=400, detail="Missing BRAINTRUST_PROJECT")
    assignee_ids = _parse_assignees(os.getenv("ENGINEER_ASSIGNEE_IDS"))
    _flag_for_review(span_id=span_id, project=project, assignee_ids=assignee_ids)
    return {"status": "ok", "span_id": span_id, "assignees": assignee_ids}
