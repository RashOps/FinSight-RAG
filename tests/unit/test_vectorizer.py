from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.ingestion.vectorizer import (
    _assign_deterministic_node_ids,
    get_article,
    update_mongodb_after_vectorization,
)


def _article_nodes():
    return [
        SimpleNamespace(id_="temporary-1", metadata={"_id": "article-1"}),
        SimpleNamespace(id_="temporary-2", metadata={"_id": "article-1"}),
        SimpleNamespace(id_="temporary-3", metadata={"_id": "article-2"}),
    ]


def test_vector_chunk_ids_are_stable_across_retries():
    first_batch = _article_nodes()
    retry_batch = _article_nodes()

    _assign_deterministic_node_ids(first_batch)
    _assign_deterministic_node_ids(retry_batch)

    first_ids = [node.id_ for node in first_batch]
    retry_ids = [node.id_ for node in retry_batch]
    assert first_ids == retry_ids
    assert len(set(first_ids)) == len(first_ids)


def test_get_article_includes_partial_archives_without_starving_them():
    full_article = {"_id": "full-article"}
    partial_article = {"_id": "partial-article"}
    regular_collection = Mock()
    failed_collection = Mock()
    regular_collection.find.return_value.sort.return_value.limit.return_value = [
        full_article
    ]
    failed_collection.find.return_value.sort.return_value.limit.return_value = [
        partial_article
    ]

    with patch(
        "src.ingestion.vectorizer.get_db",
        return_value={
            "news-scraped": regular_collection,
            "failed-dlq": failed_collection,
        },
    ):
        articles = get_article(numb_articles=2)

    assert [article["_collection"] for article in articles] == [
        "failed-dlq",
        "news-scraped",
    ]


def test_partial_vectorization_updates_failed_dlq_archive():
    regular_collection = Mock()
    failed_collection = Mock()
    node = SimpleNamespace(
        metadata={"_id": "failed-dlq:article-id", "_collection": "failed-dlq"},
        node_id="qdrant-node-id",
    )

    with patch(
        "src.ingestion.vectorizer.get_db",
        return_value={
            "news-scraped": regular_collection,
            "failed-dlq": failed_collection,
        },
    ):
        update_mongodb_after_vectorization([node])

    failed_collection.bulk_write.assert_called_once()
    regular_collection.bulk_write.assert_not_called()
