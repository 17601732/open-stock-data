"""In-memory Chan data source used by the daily screening job.

This file is a repo-local addition to the vendored chan.py core (the rest of this
directory is upstream MIT code, see LICENSE). Bars are handed over through
``set_bars`` and consumed through the normal ``CCommonStockApi`` interface, so the
unmodified Chan -> KLine -> Bi -> Seg -> ZS -> BSPoint pipeline runs unchanged.
"""

from __future__ import annotations

from typing import Any, Iterable

from Common.CEnum import DATA_FIELD
from Common.CTime import CTime
from KLine.KLine_Unit import CKLine_Unit

from .CommonStockAPI import CCommonStockApi

_BARS: list[dict[str, Any]] = []


def set_bars(bars: list[dict[str, Any]]) -> None:
    global _BARS
    _BARS = bars


def clear_bars() -> None:
    global _BARS
    _BARS = []


def _make_klu(bar: dict[str, Any]) -> CKLine_Unit:
    text = str(bar["date"])[:10]
    year, month, day = int(text[0:4]), int(text[5:7]), int(text[8:10])
    item = {
        DATA_FIELD.FIELD_TIME: CTime(year, month, day, 0, 0),
        DATA_FIELD.FIELD_OPEN: float(bar["open"]),
        DATA_FIELD.FIELD_HIGH: float(bar["high"]),
        DATA_FIELD.FIELD_LOW: float(bar["low"]),
        DATA_FIELD.FIELD_CLOSE: float(bar["close"]),
    }
    if bar.get("volume") is not None:
        item[DATA_FIELD.FIELD_VOLUME] = float(bar["volume"])
    return CKLine_Unit(item)


class CScreenData(CCommonStockApi):
    def get_kl_data(self) -> Iterable[CKLine_Unit]:
        for bar in _BARS:
            yield _make_klu(bar)

    def SetBasciInfo(self) -> None:
        self.name = "screen"
        self.is_stock = True

    @classmethod
    def do_init(cls) -> None:
        pass

    @classmethod
    def do_close(cls) -> None:
        pass
