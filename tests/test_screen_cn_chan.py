"""Tests for the Chan buy-point screener."""

from __future__ import annotations

import datetime as dt
import random
import zipfile
from typing import TYPE_CHECKING, Any

from scripts.publish_cn_daily import RECORD
from scripts.screen_cn_chan import (
    analyze_bars,
    iter_symbol_bars,
    latest_trade_date,
    load_names,
    parse_qfq_payload,
    prefilter,
    select_signal,
)

if TYPE_CHECKING:
    from pathlib import Path


def _trend_bars(count: int = 120, start: float = 8.0, step: float = 0.02) -> list[dict[str, Any]]:
    bars = []
    for i in range(count):
        close = start + i * step
        bars.append(
            {
                "date": f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}",
                "open": close,
                "high": close + 0.05,
                "low": close - 0.05,
                "close": close,
                "volume": 1000,
            }
        )
    return bars


def _point(idx: int, price: float, types: list[str], *, buy: bool = True, level: str = "seg") -> dict[str, Any]:
    return {
        "idx": idx,
        "date": "2026-12-08",
        "price": price,
        "buy": buy,
        "types": types,
        "level": level,
        "sure": True,
    }


def test_segment_buy_passes() -> None:
    bars = _trend_bars()
    close = bars[-1]["close"]
    result = select_signal(bars, [], [_point(116, 10.0, ["3a"])])
    assert result is not None
    assert result["signal"]["level"] == "seg"
    assert result["close"] == round(close, 3)


def test_broken_buy_point_is_rejected() -> None:
    bars = _trend_bars()
    assert select_signal(bars, [], [_point(116, bars[-1]["close"] * 1.02, ["3a"])]) is None


def test_chasing_is_rejected() -> None:
    bars = _trend_bars()
    assert select_signal(bars, [], [_point(116, bars[-1]["close"] / 1.09, ["3a"])]) is None


def test_recent_2s_sell_is_rejected() -> None:
    bars = _trend_bars()
    sell = _point(117, 10.0, ["2s"], buy=False)
    assert select_signal(bars, [], [_point(116, 10.0, ["3a"]), sell]) is None


def test_any_sell_after_buy_is_rejected() -> None:
    bars = _trend_bars()
    sell = _point(118, 10.0, ["2"], buy=False)
    assert select_signal(bars, [], [_point(116, 10.0, ["3a"]), sell]) is None


def test_bi_needs_segment_resonance() -> None:
    bars = _trend_bars()
    bi = _point(117, 10.0, ["2"], level="bi")
    assert select_signal(bars, [bi], []) is None

    seg = _point(80, 9.0, ["1"])
    result = select_signal(bars, [bi], [seg])
    assert result is not None
    assert result["signal"]["level"] == "bi"
    assert result["signal"]["resonance"] is True


def test_require_sure_drops_unconfirmed_structure() -> None:
    bars = _trend_bars()
    point = _point(116, 10.0, ["3a"])
    point["sure"] = False
    assert select_signal(bars, [], [point], require_sure=False) is not None
    assert select_signal(bars, [], [point], require_sure=True) is None


def test_prefilter_checks_trend_date_and_price() -> None:
    rows = [(b["date"], b["open"], b["high"], b["low"], b["close"], 1) for b in _trend_bars(300)]
    assert prefilter(rows, rows[-1][0], ma_period=60)
    assert not prefilter(rows, "1999-01-01", ma_period=60)
    assert not prefilter(rows[:100], rows[99][0], ma_period=60)

    falling = [(row[0], row[1], row[2], row[3], 20.0 - i * 0.1, 1) for i, row in enumerate(rows)]
    assert not prefilter(falling, falling[-1][0], ma_period=60)


def test_parse_qfq_payload_converts_tencent_column_order() -> None:
    payload = {
        "data": {
            "sh600000": {
                "qfqday": [
                    ["2026-12-07", "10.00", "10.50", "10.60", "9.90", "1234.00"],
                    ["2026-12-08", "10.50", "10.80", "10.90", "10.40", "2345.00"],
                ]
            }
        }
    }
    rows = parse_qfq_payload(payload, "sh600000")
    assert rows == [
        ("2026-12-07", 10.0, 10.6, 9.9, 10.5, 1234),
        ("2026-12-08", 10.5, 10.9, 10.4, 10.8, 2345),
    ]
    assert parse_qfq_payload({"data": {"sh600000": {"day": []}}}, "sh600000") == []


def _record(date: int, close: int) -> bytes:
    return RECORD.pack(date, close, close, close, close, 0.0, 100, 0)


def test_iter_symbol_bars_and_latest_date(tmp_path: Path) -> None:
    archive_path = tmp_path / "hsjday.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("vipdoc/sh/lday/sh000001.day", _record(20261208, 300000))
        archive.writestr("vipdoc/sh/lday/sh600000.day", _record(20261208, 1050))
        archive.writestr("vipdoc/sh/lday/sh510300.day", _record(20261208, 4000))
        archive.writestr("vipdoc/sz/lday/sz000001.day", _record(20261207, 950))

    assert latest_trade_date(archive_path) == "2026-12-08"
    rows = dict(iter_symbol_bars(archive_path, 10))
    assert set(rows) == {"sh600000", "sz000001"}  # index and ETF are skipped
    assert rows["sh600000"][-1][4] == 10.5


def test_load_names(tmp_path: Path) -> None:
    (tmp_path / "SSE.csv").write_text("\ufeffcode,region,name,exchange,type\n600000,SH,浦发银行,SSE,stock\n", encoding="utf-8")
    assert load_names(tmp_path) == {"sh600000": "浦发银行"}


def test_vendored_chan_core_runs() -> None:
    # A seeded random walk gives the core enough real swings to build bi/seg structures.
    start = dt.date(2025, 1, 1)
    rng = random.Random(7)
    price = 50.0
    bars = []
    for i in range(300):
        price += rng.choice([-1.2, -0.8, 0.8, 1.2])
        close = price + rng.choice([-0.5, 0.0, 0.5])
        bars.append(
            {
                "date": (start + dt.timedelta(days=i)).isoformat(),
                "open": price,
                "high": max(price, close) + 0.3,
                "low": min(price, close) - 0.3,
                "close": close,
                "volume": 1000,
            }
        )
    points = analyze_bars(bars)
    assert len(points["bi"]) > 0
    assert all(p["idx"] < len(bars) for p in points["bi"] + points["seg"])
