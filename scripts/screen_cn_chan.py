"""Screen the whole CN A-share market for high-conviction Chan buy points.

The Android app can only scan a handful of symbols on a phone. This script runs the
same chan.py core on the server, once per trading day, and publishes a short list of
stocks whose *segment-level* structure is still bullish:

1. coarse stage on the raw (unadjusted) TDX bars of every A-share, which is cheap
   enough for ~7000 symbols and mirrors what the app sees locally;
2. for the few survivors, re-fetch forward-adjusted (qfq) daily bars from Tencent and
   re-run the analysis, because dividends/splits would otherwise create fake gaps.

Filters (all configurable on the command line):

- a segment-level buy point (default types ``1,1p,2,3a,3b``) no older than ``--max-age``
  bars, or a bi-level buy point that is backed by a recent segment-level buy
  (``--seg-window``) -- the "笔+段共振" case;
- no 2s/3a sell point within ``--sell-window`` bars, and no sell point at all after
  the selected buy point;
- close above the buy price by at least 1% (the low was not broken) and by at most 8%
  (the move was not already chased);
- close above MA60.

Output is a small JSON file (``data/picks.json``) that the workflow commits and also
attaches to the ``chan-picks`` release.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import logging
import sys
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests

from scripts.publish_cn_daily import (
    download,
    is_a_stock,
    parse_day_bytes,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://data.tdx.com.cn/vipdoc/hsjday.zip"
QFQ_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{count},qfq"

# Raw TDX rows are (date, open, high, low, close, volume); the app uses the same fields.
Bar = tuple[str, float, float, float, float, int]

# chan.py is vendored verbatim under scripts/vendor/chan (MIT, see its LICENSE file).
_CHAN_DIR = Path(__file__).resolve().parent / "vendor" / "chan"
if str(_CHAN_DIR) not in sys.path:
    sys.path.insert(0, str(_CHAN_DIR))

from Chan import CChan  # noqa: E402
from ChanConfig import CChanConfig  # noqa: E402
from Common.CEnum import AUTYPE, KL_TYPE  # noqa: E402
from DataAPI import ScreenAPI  # noqa: E402

CHAN_CONFIG: dict[str, Any] = {
    "bi_strict": True,
    "trigger_step": False,
    "divergence_rate": float("inf"),
    "bsp2_follow_1": False,
    "bsp3_follow_1": False,
    "min_zs_cnt": 0,
    "bs1_peak": False,
    "macd_algo": "peak",
    "bs_type": "1,1p,2,2s,3a,3b",
    "zs_algo": "normal",
    "kl_data_check": False,
    "print_warning": False,
    "print_err_time": False,
    "cal_demark": False,
    "cal_rsi": False,
    "cal_kdj": False,
}

BUY_TYPES = {"1", "1p", "2", "3a", "3b"}
BAD_SELL_TYPES = {"2s", "3a"}


def parse_qfq_payload(payload: dict, symbol: str) -> list[Bar]:
    """Turn a Tencent ``fqkline`` response into ascending raw-shaped bars.

    Tencent rows are ``[date, open, close, high, low, volume]`` -- note the close/high
    order differs from TDX, so do not reuse the TDX record struct here.
    """
    data = payload.get("data") or {}
    entry = data.get(symbol) or {}
    rows = entry.get("qfqday") or entry.get("day") or []
    out: dict[str, Bar] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        date = str(row[0])[:10]
        if len(date) != 10:
            continue
        try:
            open_ = float(row[1])
            close = float(row[2])
            high = float(row[3])
            low = float(row[4])
            volume = int(float(row[5]))
        except (TypeError, ValueError):
            continue
        if min(open_, close, high, low) <= 0:
            continue
        out[date] = (date, open_, high, low, close, volume)
    return [out[date] for date in sorted(out)]


def fetch_qfq_bars(symbol: str, count: int, timeout: float = 10.0) -> list[Bar]:
    """Fetch forward-adjusted daily bars from Tencent (no token, small payload)."""
    url = QFQ_URL.format(symbol=symbol, count=count)
    response = requests.get(
        url,
        timeout=timeout,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
            "Referer": "https://gu.qq.com/",
        },
    )
    response.raise_for_status()
    return parse_qfq_payload(response.json(), symbol)


def iter_symbol_bars(zip_path: Path, limit: int, codes: set[str] | None = None) -> Iterator[tuple[str, list[Bar]]]:
    """Yield ``(code, bars_ascending)`` for every A-share in a TDX ``hsjday.zip``.

    Streaming keeps memory flat: the archive holds ~7000 symbols and we never need
    more than one symbol's bars at a time.
    """
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if not name.endswith(".day") or "/lday/" not in name:
                continue
            parts = name.split("/")
            market = parts[-3] if len(parts) >= 3 else ""
            code = Path(parts[-1]).stem
            if market not in {"sh", "sz", "bj"} or not code.startswith(market):
                continue
            if codes is not None and code not in codes:
                continue
            if not is_a_stock(code):
                continue
            bars = parse_day_bytes(archive.read(info), code, limit)
            if bars:
                yield code, bars


def latest_trade_date(zip_path: Path) -> str | None:
    """Read the newest date from the Shanghai composite index file.

    The archive has shipped both as ``vipdoc/sh/lday/sh000001.day`` and as the flatter
    ``sh/lday/sh000001.day``, so match on the suffix instead of a fixed path.
    """
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if name.endswith("/lday/sh000001.day") or name.endswith("/lday/sz399001.day"):
                rows = parse_day_bytes(archive.read(info), "sh000001", 1)
                if rows:
                    return rows[-1][0]
    return None


def load_names(symbols_dir: Path) -> dict[str, str]:
    """Map ``sh600000`` -> ``浦发银行`` using the exchange symbol CSVs."""
    names: dict[str, str] = {}
    for filename, prefix in (("SSE.csv", "sh"), ("SZSE.csv", "sz"), ("BSE.csv", "bj")):
        path = symbols_dir / filename
        if not path.exists():
            continue
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                code = (row.get("code") or "").strip()
                name = (row.get("name") or "").strip()
                if code and name:
                    names[prefix + code] = name
    return names


def prefilter(
    bars: list[Bar],
    trade_date: str | None,
    *,
    ma_period: int = 60,
    min_price: float = 2.0,
    min_bars: int = 250,
) -> bool:
    """Cheap checks that avoid running the (relatively slow) Chan pipeline."""
    if len(bars) < min_bars:
        return False
    if trade_date is not None and bars[-1][0] != trade_date:
        return False
    closes = [row[4] for row in bars]
    if closes[-1] < min_price:
        return False
    return closes[-1] > sum(closes[-ma_period:]) / ma_period


def _to_dicts(bars: list[Bar]) -> list[dict[str, Any]]:
    return [
        {"date": date, "open": open_, "high": high, "low": low, "close": close, "volume": volume}
        for date, open_, high, low, close, volume in bars
    ]


def analyze_bars(bars: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Run the vendored chan.py core and return bi/seg buy-sell points as plain rows."""
    ScreenAPI.set_bars(bars)
    try:
        chan = CChan(
            code="screen",
            data_src="custom:ScreenAPI.CScreenData",
            lv_list=[KL_TYPE.K_DAY],
            config=CChanConfig(dict(CHAN_CONFIG)),
            autype=AUTYPE.QFQ,
        )
    finally:
        ScreenAPI.clear_bars()

    kl = chan[0]
    return {
        "bi": _bsp_rows(kl.bs_point_lst.getSortedBspList(), bars, "bi"),
        "seg": _bsp_rows(kl.seg_bs_point_lst.getSortedBspList(), bars, "seg"),
    }


