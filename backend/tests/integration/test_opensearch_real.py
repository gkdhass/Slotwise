"""Real OpenSearch integration: index one document and fetch it back.

Runs only when a real OpenSearch/Elasticsearch node answers at
``OPENSEARCH_URL`` (CI provides a service container). Locally, without a
node, the test skips with an explicit reason instead of pretending to pass.
"""

from __future__ import annotations

import contextlib
import uuid

import httpx
import pytest

from app.core.config import get_settings
from app.services.opensearch import HttpOpenSearchClient

pytestmark = pytest.mark.integration


async def _reachable(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(url.rstrip("/") + "/")
    except httpx.HTTPError:
        return False
    return response.status_code < 500


async def test_index_and_get_document_round_trip() -> None:
    """A document indexed through the client is retrievable by id."""
    settings = get_settings()
    if not await _reachable(settings.opensearch.url):
        pytest.skip(f"no OpenSearch node reachable at {settings.opensearch.url}")

    client = HttpOpenSearchClient(settings)
    index = f"{settings.opensearch.index_prefix}-it-{uuid.uuid4().hex[:8]}"
    doc_id = uuid.uuid4().hex
    document = {"event_id": doc_id, "kind": "network_flow", "severity": "HIGH"}
    with contextlib.suppress(httpx.HTTPError):
        await client.delete_index(index)
    try:
        await client.index_document(
            index,
            doc_id,
            document,
            mapping={"properties": {"event_id": {"type": "keyword"}}},
        )
        fetched = await client.get_document(index, doc_id)
        assert fetched is not None, "indexed document must be retrievable"
        assert fetched["event_id"] == doc_id
        assert fetched["kind"] == "network_flow"
        assert fetched["severity"] == "HIGH"

        missing = await client.get_document(index, "does-not-exist")
        assert missing is None
    finally:
        with contextlib.suppress(httpx.HTTPError):
            await client.delete_index(index)
        await client.aclose()
