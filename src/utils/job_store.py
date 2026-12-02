"""MongoDB persistence for API background-job state."""

import json
import threading
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pymongo import ASCENDING

from src.utils.db_client import get_db

JobState = Literal["queued", "running", "succeeded", "failed"]

_index_lock = threading.Lock()
_index_ready = False


def _jobs_collection():
    global _index_ready

    collection = get_db()["api-jobs"]
    if not _index_ready:
        with _index_lock:
            if not _index_ready:
                collection.create_index(
                    [("created_at", ASCENDING)],
                    expireAfterSeconds=7 * 24 * 60 * 60,
                    name="api_jobs_ttl",
                )
                _index_ready = True
    return collection


def create_job(job_type: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    job = {
        "_id": uuid4().hex,
        "job_type": job_type,
        "status": "queued",
        "created_at": now,
        "updated_at": now,
    }
    _jobs_collection().insert_one(job)
    return _serialize_job(job)


def update_job(
    job_id: str,
    status: JobState,
    *,
    result: Any = None,
    error: str | None = None,
) -> None:
    updates: dict[str, Any] = {
        "status": status,
        "updated_at": datetime.now(timezone.utc),
    }
    unset: dict[str, str] = {}
    if result is not None:
        updates["result"] = json.loads(json.dumps(result, default=_json_default))
        unset["error"] = ""
    elif status == "succeeded":
        unset["result"] = ""
        unset["error"] = ""
    if error is not None:
        updates["error"] = error
        unset["result"] = ""

    update: dict[str, Any] = {"$set": updates}
    if unset:
        update["$unset"] = unset

    outcome = _jobs_collection().update_one({"_id": job_id}, update)
    if outcome.matched_count != 1:
        raise KeyError(f"Unknown background job: {job_id}")


def get_job(job_id: str) -> dict[str, Any] | None:
    job = _jobs_collection().find_one({"_id": job_id})
    return _serialize_job(job) if job else None


def _serialize_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["_id"],
        "job_type": job["job_type"],
        "status": job["status"],
        "created_at": _isoformat(job["created_at"]),
        "updated_at": _isoformat(job["updated_at"]),
        "result": job.get("result"),
        "error": job.get("error"),
    }


def _isoformat(value: datetime) -> str:
    return value.isoformat()


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