def _bsp_rows(bsp_list: Iterable[Any], bars: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for bsp in bsp_list:
        idx = bsp.klu.idx
        if idx < 0 or idx >= len(bars):
            continue
        price = float(bsp.bi.get_end_val())
        if price <= 0:
            continue
        rows.append(
            {
                "idx": int(idx),
                "date": bars[idx]["date"],
                "price": round(price, 3),
                "buy": bool(bsp.is_buy),
                "types": [str(t.value) for t in bsp.type],
                "level": level,
                "sure": bool(bsp.bi.is_sure),
            }
        )
    return rows


def select_signal(
    bars: list[dict[str, Any]],
    bi_bsp: list[dict[str, Any]],
    seg_bsp: list[dict[str, Any]],
    *,
    max_age: int = 15,
    seg_window: int = 60,
    sell_window: int = 20,
    ma_period: int = 60,
    min_gain: float = 1.01,
    max_gain: float = 1.08,
    require_sure: bool = True,
) -> dict[str, Any] | None:
    """Apply the certainty filters and return a pick-level description (or None)."""
    if len(bars) < ma_period or not bars:
        return None
    close = float(bars[-1]["close"])
    if close <= sum(float(b["close"]) for b in bars[-ma_period:]) / ma_period:
        return None

    last_idx = len(bars) - 1
    seg_buys = [b for b in seg_bsp if b["buy"] and set(b["types"]) & BUY_TYPES]
    bi_buys = [b for b in bi_bsp if b["buy"] and set(b["types"]) & BUY_TYPES]
    latest_seg = max(seg_buys, key=lambda b: b["idx"], default=None)
    latest_bi = max(bi_buys, key=lambda b: b["idx"], default=None)

    signal: dict[str, Any] | None = None
    if latest_seg is not None and last_idx - latest_seg["idx"] <= max_age:
        signal = dict(latest_seg)
    elif (
        latest_bi is not None
        and last_idx - latest_bi["idx"] <= max_age
        and latest_seg is not None
        and last_idx - latest_seg["idx"] <= seg_window
    ):
        signal = dict(latest_bi)
        signal["resonance"] = True
    if signal is None:
        return None
    if require_sure and not signal["sure"]:
        return None

    if close < signal["price"] * min_gain:
        return None
    gain = close / signal["price"] - 1.0
    if gain > max_gain - 1.0:
        return None

    others = [b for b in bi_bsp + seg_bsp if not b["buy"]]
    if any(set(b["types"]) & BAD_SELL_TYPES and last_idx - b["idx"] <= sell_window for b in others):
        return None
    if any(b["idx"] > signal["idx"] for b in others):
        return None

    return {
        "signal": signal,
        "close": round(close, 3),
        "gain_pct": round(gain * 100, 2),
        "ma": round(sum(float(b["close"]) for b in bars[-ma_period:]) / ma_period, 3),
    }


def screen_symbol(
    code: str,
    bars: list[Bar],
    name: str | None,
    **filters: Any,
) -> dict[str, Any] | None:
    """Run the Chan analysis for one symbol and turn a hit into a JSON-friendly pick."""
    payload = _to_dicts(bars)
    points = analyze_bars(payload)
    selected = select_signal(payload, points["bi"], points["seg"], **filters)
    if selected is None:
        return None
    signal = selected["signal"]
    return {
        "code": code,
        "name": name or "",
        "date": signal["date"],
        "age": len(payload) - 1 - signal["idx"],
        "level": signal["level"],
        "types": ",".join(signal["types"]),
        "resonance": bool(signal.get("resonance", False)),
        "sure": signal["sure"],
        "buy_price": signal["price"],
        "close": selected["close"],
        "gain_pct": selected["gain_pct"],
        "ma": selected["ma"],
    }


def run(
    zip_path: Path,
    *,
    names: dict[str, str],
    bars_limit: int,
    qfq: bool,
    codes: set[str] | None = None,
    **filters: Any,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Two-stage scan. Returns ``(picks, stats)``."""
    trade_date = latest_trade_date(zip_path)
    names = names or {}
    stats = {"symbols": 0, "prefiltered": 0, "stage1_hits": 0, "qfq_misses": 0, "errors": 0}
    stats["trade_date"] = trade_date
    candidates: list[tuple[str, dict[str, Any]]] = []

    for code, bars in iter_symbol_bars(zip_path, bars_limit, codes):
        stats["symbols"] += 1
        name = names.get(code, "")
        if "ST" in name.upper() or "退" in name:
            continue
        if not prefilter(bars, trade_date, ma_period=filters.get("ma_period", 60)):
            continue
        stats["prefiltered"] += 1
        try:
            pick = screen_symbol(code, bars, name, **filters)
        except Exception:
            stats["errors"] += 1
            logger.debug("chan failed on %s", code, exc_info=True)
            continue
        if pick is not None:
            stats["stage1_hits"] += 1
            candidates.append((code, pick))

    picks: list[dict[str, Any]] = []
    for code, raw_pick in candidates:
        if not qfq:
            picks.append(raw_pick)
            continue
        try:
            adjusted = fetch_qfq_bars(code, bars_limit)
        except requests.RequestException:
            stats["qfq_misses"] += 1
            logger.warning("qfq fetch failed for %s", code)
            continue
        if len(adjusted) < 250:
            stats["qfq_misses"] += 1
            continue
        try:
            pick = screen_symbol(code, adjusted, raw_pick.get("name", ""), **filters)
        except Exception:
            stats["errors"] += 1
            logger.debug("chan failed on qfq bars for %s", code, exc_info=True)
            continue
        if pick is not None:
            picks.append(pick)
        time.sleep(0.15)

    picks.sort(key=lambda p: (0 if p["level"] == "seg" else 1, p["age"], p["gain_pct"]))
    return picks, stats


def _csv_set(value: str | None) -> set[str] | None:
    if not value:
        return None
    return {item.strip() for item in value.split(",") if item.strip()}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--zip", type=Path, default=None, help="use an existing hsjday.zip")
    parser.add_argument("--symbols-dir", type=Path, default=Path("symbols"))
    parser.add_argument("--out", type=Path, default=Path("data/picks.json"))
    parser.add_argument("--bars", type=int, default=400, help="daily bars kept per symbol")
    parser.add_argument("--codes", default=None, help="comma separated codes for debugging")
    parser.add_argument("--max-age", type=int, default=15, help="max bars since the buy point")
    parser.add_argument("--seg-window", type=int, default=60, help="seg buy must be this recent")
    parser.add_argument("--sell-window", type=int, default=20, help="lookback for 2s/3a sells")
    parser.add_argument("--ma", type=int, default=60, dest="ma_period")
    parser.add_argument("--min-gain", type=float, default=1.01)
    parser.add_argument("--max-gain", type=float, default=1.08)
    parser.add_argument("--no-qfq", action="store_true", help="skip the adjusted-data recheck")
    parser.add_argument(
        "--require-sure",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="only keep confirmed structures, so a published pick cannot repaint (default: on)",
    )
    args = parser.parse_args()

    zip_path = args.zip if args.zip and args.zip.exists() else download(args.url, Path("/tmp/hsjday.zip"))
    filters: dict[str, Any] = {
        "max_age": args.max_age,
        "seg_window": args.seg_window,
        "sell_window": args.sell_window,
        "ma_period": args.ma_period,
        "min_gain": args.min_gain,
        "max_gain": args.max_gain,
        "require_sure": args.require_sure,
    }
    picks, stats = run(
        zip_path,
        names=load_names(args.symbols_dir),
        bars_limit=args.bars,
        qfq=not args.no_qfq,
        codes=_csv_set(args.codes),
        **filters,
    )

    output = {
        "generated": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trade_date": stats.pop("trade_date", None),
        "count": len(picks),
        "filters": {
            "max_age": args.max_age,
            "seg_window": args.seg_window,
            "sell_window": args.sell_window,
            "ma": args.ma_period,
            "min_gain": args.min_gain,
            "max_gain": args.max_gain,
            "require_sure": args.require_sure,
            "qfq_recheck": not args.no_qfq,
        },
        "stats": stats,
        "picks": picks,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"count": len(picks), **stats}, ensure_ascii=False))


if __name__ == "__main__":
    main()
