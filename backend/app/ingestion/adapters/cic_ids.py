"""CIC-IDS2017-style flow CSV adapter."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any, ClassVar, cast

from app.ingestion.adapters.base import AdapterError, DatasetAdapter, derive_external_id
from app.models.enums import EventType, SourceType


class CICIDSAdapter(DatasetAdapter):
    name = "cic_ids"
    version = "1.0"
    required_columns: ClassVar[list[str]] = [
        "Source IP",
        "Destination IP",
        "Source Port",
        "Destination Port",
        "Protocol",
    ]

    column_map: ClassVar[dict[str, str]] = {
        "Source IP": "src_ip",
        "Destination IP": "dst_ip",
        "Source Port": "src_port",
        "Destination Port": "dst_port",
        "Protocol": "protocol",
        "Flow Duration": "flow_duration",
        "Flow Bytes/s": "flow_bytes_s",
        "Flow Bytes/s ".strip(): "flow_bytes_s",
        "Flow Packets/s": "flow_packets_s",
        "Fwd Packet Length Max": "fwd_packet_length_max",
        "Fwd Packet Length Min": "fwd_packet_length_min",
        "Fwd Packet Length Mean": "fwd_packet_length_mean",
        "Fwd Packet Length Std": "fwd_packet_length_std",
        "Bwd Packet Length Max": "bwd_packet_length_max",
        "Bwd Packet Length Min": "bwd_packet_length_min",
        "Bwd Packet Length Mean": "bwd_packet_length_mean",
        "Bwd Packet Length Std": "bwd_packet_length_std",
        "Label": "label",
        "Timestamp": "observed_at",
    }

    def _float(self, value: Any, field: str, row_number: int) -> float:
        try:
            v = float(value)
        except (TypeError, ValueError) as exc:
            raise AdapterError(row_number, "INVALID_VALUE", f"{field} must be numeric") from exc
        if not math.isfinite(v):
            raise AdapterError(row_number, "INVALID_VALUE", f"{field} must be finite")
        return v

    def _int(self, value: Any, field: str, row_number: int) -> int:
        try:
            v = int(float(value))
        except (TypeError, ValueError) as exc:
            raise AdapterError(row_number, "INVALID_VALUE", f"{field} must be integer") from exc
        return v

    def adapt_row(self, row: dict[str, Any], row_number: int = 1) -> dict[str, Any]:
        src_ip = str(row["Source IP"]).strip()
        dst_ip = str(row["Destination IP"]).strip()
        src_port = self._int(row["Source Port"], "src_port", row_number)
        dst_port = self._int(row["Destination Port"], "dst_port", row_number)
        protocol = self._int(row["Protocol"], "protocol", row_number)
        if not (0 <= src_port <= 65535 and 0 <= dst_port <= 65535 and 0 <= protocol <= 255):
            raise AdapterError(row_number, "OUT_OF_RANGE", "port or protocol out of range")

        flow_duration = self._float(row.get("Flow Duration", 0), "flow_duration", row_number)
        if flow_duration < 0:
            raise AdapterError(row_number, "OUT_OF_RANGE", "flow_duration must be >= 0")

        payload = {
            "type": "network_flow",
            "src_ip": src_ip,
            "dst_ip": dst_ip,
            "src_port": src_port,
            "dst_port": dst_port,
            "protocol": protocol,
            "flow_duration": flow_duration,
            "flow_bytes_s": self._float(row.get("Flow Bytes/s", 0), "flow_bytes_s", row_number),
            "flow_bytes_d": self._float(row.get("Flow Bytes/s", 0), "flow_bytes_d", row_number),
            "flow_packets_s": self._float(
                row.get("Flow Packets/s", 0), "flow_packets_s", row_number
            ),
            "flow_packets_d": self._float(
                row.get("Flow Packets/s", 0), "flow_packets_d", row_number
            ),
            "fwd_packet_length_max": self._float(
                row.get("Fwd Packet Length Max", 0), "fwd_packet_length_max", row_number
            ),
            "fwd_packet_length_min": self._float(
                row.get("Fwd Packet Length Min", 0), "fwd_packet_length_min", row_number
            ),
            "fwd_packet_length_mean": self._float(
                row.get("Fwd Packet Length Mean", 0), "fwd_packet_length_mean", row_number
            ),
            "fwd_packet_length_std": self._float(
                row.get("Fwd Packet Length Std", 0), "fwd_packet_length_std", row_number
            ),
            "bwd_packet_length_max": self._float(
                row.get("Bwd Packet Length Max", 0), "bwd_packet_length_max", row_number
            ),
            "bwd_packet_length_min": self._float(
                row.get("Bwd Packet Length Min", 0), "bwd_packet_length_min", row_number
            ),
            "bwd_packet_length_mean": self._float(
                row.get("Bwd Packet Length Mean", 0), "bwd_packet_length_mean", row_number
            ),
            "bwd_packet_length_std": self._float(
                row.get("Bwd Packet Length Std", 0), "bwd_packet_length_std", row_number
            ),
        }
        # range checks
        for k in ("flow_bytes_s", "flow_bytes_d", "flow_packets_s", "flow_packets_d"):
            if cast(float, payload[k]) < 0:
                raise AdapterError(row_number, "OUT_OF_RANGE", f"{k} must be >= 0")

        source_id = str(row.get("Source IP", "cic")).strip() or "cic"
        observed_at = self._parse_observed_at(row.get("Timestamp"))
        envelope: dict[str, Any] = {
            "external_id": derive_external_id(source_id, observed_at, payload),
            "source_type": SourceType.ZEEK,
            "source_id": source_id,
            "observed_at": observed_at,
            "event_type": EventType.NETWORK_FLOW,
            "normalized_payload": payload,
        }
        label = row.get("Label")
        if label is not None and str(label).strip() != "":
            envelope["label"] = {"label": str(label).strip()}
        return envelope

    def _parse_observed_at(self, value: Any) -> Any:
        if value is None or str(value).strip() == "":
            return datetime.now(UTC)
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except ValueError as exc:
            raise AdapterError(1, "INVALID_VALUE", "observed_at must be ISO timestamp") from exc
