"""Synthetic sample data generator: determinism, labelling and adapter acceptance."""

from __future__ import annotations

import csv
import importlib.util
from pathlib import Path
from typing import Any

import pytest

from app.ingestion.adapters import CICIDSAdapter, PhishingAdapter, UNSWNB15Adapter

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATOR_PATH = REPO_ROOT / "infra" / "scripts" / "generate_sample_data.py"


def _load_generator() -> Any:
    spec = importlib.util.spec_from_file_location("generate_sample_data", GENERATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = [dict(row) for row in reader]
        return list(reader.fieldnames or []), rows


def test_same_seed_is_byte_identical(tmp_path: Path) -> None:
    generator = _load_generator()
    first = tmp_path / "first"
    second = tmp_path / "second"
    generator.generate(7, first, n=25)
    generator.generate(7, second, n=25)

    files = sorted(path.name for path in first.iterdir())
    assert files, "generator produced no files"
    assert files == sorted(path.name for path in second.iterdir())
    for name in files:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


def test_different_seed_differs(tmp_path: Path) -> None:
    generator = _load_generator()
    first = tmp_path / "seed7"
    second = tmp_path / "seed8"
    generator.generate(7, first, n=25)
    generator.generate(8, second, n=25)

    files = sorted(path.name for path in first.iterdir())
    assert any((first / name).read_bytes() != (second / name).read_bytes() for name in files)


def test_every_file_and_row_is_labelled_synthetic(tmp_path: Path) -> None:
    generator = _load_generator()
    out = tmp_path / "labelled"
    generator.generate(11, out, n=10)

    files = sorted(out.glob("*.csv"))
    assert len(files) == 3
    for path in files:
        assert path.name.startswith("synthetic_"), path.name
        fieldnames, rows = _read_csv(path)
        assert "SYNTHETIC" in fieldnames, f"{path.name} has no SYNTHETIC column"
        assert len(rows) == 10
        assert {row["SYNTHETIC"] for row in rows} == {"SYNTHETIC"}, path.name


def test_output_is_accepted_by_the_adapters(tmp_path: Path) -> None:
    generator = _load_generator()
    out = tmp_path / "adaptable"
    generator.generate(3, out, n=20)

    cases = [
        ("synthetic_flows.csv", CICIDSAdapter()),
        ("synthetic_unsw.csv", UNSWNB15Adapter()),
        ("synthetic_phishing.csv", PhishingAdapter()),
    ]
    for filename, adapter in cases:
        _, rows = _read_csv(out / filename)
        result = adapter.adapt_rows(rows)
        assert result.errors == [], f"{filename}: {result.errors}"
        assert len(result.envelopes) == 20, filename
        # Every row carries a content-derived identity, so re-import is idempotent.
        assert len({envelope["external_id"] for envelope in result.envelopes}) == 20


@pytest.mark.parametrize("rows", [1, 5])
def test_generator_honours_row_count(tmp_path: Path, rows: int) -> None:
    generator = _load_generator()
    out = tmp_path / f"count-{rows}"
    generator.generate(1, out, n=rows)
    for path in sorted(out.glob("*.csv")):
        _, parsed = _read_csv(path)
        assert len(parsed) == rows, path.name
