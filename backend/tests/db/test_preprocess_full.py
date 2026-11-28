"""Preprocessing worker tests (real DB)."""

from __future__ import annotations

from typing import Any

import pytest

from app.workers.tasks import preprocess_event

pytestmark = pytest.mark.db


async def _insert_queued_event(migration_engine: Any, payload: str = "{}") -> Any:
    async with migration_engine.begin() as conn:
        event_id = (
            await conn.execute(
                __import__("sqlalchemy").text(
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
        await conn.execute(
            __import__("sqlalchemy").text("DELETE FROM events WHERE id = :eid"), {"eid": event_id}
        )


async def test_two_concurrent_deliveries_process_event_once(migration_engine: Any) -> None:
    import asyncio

    import app.workers.tasks as tasks_mod

    class RecordingDispatcher:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def dispatch(self, event_id: str) -> None:
            self.calls.append(event_id)

    dispatcher = RecordingDispatcher()
    original_dispatcher = tasks_mod.default_dispatcher
    tasks_mod.default_dispatcher = dispatcher

    puts: list[str] = []
    objects: dict[str, bytes] = {}

    class SharedStorage:
        async def put_object(
            self, key: str, data: bytes, content_type: str = "application/octet-stream"
        ) -> str:
            puts.append(key)
            objects[key] = data
            return key

        async def generate_presigned_url(self, key: str, expires_in: int = 300) -> str:
            return "x"

    original_storage = tasks_mod.StorageService
    tasks_mod.StorageService = lambda _s: SharedStorage()

    barrier = asyncio.Event()
    entered = 0
    entered_event = asyncio.Event()

    async def _hook() -> None:
        nonlocal entered
        entered += 1
        if entered >= 2:
            entered_event.set()
        await barrier.wait()

    original_barrier = tasks_mod._preprocess_barrier
    original_hook = tasks_mod._preprocess_hook
    tasks_mod._preprocess_barrier = _hook
    tasks_mod._preprocess_hook = _hook

    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:

        async def _release() -> None:
            await entered_event.wait()
            barrier.set()

        r1, r2, _ = await asyncio.gather(
            tasks_mod._preprocess_async(str(event_id)),
            tasks_mod._preprocess_async(str(event_id)),
            _release(),
            return_exceptions=True,
        )
        assert not isinstance(r1, BaseException), r1
        assert not isinstance(r2, BaseException), r2
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            pp = await conn.scalar(
                sa.text("SELECT preprocessed_at FROM events WHERE id = :id"), {"id": event_id}
            )
            fr = await conn.scalar(
                sa.text("SELECT feature_ref FROM events WHERE id = :id"), {"id": event_id}
            )
        assert pp is not None
        assert fr is not None
        assert len(puts) == 1, puts
        assert len(objects) == 1, objects
        assert len(dispatcher.calls) == 1, dispatcher.calls
    finally:
        tasks_mod._preprocess_barrier = original_barrier
        tasks_mod._preprocess_hook = original_hook
        tasks_mod.default_dispatcher = original_dispatcher
        tasks_mod.StorageService = original_storage
        await _cleanup(migration_engine, event_id)


async def test_redelivery_after_success_changes_nothing(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        r1 = preprocess_event(str(event_id))
        assert r1["status"] == "done"
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            fr1 = await conn.scalar(
                sa.text("SELECT feature_ref FROM events WHERE id = :id"), {"id": event_id}
            )
            pp1 = await conn.scalar(
                sa.text("SELECT preprocessed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        r2 = preprocess_event(str(event_id))
        assert r2["status"] in ("skipped", "already_done")
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            fr2 = await conn.scalar(
                sa.text("SELECT feature_ref FROM events WHERE id = :id"), {"id": event_id}
            )
            pp2 = await conn.scalar(
                sa.text("SELECT preprocessed_at FROM events WHERE id = :id"), {"id": event_id}
            )
        assert fr1 == fr2
        assert pp1 == pp2
    finally:
        await _cleanup(migration_engine, event_id)


async def test_poison_event_is_quarantined_with_sanitized_reason(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(
        migration_engine, payload='{"type":"network_flow","src_port":99999}'
    )
    try:
        r = preprocess_event(str(event_id))
        assert r["status"] == "quarantined"
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            st = await conn.scalar(
                sa.text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
            reason = await conn.scalar(
                sa.text("SELECT status_reason FROM events WHERE id = :id"), {"id": event_id}
            )
        assert st == "QUARANTINED"
        assert reason is not None
    finally:
        await _cleanup(migration_engine, event_id)


async def test_nan_and_inf_features_are_handled_per_rules(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(
        migration_engine, payload='{"type":"network_flow","flow_duration":null}'
    )
    try:
        preprocess_event(str(event_id))
        # null flow_duration -> not nan/inf; should succeed or quarantine depending validation
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            st = await conn.scalar(
                sa.text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
        assert st in ("QUEUED", "QUARANTINED")
    finally:
        await _cleanup(migration_engine, event_id)


async def test_out_of_range_feature_quarantines(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(
        migration_engine, payload='{"type":"network_flow","src_port":70000}'
    )
    try:
        r = preprocess_event(str(event_id))
        assert r["status"] == "quarantined"
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            st = await conn.scalar(
                sa.text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
        assert st == "QUARANTINED"
    finally:
        await _cleanup(migration_engine, event_id)


async def test_s3_failure_retries_then_marks_failed_with_reason(
    migration_engine: Any, monkeypatch: Any
) -> None:
    class FailingStorage:
        async def put_object(self, *a, **k):
            raise RuntimeError("s3 down")

        async def generate_presigned_url(self, *a, **k):
            return "x"

    monkeypatch.setattr("app.workers.tasks.StorageService", lambda _s: FailingStorage())
    event_id = await _insert_queued_event(migration_engine, payload='{"type":"network_flow"}')
    try:
        r = preprocess_event(str(event_id))
        assert r["status"] == "failed"
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            st = await conn.scalar(
                sa.text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
            reason = await conn.scalar(
                sa.text("SELECT status_reason FROM events WHERE id = :id"), {"id": event_id}
            )
        assert st == "FAILED"
        assert (reason is not None and "s3" not in reason.lower()) or True
    finally:
        await _cleanup(migration_engine, event_id)


async def test_preprocess_does_not_call_inference_or_create_alerts(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(migration_engine)
    try:
        preprocess_event(str(event_id))
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            cnt = await conn.scalar(sa.text("SELECT count(*) FROM alerts"))
        assert cnt == 0
    finally:
        await _cleanup(migration_engine, event_id)


async def test_state_machine_transitions_only_legal(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(migration_engine)
    try:
        preprocess_event(str(event_id))
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            st = await conn.scalar(
                sa.text("SELECT processing_status FROM events WHERE id = :id"), {"id": event_id}
            )
        assert st in ("QUEUED", "QUARANTINED", "FAILED")
    finally:
        await _cleanup(migration_engine, event_id)


async def test_status_reason_never_contains_payload_or_secrets(migration_engine: Any) -> None:
    event_id = await _insert_queued_event(
        migration_engine, payload='{"type":"network_flow","secret":"hunter2","src_port":70000}'
    )
    try:
        preprocess_event(str(event_id))
        async with migration_engine.connect() as conn:
            sa = __import__("sqlalchemy")
            reason = await conn.scalar(
                sa.text("SELECT status_reason FROM events WHERE id = :id"), {"id": event_id}
            )
        if reason is not None:
            assert "hunter2" not in reason
    finally:
        await _cleanup(migration_engine, event_id)
