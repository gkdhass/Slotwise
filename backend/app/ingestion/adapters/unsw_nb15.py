"""UNSW-NB15-style flow CSV adapter."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any, ClassVar

from app.ingestion.adapters.base import AdapterError, DatasetAdapter, derive_external_id
from app.models.enums import EventType, SourceType


class UNSWNB15Adapter(DatasetAdapter):
    name = "unsw_nb15"
    version = "1.0"
    required_columns: ClassVar[list[str]] = ["srcip", "dstip", "sport", "dsport", "proto"]

    column_map: ClassVar[dict[str, str]] = {
        "srcip": "src_ip",
        "dstip": "dst_ip",
        "sport": "src_port",
        "dsport": "dst_port",
        "proto": "protocol",
        "dur": "flow_duration",
        "sbytes": "flow_bytes_s",
        "dbytes": "flow_bytes_d",
        "spkts": "flow_packets_s",
        "dpkts": "flow_packets_d",
        "attack_cat": "label",
        "Stime": "observed_at",
    }

    def _int(self, value: Any, field: str, row_number: int) -> int:
        try:
            return int(float(value))
        except (TypeError, ValueError) as exc:
            raise AdapterError(row_number, "INVALID_VALUE", f"{field} must be integer") from exc

    def _float(self, value: Any, field: str, row_number: int) -> float:
        try:
            v = float(value)
        except (TypeError, ValueError) as exc:
            raise AdapterError(row_number, "INVALID_VALUE", f"{field} must be numeric") from exc
        if not math.isfinite(v) or v < 0:
            raise AdapterError(row_number, "INVALID_VALUE", f"{field} must be finite and >= 0")
        return v

    def adapt_row(self, row: dict[str, Any], row_number: int = 1) -> dict[str, Any]:
        src_ip = str(row["srcip"]).strip()
        dst_ip = str(row["dstip"]).strip()
        src_port = self._int(row["sport"], "src_port", row_number)
        dst_port = self._int(row["dsport"], "dst_port", row_number)
        protocol = 6
        if not (0 <= src_port <= 65535 and 0 <= dst_port <= 65535):
            raise AdapterError(row_number, "OUT_OF_RANGE", "port out of range")
        payload = {
            "type": "network_flow",
            "src_ip": src_ip,
            "dst_ip": dst_ip,
            "src_port": src_port,
            "dst_port": dst_port,
            "protocol": protocol,
            "flow_duration": self._float(row.get("dur", 0), "flow_duration", row_number),
            "flow_bytes_s": self._float(row.get("sbytes", 0), "flow_bytes_s", row_number),
            "flow_bytes_d": self._float(row.get("dbytes", 0), "flow_bytes_d", row_number),
            "flow_packets_s": self._float(row.get("spkts", 0), "flow_packets_s", row_number),
            "flow_packets_d": self._float(row.get("dpkts", 0), "flow_packets_d", row_number),
            "fwd_packet_length_max": 0.0,
            "fwd_packet_length_min": 0.0,
            "fwd_packet_length_mean": 0.0,
            "fwd_packet_length_std": 0.0,
            "bwd_packet_length_max": 0.0,
            "bwd_packet_length_min": 0.0,
            "bwd_packet_length_mean": 0.0,
            "bwd_packet_length_std": 0.0,
        }
        source_id = src_ip or "unsw"
        observed_at = self._parse_observed_at(row.get("Stime"))
        envelope: dict[str, Any] = {
            "external_id": derive_external_id(source_id, observed_at, payload),
            "source_type": SourceType.ZEEK,
            "source_id": source_id,
            "observed_at": observed_at,
            "event_type": EventType.NETWORK_FLOW,
            "normalized_payload": payload,
        }
        label = row.get("attack_cat")
        if label is not None and str(label).strip() != "":
            envelope["label"] = {"label": str(label).strip()}
        return envelope

    def _parse_observed_at(self, value: Any) -> Any:
        if value is None or str(value).strip() == "":
            return datetime.now(UTC)
        try:
            # UNSW Stime is epoch seconds
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (TypeError, ValueError) as exc:
            raise AdapterError(1, "INVALID_VALUE", "observed_at must be epoch or ISO") from exc
