#!/usr/bin/env python
"""Generate deterministic SYNTHETIC sample data for adapter testing.

This data is SYNTHETIC and must not be used for research results.
"""

from __future__ import annotations

import argparse
import csv
import random
from pathlib import Path


def generate(seed: int, out_dir: Path, n: int = 200) -> None:
    rng = random.Random(seed)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Flows CSV (CIC-IDS style)
    flow_path = out_dir / "synthetic_flows.csv"
    with flow_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            ["Source IP", "Destination IP", "Source Port", "Destination Port", "Protocol",
             "Flow Duration", "Flow Bytes/s", "Flow Packets/s", "Fwd Packet Length Max",
             "Fwd Packet Length Min", "Fwd Packet Length Mean", "Fwd Packet Length Std",
             "Bwd Packet Length Max", "Bwd Packet Length Min", "Bwd Packet Length Mean",
             "Bwd Packet Length Std", "Label", "Timestamp", "SYNTHETIC"]
        )
        for i in range(n):
            w.writerow(
                [
                    f"10.0.0.{rng.randint(1, 254)}",
                    f"10.0.1.{rng.randint(1, 254)}",
                    1024 + i,
                    rng.choice([80, 443, 22, 53]),
                    6,
                    round(rng.random() * 10, 3),
                    round(rng.random() * 1000, 3),
                    round(rng.random() * 100, 3),
                    round(rng.random() * 1500, 3),
                    round(rng.random() * 10, 3),
                    round(rng.random() * 500, 3),
                    round(rng.random() * 50, 3),
                    round(rng.random() * 1500, 3),
                    round(rng.random() * 10, 3),
                    round(rng.random() * 500, 3),
                    round(rng.random() * 50, 3),
                    rng.choice(["BENIGN", "DDoS", "PortScan"]),
                    "2026-01-01T00:00:00+00:00",
                    "SYNTHETIC",
                ]
            )

    # UNSW style
    unsw_path = out_dir / "synthetic_unsw.csv"
    with unsw_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["srcip", "dstip", "sport", "dsport", "proto", "dur", "sbytes", "dbytes", "spkts", "dpkts", "attack_cat", "Stime", "SYNTHETIC"])
        for i in range(n):
            w.writerow(
                [
                    f"192.168.0.{rng.randint(1, 254)}",
                    f"192.168.1.{rng.randint(1, 254)}",
                    1024 + i,
                    rng.choice([80, 443, 22]),
                    "tcp",
                    round(rng.random() * 5, 3),
                    rng.randint(0, 10000),
                    rng.randint(0, 5000),
                    rng.randint(0, 100),
                    rng.randint(0, 50),
                    rng.choice(["Normal", "DoS", "Reconnaissance"]),
                    1700000000 + rng.randint(0, 1000),
                    "SYNTHETIC",
                ]
            )

    # Phishing
    phish_path = out_dir / "synthetic_phishing.csv"
    with phish_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["url", "text", "label", "timestamp", "SYNTHETIC"])
        for i in range(n):
            w.writerow(
                [
                    f"http://example-{i}-{rng.randint(1, 1000)}.com/login",
                    "verify your account",
                    rng.choice(["phishing", "benign"]),
                    "2026-01-01T00:00:00+00:00",
                    "SYNTHETIC",
                ]
            )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=Path("sample_data"))
    parser.add_argument("--rows", type=int, default=200)
    args = parser.parse_args()
    generate(args.seed, args.out, args.rows)


if __name__ == "__main__":
    main()