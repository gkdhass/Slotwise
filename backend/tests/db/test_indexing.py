"""OpenSearch indexing worker tests (real DB)."""

from __future__ import annotations

import asyncio
from datetime import UTC
from typing import Any

import pytest
from sqlalchemy import text

from app.workers import tasks as tasks_mod

pytestmark = pytest.mark.db


async def _insert_queued_event(migration_engine: Any, payload: str = "{}") -> Any:
    async with migration_engine.begin() as conn:
        event_id = (
            await conn.execute(
                text(
                    "INSERT INTO events (source_type, source_id, observed_at, event_type, "
                    "raw_ref, raw_checksum, normalized_payload, schema_version, processing_status, "
                    "received_via) VALUES ('ZEEK','s', now(), 'NETWORK_FLOW', 'k', "
                    "'0000000000000000000000000000000000000000000000000000000000000000', "
                    "CAST(:p AS jsonb), '1.0', 'QUEUED', 'api') RETURNING id"
                ),
                {"p": payload},
            )
        ).scalar_one()
    return event_id


async def _cleanup(migration_engine: Any, event_id: Any) -> None:
    async with migration_engine.begin() as conn:
        await conn.execute(text("DELETE FROM events WHERE id = :eid"), {"eid": event_id})


async def _set_search_indexed_at_null(migration_engine: Any, event_id: Any) -> None:
    async with migration_engine.begin() as conn:
        await conn.execute(
            text("UPDATE events SET search_indexed_at = NULL WHERE id = :eid"), {"eid": event_id}
        )


class CountingFailingClient:
    def __init__(self) -> None:
        self.calls = 0

    async def index_document(self, *a: Any, **k: Any) -> None:
        self.calls += 1
        raise RuntimeError("opensearch down")

    async def bulk_index(self, *a: Any, **k: Any) -> None:
        raise RuntimeError("opensearch down")


