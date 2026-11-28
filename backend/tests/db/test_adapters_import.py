"""Dataset adapters driven end to end through the real import API on PostgreSQL.

Each test builds a small dataset-format CSV, maps it with the adapter, uploads the
resulting envelopes to ``POST /api/v1/events/imports`` as an Analyst, and asserts
the API summary plus the committed rows in ``events``, ``event_labels`` and
``event_outbox``.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from app.ingestion.adapters import CICIDSAdapter, PhishingAdapter, UNSWNB15Adapter
from app.models.events import Event, EventLabel, EventOutbox

pytestmark = [pytest.mark.db]


# --------------------------------------------------------------------------- helpers


async def _analyst_headers(api_client: Any, make_user: Any, login_headers: Any) -> dict[str, str]:
    password = "Analyst-Password-2026!"
    email = f"analyst-{uuid.uuid4().hex}@example.com"
    await make_user(email=email, password=password, role="ANALYST")
    return await login_headers(api_client, email, password)


async def _counts(api_session_factory: Any) -> tuple[int, int, int]:
    async with api_session_factory() as session:
        events = await session.scalar(select(func.count(Event.id)))
        labels = await session.scalar(select(func.count(EventLabel.id)))
        outbox = await session.scalar(select(func.count(EventOutbox.id)))
    return events or 0, labels or 0, outbox or 0


def _csv_rows(fieldnames: list[str], rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    buffer.seek(0)
    return [dict(row) for row in csv.DictReader(buffer)]


def _envelopes_json(envelopes: list[dict[str, Any]]) -> bytes:
    return json.dumps(envelopes, default=str).encode("utf-8")


async def _import(api_client: Any, headers: dict[str, str], payload: bytes) -> dict[str, Any]:
    response = await api_client.post(
        "/api/v1/events/imports",
        headers=headers,
        files={"file": ("events.json", payload, "application/json")},
    )
    assert response.status_code == 202, response.text
    return response.json()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ------------------------------------------------------------------ CIC-IDS 2017


def _cic_rows() -> list[dict[str, str]]:
    fieldnames = [
        "Source IP",
        "Destination IP",
        "Source Port",
        "Destination Port",
        "Protocol",
        "Flow Duration",
        "Flow Bytes/s",
        "Flow Packets/s",
        "Fwd Packet Length Max",
        "Fwd Packet Length Min",
        "Fwd Packet Length Mean",
        "Fwd Packet Length Std",
        "Bwd Packet Length Max",
        "Bwd Packet Length Min",
        "Bwd Packet Length Mean",
        "Bwd Packet Length Std",
        "Label",
        "Timestamp",
        "Vendor Debug Column",
    ]
    rows = [
        {
            "Source IP": f"10.10.0.{i + 1}",
            "Destination IP": "10.10.1.1",
            "Source Port": str(40000 + i),
            "Destination Port": "443",
            "Protocol": "6",
            "Flow Duration": "12.5",
            "Flow Bytes/s": "1000.0",
            "Flow Packets/s": "20.0",
            "Fwd Packet Length Max": "1500",
            "Fwd Packet Length Min": "40",
            "Fwd Packet Length Mean": "800",
            "Fwd Packet Length Std": "100",
            "Bwd Packet Length Max": "1500",
            "Bwd Packet Length Min": "40",
            "Bwd Packet Length Mean": "700",
            "Bwd Packet Length Std": "90",
            "Label": "BENIGN",
            "Timestamp": _now_iso(),
            "Vendor Debug Column": "drop-me",
        }
        for i in range(3)
    ]
    return _csv_rows(fieldnames, rows)


async def test_cic_ids_adapter_import_end_to_end(
    api_client: Any, api_session_factory: Any, make_user: Any, login_headers: Any
) -> None:
    headers = await _analyst_headers(api_client, make_user, login_headers)
    adapter = CICIDSAdapter()
    result = adapter.adapt_rows(_cic_rows())
    assert result.errors == []
    assert result.unknown_columns == 3  # one unknown column on each of three rows
    assert len(result.envelopes) == 3

    before = await _counts(api_session_factory)
    summary = await _import(api_client, headers, _envelopes_json(result.envelopes))

    assert summary["accepted"] == 3
    assert summary["duplicates"] == 0
    assert summary["rejected"] == []
    after = await _counts(api_session_factory)
    assert after[0] == before[0] + 3, "three event rows"
    assert after[1] == before[1] + 3, "three sensor-supplied labels"
    assert after[2] == before[2] + 3, "three outbox rows"

    async with api_session_factory() as session:
        events = (
            (await session.execute(select(Event).where(Event.source_id.like("10.10.0.%"))))
            .scalars()
            .all()
        )
        assert {event.received_via for event in events} == {"import"}
        assert {event.event_type for event in events} == {"NETWORK_FLOW"}
        assert {event.source_type for event in events} == {"ZEEK"}
        labels = (
            (
                await session.execute(
                    select(EventLabel).where(
                        EventLabel.event_id.in_([event.id for event in events])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {label.source for label in labels} == {"SENSOR_SUPPLIED"}
        assert {label.label for label in labels} == {"BENIGN"}
        outbox = (
            (
                await session.execute(
                    select(EventOutbox).where(
                        EventOutbox.event_id.in_([event.id for event in events])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {row.task_name for row in outbox} == {"event.imported"}
        assert {row.status for row in outbox} == {"PENDING"}


# -------------------------------------------------------------------- UNSW-NB15


def _unsw_rows() -> list[dict[str, str]]:
    fieldnames = [
        "srcip",
        "dstip",
        "sport",
        "dsport",
        "proto",
        "dur",
        "sbytes",
        "dbytes",
        "spkts",
        "dpkts",
        "attack_cat",
        "Stime",
        "Unused",
    ]
    now_epoch = int(datetime.now(UTC).timestamp())
    rows = [
        {
            "srcip": f"192.168.50.{i + 1}",
            "dstip": "192.168.60.1",
            "sport": str(50000 + i),
            "dsport": "80",
            "proto": "tcp",
            "dur": "1.5",
            "sbytes": "200",
            "dbytes": "300",
            "spkts": "4",
            "dpkts": "6",
            "attack_cat": "Normal",
            "Stime": str(now_epoch),
            "Unused": "drop-me",
        }
        for i in range(2)
    ]
    return _csv_rows(fieldnames, rows)


async def test_unsw_nb15_adapter_import_end_to_end(
    api_client: Any, api_session_factory: Any, make_user: Any, login_headers: Any
) -> None:
    headers = await _analyst_headers(api_client, make_user, login_headers)
    adapter = UNSWNB15Adapter()
    result = adapter.adapt_rows(_unsw_rows())
    assert result.errors == []
    assert result.unknown_columns == 2
    assert len(result.envelopes) == 2

    before = await _counts(api_session_factory)
    summary = await _import(api_client, headers, _envelopes_json(result.envelopes))

    assert summary["accepted"] == 2
    assert summary["duplicates"] == 0
    assert summary["rejected"] == []
    after = await _counts(api_session_factory)
    assert after[0] == before[0] + 2
    assert after[1] == before[1] + 2
    assert after[2] == before[2] + 2

    async with api_session_factory() as session:
        events = (
            (await session.execute(select(Event).where(Event.source_id.like("192.168.50.%"))))
            .scalars()
            .all()
        )
        assert {event.received_via for event in events} == {"import"}
        assert {event.event_type for event in events} == {"NETWORK_FLOW"}
        labels = (
            (
                await session.execute(
                    select(EventLabel).where(
                        EventLabel.event_id.in_([event.id for event in events])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {label.source for label in labels} == {"SENSOR_SUPPLIED"}
        assert {label.label for label in labels} == {"Normal"}


# --------------------------------------------------------------------- Phishing


def _phishing_rows() -> list[dict[str, str]]:
    fieldnames = ["url", "text", "label", "timestamp", "Unused"]
    rows = [
        {
            "url": f"http://phish-{i}.example/login",
            "text": "verify your account",
            "label": "phishing",
            "timestamp": _now_iso(),
            "Unused": "drop-me",
        }
        for i in range(2)
    ]
    return _csv_rows(fieldnames, rows)


async def test_phishing_adapter_import_end_to_end(
    api_client: Any, api_session_factory: Any, make_user: Any, login_headers: Any
) -> None:
    headers = await _analyst_headers(api_client, make_user, login_headers)
    adapter = PhishingAdapter()
    result = adapter.adapt_rows(_phishing_rows())
    assert result.errors == []
    assert result.unknown_columns == 2
    assert len(result.envelopes) == 2

    before = await _counts(api_session_factory)
    summary = await _import(api_client, headers, _envelopes_json(result.envelopes))

    assert summary["accepted"] == 2
    assert summary["duplicates"] == 0
    assert summary["rejected"] == []
    after = await _counts(api_session_factory)
    assert after[0] == before[0] + 2
    assert after[1] == before[1] + 2
    assert after[2] == before[2] + 2

    async with api_session_factory() as session:
        events = (
            (await session.execute(select(Event).where(Event.source_id.like("http://phish-%"))))
            .scalars()
            .all()
        )
        assert {event.event_type for event in events} == {"PHISHING_ITEM"}
        assert {event.source_type for event in events} == {"OTHER"}
        labels = (
            (
                await session.execute(
                    select(EventLabel).where(
                        EventLabel.event_id.in_([event.id for event in events])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {label.source for label in labels} == {"SENSOR_SUPPLIED"}
        assert {label.label for label in labels} == {"phishing"}


# --------------------------------------------------- duplicate + malformed rows


async def test_second_identical_import_counts_duplicates_and_adds_no_rows(
    api_client: Any, api_session_factory: Any, make_user: Any, login_headers: Any
) -> None:
    headers = await _analyst_headers(api_client, make_user, login_headers)
    adapter = CICIDSAdapter()
    rows = _cic_rows()
    for index, row in enumerate(rows):
        row["Source IP"] = f"172.16.9.{index + 1}"
    envelopes = adapter.adapt_rows(rows).envelopes
    payload = _envelopes_json(envelopes)

    before = await _counts(api_session_factory)
    first = await _import(api_client, headers, payload)
    assert first["accepted"] == 3
    assert first["duplicates"] == 0
    after_first = await _counts(api_session_factory)
    assert after_first == (before[0] + 3, before[1] + 3, before[2] + 3)

    second = await _import(api_client, headers, payload)
    assert second["accepted"] == 0
    assert second["duplicates"] == 3
    assert second["rejected"] == []
    after_second = await _counts(api_session_factory)
    assert after_second == after_first, "an identical import adds no rows"


async def test_malformed_rows_report_row_numbers(
    api_client: Any, api_session_factory: Any, make_user: Any, login_headers: Any
) -> None:
    headers = await _analyst_headers(api_client, make_user, login_headers)
    adapter = CICIDSAdapter()
    rows = _cic_rows()
    for index, row in enumerate(rows):
        row["Source IP"] = f"172.16.10.{index + 1}"
    envelopes = adapter.adapt_rows(rows).envelopes
    assert len(envelopes) == 3

    # Row 2: an unsupported enum value. Row 4 (extra): a missing required field.
    envelopes[1] = dict(envelopes[1], source_type="NOT_A_SOURCE")
    broken = dict(envelopes[2])
    broken.pop("normalized_payload")
    envelopes.append(broken)

    before = await _counts(api_session_factory)
    summary = await _import(api_client, headers, _envelopes_json(envelopes))

    assert summary["accepted"] == 2
    assert summary["duplicates"] == 0
    rejected = {item["row"]: item["code"] for item in summary["rejected"]}
    assert rejected == {2: "INVALID_ROW", 4: "INVALID_ROW"}
    after = await _counts(api_session_factory)
    assert after == (before[0] + 2, before[1] + 2, before[2] + 2), "rejected rows store nothing"
