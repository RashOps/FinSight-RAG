from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from src.utils import job_store


def test_create_job_persists_queued_job():
    collection = MagicMock()
    with (
        patch.object(job_store, "_index_ready", False),
        patch.object(job_store, "get_db", return_value={"api-jobs": collection}),
    ):
        job = job_store.create_job("query")

    assert job["job_type"] == "query"
    assert job["status"] == "queued"
    assert job["job_id"]
    collection.insert_one.assert_called_once()


def test_update_job_persists_result_and_status():
    collection = MagicMock()
    collection.update_one.return_value.matched_count = 1
    with patch.object(job_store, "_index_ready", True), patch.object(
        job_store, "get_db", return_value={"api-jobs": collection}
    ):
        job_store.update_job(
            "job-123",
            "succeeded",
            result={"answer": "Grounded response"},
        )

    update = collection.update_one.call_args.args[1]
    assert update["$set"]["status"] == "succeeded"
    assert update["$set"]["result"] == {"answer": "Grounded response"}


def test_get_job_serializes_timestamps():
    created_at = datetime(2026, 12, 2, tzinfo=timezone.utc)
    collection = MagicMock()
    collection.find_one.return_value = {
        "_id": "job-123",
        "job_type": "vectorization",
        "status": "running",
        "created_at": created_at,
        "updated_at": created_at,
    }
    with patch.object(job_store, "_index_ready", True), patch.object(
        job_store, "get_db", return_value={"api-jobs": collection}
    ):
        job = job_store.get_job("job-123")

    assert job is not None
    assert job["job_id"] == "job-123"
    assert job["created_at"] == created_at.isoformat()
    assert job["status"] == "running"
