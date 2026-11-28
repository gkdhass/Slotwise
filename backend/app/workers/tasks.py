"""Celery tasks.

Phase 4-2: outbox relay and preprocessing worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import socket
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from celery import Task

from app.core.config import get_settings
from app.models.enums import EventStatus
from app.models.events import Event, EventOutbox
from app.policies.state_machines import require_transition
from app.services.inference_dispatcher import default_dispatcher
from app.services.opensearch import default_search_client
from app.services.storage import StorageService
from app.workers.celery_app import celery_app


# Production no-op hook (module-level async callable). Tests may replace it to
# coordinate concurrent deliveries; the default does nothing.
async def _preprocess_noop() -> None:
    return None


_preprocess_hook: Any = _preprocess_noop
_preprocess_barrier: Any = _preprocess_noop

# OpenSearch client used by the indexing task (no-op by default).
search_client: Any = default_search_client


async def _run_preprocess_hooks() -> None:
    seen: set[int] = set()
    for candidate in (_preprocess_hook, _preprocess_barrier):
        if candidate is None or candidate is _preprocess_noop:
            continue
        if id(candidate) in seen:
            continue
        seen.add(id(candidate))
        await candidate()
    if not seen:
        await _preprocess_noop()


def _run(coro: Any) -> Any:
    result: dict[str, Any] = {}
    error: list[BaseException] = []

    def _worker() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            error.append(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result.get("value")


async def _relay_async(batch_size: int) -> dict[str, Any]:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    s = get_settings()
    engine = create_async_engine(s.database.url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    relayed = 0
    failed = 0
    async with factory() as session, session.begin():
        stmt = (
            select(EventOutbox)
            .where(
                EventOutbox.status == "PENDING",
                (EventOutbox.next_attempt_at.is_(None))
                | (EventOutbox.next_attempt_at <= datetime.now(UTC)),
            )
            .order_by(EventOutbox.next_attempt_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        rows = (await session.execute(stmt)).scalars().all()
        for row in rows:
            try:
                celery_app.send_task(
                    "app.workers.tasks.preprocess_event",
                    args=[str(row.event_id)],
                    queue="preprocess",
                )
                row.status = "SENT"
                row.sent_at = datetime.now(UTC)
                ev_stmt = select(Event).where(Event.id == row.event_id)
                event = (await session.execute(ev_stmt)).scalar_one_or_none()
                if event is not None and event.processing_status == EventStatus.VALIDATED.value:
                    require_transition(EventStatus, event.processing_status, EventStatus.QUEUED)
                    event.processing_status = EventStatus.QUEUED.value
                relayed += 1
            except Exception:
                row.attempts = (row.attempts or 0) + 1
                base = min(2**row.attempts, 300)
                jitter = random.uniform(0, base * 0.1)  # noqa: S311  # nosec B311
                row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=base + jitter)
                max_attempts = 5
                if row.attempts >= max_attempts:
                    row.status = "FAILED"
                    ev_stmt = select(Event).where(Event.id == row.event_id)
                    event = (await session.execute(ev_stmt)).scalar_one_or_none()
                    if event is not None:
                        event.processing_status = EventStatus.FAILED.value
                        event.status_reason = "relay failed after max attempts"
                failed += 1
        with contextlib.suppress(Exception):
            from sqlalchemy import func

            from app.core.metrics import (
                OUTBOX_OLDEST_PENDING_AGE_SECONDS,
                OUTBOX_PENDING_DEPTH,
            )

            pending_count = (
                await session.scalar(
                    select(func.count())
                    .select_from(EventOutbox)
                    .where(EventOutbox.status == "PENDING")
                )
            ) or 0
            OUTBOX_PENDING_DEPTH.set(int(pending_count))
            oldest = await session.scalar(
                select(func.min(EventOutbox.created_at)).where(EventOutbox.status == "PENDING")
            )
            if oldest is not None:
                OUTBOX_OLDEST_PENDING_AGE_SECONDS.set(
                    max((datetime.now(UTC) - oldest).total_seconds(), 0.0)
                )
    await engine.dispose()
    return {"relayed": relayed, "failed": failed}


async def _preprocess_async(event_id: str) -> dict[str, Any]:
    import time

    from sqlalchemy import select, update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    s = get_settings()
    engine = create_async_engine(s.database.url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    result: dict[str, Any] = {"event_id": event_id, "status": "skipped"}
    _started = time.perf_counter()
    try:
        async with factory() as session, session.begin():
            ev_stmt = select(Event).where(Event.id == event_id)
            event = (await session.execute(ev_stmt)).scalar_one_or_none()
            if event is None:
                return {"event_id": event_id, "status": "not_found"}
            if event.preprocessed_at is not None:
                return {"event_id": event_id, "status": "already_done"}
            # Production no-op hook: tests replace it to force concurrent
            # deliveries into the critical section before any write.
            await _run_preprocess_hooks()
            # Row lock: serialize concurrent deliveries on this event row.
            lock_stmt = select(Event).where(Event.id == event_id).with_for_update()
            await session.execute(lock_stmt)
            stmt = (
                update(Event)
                .where(
                    Event.id == event_id,
                    Event.processing_status == EventStatus.QUEUED.value,
                    Event.preprocessed_at.is_(None),
                )
                .values(preprocessed_at=datetime.now(UTC))
            )
            res = await session.execute(stmt)
            if res.rowcount == 0:
                return {"event_id": event_id, "status": "skipped"}
            await session.refresh(event)
            payload = event.normalized_payload or {}
            try:
                feature = _clean_features(payload)
            except ValueError as exc:
                event.processing_status = EventStatus.QUARANTINED.value
                event.status_reason = str(exc)[:200]
                with contextlib.suppress(Exception):
                    from app.core.metrics import EVENTS_QUARANTINED_TOTAL

                    EVENTS_QUARANTINED_TOTAL.inc()
                return {
                    "event_id": event_id,
                    "status": "quarantined",
                    "reason": event.status_reason,
                }
            storage = StorageService(s)
            key = f"features/{event_id}.json"
            import json

            last_exc: Exception | None = None
            for _attempt in range(3):
                try:
                    await storage.put_object(
                        key, json.dumps(feature).encode(), content_type="application/json"
                    )
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    await asyncio.sleep(0.05)
            if last_exc is not None:
                event.processing_status = EventStatus.FAILED.value
                event.status_reason = "storage unavailable"
                with contextlib.suppress(Exception):
                    from app.core.metrics import EVENTS_FAILED_TOTAL

                    EVENTS_FAILED_TOTAL.inc()
                return {"event_id": event_id, "status": "failed", "reason": event.status_reason}
            event.feature_ref = key
            event.feature_schema_version = "1.0"
            event.preprocessed_at = datetime.now(UTC)
            default_dispatcher.dispatch(event_id)
            with contextlib.suppress(Exception):
                from app.core.metrics import PREPROCESSING_DURATION_SECONDS

                PREPROCESSING_DURATION_SECONDS.observe(time.perf_counter() - _started)
            with contextlib.suppress(Exception):
                celery_app.send_task(
                    "app.workers.tasks.index_event", args=[str(event_id)], queue="index"
                )
            result = {"event_id": event_id, "status": "done"}
    finally:
        await engine.dispose()
    return result


def _clean_features(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    import math

    cleaned = dict(payload)
    if "type" not in cleaned:
        raise ValueError("missing type")
    for key in ("source_id",):
        if key in cleaned and isinstance(cleaned[key], str):
            cleaned[key] = cleaned[key].strip()
    for key in ("src_port", "dst_port"):
        if key in cleaned:
            try:
                val = int(cleaned[key])
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid port") from exc
            if val < 0 or val > 65535:
                raise ValueError("port out of range")
            cleaned[key] = val
    for key in ("protocol",):
        if key in cleaned:
            try:
                val = int(cleaned[key])
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid protocol") from exc
            if val < 0 or val > 255:
                raise ValueError("protocol out of range")
            cleaned[key] = val
    for _k, val in list(cleaned.items()):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            raise ValueError("nan or inf feature")
    for key in ("flow_duration", "flow_bytes_s", "flow_bytes_d"):
        if key in cleaned and isinstance(cleaned[key], int | float) and cleaned[key] < 0:
            raise ValueError("negative feature")
    return cleaned


@celery_app.task(  # type: ignore[misc]
    name="app.workers.tasks.ping",
    bind=True,
    max_retries=3,
    autoretry_for=(ConnectionError,),
    retry_backoff=True,
    retry_jitter=True,
)
def ping(_self: Task) -> dict[str, Any]:
    return {
        "pong": True,
        "task_id": _self.request.id,
        "worker": socket.gethostname(),
        "timestamp": datetime.now(UTC).isoformat(),
    }


@celery_app.task(  # type: ignore[misc]
    name="app.workers.tasks.relay_outbox",
    bind=True,
    max_retries=3,
    autoretry_for=(ConnectionError,),
    retry_backoff=True,
    retry_jitter=True,
)
def relay_outbox(_self: Task, batch_size: int = 50) -> dict[str, Any]:
    return _run(_relay_async(batch_size))  # type: ignore[no-any-return]


@celery_app.task(  # type: ignore[misc]
    name="app.workers.tasks.preprocess_event",
    bind=True,
    max_retries=3,
    autoretry_for=(ConnectionError,),
    retry_backoff=True,
    retry_jitter=True,
)
def preprocess_event(_self: Task, event_id: str) -> dict[str, Any]:
    return _run(_preprocess_async(event_id))  # type: ignore[no-any-return]


@celery_app.task(  # type: ignore[misc]
    name="app.workers.tasks.index_event",
    bind=True,
    max_retries=3,
    autoretry_for=(ConnectionError,),
    retry_backoff=True,
    retry_jitter=True,
)
def index_event(_self: Task, event_id: str) -> dict[str, Any]:
    return _run(_index_async(event_id))  # type: ignore[no-any-return]


async def _index_async(event_id: str) -> dict[str, Any]:
    import logging

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.metrics import (
        EVENTS_INDEXED_TOTAL,
        INDEX_FAILURES_TOTAL,
        SEARCH_INDEX_LAG_SECONDS,
    )

    logger = logging.getLogger(__name__)
    s = get_settings()
    engine = create_async_engine(s.database.url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            ev_stmt = select(Event).where(Event.id == event_id)
            event = (await session.execute(ev_stmt)).scalar_one_or_none()
            if event is None:
                return {"event_id": event_id, "status": "not_found"}
            if event.search_indexed_at is not None:
                return {"event_id": event_id, "status": "already_indexed"}
            doc = _build_search_document(event)
            index_name = _search_index_name(event)
            mapping = _search_mapping()
            client = search_client
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    await client.index_document(index_name, str(event.id), doc, mapping)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    await asyncio.sleep(0.05 * (attempt + 1))
            if last_exc is not None:
                INDEX_FAILURES_TOTAL.inc()
                logger.warning(
                    "index_event_failed",
                    extra={"event_id": event_id, "error_type": type(last_exc).__name__},
                )
                return {"event_id": event_id, "status": "failed"}
            event.search_indexed_at = datetime.now(UTC)
            EVENTS_INDEXED_TOTAL.inc()
            with contextlib.suppress(Exception):
                lag = (datetime.now(UTC) - event.observed_at).total_seconds()
                SEARCH_INDEX_LAG_SECONDS.set(max(lag, 0.0))
            return {"event_id": event_id, "status": "done"}
    finally:
        await engine.dispose()


def _search_index_name(event: Event) -> str:
    source = (event.source_type or "unknown").lower()
    date_part = event.observed_at.strftime("%Y.%m.%d")
    return f"events-{source}-{date_part}"


def _search_mapping() -> dict[str, Any]:
    return {
        "properties": {
            "event_id": {"type": "keyword"},
            "source_type": {"type": "keyword"},
            "source_id": {"type": "keyword"},
            "asset_id": {"type": "keyword"},
            "observed_at": {"type": "date"},
            "received_at": {"type": "date"},
            "event_type": {"type": "keyword"},
            "processing_status": {"type": "keyword"},
            "src_ip": {"type": "ip"},
            "dst_ip": {"type": "ip"},
            "src_port": {"type": "integer"},
            "dst_port": {"type": "integer"},
        }
    }


@celery_app.task(  # type: ignore[misc]
    name="app.workers.tasks.reindex_events",
    bind=True,
    max_retries=3,
)
def reindex_events(_self: Task, batch_size: int = 100, reindex_all: bool = False) -> dict[str, Any]:
    return _run(_reindex_async(batch_size, reindex_all))  # type: ignore[no-any-return]


async def _reindex_async(batch_size: int, reindex_all: bool) -> dict[str, Any]:
    from sqlalchemy import select, update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    s = get_settings()
    engine = create_async_engine(s.database.url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    reindexed = 0
    try:
        offset = 0
        while True:
            async with factory() as session:
                stmt = select(Event)
                if not reindex_all:
                    stmt = stmt.where(Event.search_indexed_at.is_(None))
                stmt = stmt.order_by(Event.observed_at, Event.id).limit(batch_size).offset(offset)
                rows = (await session.execute(stmt)).scalars().all()
            if not rows:
                break
            actions = [
                {
                    "index": _search_index_name(event),
                    "id": str(event.id),
                    "document": _build_search_document(event),
                    "mapping": _search_mapping(),
                }
                for event in rows
            ]
            await search_client.bulk_index(actions)
            ids = [e.id for e in rows]
            async with factory() as session, session.begin():
                await session.execute(
                    update(Event)
                    .where(Event.id.in_(ids))
                    .values(search_indexed_at=datetime.now(UTC))
                )
            reindexed += len(rows)
            if not reindex_all:
                offset = 0
            else:
                offset += batch_size
            if len(rows) < batch_size:
                break
        return {"reindexed": reindexed}
    finally:
        await engine.dispose()


def _build_search_document(event: Event) -> dict[str, Any]:
    payload = event.normalized_payload or {}
    doc: dict[str, Any] = {
        "event_id": str(event.id),
        "source_type": event.source_type,
        "source_id": event.source_id,
        "asset_id": str(event.asset_id) if event.asset_id is not None else None,
        "observed_at": event.observed_at.isoformat(),
        "received_at": (
            event.received_at.isoformat() if getattr(event, "received_at", None) else None
        ),
        "event_type": event.event_type,
        "processing_status": event.processing_status,
    }
    for key in ("src_ip", "dst_ip", "src_port", "dst_port"):
        if key in payload:
            doc[key] = payload.get(key)
    return doc
