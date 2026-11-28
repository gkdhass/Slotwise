"""Phishing URL CSV adapter."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

from app.ingestion.adapters.base import AdapterError, DatasetAdapter, derive_external_id
from app.models.enums import EventType, SourceType


class PhishingAdapter(DatasetAdapter):
    name = "phishing"
    version = "1.0"
    required_columns: ClassVar[list[str]] = ["url"]

    column_map: ClassVar[dict[str, str]] = {
        "url": "url",
        "text": "text",
        "label": "label",
        "timestamp": "observed_at",
    }

    def adapt_row(self, row: dict[str, Any], row_number: int = 1) -> dict[str, Any]:
        url = row.get("url")
        text = row.get("text")
        if (url is None or str(url).strip() == "") and (text is None or str(text).strip() == ""):
            raise AdapterError(row_number, "MISSING_VALUE", "url or text required")
        if url is not None and len(str(url)) > 2000:
            raise AdapterError(row_number, "OUT_OF_RANGE", "url too long")
        if text is not None and len(str(text)) > 50000:
            raise AdapterError(row_number, "OUT_OF_RANGE", "text too long")
        payload: dict[str, Any] = {"type": "phishing_item"}
        if url is not None and str(url).strip() != "":
            payload["url"] = str(url).strip()
        if text is not None and str(text).strip() != "":
            payload["text"] = str(text).strip()
        source_id = str(url or text)[:200]
        observed_at = self._parse_observed_at(row.get("timestamp"))
        envelope: dict[str, Any] = {
            "external_id": derive_external_id(source_id, observed_at, payload),
            "source_type": SourceType.OTHER,
            "source_id": source_id,
            "observed_at": observed_at,
            "event_type": EventType.PHISHING_ITEM,
            "normalized_payload": payload,
        }
        label = row.get("label")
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
