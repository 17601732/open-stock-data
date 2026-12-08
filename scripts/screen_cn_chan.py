"""Screen the whole CN A-share market for high-conviction Chan buy points.

The Android app can only scan a handful of symbols on a phone. This script runs the
same chan.py core on the server, once per trading day, and publishes a short list of
stocks whose structure is still bullish. It uses the same **full history** and the same
**前复权 conversion** as the app (`AdjustmentRepository.kt`), then requires the pick to
survive both the raw and the adjusted analysis. That way a published pick never
contradicts the buy/sell marks the user sees on the phone.

Filters (all configurable on the command line):

- a segment-level buy point (default types ``1,1p,2,3a,3b``) no older than ``--max-age``
  bars, or a bi-level buy point that is backed by a recent segment-level buy
  (``--seg-window``) -- the "笔+段共振" case;
- confirmed structure only (``--require-sure``), so a published pick cannot repaint;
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
import bisect
import csv
import datetime as dt
import json
import logging
import re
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
FACTOR_URL = "https://finance.sina.com.cn/realstock/company/{symbol}/qianfuquan.js"
FACTOR_RE = re.compile(r'_(\d{4})_(\d{2})_(\d{2}):"([0-9.]+)"')

# Same epsilon as AdjustmentRepository.kt: a ratio change larger than this is a real
# ex-right/ex-dividend point; smaller moves are rounding noise.
RATIO_EPSILON = 5e-4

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


def parse_qfq_values(text: str) -> dict[str, float]:
    """Parse Sina's ``qianfuquan.js`` into ``{date: adjusted_value}``.

    The values are not factors: ``value / raw_close`` is the ratio that stays constant
    between ex-right days (identical to AdjustmentRepository.kt in the app).
    """
    values: dict[str, float] = {}
    for year, month, day, value in FACTOR_RE.findall(text):
        try:
            parsed = float(value)
        except ValueError:
            continue
        if parsed > 0:
            values[f"{year}-{month}-{day}"] = parsed
    return values


def fetch_qfq_values(symbol: str, timeout: float = 20.0) -> dict[str, float]:
    """Fetch Sina's adjustment values for one symbol."""
    response = requests.get(
        FACTOR_URL.format(symbol=symbol),
        timeout=timeout,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
            "Referer": "https://finance.sina.com.cn/",
        },
    )
    response.raise_for_status()
    return parse_qfq_values(response.text)


def build_ratio_points(bars: list[Bar], values: dict[str, float], epsilon: float = RATIO_EPSILON) -> list[tuple[str, float]]:
    """Collapse ``value / raw_close`` into its change points (ascending)."""
    points: list[tuple[str, float]] = []
    last = 0.0
    for date, _open, _high, _low, close, _volume in bars:
        value = values.get(date)
        if value is None or close <= 0:
            continue
        ratio = value / close
        if ratio <= 0:
            continue
        if last <= 0 or abs(ratio / last - 1) > epsilon:
            points.append((date, ratio))
            last = ratio
    return points


def ratio_at(points: list[tuple[str, float]], date: str) -> float:
    """Ratio in force on ``date``: the last change point at or before it."""
    dates = [point[0] for point in points]
    pos = bisect.bisect_right(dates, date) - 1
    return points[max(pos, 0)][1]


def adjust_bars(bars: list[Bar], points: list[tuple[str, float]]) -> list[Bar]:
    """Scale every price by ``ratio(t) / ratio(latest)`` so the newest bar is unchanged."""
    if not points:
        return bars
    base = ratio_at(points, bars[-1][0])
    if base <= 0:
        return bars
    adjusted: list[Bar] = []
    for date, open_, high, low, close, volume in bars:
        k = ratio_at(points, date) / base
        if k == 1.0:
            adjusted.append((date, open_, high, low, close, volume))
        else:
            adjusted.append(
                (
                    date,
                    round(open_ * k, 2),
                    round(high * k, 2),
                    round(low * k, 2),
                    round(close * k, 2),
                    volume,
                )
            )
    return adjusted


