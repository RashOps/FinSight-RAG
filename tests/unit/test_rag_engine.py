from unittest.mock import Mock

import pytest

from src.rag import engine


def test_check_qdrant_connection_verifies_query_collection(monkeypatch):
    client = Mock()
    monkeypatch.setattr(engine, "_setup_qdrant_client", lambda: client)

    engine.check_qdrant_connection()

    client.get_collection.assert_called_once_with(
        collection_name="finsight_news"
    )
    client.close.assert_called_once()


def test_check_qdrant_connection_closes_client_when_collection_is_missing(monkeypatch):
    client = Mock()
    client.get_collection.side_effect = RuntimeError("collection missing")
    monkeypatch.setattr(engine, "_setup_qdrant_client", lambda: client)

    with pytest.raises(RuntimeError, match="collection missing"):
        engine.check_qdrant_connection()

    client.close.assert_called_once()
