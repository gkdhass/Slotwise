#!/usr/bin/env python
"""Replay synthetic sample data as a sensor, with deliberate fault injection.

The simulator authenticates with a sensor key, replays sample rows at a
configurable rate, and can inject duplicates, malformed events, oversize
payloads and out-of-order timestamps. It prints a JSON summary of the status
codes it received so the result can be checked against stored rows.

Documented timestamp rule (enforced by ``EventEnvelope``):
  * accepted when ``now - event_max_age_days (30d) <= observed_at <= now +
    event_future_skew_seconds (300s)``
  * rejected otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime
import json
import os
import random
import sys
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx


def _adapter_class() -> Any:
    backend = Path(__file__).resolve().parents[2] / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    from app.ingestion.adapters import CICIDSAdapter

    return CICIDSAdapter


def load_envelopes(csv_path: Path, *, limit: int | None = None, now: bool = True) -> list[dict[str, Any]]:
    """Map a synthetic flow CSV into envelopes, refreshing observed_at for replay."""
    adapter = _adapter_class()()
    with csv_path.open(newline="", encoding="utf-8") as handle:
        rows = [dict(row) for row in csv.DictReader(handle)]
    if limit is not None:
        rows = rows[:limit]
    result = adapter.adapt_rows(rows)
    if result.errors:
        raise SystemExit(f"adapter errors: {result.errors}")
    envelopes = result.envelopes
    if now:
        timestamp = datetime.datetime.now(datetime.timezone.utc)
        for envelope in envelopes:
            envelope["observed_at"] = timestamp
    return envelopes


def _jsonable(value: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(value, default=str))


def _flow_body(observed_at: datetime.datetime, external_id: str) -> dict[str, Any]:
    return {
        "source_type": "ZEEK",
        "source_id": "simulator",
        "observed_at": observed_at.isoformat(),
        "event_type": "NETWORK_FLOW",
        "external_id": external_id,
        "normalized_payload": {
            "type": "network_flow",
            "src_ip": "198.51.100.10",
            "dst_ip": "198.51.100.20",
            "src_port": 40000,
            "dst_port": 443,
            "protocol": 6,
            "flow_duration": 1.0,
            "flow_bytes_s": 10.0,
            "flow_bytes_d": 20.0,
            "flow_packets_s": 2.0,
            "flow_packets_d": 3.0,
            "fwd_packet_length_max": 1500.0,
            "fwd_packet_length_min": 40.0,
            "fwd_packet_length_mean": 800.0,
            "fwd_packet_length_std": 100.0,
            "bwd_packet_length_max": 1500.0,
            "bwd_packet_length_min": 40.0,
            "bwd_packet_length_mean": 700.0,
            "bwd_packet_length_std": 90.0,
        },
    }


def _oversize_body() -> dict[str, Any]:
    return {
        "source_type": "OTHER",
        "source_id": "oversize",
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "event_type": "PHISHING_ITEM",
        "external_id": f"oversize-{uuid.uuid4().hex}",
        "normalized_payload": {"type": "phishing_item", "text": "x" * 60_000},
    }


async def simulate(
    client: httpx.AsyncClient,
    sensor_key: str,
    envelopes: list[dict[str, Any]],
    *,
    duplicate_rate: float = 0.0,
    malformed_rate: float = 0.0,
    oversize_rate: float = 0.0,
    rate: float = 0.0,
    out_of_order: bool = True,
    rng: random.Random | None = None,
    emit_summary: bool = True,
) -> dict[str, Any]:
    """Drive the fault-injecting replay and return (and print) the summary."""
    rng = rng or random.Random(42)
    headers = {"X-Sensor-Key": sensor_key}
    statuses: Counter[str] = Counter()
    counts = {
        "accepted": 0,
        "duplicates": 0,
        "malformed_rejected": 0,
        "oversize_rejected": 0,
        "out_of_order_accepted": 0,
        "out_of_order_rejected": 0,
    }
    duplicate_pairs: list[dict[str, Any]] = []

    async def post(body: dict[str, Any]) -> httpx.Response:
        response = await client.post("/api/v1/events", headers=headers, json=body)
        statuses[str(response.status_code)] += 1
        return response

    for envelope in envelopes:
        if rate > 0:
            await asyncio.sleep(1.0 / rate)
        body = _jsonable(envelope)
        response = await post(body)
        if response.status_code == 202:
            counts["accepted"] += 1
        elif response.status_code == 200 and response.json().get("duplicate"):
            counts["duplicates"] += 1

        if rng.random() < duplicate_rate and response.status_code == 202:
            first_id = response.json()["event_id"]
            repeat = await post(body)
            repeat_body = repeat.json() if repeat.status_code == 200 else {}
            pair = {
                "status": repeat.status_code,
                "first": first_id,
                "second": repeat_body.get("event_id"),
                "duplicate": repeat_body.get("duplicate"),
            }
            duplicate_pairs.append(pair)
            if pair["status"] == 200 and pair["duplicate"] and pair["second"] == first_id:
                counts["duplicates"] += 1

        if rng.random() < malformed_rate:
            bad = await post({"this": "is not an event"})
            if 400 <= bad.status_code < 500:
                counts["malformed_rejected"] += 1

        if rng.random() < oversize_rate:
            oversize = await post(_oversize_body())
            if 400 <= oversize.status_code < 500:
                counts["oversize_rejected"] += 1

    if out_of_order:
        now = datetime.datetime.now(datetime.timezone.utc)
        within = await post(_flow_body(now - datetime.timedelta(days=1), f"ooo-{uuid.uuid4().hex}"))
        if within.status_code == 202:
            counts["out_of_order_accepted"] += 1
        too_old = await post(
            _flow_body(now - datetime.timedelta(days=40), f"old-{uuid.uuid4().hex}")
        )
        if 400 <= too_old.status_code < 500:
            counts["out_of_order_rejected"] += 1
        too_new = await post(
            _flow_body(now + datetime.timedelta(hours=1), f"future-{uuid.uuid4().hex}")
        )
        if 400 <= too_new.status_code < 500:
            counts["out_of_order_rejected"] += 1

    summary = {
        **counts,
        "statuses": dict(sorted(statuses.items())),
        "duplicate_pairs": duplicate_pairs,
        "stored_events": counts["accepted"] + counts["out_of_order_accepted"],
    }
    if emit_summary:
        print("SIMULATOR_SUMMARY " + json.dumps(summary, sort_keys=True))
    return summary


async def _main_async(args: argparse.Namespace) -> None:
    if not args.sensor_key:
        raise SystemExit("SENSOR_API_KEY (or --sensor-key) is required")
    envelopes = load_envelopes(args.csv, limit=args.limit)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=60.0) as client:
        await simulate(
            client,
            args.sensor_key,
            envelopes,
            duplicate_rate=args.duplicate_rate,
            malformed_rate=args.malformed_rate,
            oversize_rate=args.oversize_rate,
            rate=args.rate,
            out_of_order=args.out_of_order,
            rng=random.Random(args.seed),
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--sensor-key", default=os.getenv("SENSOR_API_KEY"))
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--rate", type=float, default=0.0)
    parser.add_argument("--duplicate-rate", type=float, default=0.0)
    parser.add_argument("--malformed-rate", type=float, default=0.0)
    parser.add_argument("--oversize-rate", type=float, default=0.0)
    parser.add_argument("--no-out-of-order", dest="out_of_order", action="store_false")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    asyncio.run(_main_async(args))


if __name__ == "__main__":
    main()