def iter_symbol_bars(zip_path: Path, limit: int, codes: set[str] | None = None) -> Iterator[tuple[str, list[Bar]]]:
    """Yield ``(code, bars_ascending)`` for every A-share in a TDX ``hsjday.zip``.

    ``limit <= 0`` means full history. Streaming keeps memory flat: the archive holds
    ~7000 symbols and we never need more than one symbol's bars at a time.
    """
    full = limit <= 0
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
            bars = parse_day_bytes(archive.read(info), code, 10**9 if full else limit)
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
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Two-pass scan. Returns ``(picks, stats)``.

    Pass 1 only looks at the tail to drop symbols that cannot qualify, then pass 2
    re-reads the survivors' **full** history: chan.py's segment structure is path
    dependent, and the app also analyzes full history. Truncating the input can hide
    a recent segment-level sell point and let a stale buy through.

    Every full-history hit is then re-checked on forward-adjusted bars using the same
    ratio math as the app, so a dividend/split cannot keep a fake buy alive.
    """
    trade_date = latest_trade_date(zip_path)
    names = names or {}
    stats: dict[str, Any] = {
        "symbols": 0,
        "prefiltered": 0,
        "hits": 0,
        "qfq_misses": 0,
        "errors": 0,
        "trade_date": trade_date,
    }

    tail = max(250, int(filters.get("ma_period", 60)) + 1)
    candidates: list[str] = []
    for code, bars in iter_symbol_bars(zip_path, tail, codes):
        stats["symbols"] += 1
        name = names.get(code, "")
        if "ST" in name.upper() or "退" in name:
            continue
        if not prefilter(bars, trade_date, ma_period=filters.get("ma_period", 60)):
            continue
        stats["prefiltered"] += 1
        candidates.append(code)

    stage1: list[tuple[str, list[Bar], dict[str, Any]]] = []
    for code, bars in iter_symbol_bars(zip_path, bars_limit, set(candidates)):
        try:
            pick = screen_symbol(code, bars, names.get(code, ""), **filters)
        except Exception:
            stats["errors"] += 1
            logger.debug("chan failed on %s", code, exc_info=True)
            continue
        if pick is not None:
            stage1.append((code, bars, pick))

    picks: list[dict[str, Any]] = []
    for code, raw_bars, raw_pick in stage1:
        checked = False
        pick = raw_pick
        try:
            values = fetch_qfq_values(code) if qfq else {}
        except requests.RequestException:
            values = {}
            logger.warning("qfq values unavailable for %s, keeping raw bars", code)
        if values:
            points = build_ratio_points(raw_bars, values)
            if points:
                try:
                    adjusted_pick = screen_symbol(
                        code,
                        adjust_bars(raw_bars, points),
                        raw_pick.get("name", ""),
                        **filters,
                    )
                except Exception:
                    stats["errors"] += 1
                    logger.debug("chan failed on qfq bars for %s", code, exc_info=True)
                    adjusted_pick = None
                if adjusted_pick is None:
                    continue
                pick = adjusted_pick
                checked = True
        if qfq and not checked:
            stats["qfq_misses"] += 1
        pick["qfq_checked"] = checked
        picks.append(pick)
        if qfq:
            time.sleep(0.2)

    picks.sort(key=lambda p: (0 if p["level"] == "seg" else 1, p["age"], p["gain_pct"]))
    stats["hits"] = len(picks)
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
    parser.add_argument("--bars", type=int, default=0, help="daily bars kept per symbol; 0 = full history")
    parser.add_argument("--codes", default=None, help="comma separated codes for debugging")
    parser.add_argument("--max-age", type=int, default=15, help="max bars since the buy point")
    parser.add_argument("--seg-window", type=int, default=60, help="seg buy must be this recent")
    parser.add_argument("--sell-window", type=int, default=20, help="lookback for 2s/3a sells")
    parser.add_argument("--ma", type=int, default=60, dest="ma_period")
    parser.add_argument("--min-gain", type=float, default=1.01)
    parser.add_argument("--max-gain", type=float, default=1.08)
    parser.add_argument("--no-qfq", action="store_true", help="skip the forward-adjusted recheck")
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
            "bars": "full" if args.bars <= 0 else args.bars,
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
