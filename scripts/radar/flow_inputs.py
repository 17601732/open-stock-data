# -*- coding: utf-8 -*-
"""资金面与跨市场数据模块：北向资金 / 两融斜率 / 美元与人民币 / 美债 / 大宗商品。

设计原则（与 alt_inputs.py 一致）：
- 每个源先小样本实测再全量，取不到显式标记 unavailable，不做替代值。
- 历史序列落盘 data/radar/flow/（在 Actions 缓存里，不进 git），增量补抓。
- 单个源超时/失败只丢它自己，绝不阻塞主雷达流水线。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

FLOW_DIR = Path("data/radar/flow")


def _run(fn, timeout=90, default=None):
    box = {}

    def go():
        try:
            box["v"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["e"] = exc

    th = threading.Thread(target=go, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        logger.warning("flow 数据源超时(%ss)", timeout)
        return default
    if "e" in box:
        logger.warning("flow 数据源失败: %s", str(box["e"])[:120])
        return default
    return box["v"]


def _load(name: str) -> pd.DataFrame:
    p = FLOW_DIR / name
    return pd.read_csv(p) if p.exists() else pd.DataFrame()


def _save(df: pd.DataFrame, name: str) -> None:
    FLOW_DIR.mkdir(parents=True, exist_ok=True)
    df.drop_duplicates().to_csv(FLOW_DIR / name, index=False)


def _norm_date(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s).dt.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 北向资金
def northbound_module(dates: list[str], lookback: int = 300) -> dict:
    """北向资金（陆股通）净买入。akshare stock_hsgt_hist_em 取历史日频。

    注意：北向资金日频净买入自 2024-08 起停止披露，最新净买额可能为 NaN，
    这里用最后一个有效净买额日期作为 asof，并显式标注披露口径。
    """
    import akshare as ak

    cache = _load("northbound.csv")
    have = set(cache["date"].astype(str)) if not cache.empty else set()
    todo = [d for d in dates[-lookback:] if d not in have]

    def pull():
        df = ak.stock_hsgt_hist_em(symbol="北向资金")
        if df.empty:
            return pd.DataFrame()
        dcol = [c for c in df.columns if "日期" in c]
        ncol = [c for c in df.columns if "当日成交净买额" in c]
        if not dcol or not ncol:
            return pd.DataFrame()
        out = pd.DataFrame({"date": _norm_date(df[dcol[0]]),
                            "net": pd.to_numeric(df[ncol[0]], errors="coerce")})
        out = out.dropna(subset=["net"])
        return out

    got = _run(pull, 120)
    if got is None or got.empty:
        return {"available": False, "reason": "北向资金接口无返回"}

    got["date"] = _norm_date(got["date"])
    if not cache.empty:
        cache = pd.concat([cache, got]).drop_duplicates("date", keep="last")
    else:
        cache = got
    _save(cache, "northbound.csv")

    cache = cache.sort_values("date")
    cache["net"] = pd.to_numeric(cache["net"], errors="coerce")
    valid = cache.dropna(subset=["net"])
    if valid.empty:
        return {"available": False, "reason": "北向资金净买额无有效值"}
    latest = valid["date"].max()
    last_net = float(valid.iloc[-1]["net"])
    net_20 = float(valid["net"].tail(20).sum())
    hist = pd.DataFrame({"date": valid["date"],
                         "value": valid["net"].round(2)}).tail(260)
    return {
        "available": True, "asof": latest, "last_net": round(last_net, 2),
        "net_20d": round(net_20, 2),
        "series": hist.to_dict("records"),
        "note": "北向资金(陆股通)日净买入，亿元；日频自2024-08起停止披露，最新值为最后有效披露日",
    }


# ---------------------------------------------------------------- 两融斜率
def margin_slope_module(dates: list[str], lookback: int = 300) -> dict:
    """两融余额的 5 日/20 日变化斜率（对余额原始值做差分，捕捉边际杠杆变化）。"""
    import akshare as ak

    cache = _load("margin.csv")

    def pull_sh():
        # akshare>=1.20.48 起 macro_china_market_margin_sh 更名为 stock_margin_sse_js（无参）
        fn = getattr(ak, "stock_margin_sse_js", None) or getattr(ak, "macro_china_market_margin_sh")
        df = fn()
        df = df.rename(columns={c: "date" for c in df.columns if "日期" in c} |
                       {c: "balance" for c in df.columns if "融资余额" in c})
        if "date" not in df.columns or "balance" not in df.columns:
            return pd.DataFrame()
        out = df[["date", "balance"]].copy()
        out["date"] = _norm_date(out["date"])
        out["balance"] = pd.to_numeric(out["balance"], errors="coerce") / 1e8  # 元 → 亿元
        return out

    def pull_sz():
        # akshare>=1.20.48 起 macro_china_market_margin_sz 更名为 stock_margin_szse_js（无参）
        fn = getattr(ak, "stock_margin_szse_js", None) or getattr(ak, "macro_china_market_margin_sz")
        df = fn()
        df = df.rename(columns={c: "date" for c in df.columns if "日期" in c} |
                       {c: "balance" for c in df.columns if "融资余额" in c})
        if "date" not in df.columns or "balance" not in df.columns:
            return pd.DataFrame()
        out = df[["date", "balance"]].copy()
        out["date"] = _norm_date(out["date"])
        out["balance"] = pd.to_numeric(out["balance"], errors="coerce") / 1e8  # 元 → 亿元
        return out

    sh = _run(pull_sh, 120)
    sz = _run(pull_sz, 120)
    frames = [f for f in (sh, sz) if f is not None and not f.empty]
    if not frames:
        return {"available": False, "reason": "两融余额接口无返回"}

    total = pd.concat(frames).groupby("date", as_index=False)["balance"].sum()
    total = total.sort_values("date")
    total["slope_5"] = total["balance"].diff(5)
    total["slope_20"] = total["balance"].diff(20)
    _save(total[["date", "balance", "slope_5", "slope_20"]], "margin.csv")

    latest = total["date"].max()
    last = total.iloc[-1]
    hist = pd.DataFrame({
        "date": total["date"],
        "balance": total["balance"].round(0),
        "slope_5": total["slope_5"].round(0),
    }).tail(260)
    return {
        "available": True, "asof": latest,
        "balance": round(float(last["balance"]), 0),
        "slope_5d": None if pd.isna(last["slope_5"]) else round(float(last["slope_5"]), 0),
        "slope_20d": None if pd.isna(last["slope_20"]) else round(float(last["slope_20"]), 0),
        "series": hist.to_dict("records"),
        "note": "沪深两市融资余额合计(亿元)与5日/20日净变化",
    }


# ---------------------------------------------------------------- 汇率与美债
def fx_bond_module(dates: list[str], lookback: int = 300) -> dict:
    """美元兑人民币（离岸/中间价）、美元指数、美债10Y收益率。"""
    import akshare as ak

    def _pick_col(cols, *needles):
        for n in needles:
            hit = [c for c in cols if n in c]
            if hit:
                return hit[0]
        return None

    def pull_usdcny():
        # akshare>=1.20.44 起 currency_boc_sina 更名为 fx_boc_rate_sina
        pull = getattr(ak, "fx_boc_rate_sina", None) or getattr(ak, "currency_boc_sina")
        df = pull(symbol="美元", start_date="20150101",
                  end_date=pd.Timestamp.now().strftime("%Y%m%d"))
        if df.empty:
            return pd.DataFrame()
        dcol = _pick_col(df.columns, "日期", "date")
        ccol = _pick_col(df.columns, "央行中间价", "收盘", "close")
        if dcol is None or ccol is None:
            return pd.DataFrame()
        out = pd.DataFrame({"date": _norm_date(df[dcol]),
                            "usdcny": pd.to_numeric(df[ccol], errors="coerce")})
        return out

    def pull_us10y():
        # akshare>=1.20.41 起 bond_zh_us_rate 更名为 bond_zh_us_yield_em
        pull = getattr(ak, "bond_zh_us_yield_em", None) or getattr(ak, "bond_zh_us_rate")
        df = pull(start_date="20150101")
        if df.empty:
            return pd.DataFrame()
        dcol = _pick_col(df.columns, "日期", "date")
        vcol = _pick_col(df.columns, "美国国债收益率10年", "10年")
        if dcol is None or vcol is None:
            return pd.DataFrame()
        out = pd.DataFrame({"date": _norm_date(df[dcol]),
                            "us10y": pd.to_numeric(df[vcol], errors="coerce")})
        return out

    usdcny = _run(pull_usdcny, 120)
    us10y = _run(pull_us10y, 120)

    merged = None
    if usdcny is not None and not usdcny.empty:
        merged = usdcny
        if us10y is not None and not us10y.empty:
            merged = pd.merge(merged, us10y, on="date", how="outer")
    elif us10y is not None and not us10y.empty:
        merged = us10y

    if merged is None or merged.empty:
        return {"available": False, "reason": "汇率/美债接口无返回"}

    merged = merged.sort_values("date").drop_duplicates("date")
    _save(merged, "fx_bond.csv")

    latest = merged["date"].max()
    last = merged.iloc[-1]
    hist = pd.DataFrame({
        "date": merged["date"],
        "usdcny": merged["usdcny"].round(4) if "usdcny" in merged else np.nan,
        "us10y": merged["us10y"].round(3) if "us10y" in merged else np.nan,
    }).tail(260)
    out = {"available": True, "asof": latest, "series": hist.to_dict("records")}
    if "usdcny" in merged and pd.notna(last.get("usdcny")):
        out["usdcny"] = round(float(last["usdcny"]), 4)
    if "us10y" in merged and pd.notna(last.get("us10y")):
        out["us10y"] = round(float(last["us10y"]), 3)
    out["note"] = "美元兑人民币中间价 + 美债10年期收益率；用于风险偏好与外资流向的跨市场参照"
    return out


# ---------------------------------------------------------------- 大宗商品
def commodity_module(dates: list[str], lookback: int = 300) -> dict:
    """铜（沪铜主力）作为全球需求/再通胀代理。"""
    import akshare as ak

    def pull_cu():
        df = ak.futures_zh_daily_sina(symbol="CU0")
        if df.empty:
            return pd.DataFrame()
        dcol = [c for c in df.columns if "date" in c.lower()]
        ccol = [c for c in df.columns if "close" in c.lower()]
        if not dcol or not ccol:
            return pd.DataFrame()
        dcol, ccol = dcol[0], ccol[0]
        out = pd.DataFrame({"date": _norm_date(df[dcol]),
                            "copper": pd.to_numeric(df[ccol], errors="coerce")})
        return out

    cu = _run(pull_cu, 120)
    if cu is None or cu.empty:
        return {"available": False, "reason": "沪铜主力日线接口无返回"}

    cu = cu.sort_values("date").drop_duplicates("date")
    _save(cu, "copper.csv")
    latest = cu["date"].max()
    last = float(cu.iloc[-1]["copper"])
    hist = pd.DataFrame({"date": cu["date"],
                         "value": cu["copper"].round(0)}).tail(260)
    return {
        "available": True, "asof": latest, "copper": round(last, 0),
        "series": hist.to_dict("records"),
        "note": "沪铜主力连续收盘价，全球需求/再通胀预期的商品代理",
    }


def build_flow_module(dates: list[str]) -> dict:
    t0 = time.time()
    payload: dict = {"asof": dates[-1] if dates else None}
    for name, fn in (("northbound", northbound_module), ("margin_slope", margin_slope_module),
                     ("fx_bond", fx_bond_module), ("commodity", commodity_module)):
        try:
            payload[name] = fn(dates)
        except Exception as exc:  # noqa: BLE001
            logger.warning("flow 子模块 %s 失败: %s", name, str(exc)[:160])
            payload[name] = {"available": False, "reason": str(exc)[:120]}
        save_payload(payload)
    logger.info("flow 数据模块完成, %.0fs", time.time() - t0)
    return payload


def save_payload(payload: dict) -> Path:
    import json

    FLOW_DIR.mkdir(parents=True, exist_ok=True)
    p = FLOW_DIR / "payload.json"
    p.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
    return p


def load_payload() -> dict:
    import json

    p = FLOW_DIR / "payload.json"
    if not p.exists():
        return {"available": False, "reason": "未运行资金面数据抓取"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 flow payload 失败: %s", exc)
        return {"available": False, "reason": str(exc)[:120]}
