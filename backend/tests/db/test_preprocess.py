"""Preprocessing worker tests (real DB)."""

from __future__ import annotations

from typing import Any

import pytest

from app.workers.tasks import preprocess_event

pytestmark = pytest.mark.db


async def _insert_queued_event(
    migration_engine: Any, payload: str = '{"type":"network_flow"}'
) -> Any:
    from sqlalchemy import text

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
    from sqlalchemy import text

    async with migration_engine.begin() as conn:
        await conn.execute(text("DELETE FROM events WHERE id = :eid"), {"eid": event_id})


async def test_preprocess_cleans_and_sets_feature_ref_and_preprocessed_at(
    migration_engine: Any,
) -> None:
    event_id = await _insert_queued_event(migration_engine)
    try:
        res = preprocess_event(str(event_id))
        assert res["status"] == "done"
        from sqlalchemy import text

        async with migration_engine.connect() as conn:
            fr = await conn.scalar(
                text("SELECT feature_ref FROM events WHERE id = :id"), {"id": event_id}
            )
            pp = await conn.scalar(
                text("SELECT preprocessed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        assert fr is not None
        assert pp is not None
    finally:
        await _cleanup(migration_engine, event_id)


async def test_preprocess_does_not_call_inference_or_create_alerts(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(migration_engine)
    try:
        preprocess_event(str(event_id))
        from sqlalchemy import text

        async with migration_engine.connect() as conn:
            cnt = await conn.scalar(text("SELECT count(*) FROM alerts"))
        assert cnt == 0
    finally:
        await _cleanup(migration_engine, event_id)
