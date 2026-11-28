"""OpenSearch client wrapper for searchable event metadata.

The interface is small on purpose so DB tests can substitute a recording or
failing fake without touching the network.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Protocol

import httpx

from app.core.config import Settings


class OpenSearchClient(Protocol):
    async def index_document(
        self,
        index: str,
        doc_id: str,
        document: dict[str, Any],
        mapping: dict[str, Any] | None = None,
    ) -> None: ...

    async def get_document(self, index: str, doc_id: str) -> dict[str, Any] | None: ...

    async def bulk_index(self, actions: list[dict[str, Any]]) -> None: ...


class NoOpOpenSearchClient:
    async def index_document(
        self,
        _index: str,
        _doc_id: str,
        _document: dict[str, Any],
        _mapping: dict[str, Any] | None = None,
    ) -> None:
        return None

    async def get_document(self, _index: str, _doc_id: str) -> dict[str, Any] | None:
        return None

    async def bulk_index(self, _actions: list[dict[str, Any]]) -> None:
        return None


class RecordingOpenSearchClient:
    """In-memory fake that records every index call and stores documents by id."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.documents: dict[tuple[str, str], dict[str, Any]] = {}
        self.indices: dict[str, dict[str, Any]] = {}

    async def index_document(
        self,
        index: str,
        doc_id: str,
        document: dict[str, Any],
        mapping: dict[str, Any] | None = None,
    ) -> None:
        self.calls.append((index, doc_id, document))
        if mapping is not None and index not in self.indices:
            self.indices[index] = mapping
        self.documents[(index, doc_id)] = document

    async def get_document(self, index: str, doc_id: str) -> dict[str, Any] | None:
        return self.documents.get((index, doc_id))

    async def bulk_index(self, actions: list[dict[str, Any]]) -> None:
        for action in actions:
            await self.index_document(
                action["index"], action["id"], action["document"], action.get("mapping")
            )


class FailingOpenSearchClient:
    async def index_document(
        self,
        _index: str,
        _doc_id: str,
        _document: dict[str, Any],
        _mapping: dict[str, Any] | None = None,
    ) -> None:
        raise RuntimeError("opensearch down")

    async def get_document(self, _index: str, _doc_id: str) -> dict[str, Any] | None:
        raise RuntimeError("opensearch down")

    async def bulk_index(self, _actions: list[dict[str, Any]]) -> None:
        raise RuntimeError("opensearch down")


class HttpOpenSearchClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        headers = {"Content-Type": "application/json"}
        if settings.opensearch.username:
            token = base64.b64encode(
                f"{settings.opensearch.username}:{settings.opensearch.password}".encode()
            ).decode()
            headers["Authorization"] = f"Basic {token}"
        self._client = httpx.AsyncClient(
            base_url=settings.opensearch.url.rstrip("/"),
            headers=headers,
            verify=settings.opensearch.verify_certs,
            timeout=10.0,
        )

    async def _ensure_index(self, index: str, mapping: dict[str, Any] | None) -> None:
        if mapping is None:
            return
        resp = await self._client.head(f"/{index}")
        if resp.status_code == 404:
            await self._client.put(f"/{index}", content=json.dumps({"mappings": mapping}))

    async def get_document(self, index: str, doc_id: str) -> dict[str, Any] | None:
        resp = await self._client.get(f"/{index}/_doc/{doc_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        payload: dict[str, Any] = resp.json()
        return payload.get("_source")

    async def delete_index(self, index: str) -> None:
        await self._client.delete(f"/{index}")

    async def index_document(
        self,
        index: str,
        doc_id: str,
        document: dict[str, Any],
        mapping: dict[str, Any] | None = None,
    ) -> None:
        await self._ensure_index(index, mapping)
        resp = await self._client.put(f"/{index}/_doc/{doc_id}", content=json.dumps(document))
        resp.raise_for_status()

    async def bulk_index(self, actions: list[dict[str, Any]]) -> None:
        lines: list[str] = []
        for action in actions:
            lines.append(json.dumps({"index": {"_index": action["index"], "_id": action["id"]}}))
            lines.append(json.dumps(action["document"]))
            if action.get("mapping") is not None:
                await self._ensure_index(action["index"], action["mapping"])
        if not lines:
            return
        resp = await self._client.post("/_bulk", content="\n".join(lines) + "\n")
        resp.raise_for_status()

    async def aclose(self) -> None:
        await self._client.aclose()


default_search_client: OpenSearchClient = NoOpOpenSearchClient()
