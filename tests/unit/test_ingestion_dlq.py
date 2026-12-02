from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.config import Settings, settings
from src.ingestion.collector import (
    _archive_terminal_dlq_item,
    _get_new_feed_entries,
    _retry_attempts,
    collect_articles_from_feed,
    generate_content_hash,
    process_dlq,
)


def test_dlq_retry_limit_defaults_to_ten():
    settings_for_test = Settings(
        _env_file=None,
        qdrant_url="https://qdrant.example",
        qdrant_api_key="q" * 24,
        groq_api_key="g" * 24,
    )

    assert settings_for_test.dlq_max_retries == 10


def test_retry_attempts_migrates_legacy_counter_without_counting_initial_failure():
    assert _retry_attempts({"retry_count": 1}) == 0
    assert _retry_attempts({"retry_count": 5}) == 4
    assert _retry_attempts({"retry_count": 5, "retry_attempts": 2}) == 2


def test_terminal_dlq_item_is_archived_with_indexable_partial_content():
    dlq = Mock()
    failed = Mock()
    summary = "Financial results and market guidance. " * 4
    item = {
        "_id": "article-id",
        "url": "https://example.com/article",
        "title": "Quarterly results",
        "summary": summary,
        "retry_attempts": 10,
    }

    is_indexable = _archive_terminal_dlq_item(
        dlq,
        failed,
        item,
        datetime.now(timezone.utc),
    )

    assert is_indexable
    archived = failed.update_one.call_args.args[1]["$setOnInsert"]
    assert archived["_id"] == "failed-dlq:article-id"
    assert archived["content_status"] == "partial"
    assert summary.strip() in archived["content"]
    dlq.delete_one.assert_called_once_with({"_id": "article-id"})


def test_terminal_dlq_item_without_informative_summary_is_not_indexable():
    failed = Mock()
    is_indexable = _archive_terminal_dlq_item(
        Mock(),
        failed,
        {"_id": "article-id", "summary": "Brief RSS blurb."},
        datetime.now(timezone.utc),
    )

    assert not is_indexable
    archived = failed.update_one.call_args.args[1]["$setOnInsert"]
    assert archived["content_status"] == "unindexable"
    assert archived["content"] == ""


def test_get_new_feed_entries_filters_persisted_and_duplicate_urls():
    entries = [
        SimpleNamespace(link="https://example.com/known"),
        SimpleNamespace(link="https://example.com/new"),
        SimpleNamespace(link="https://example.com/new"),
    ]
    known_id = generate_content_hash("https://example.com/known")
    db = {
        "news-scraped": Mock(),
        "news-dlq": Mock(),
        "failed-dlq": Mock(),
    }
    db["news-scraped"].find.return_value = [{"_id": known_id}]
    db["news-dlq"].find.return_value = []
    db["failed-dlq"].find.return_value = []

    with patch("src.ingestion.collector.get_db", return_value=db):
        result = _get_new_feed_entries(entries, limit=1)

    assert result == [entries[1]]


@pytest.mark.asyncio
async def test_collect_articles_persists_feed_in_small_batches():
    entries = [SimpleNamespace(link=f"https://example.com/{i}") for i in range(5)]
    create_payload = AsyncMock(
        side_effect=[
            [{"_id": "article-1"}, {"_id": "article-2"}, {"_id": "article-3"}],
            [{"_id": "article-4"}, {"_id": "article-5"}],
        ]
    )
    with (
        patch("src.ingestion.collector.fetch_link", new=AsyncMock(return_value="rss")),
        patch(
            "src.ingestion.collector.parse_news",
            return_value=(entries, {"title": "Example Feed"}),
        ),
        patch(
            "src.ingestion.collector._get_new_feed_entries",
            return_value=entries,
        ),
        patch("src.ingestion.collector.create_payload", new=create_payload),
        patch(
            "src.ingestion.collector.save_news_to_db",
            side_effect=[
                {"inserted": 3, "updated": 0, "errors": 0},
                {"inserted": 2, "updated": 0, "errors": 0},
            ],
        ) as save_news,
    ):
        result = await collect_articles_from_feed(
            Mock(),
            "https://example.com/rss",
            max_articles=5,
        )

    assert result["success"]
    assert result["articles_collected"] == 5
    assert [len(call.args[1]) for call in create_payload.call_args_list] == [3, 2]
    assert save_news.call_count == 2


@pytest.mark.asyncio
async def test_process_dlq_archives_article_after_tenth_retry():
    item = {
        "_id": "article-id",
        "url": "https://example.com/article",
        "title": "Quarterly results",
        "source": "Example",
        "summary": "Financial results and market guidance. " * 4,
        "retry_attempts": 9,
    }
    dlq = Mock()
    failed = Mock()
    terminal_cursor = Mock()
    terminal_cursor.limit.return_value = []
    pending_cursor = Mock()
    pending_cursor.limit.return_value = [item]
    dlq.find.side_effect = [terminal_cursor, pending_cursor]
    db = {"news-dlq": dlq, "failed-dlq": failed}

    with (
        patch("src.ingestion.collector.get_db", return_value=db),
        patch("src.ingestion.collector._remove_legacy_dlq_ttl"),
        patch(
            "src.ingestion.collector.fetch_article_text",
            new=AsyncMock(return_value=None),
        ),
        patch.object(settings, "dlq_max_retries", 10),
    ):
        stats = await process_dlq(Mock())

    assert stats["failed_permanently"] == 1
    assert stats["partial_index_candidates"] == 1
    archived = failed.update_one.call_args.args[1]["$setOnInsert"]
    assert archived["retry_attempts"] == 10
    assert archived["content_status"] == "partial"
    dlq.delete_one.assert_called_once_with({"_id": "article-id"})