async def test_index_task_indexes_document_with_event_id(migration_engine: Any) -> None:
    from app.services.opensearch import RecordingOpenSearchClient

    client = RecordingOpenSearchClient()
    original = tasks_mod.search_client
    tasks_mod.search_client = client
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        res = tasks_mod.index_event(str(event_id))
        assert res["status"] == "done"
        assert len(client.calls) == 1
        assert client.calls[0][1] == str(event_id)
        async with migration_engine.connect() as conn:
            val = await conn.scalar(
                text("SELECT search_indexed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        assert val is not None
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_index_is_idempotent_on_redelivery(migration_engine: Any) -> None:
    from app.services.opensearch import RecordingOpenSearchClient

    client = RecordingOpenSearchClient()
    original = tasks_mod.search_client
    tasks_mod.search_client = client
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        r1 = tasks_mod.index_event(str(event_id))
        r2 = tasks_mod.index_event(str(event_id))
        assert r1["status"] == "done"
        assert r2["status"] == "already_indexed"
        assert len(client.calls) == 1
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_opensearch_down_does_not_change_event_state_or_ingestion(
    migration_engine: Any,
) -> None:
    from app.services.opensearch import FailingOpenSearchClient

    original = tasks_mod.search_client
    tasks_mod.search_client = FailingOpenSearchClient()
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        async with migration_engine.connect() as conn:
            before_status = await conn.scalar(
                text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
            before_indexed = await conn.scalar(
                text("SELECT search_indexed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        res = tasks_mod.index_event(str(event_id))
        assert res["status"] == "failed"
        async with migration_engine.connect() as conn:
            after_status = await conn.scalar(
                text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
            after_indexed = await conn.scalar(
                text("SELECT search_indexed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        assert before_status == after_status
        assert before_indexed == after_indexed
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_index_failure_is_retried_then_counted(migration_engine: Any) -> None:
    client = CountingFailingClient()
    original = tasks_mod.search_client
    tasks_mod.search_client = client
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        res = tasks_mod.index_event(str(event_id))
        assert res["status"] == "failed"
        assert client.calls == 3
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_reindex_restores_missing_documents_and_sets_search_indexed_at(
    migration_engine: Any,
) -> None:
    from app.services.opensearch import RecordingOpenSearchClient

    client = RecordingOpenSearchClient()
    original = tasks_mod.search_client
    tasks_mod.search_client = client
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        await _set_search_indexed_at_null(migration_engine, event_id)
        res = tasks_mod.reindex_events(batch_size=10, reindex_all=False)
        assert res["reindexed"] >= 1
        assert any(call[1] == str(event_id) for call in client.calls)
        async with migration_engine.connect() as conn:
            val = await conn.scalar(
                text("SELECT search_indexed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        assert val is not None
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_index_document_contains_no_secrets_or_raw_payload(
    migration_engine: Any,
) -> None:
    from app.services.opensearch import RecordingOpenSearchClient

    client = RecordingOpenSearchClient()
    original = tasks_mod.search_client
    tasks_mod.search_client = client
    payload = '{"type":"network_flow","secret":"hunter2","password":"pw","raw_body":"big"}'
    event_id = await _insert_queued_event(migration_engine, payload=payload)
    try:
        tasks_mod.index_event(str(event_id))
        assert len(client.calls) == 1
        doc = client.calls[0][2]
        rendered = str(doc)
        assert "hunter2" not in rendered
        assert "pw" not in rendered
        assert "raw_body" not in rendered
        assert "normalized_payload" not in doc
        assert "raw_ref" not in doc
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_two_concurrent_index_runs_create_one_document(
    migration_engine: Any,
) -> None:
    from app.services.opensearch import RecordingOpenSearchClient

    client = RecordingOpenSearchClient()
    original = tasks_mod.search_client
    tasks_mod.search_client = client
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        r1, r2 = await asyncio.gather(
            tasks_mod._index_async(str(event_id)),
            tasks_mod._index_async(str(event_id)),
            return_exceptions=True,
        )
        assert not isinstance(r1, BaseException), r1
        assert not isinstance(r2, BaseException), r2
        distinct_docs = {(c[0], c[1]) for c in client.calls}
        assert len(distinct_docs) == 1
    finally:
        tasks_mod.search_client = original

        await _cleanup(migration_engine, event_id)


async def test_post_events_succeeds_with_opensearch_down(
    api_client: Any, make_user: Any, login_headers: Any
) -> None:
    from app.services.opensearch import FailingOpenSearchClient

    original = tasks_mod.search_client
    tasks_mod.search_client = FailingOpenSearchClient()
    try:
        import uuid as _uuid
        from datetime import datetime

        password = "Test-Password-2026!"
        await make_user(email="admin@example.com", password=password, role="ADMIN")
        admin_headers = await login_headers(api_client, "admin@example.com", password)
        sr = await api_client.post(
            "/api/v1/sensors", headers=admin_headers, json={"name": "s", "sensor_type": "test"}
        )
        key = sr.json()["api_key"]
        env = {
            "source_id": "s",
            "source_type": "ZEEK",
            "event_type": "NETWORK_FLOW",
            "observed_at": datetime.now(UTC).isoformat(),
            "external_id": f"e-{_uuid.uuid4().hex[:6]}",
            "normalized_payload": {
                "type": "network_flow",
                "src_ip": "1.1.1.1",
                "dst_ip": "2.2.2.2",
                "src_port": 80,
                "dst_port": 443,
                "protocol": 6,
                "flow_duration": 1.0,
                "flow_bytes_s": 1,
                "flow_bytes_d": 1,
                "flow_packets_s": 1,
                "flow_packets_d": 1,
                "fwd_packet_length_max": 1,
                "fwd_packet_length_min": 1,
                "fwd_packet_length_mean": 1,
                "fwd_packet_length_std": 1,
                "bwd_packet_length_max": 1,
                "bwd_packet_length_min": 1,
                "bwd_packet_length_mean": 1,
                "bwd_packet_length_std": 1,
            },
        }
        r = await api_client.post("/api/v1/events", headers={"X-Sensor-Key": key}, json=env)
        assert r.status_code == 202
    finally:
        tasks_mod.search_client = original
