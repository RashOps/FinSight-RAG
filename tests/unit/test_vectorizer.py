from types import SimpleNamespace

from src.ingestion.vectorizer import _assign_deterministic_node_ids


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
