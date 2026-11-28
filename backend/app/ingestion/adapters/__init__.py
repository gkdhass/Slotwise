"""Dataset adapters mapping public formats to the Slotwise event envelope."""

from __future__ import annotations

from app.ingestion.adapters.base import AdapterError, DatasetAdapter
from app.ingestion.adapters.cic_ids import CICIDSAdapter
from app.ingestion.adapters.phishing import PhishingAdapter
from app.ingestion.adapters.unsw_nb15 import UNSWNB15Adapter

__all__ = [
    "AdapterError",
    "CICIDSAdapter",
    "DatasetAdapter",
    "PhishingAdapter",
    "UNSWNB15Adapter",
]
