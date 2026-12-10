"""Tests for the per-day NDJSON publisher."""

from __future__ import annotations

import gzip
import json
import zipfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

from scripts.publish_cn_daily import (
    RECORD,
    collect,
    is_a_stock,
    is_etf,
    parse_day_bytes,
    price_divisor,
    source_unchanged,
    write_days,
    write_manifest,
)


def _record(date: int, open_: int, high: int, low: int, close: int, volume: int) -> bytes:
    return RECORD.pack(date, open_, high, low, close, 0.0, volume, 0)


def test_price_divisor_matches_app() -> None:
    assert price_divisor("sh600000") == 100.0
    assert price_divisor("sz000001") == 100.0
    assert price_divisor("bj430047") == 100.0
    assert price_divisor("sh510300") == 1000.0
    assert price_divisor("sz159915") == 1000.0


def test_code_classification() -> None:
    assert is_a_stock("sh688981")
    assert is_a_stock("sz300750")
    assert is_a_stock("bj920000")
    assert not is_a_stock("sh000001")  # index
    assert is_etf("sh510300")
    assert is_etf("sz159915")
    assert not is_etf("sh600000")


def test_parse_day_bytes_keeps_tail_and_scales_etf() -> None:
    raw = b"".join(
        [
            _record(20261204, 4012, 4050, 3990, 4020, 1000),
            _record(20261205, 4020, 4080, 4010, 4070, 2000),
        ]
    )
    stock = parse_day_bytes(raw, "sh600000", 10)
    assert stock[-1][1:] == (40.2, 40.8, 40.1, 40.7, 2000)

    etf = parse_day_bytes(raw, "sh510300", 1)
    assert len(etf) == 1
    assert etf[0][4] == 4.07


def test_collect_and_write(tmp_path: Path) -> None:
    archive_path = tmp_path / "hsjday.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("vipdoc/sh/lday/sh600000.day", _record(20261205, 800, 810, 790, 805, 100))
        archive.writestr("vipdoc/sz/lday/sz000001.day", _record(20261205, 1200, 1210, 1190, 1205, 200))
        archive.writestr("vipdoc/sh/lday/sh000001.day", _record(20261205, 300000, 301000, 299000, 300500, 1))

    by_day = collect(archive_path, 5)
    rows = {row[0]: row for row in by_day["2026-12-05"]}
    assert set(rows) == {"sh600000", "sz000001"}  # index is filtered out
    assert rows["sh600000"][4] == 8.05

    days = write_days(by_day, tmp_path / "out")
    assert days == ["2026-12-05"]
    with gzip.open(tmp_path / "out" / "2026-12-05.ndjson.gz", "rt", encoding="utf-8") as handle:
        assert "sh600000,8.000,8.100,7.900,8.050,100" in handle.read()

    manifest = write_manifest(by_day, tmp_path / "data" / "manifest.json", {}, 750)
    assert manifest["latest"] == "2026-12-05"
    assert json.loads((tmp_path / "data" / "manifest.json").read_text(encoding="utf-8"))["counts"] == {"2026-12-05": 2}


def test_manifest_is_cumulative(tmp_path: Path) -> None:
    """A phone that was off for weeks must still see every published day."""
    previous = {
        "days": ["2026-12-03", "2026-12-04"],
        "counts": {"2026-12-03": 100, "2026-12-04": 101},
    }
    by_day = {"2026-12-07": [("sh600000", 1.0, 2.0, 0.5, 1.5, 10)]}

    manifest = write_manifest(by_day, tmp_path / "manifest.json", previous, 750)

    assert manifest["days"] == ["2026-12-03", "2026-12-04", "2026-12-07"]
    assert manifest["counts"]["2026-12-03"] == 100
    assert manifest["counts"]["2026-12-07"] == 1


def test_write_days_only_emits_missing_days(tmp_path: Path) -> None:
    by_day = {
        "2026-12-04": [("sh600000", 1.0, 2.0, 0.5, 1.5, 10)],
        "2026-12-07": [("sh600000", 1.0, 2.0, 0.5, 1.5, 10)],
    }

    assert write_days(by_day, tmp_path, {"2026-12-07"}) == ["2026-12-07"]
    assert (tmp_path / "2026-12-07.ndjson.gz").exists()
    assert not (tmp_path / "2026-12-04.ndjson.gz").exists()


def test_source_unchanged_only_skips_matching_nonempty_fingerprint() -> None:
    previous = {"source": "Wed, 09 Dec 2026 07:58:53 GMT"}
    assert source_unchanged(previous, "Wed, 09 Dec 2026 07:58:53 GMT")
    assert not source_unchanged(previous, "Wed, 09 Dec 2026 08:30:00 GMT")
    assert not source_unchanged(previous, "")
    assert not source_unchanged({}, "anything")


def test_manifest_preserves_source_fingerprint(tmp_path: Path) -> None:
    by_day = {"2026-12-09": [("sh600000", 1.0, 2.0, 0.5, 1.5, 10)]}
    manifest = write_manifest(by_day, tmp_path / "manifest.json", {}, 750, source="version-1")
    assert manifest["source"] == "version-1"

    preserved = write_manifest(by_day, tmp_path / "manifest.json", manifest, 750)
    assert preserved["source"] == "version-1"
