"""Cloud full-market Chan scorecard scan.

Runs the same vendored chan.py core and the same raw TDX daily bars that the
Android app's local ``scan()`` uses, but on the server with a process pool.
Publishes a compact scorecard (grade / score / ATR / chase / market
environment) for every symbol with a recent stable buy point, so the phone can
skip the slow on-device scan.

The market is split into ``--partitions`` code-hash buckets and processed by a
pool of ``--workers`` processes (default: one per CPU core). Buckets are tasks,
not processes: 70 partitions still run on a 2-core runner via task scheduling.

Output: data/scan.json  (fields align with the app's ScanHit model)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import multiprocessing as mp
import os
import sys
import zipfile
from pathlib import Path
from typing import Any

from scripts.screen_cn_chan import (
    BUY_TYPES,
    CHAN_CONFIG,
    DEFAULT_URL,
    _to_dicts,
    download,
    is_a_stock,
    iter_symbol_bars,
    latest_trade_date,
    load_names,
    parse_day_bytes,
)

_CHAN_DIR = Path(__file__).resolve().parent / "vendor" / "chan"
if str(_CHAN_DIR) not in sys.path:
    sys.path.insert(0, str(_CHAN_DIR))

from Chan import CChan  # noqa: E402
from ChanConfig import CChanConfig  # noqa: E402
from Common.CEnum import AUTYPE, KL_TYPE  # noqa: E402
from DataAPI import ScreenAPI  # noqa: E402

logger = logging.getLogger(__name__)

STABLE_MIN_AGE = 2


# ---------------------------------------------------------------------------
# Scoring helpers — verbatim port of android_bridge.py so cloud and phone agree.
# ---------------------------------------------------------------------------
def _as_float(v: Any) -> float | None:
    try:
        f = float(v)
        return round(f, 4)
    except (TypeError, ValueError):
        return None


def _is_stable(bsp: Any, bars_len: int, last_line_idx: int) -> bool:
    line = bsp.bi
    if not bool(getattr(line, "is_sure", False)):
        return False
    line_idx = getattr(line, "idx", -1)
    if line_idx < 0 or line_idx >= last_line_idx:
        return False
    idx = bsp.klu.idx
    if idx < 0 or idx >= bars_len:
        return False
    return bars_len - 1 - idx >= STABLE_MIN_AGE


def _atr_pct(bars: list[dict[str, Any]], idx: int, n: int = 20) -> float | None:
    if not bars or idx is None or idx < 1:
        return None
    end = min(idx, len(bars) - 1)
    start = max(1, end - n + 1)
    trs = []
    for j in range(start, end + 1):
        h = bars[j]["high"]
        lo = bars[j]["low"]
        pc = bars[j - 1]["close"]
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    if not trs:
        return None
    c = bars[end]["close"]
    if not c:
        return None
    return round((sum(trs) / len(trs)) / c * 100, 2)


def _chase_pct(bars: list[dict[str, Any]], anchor_idx: int) -> float | None:
    if not bars or anchor_idx is None:
        return None
    a = max(0, min(anchor_idx, len(bars) - 1))
    low = bars[a]["low"]
    cur = bars[-1]["close"]
    if not low or not cur:
        return None
    return round((cur / low - 1) * 100, 2)


def _candle_flags(bars: list[dict[str, Any]]) -> list[str]:
    """识别扫描日当天的顶部/风险 K 线形态，用于否决追高与提示止盈。"""
    if not bars:
        return []
    i = len(bars) - 1
    b = bars[i]
    try:
        o = float(b["open"])
        h = float(b["high"])
        l = float(b["low"])
        c = float(b["close"])
        v = float(b.get("volume") or 0.0)
    except (TypeError, ValueError, KeyError):
        return []
    if c <= 0 or h <= l:
        return []
    body = abs(c - o)
    upper = h - max(o, c)
    lower = min(o, c) - l
    rng = h - l
    flags: list[str] = []

    rise = 0.0
    if i >= 5:
        prev = float(bars[i - 5].get("close") or 0.0)
        if prev > 0:
            rise = c / prev - 1.0

    # 射击之星 / 避雷针：长上影、小实体、出现在一段上涨之后。
    if (
        upper / rng >= 0.5
        and body / c < 0.01
        and upper >= body * 2
        and lower <= body
        and rise > 0.01
    ):
        flags.append("射击之星")

    # 放量滞涨：量能放大但价格几乎不涨，上影明显。
    if i >= 5 and v > 0:
        vols = [float(x.get("volume") or 0.0) for x in bars[i - 5:i]]
        ma5 = sum(vols) / len(vols) if vols else 0.0
        chg = c / max(float(bars[i - 1].get("close") or 0.0), 1e-9) - 1.0
        if ma5 > 0 and v / ma5 >= 1.5 and chg < 0.01 and upper >= body:
            flags.append("放量滞涨")

    return flags


def _score_point(
    atr_pct: float | None,
    chase_pct: float | None,
    types: list[str],
    buy: bool,
    index_bull: bool | None,
    risk_flags: list[str] | None = None,
) -> tuple[int, str, list[str]]:
    if not buy:
        return 50, "B", []
    score = 50
    reasons: list[str] = []
    if atr_pct is not None:
        if atr_pct <= 3.0:
            score += 20
            reasons.append("低波动")
        elif atr_pct <= 4.0:
            score += 5
        else:
            score -= 25
            reasons.append("高波动")
    if chase_pct is not None:
        if chase_pct < 3:
            score += 10
            reasons.append("贴锚点")
        elif chase_pct < 8:
            score += 5
        elif chase_pct > 15:
            score -= 20
            reasons.append("追高")
    if index_bull is True:
        score += 15
        reasons.append("大盘向上")
    elif index_bull is False:
        score -= 10
        reasons.append("大盘向下")
    ts = set(types or [])
    if "3a" in ts:
        score -= 40
        reasons.append("3a弱信号")
    if "3b" in ts:
        score += 15
    if "2s" in ts:
        score += 5
    for flag in risk_flags or []:
        if flag == "射击之星":
            score -= 20
        elif flag == "放量滞涨":
            score -= 10
        reasons.append(flag)
    score = max(0, min(100, int(round(score))))
    grade = "A" if score >= 78 else ("B" if score >= 50 else "C")
    return score, grade, reasons


def _bsp_dict(
    bsp: Any,
    bars: list[dict[str, Any]],
    level: str,
    last_line_idx: int,
    code: str = "",
) -> dict[str, Any]:
    raw_idx = bsp.klu.idx
    idx = raw_idx
    if idx < 0 or idx >= len(bars):
        idx = max(0, min(idx, len(bars) - 1))
    price = _as_float(bsp.bi.get_end_val())
    date = bars[idx]["date"]
    buy = bool(bsp.is_buy)
    stable = _is_stable(bsp, len(bars), last_line_idx)
    return {
        "idx": idx,
        "date": date,
        "price": price,
        "buy": buy,
        "types": [str(t.value) for t in bsp.type],
        "level": level,
        "stable": stable,
        "actionable": bool(buy and stable),
        "barsSinceAnchor": int(max(0, len(bars) - 1 - raw_idx)),
        "atrPct": _atr_pct(bars, idx),
        "chasePct": _chase_pct(bars, raw_idx),
    }


def _latest_signal(
    bsp: list[dict[str, Any]], seg_bsp: list[dict[str, Any]],
) -> dict[str, Any] | None:
    candidates = list(bsp) + list(seg_bsp)
    if not candidates:
        return None
    stable = [x for x in candidates if x.get("actionable")]
    if not stable:
        return None
    order = lambda x: (x["idx"], 1 if x["level"] == "seg" else 0)  # noqa: E731
    return max(stable, key=order)


def _latest_watch(
    bsp: list[dict[str, Any]], seg_bsp: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """最新一个已出现但尚未确认的买点，用于观察池（只展示、不推荐买入）。"""
    candidates = [
        x for x in (list(bsp) + list(seg_bsp))
        if x.get("buy") and not x.get("actionable")
    ]
    if not candidates:
        return None
    order = lambda x: (x["idx"], 1 if x["level"] == "seg" else 0)  # noqa: E731
    return max(candidates, key=order)


# ---------------------------------------------------------------------------
# 箱体（笔中枢）下沿选股 — 与 APP 端 android_bridge.box_scan 完全同源。
# 箱体定义 = 连续 3 笔的重叠区间 [max(笔低点), min(笔高点)]，之后每一笔只要仍与
# 该区间重叠就视为延伸；区间由前 3 笔决定，成型后不再变化。取第 3 笔已确认的箱体；
# 当前收盘在箱体内且相对位置 <= BOX_NEAR_RATIO 才命中（"贴近下沿"）。
# ---------------------------------------------------------------------------
BOX_MIN_BIS = 3
BOX_NEAR_RATIO = 0.25


def _bi_boxes(bis: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    n = len(bis)
    i = 0
    while i + 2 < n:
        lows = [float(bis[i + k]._low()) for k in range(3)]
        highs = [float(bis[i + k]._high()) for k in range(3)]
        low = max(lows)
        high = min(highs)
        if low >= high:
            i += 1
            continue
        end = i + 2
        j = i + 3
        while j < n and float(bis[j]._low()) <= high and float(bis[j]._high()) >= low:
            end = j
            j += 1
        third = bis[i + 2]
        out.append({
            "biStart": i,
            "biEnd": end,
            "b": int(bis[i].get_begin_klu().idx),
            "third": int(third.get_end_klu().idx),
            "e": int(bis[end].get_end_klu().idx),
            "low": round(low, 4),
            "high": round(high, 4),
            "bis": j - i,
            "sure": bool(third.is_sure),
        })
        i = j if j > i else i + 1
    return out


def _box_life(bars: list[dict[str, Any]], box: dict[str, Any]) -> tuple[int, int]:
    low, high = box["low"], box["high"]
    start = min(box["third"] + 1, len(bars))
    for i in range(start, len(bars)):
        c = float(bars[i]["close"])
        if c < low or c > high:
            return start, i
    return start, len(bars)


def _box_payload(
    code: str,
    name: str,
    bars: list[dict[str, Any]],
    boxes: list[dict[str, Any]],
    near_ratio: float,
) -> dict[str, Any]:
    close = float(bars[-1]["close"])
    last = len(bars) - 1
    for box in reversed(boxes):
        start, life = _box_life(bars, box)
        if life != len(bars) or start > last:
            continue
        low, high = box["low"], box["high"]
        span = high - low
        if span <= 0:
            continue
        pos = (close - low) / span
        return {
            "code": code,
            "name": name,
            "inBox": True,
            "nearLower": pos <= near_ratio,
            "pos": round(pos, 4),
            "low": low,
            "high": high,
            "close": _as_float(close),
            "width": round(span / low * 100.0, 2),
            "bis": box["bis"],
            "beginDate": bars[box["b"]]["date"],
            "endDate": bars[box["e"]]["date"],
            "barsInBox": last - box["third"],
            "nearRatio": near_ratio,
        }
    return {
        "code": code,
        "name": name,
        "inBox": False,
        "nearLower": False,
        "nearRatio": near_ratio,
    }


def _box_hit(kl: Any, code: str, name: str, payload: list[dict[str, Any]]) -> dict[str, Any] | None:
    """箱体下沿命中项（与 APP 端 boxScan 命中结构对齐，可直接被云端 list 消费）。"""
    try:
        boxes = [
            b for b in _bi_boxes(kl.bi_list)
            if b["sure"] and b["bis"] >= BOX_MIN_BIS
        ]
    except Exception:  # noqa: BLE001
        return None
    if not boxes:
        return None
    bx = _box_payload(code, name, payload, boxes, BOX_NEAR_RATIO)
    if not (bx.get("inBox") and bx.get("nearLower")):
        return None
    return {
        "code": code,
        "name": name or "",
        "buy": True,
        "types": ["箱体下沿"],
        "level": "box",
        "date": bx["endDate"],
        "price": bx["close"],
        "barsAgo": bx["barsInBox"],
        "barsSinceAnchor": bx["barsInBox"],
        "boxLow": bx["low"],
        "boxHigh": bx["high"],
        "boxPos": bx["pos"],
        "boxWidth": bx["width"],
        "bis": bx["bis"],
        "beginDate": bx["beginDate"],
    }


# ---------------------------------------------------------------------------
# Per-symbol analysis — same CChan setup as screen_cn_chan.analyze_bars.
# ---------------------------------------------------------------------------
def analyze_code(
    code: str,
    bars: list[tuple[str, float, float, float, float, int]],
    name: str,
    index_bull: bool | None,
    recent_bars: int,
    trade_date: str = "",
) -> dict[str, Any] | None:
    if trade_date and bars and str(bars[-1][0])[:10] != trade_date:
        return None
    payload = _to_dicts(bars)
    ScreenAPI.set_bars(payload)
    try:
        chan = CChan(
            code=code,
            data_src="custom:ScreenAPI.CScreenData",
            lv_list=[KL_TYPE.K_DAY],
            config=CChanConfig(dict(CHAN_CONFIG)),
            autype=AUTYPE.QFQ,
        )
    finally:
        ScreenAPI.clear_bars()

    kl = chan[0]
    bi_last = len(kl.bi_list) - 1
    seg_last = len(kl.seg_list) - 1
    bsp = sorted(
        [_bsp_dict(x, payload, "bi", bi_last, code) for x in kl.bs_point_lst.getSortedBspList()],
        key=lambda x: x["idx"],
    )
    seg_bsp = sorted(
        [_bsp_dict(x, payload, "seg", seg_last, code) for x in kl.seg_bs_point_lst.getSortedBspList()],
        key=lambda x: x["idx"],
    )
    latest = _latest_signal(bsp, seg_bsp)
    watch_sig = _latest_watch(bsp, seg_bsp)
    risk_flags = _candle_flags(payload)

    def build_item(sig: dict[str, Any] | None, is_watch: bool) -> dict[str, Any] | None:
        if sig is None or not sig.get("buy"):
            return None
        ago = len(bars) - 1 - sig["idx"]
        if ago > recent_bars:
            return None
        chase = float(sig["chasePct"] or 0.0)
        if is_watch:
            mode = "watch"
        elif ago > 3 or chase > 3 or risk_flags:
            mode = "pullback"
        else:
            mode = "open"
        score, grade, reasons = _score_point(
            sig["atrPct"], chase, sig["types"], True, index_bull, risk_flags,
        )
        return {
            "code": code,
            "name": name or "",
            "buy": True,
            "types": sig["types"],
            "level": sig["level"],
            "date": sig["date"],
            "price": sig["price"],
            "barsAgo": ago,
            "barsSinceAnchor": sig["barsSinceAnchor"],
            "grade": grade,
            "score": score,
            "atrPct": sig["atrPct"] or 0.0,
            "chasePct": chase,
            "indexBull": index_bull,
            "reasons": reasons,
            "riskFlags": risk_flags,
            "entryMode": mode,
            "watch": is_watch,
            "stable": not is_watch,
            "confirmed": not is_watch,
        }

    pick = build_item(latest, False)
    watch = build_item(watch_sig, True)
    box_hit = _box_hit(kl, code, name, payload)
    if pick is None and watch is None and box_hit is None:
        return None
    return {"pick": pick, "watch": watch, "box": box_hit}


def index_bull_from_zip(zip_path: Path) -> bool | None:
    """沪深300 (sh000300) 收盘是否在 MA20 上方；缺失则回退上证指数。"""
    with zipfile.ZipFile(zip_path) as archive:
        for suffix in ("sh000300.day", "sh000001.day"):
            for info in archive.infolist():
                if info.filename.replace("\\", "/").endswith("/lday/" + suffix):
                    try:
                        rows = parse_day_bytes(archive.read(info), suffix[:-4], 10**9)
                    except Exception:  # noqa: BLE001
                        continue
                    if len(rows) >= 20:
                        closes = [r[4] for r in rows]
                        return bool(closes[-1] > sum(closes[-20:]) / 20)
    return None


# ---------------------------------------------------------------------------
# Worker pool — globals are set through the initializer (fork inherits imports).
# ---------------------------------------------------------------------------
_W_ZIP: str = ""
_W_BULL: bool | None = None
_W_NAMES: dict[str, str] = {}
_W_RECENT: int = 10
_W_TRADE_DATE: str = ""


def _worker_init(
    zip_path: str, bull: bool | None, names: dict[str, str], recent: int, trade_date: str,
) -> None:
    global _W_ZIP, _W_BULL, _W_NAMES, _W_RECENT, _W_TRADE_DATE
    _W_ZIP, _W_BULL, _W_NAMES, _W_RECENT, _W_TRADE_DATE = (
        zip_path, bull, names, recent, trade_date,
    )


def _worker(codes: list[str]) -> dict[str, list[dict[str, Any]]]:
    picks: list[dict[str, Any]] = []
    watch: list[dict[str, Any]] = []
    box: list[dict[str, Any]] = []
    code_set = set(codes)
    for code, bars in iter_symbol_bars(Path(_W_ZIP), 0, code_set):
        try:
            result = analyze_code(
                code, bars, _W_NAMES.get(code, ""), _W_BULL, _W_RECENT, _W_TRADE_DATE,
            )
            if result is not None:
                if result.get("pick") is not None:
                    picks.append(result["pick"])
                if result.get("watch") is not None:
                    watch.append(result["watch"])
                if result.get("box") is not None:
                    box.append(result["box"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("scan failed on %s: %s", code, exc)
    return {"picks": picks, "watch": watch, "box": box}


def collect_codes(zip_path: Path, names: dict[str, str]) -> list[str]:
    codes: list[str] = []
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
            if not is_a_stock(code):
                continue
            label = names.get(code, "")
            if "ST" in label.upper() or "退" in label:
                continue
            codes.append(code)
    return sorted(set(codes))


def run(
    zip_path: Path,
    names: dict[str, str],
    *,
    partitions: int,
    workers: int,
    recent_bars: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    trade_date = latest_trade_date(zip_path)
    bull = index_bull_from_zip(zip_path)
    codes = collect_codes(zip_path, names)
    chunks = [codes[i::partitions] for i in range(partitions)]
    chunks = [c for c in chunks if c]

    stats: dict[str, Any] = {
        "symbols": len(codes),
        "partitions": partitions,
        "workers": workers,
        "trade_date": trade_date,
        "indexBull": bull,
    }
    picks: list[dict[str, Any]] = []
    watch: list[dict[str, Any]] = []
    box: list[dict[str, Any]] = []
    effective_workers = max(1, min(workers, len(chunks)))
    with mp.Pool(
        effective_workers,
        initializer=_worker_init,
        initargs=(str(zip_path), bull, names, recent_bars, trade_date),
    ) as pool:
        for part in pool.map(_worker, chunks):
            picks.extend(part.get("picks", []))
            watch.extend(part.get("watch", []))
            box.extend(part.get("box", []))

    order = lambda p: (-p["score"], p["barsAgo"], p["code"])  # noqa: E731
    picks.sort(key=order)
    watch.sort(key=order)
    watch = watch[:300]
    # 箱体下沿：越靠近下沿（pos 越小）越靠前；同位置按箱体已震荡时长倒序。
    box.sort(key=lambda b: (float(b.get("boxPos", 9.0)), -int(b.get("barsAgo", 0)), b["code"]))
    stats["hits"] = len(picks)
    stats["watch"] = len(watch)
    stats["box"] = len(box)
    stats["gradeA"] = sum(1 for p in picks if p["grade"] == "A")
    stats["gradeB"] = sum(1 for p in picks if p["grade"] == "B")
    stats["gradeC"] = sum(1 for p in picks if p["grade"] == "C")
    stats["riskFlags"] = sum(1 for p in picks if p.get("riskFlags"))
    return picks, watch, box, stats


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--zip", type=Path, default=None, help="use an existing hsjday.zip")
    parser.add_argument("--symbols-dir", type=Path, default=Path("symbols"))
    parser.add_argument("--out", type=Path, default=Path("data/scan.json"))
    parser.add_argument(
        "--partitions", type=int, default=70,
        help="number of code-hash buckets (tasks), default 70",
    )
    parser.add_argument(
        "--workers", type=int, default=0,
        help="process count; 0 = CPU core count (capped by partition count)",
    )
    parser.add_argument(
        "--recent-bars", type=int, default=10,
        help="max bars since the confirmed buy point",
    )
    args = parser.parse_args()

    workers = args.workers if args.workers > 0 else (os.cpu_count() or 2)
    zip_path = args.zip if args.zip and args.zip.exists() else download(args.url, Path("/tmp/hsjday_scan.zip"))
    names = load_names(args.symbols_dir)
    picks, watch, box, stats = run(
        zip_path,
        names,
        partitions=max(1, args.partitions),
        workers=workers,
        recent_bars=args.recent_bars,
    )
    output = {
        "generated": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trade_date": stats.get("trade_date"),
        "indexBull": stats.get("indexBull"),
        "count": len(picks),
        "watchCount": len(watch),
        "boxCount": len(box),
        "filters": {
            "recent_bars": args.recent_bars,
            "partitions": args.partitions,
            "workers": workers,
        },
        "stats": stats,
        "picks": picks,
        "watch": watch,
        "box": box,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(output, ensure_ascii=False, indent=2) + "\n"
    args.out.write_text(payload, encoding="utf-8")

    # Daily archive: one immutable snapshot per trade date, used later for
    # full-sample backtesting (signal date -> next-day open -> hold N days).
    # Keyed by trade_date so re-runs on the same day simply overwrite.
    trade_date = str(stats.get("trade_date") or "")[:10]
    if trade_date:
        archive = args.out.parent / "scan_history" / f"{trade_date}.json"
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_text(payload, encoding="utf-8")
        logging.info("archived %s", archive)
    print(json.dumps({"count": len(picks), "watch": len(watch), "box": len(box), **stats}, ensure_ascii=False))


if __name__ == "__main__":
    main()
