"""Sensor simulator driven through the real ASGI app and PostgreSQL.

The simulator's own HTTP code is exercised (no reimplementation): it authenticates
with a real sensor key, replays adapter-produced envelopes, injects duplicates,
malformed events, oversize payloads and out-of-order timestamps, and prints a
JSON summary that must agree with the stored rows.
"""

from __future__ import annotations

import importlib.util
import json
import random
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.events import Event, EventLabel, EventOutbox

pytestmark = [pytest.mark.db]

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _sensor_key(api_client: Any, make_user: Any, login_headers: Any) -> str:
    password = "Simulator-Password-2026!"
    email = f"sim-admin-{uuid.uuid4().hex}@example.com"
    await make_user(email=email, password=password, role="ADMIN")
    headers = await login_headers(api_client, email, password)
    response = await api_client.post(
        "/api/v1/sensors",
        headers=headers,
        json={"name": f"sim-{uuid.uuid4().hex[:8]}", "sensor_type": "test"},
    )
    assert response.status_code == 201, response.text
    return response.json()["api_key"]


async def _counts(api_session_factory: Any) -> tuple[int, int, int]:
    async with api_session_factory() as session:
        events = await session.scalar(select(func.count(Event.id)))
        labels = await session.scalar(select(func.count(EventLabel.id)))
        outbox = await session.scalar(select(func.count(EventOutbox.id)))
    return events or 0, labels or 0, outbox or 0


async def test_simulator_fault_injection_matches_rows(
    api_client: Any,
    api_session_factory: Any,
    make_user: Any,
    login_headers: Any,
    tmp_path: Path,
    capsys: Any,
) -> None:
    generator = _load_module(
        "generate_sample_data", REPO_ROOT / "infra" / "scripts" / "generate_sample_data.py"
    )
    simulator = _load_module(
        "sensor_simulator", REPO_ROOT / "infra" / "scripts" / "sensor_simulator.py"
    )

    generator.generate(21, tmp_path, n=3)
    envelopes = simulator.load_envelopes(tmp_path / "synthetic_flows.csv")
    assert len(envelopes) == 3

    sensor_key = await _sensor_key(api_client, make_user, login_headers)
    before = await _counts(api_session_factory)

    summary = await simulator.simulate(
        api_client,
        sensor_key,
        envelopes,
        duplicate_rate=1.0,
        malformed_rate=1.0,
        oversize_rate=1.0,
        out_of_order=True,
        rng=random.Random(0),  # noqa: S311 - deterministic seed, not security material
    )

    assert summary["accepted"] == 3
    assert summary["duplicates"] == 3
    assert summary["malformed_rejected"] == 3
    assert summary["oversize_rejected"] == 3
    assert summary["out_of_order_accepted"] == 1
    assert summary["out_of_order_rejected"] == 2
    assert summary["stored_events"] == 4
    assert summary["statuses"] == {"200": 3, "202": 4, "400": 8}

    # Every duplicate returned 200 with the original event_id.
    assert len(summary["duplicate_pairs"]) == 3
    for pair in summary["duplicate_pairs"]:
        assert pair["status"] == 200
        assert pair["duplicate"] is True
        assert pair["second"] == pair["first"]

    after = await _counts(api_session_factory)
    assert after[0] - before[0] == summary["stored_events"], "only accepted events are stored"
    assert after[2] - before[2] == summary["stored_events"], "one outbox row per stored event"
    assert after[1] - before[1] == 3, "the three flow labels; duplicates add none"

    # The printed summary is the same object the caller received.
    printed = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("SIMULATOR_SUMMARY ")
    ]
    assert printed, "simulator did not print its summary"
    assert json.loads(printed[-1].split(" ", 1)[1]) == summary
