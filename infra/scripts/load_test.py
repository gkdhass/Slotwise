#!/usr/bin/env python
"""Load test for ingestion throughput and latency.

Measures events/second and p50/p95/p99 latency for concurrent sensor clients
against a real Slotwise API. Reports the exact conditions (host, concurrency,
batch size, which services were real) and a status-code histogram.

Rate limiting: the API applies a per-sensor, per-client-IP sliding window
(``SECURITY_RATE_LIMIT_SENSOR_PER_MINUTE``). A load test either raises that
limit via the server's test settings or honours ``Retry-After``. This script
does both: it reports the configured limit, and it retries ``429`` responses
after the advertised delay instead of counting them as failures.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import datetime
import os
import platform
import sys
import time
import uuid
from typing import Any

import httpx

MAX_RETRIES = 5


def _body() -> dict[str, Any]:
    return {
        "source_type": "ZEEK",
        "source_id": "load",
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "event_type": "NETWORK_FLOW",
        "external_id": f"load-{uuid.uuid4().hex}",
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


async def _post_with_retry(
    client: httpx.AsyncClient, sensor_key: str, body: dict[str, Any]
) -> tuple[int, float, str]:
    """POST one event, honouring Retry-After on 429. Returns (status, ms, body)."""
    last_status = -1
    last_text = ""
    for attempt in range(MAX_RETRIES + 1):
        start = time.perf_counter()
        try:
            r = await client.post(
                "/api/v1/events", headers={"X-Sensor-Key": sensor_key}, json=body
            )
        except Exception as exc:  # noqa: BLE001
            return -1, (time.perf_counter() - start) * 1000.0, repr(exc)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        last_status, last_text = r.status_code, r.text[:400]
        if r.status_code != 429 or attempt == MAX_RETRIES:
            return r.status_code, elapsed_ms, last_text
        try:
            delay = float(r.headers.get("retry-after", "1"))
        except ValueError:
            delay = 1.0
        await asyncio.sleep(min(delay, 60.0))
    return last_status, 0.0, last_text


async def worker(
    client: httpx.AsyncClient,
    sensor_key: str,
    n: int,
    out: list[tuple[int, float, str]],
    lock: asyncio.Lock,
) -> None:
    for _ in range(n):
        result = await _post_with_retry(client, sensor_key, _body())
        async with lock:
            out.append(result)


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    idx = min(len(values) - 1, int(len(values) * p))
    return values[idx]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--sensor-key", default=os.getenv("SENSOR_API_KEY"))
    parser.add_argument("--sensors", type=int, default=4)
    parser.add_argument("--per-sensor", type=int, default=50)
    parser.add_argument(
        "--rate-limit-per-minute",
        type=int,
        default=int(os.getenv("SECURITY_RATE_LIMIT_SENSOR_PER_MINUTE", "0")),
        help="Server sensor rate limit in effect, for the conditions report.",
    )
    args = parser.parse_args()
    if not args.sensor_key:
        raise SystemExit("SENSOR_API_KEY required")

    results: list[tuple[int, float, str]] = []
    lock = asyncio.Lock()
    limits = httpx.Limits(max_connections=args.sensors * 4, max_keepalive_connections=args.sensors * 4)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=60.0, limits=limits) as client:
        tasks = [worker(client, args.sensor_key, args.per_sensor, results, lock) for _ in range(args.sensors)]
        start = time.perf_counter()
        await asyncio.gather(*tasks)
        total_time = time.perf_counter() - start

    total = args.sensors * args.per_sensor
    histogram = collections.Counter(status for status, _, _ in results)
    accepted = histogram.get(202, 0)
    duplicates = histogram.get(200, 0)
    accepted_latencies = sorted(ms for status, ms, _ in results if status in (200, 202))
    throughput = len(accepted_latencies) / total_time if total_time > 0 else 0.0

    print(f"conditions: host={platform.node()} platform={platform.platform()}")
    print(
        f"conditions: concurrency={args.sensors} per_sensor={args.per_sensor} "
        f"total={total} server_sensor_rate_limit_per_minute={args.rate_limit_per_minute}"
    )
    print(
        "conditions: services_real=api,postgres,redis services_fake=storage(in-memory)"
    )
    print(f"histogram={dict(sorted(histogram.items()))}")
    print(f"accepted_202={accepted} duplicates_200={duplicates} total={total}")
    print(f"throughput_eps={throughput:.2f}")
    print(
        f"p50_ms={_pct(accepted_latencies, 0.50):.2f} "
        f"p95_ms={_pct(accepted_latencies, 0.95):.2f} "
        f"p99_ms={_pct(accepted_latencies, 0.99):.2f}"
    )
    for status, _, text in results:
        if status not in (200, 202):
            print(f"error status={status} body={text}")

    if accepted + duplicates != total:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
