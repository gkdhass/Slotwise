"""Base adapter contract."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, ClassVar


def derive_external_id(source_id: str, observed_at: Any, payload: dict[str, Any]) -> str:
    """Stable, content-derived identity so re-importing a file is idempotent.

    Only mapped fields participate, so dropped vendor columns do not change the
    identity of an otherwise identical row. The value is a SHA-256 hex digest
    (64 characters), well within the ``events.external_id`` limit.
    """
    canonical = json.dumps(
        {"source_id": source_id, "observed_at": str(observed_at), "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AdapterError(Exception):
    def __init__(self, row_number: int, code: str, message: str) -> None:
        super().__init__(message)
        self.row_number = row_number
        self.code = code
        self.message = message


@dataclass
class AdapterResult:
    envelopes: list[dict[str, Any]]
    unknown_columns: int
    errors: list[AdapterError]


class DatasetAdapter:
    name: ClassVar[str] = "base"
    version: ClassVar[str] = "1.0"
    required_columns: ClassVar[list[str]] = []
    column_map: ClassVar[dict[str, str]] = {}

    def adapt_row(self, row: dict[str, Any], row_number: int = 1) -> dict[str, Any]:
        raise NotImplementedError

    def adapt_rows(self, rows: list[Any]) -> AdapterResult:
        envelopes: list[dict[str, Any]] = []
        unknown = 0
        errors: list[AdapterError] = []
        for idx, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                errors.append(AdapterError(idx, "INVALID_ROW", "row must be a mapping"))
                continue
            cols = set(row.keys())
            known = set(self.column_map.keys())
            unknown += len(cols - known)
            missing = [c for c in self.required_columns if c not in cols or row.get(c) is None]
            if missing:
                errors.append(
                    AdapterError(idx, "MISSING_COLUMNS", f"missing required columns: {missing}")
                )
                continue
            try:
                envelopes.append(self.adapt_row(row, idx))
            except AdapterError as exc:
                errors.append(exc)
            except Exception as exc:
                errors.append(AdapterError(idx, "INVALID_VALUE", str(exc)))
        return AdapterResult(envelopes=envelopes, unknown_columns=unknown, errors=errors)
