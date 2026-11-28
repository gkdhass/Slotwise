"""Dataset adapter tests."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.ingestion.adapters import CICIDSAdapter, PhishingAdapter, UNSWNB15Adapter
from app.schemas.events import EventEnvelope


def _valid_cic_row() -> dict[str, Any]:
    return {
        "Source IP": "1.2.3.4",
        "Destination IP": "5.6.7.8",
        "Source Port": 80,
        "Destination Port": 443,
        "Protocol": 6,
        "Flow Duration": 1.5,
        "Flow Bytes/s": 10.0,
        "Flow Packets/s": 2.0,
        "Fwd Packet Length Max": 100.0,
        "Fwd Packet Length Min": 10.0,
        "Fwd Packet Length Mean": 50.0,
        "Fwd Packet Length Std": 5.0,
        "Bwd Packet Length Max": 90.0,
        "Bwd Packet Length Min": 5.0,
        "Bwd Packet Length Mean": 40.0,
        "Bwd Packet Length Std": 4.0,
        "Label": "BENIGN",
        "Unknown Col": "x",
    }


def test_cic_ids_adapter_maps_row() -> None:
    adapter = CICIDSAdapter()
    env = adapter.adapt_row(_valid_cic_row(), 1)
    EventEnvelope.model_validate(env)
    assert env["normalized_payload"]["type"] == "network_flow"
    assert "label" in env


def test_unsw_nb15_adapter_maps_row() -> None:
    adapter = UNSWNB15Adapter()
    row = {
        "srcip": "1.2.3.4",
        "dstip": "5.6.7.8",
        "sport": 80,
        "dsport": 443,
        "proto": 6,
        "dur": 1.0,
        "sbytes": 10,
        "dbytes": 5,
        "spkts": 2,
        "dpkts": 1,
        "attack_cat": "Normal",
        "junk": 1,
    }
    env = adapter.adapt_row(row, 1)
    EventEnvelope.model_validate(env)
    assert env["normalized_payload"]["type"] == "network_flow"


def test_phishing_adapter_maps_row() -> None:
    adapter = PhishingAdapter()
    row = {
        "url": "http://example.com/login",
        "text": "verify account",
        "label": "phishing",
        "foo": "bar",
    }
    env = adapter.adapt_row(row, 1)
    EventEnvelope.model_validate(env)
    assert env["normalized_payload"]["type"] == "phishing_item"


def test_adapter_drops_unknown_columns() -> None:
    adapter = CICIDSAdapter()
    res = adapter.adapt_rows([_valid_cic_row()])
    assert res.unknown_columns >= 1
    assert len(res.envelopes) == 1


def test_adapter_missing_required_column() -> None:
    adapter = CICIDSAdapter()
    row = _valid_cic_row()
    del row["Source IP"]
    res = adapter.adapt_rows([row])
    assert len(res.errors) == 1
    assert res.errors[0].code == "MISSING_COLUMNS"


def test_adapter_rejects_malformed_row_number() -> None:
    adapter = CICIDSAdapter()
    row = _valid_cic_row()
    row["Source Port"] = "not-a-port"
    res = adapter.adapt_rows([row])
    assert len(res.errors) == 1
    assert res.errors[0].row_number == 1


def test_adapter_rejects_hostile_values() -> None:
    adapter = CICIDSAdapter()
    # NaN
    row = _valid_cic_row()
    row["Flow Bytes/s"] = float("nan")
    res = adapter.adapt_rows([row])
    assert len(res.errors) == 1
    # huge string
    row2 = _valid_cic_row()
    row2["Source IP"] = "x" * 10000
    env = adapter.adapt_row(row2, 1)
    # IP validation should fail at envelope validation
    with pytest.raises(ValidationError):
        EventEnvelope.model_validate(env)


def test_adapter_labels_sensor_supplied() -> None:
    adapter = PhishingAdapter()
    row = {"url": "http://example.com", "label": "phishing"}
    env = adapter.adapt_row(row, 1)
    assert "label" in env
