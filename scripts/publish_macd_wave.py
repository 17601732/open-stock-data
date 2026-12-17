# -*- coding: utf-8 -*-
"""
灵敏型 MACD(日/周/月) 波段数据发布 —— 供 APP 折线图每日更新
================================================================
零第三方依赖(仅标准库), 本地生成兜底 / GitHub Actions 云端每日跑同一脚本.

数据口径(与 sensitive_macd_backtest.py 回测一致):
  - 灵敏MACD: EMA(6)-EMA(13), DEA=EMA(DIF,5), HIST=2*(DIF-DEA)
  - 周线/月线: 按ISO周/自然月取最后交易日收盘算MACD, 状态对齐到周期最后交易日后ffill(无前视)
  - 顶部预警: 标准MACD(12,26,9) DIF 的250日分位>=80 且 灵敏死叉
  - 波段买点: 灵敏金叉 且 周线DIF>DEA(周线多头)
  - DIF 归一化 = DIF/close*100, 使日/周/月可同轴对比

用法:
  python publish_macd_wave.py [--out path] [--keep 1200]
默认输出: data/radar/macd_wave.json
"""
import json, os, sys, time, urllib.request
from collections import OrderedDict
from datetime import date

FAST, SLOW, SIG = 6, 13, 5
STD_FAST, STD_SLOW, STD_SIG = 12, 26, 9
RPW = 250
KEEP = 1200

INDEXES = [
    ("kc50", "科创50", "sh000688"),
    ("cyb", "创业板指", "sz399006"),
    ("hs300", "沪深300", "sh000300"),
]


def fetch_daily(symbol, retries=3):
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen=5000")
    last = None
    for k in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            arr = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if not arr:
                raise RuntimeError("empty")
            return [x["day"] for x in arr], [float(x["close"]) for x in arr]
        except Exception as e:
            last = e
            time.sleep(2 * (k + 1))
    raise last


def ema(xs, span):
    a = 2.0 / (span + 1)
    out = []; prev = xs[0]
    for x in xs:
        prev = a * x + (1 - a) * prev
        out.append(prev)
    return out


def macd(close, fast, slow, sig):
    ef = ema(close, fast); es = ema(close, slow)
    dif = [f - s for f, s in zip(ef, es)]
    dea = ema(dif, sig)
    hist = [2 * (d - e) for d, e in zip(dif, dea)]
    return dif, dea, hist


def cross(dif, dea):
    gold = [0] * len(dif); dead = [0] * len(dif)
    for i in range(1, len(dif)):
        if dif[i-1] <= dea[i-1] and dif[i] > dea[i]: gold[i] = 1
        if dif[i-1] >= dea[i-1] and dif[i] < dea[i]: dead[i] = 1
    return gold, dead


def rolling_pct(xs, w=RPW):
    out = [None] * len(xs)
    for i in range(w, len(xs)):
        win = xs[i-w:i]
        out[i] = sum(1 for v in win if v < xs[i]) / len(win) * 100
    return out


def period_ffill(dates, close, mode, fast, slow, sig):
    """按周/月取最后交易日, 算MACD, 对齐到周期最后交易日后ffill回日线(无前视)"""
    groups = OrderedDict()
    for d, c in zip(dates, close):
        dt = date.fromisoformat(d[:10])
        key = f"{dt.isocalendar()[0]}-W{dt.isocalendar()[1]:02d}" if mode == "W" else f"{dt.year}-{dt.month:02d}"
        groups[key] = (d, c)
    pdates = [v[0] for v in groups.values()]
    pclose = [v[1] for v in groups.values()]
    dif, dea, _ = macd(pclose, fast, slow, sig)
    pos = {d: i for i, d in enumerate(dates)}
    od = [None] * len(dates); oe = [None] * len(dates)
    for i, pd_ in enumerate(pdates):
        j = pos[pd_]
        od[j] = dif[i]; oe[j] = dea[i]
    last = None
    for i in range(len(dates)):
        if od[i] is not None:
            last = (od[i], oe[i])
        elif last:
            od[i], oe[i] = last
    return od, oe


def r(v, d=3):
    return round(v, d) if isinstance(v, (int, float)) else None


def build_index(key, name, symbol, keep):
    dates, close = fetch_daily(symbol)
    n = len(close)
    dif, dea, hist = macd(close, FAST, SLOW, SIG)
    gold, dead = cross(dif, dea)
    sdif, _, _ = macd(close, STD_FAST, STD_SLOW, STD_SIG)
    sdp = rolling_pct(sdif)
    wdif, wdea = period_ffill(dates, close, "W", FAST, SLOW, SIG)
    mdif, mdea = period_ffill(dates, close, "M", FAST, SLOW, SIG)

    # 归一化DIF(占收盘价%), 三周期同轴可比
    def norm(arr):
        return [r(a / c * 100, 3) if (a is not None and c > 0) else None for a, c in zip(arr, close)]

    # 60日均线 + 乖离率(bias60): 用于过滤"追高买点"
    # 回测结论: 科创50是均值回归市场, 金叉买在阶段高点会追涨杀跌;
    #           bias60<8 过滤后胜率41.9%->56%, 样本外53.8%/均收益+3.18%(稳健)
    #           创业板是动量市场, 追高反而继续涨, 不设bias限制
    ma60 = []
    csum = 0.0
    for i in range(n):
        csum += close[i]
        if i >= 60: csum -= close[i-60]
        ma60.append(csum / min(i+1, 60) if min(i+1, 60) > 0 else close[i])
    def bias_at(i):
        return (close[i] / ma60[i] - 1) * 100 if ma60[i] > 0 else 0.0
    # 是否启用不追高过滤: 科创50/沪深300启用, 创业板不启用(动量)
    no_chase = key in ("kc50", "hs300")
    BIAS_MAX = 8.0

    buy, sell = [], []
    for i in range(n):
        w_bull = wdif[i] is not None and wdea[i] is not None and wdif[i] > wdea[i]
        b60 = bias_at(i)
        chase_ok = (not no_chase) or (b60 < BIAS_MAX)
        if gold[i] and w_bull and chase_ok:
            tag = ("周线多头·金叉" if not no_chase else
                   ("低位金叉·不追高" if b60 < 4 else "金叉·位置偏高"))
            buy.append({"i": i, "d": dates[i], "p": r(close[i], 2),
                        "b": r(b60, 1), "tag": tag})
        if dead[i]:
            top = sdp[i] is not None and sdp[i] >= 80
            sell.append({"i": i, "d": dates[i], "p": r(close[i], 2),
                         "b": r(b60, 1), "tag": "顶部预警·死叉" if top else "死叉"})

    s = max(0, n - keep)
    last = n - 1
    state = {
        "date": dates[last], "close": r(close[last], 2),
        "d_dif": r(dif[last]), "d_dea": r(dea[last]), "d_hist": r(hist[last]),
        "w_bull": bool(wdif[last] is not None and wdea[last] is not None and wdif[last] > wdea[last]),
        "m_bull": bool(mdif[last] is not None and mdea[last] is not None and mdif[last] > mdea[last]),
        "d_dif_pct": r(sdp[last], 1),
        "bias60": r(bias_at(last), 1),
    }
    # 信号状态文字
    if state["d_hist"] is not None:
        if state["d_hist"] > 0 and state["w_bull"]:
            sig_text = "日线红柱+周线多头 · 波段持股区"
        elif state["d_hist"] < 0 and not state["w_bull"]:
            sig_text = "日线绿柱+周线转弱 · 波段观望/减仓区"
        elif state["d_hist"] > 0:
            sig_text = "日线红柱 · 短线反弹(周线未确认)"
        else:
            sig_text = "日线绿柱 · 回调中(周线仍多头)"
    else:
        sig_text = "数据不足"
    state["signal"] = sig_text

    return {
        "name": name,
        "dates": dates[s:],
        "close": [r(x, 2) for x in close[s:]],
        "d_dif": [r(x) for x in dif[s:]], "d_dea": [r(x) for x in dea[s:]],
        "d_hist": [r(x) for x in hist[s:]],
        "w_dif_n": norm(wdif)[s:], "w_dea_n": norm(wdea)[s:],
        "m_dif_n": norm(mdif)[s:], "m_dea_n": norm(mdea)[s:],
        "d_dif_n": norm(dif)[s:], "d_dea_n": norm(dea)[s:],
        "dif_pct": [r(x, 1) for x in sdp[s:]],
        "bias60": [r(bias_at(i), 1) for i in range(s, n)],
        "gold": gold[s:], "dead": dead[s:],
        "buy": [x for x in buy if x["i"] >= s],
        "sell": [x for x in sell if x["i"] >= s],
        "no_chase": no_chase, "bias_max": BIAS_MAX,
        "state": state,
    }


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--keep", type=int, default=KEEP)
    args = ap.parse_args()

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_path = args.out or os.path.join(root, "data", "radar", "macd_wave.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    out = {
        "meta": {
            "generated": time.strftime("%Y-%m-%d %H:%M"),
            "params": {"fast": FAST, "slow": SLOW, "signal": SIG,
                       "std": [STD_FAST, STD_SLOW, STD_SIG], "rpw": RPW},
            "source": "sina index daily (sh000688/sz399006/sh000300)",
            "buy_rule": "科创50/沪深300: 日线灵敏金叉+周线DIF>DEA+不追高(bias60<8%); 创业板: 金叉+周线多头(动量市场不设bias限制)",
            "sell_rule": "日线灵敏死叉; 标准MACD DIF分位>=80标注顶部预警",
            "improve_note": "不追高过滤: 科创50胜率41.9%->56%, 样本外53.8%/均收益+3.18%(vs基线样本外36.4%/+0.75%); 死叉卖出为最优卖出方式",
            "disclaimer": "历史统计, 不构成投资建议。波段信号仅作提示, 需结合趋势与仓位管理。",
        },
        "indices": {},
    }
    for key, name, sym in INDEXES:
        try:
            d = build_index(key, name, sym, args.keep)
            out["indices"][key] = d
            print(f"{name}: {d['dates'][0]}~{d['dates'][-1]} {len(d['dates'])}根 "
                  f"买点{len(d['buy'])} 卖点{len(d['sell'])} 现况[{d['state']['signal']}]")
        except Exception as e:
            print(f"{name} FAILED: {repr(e)[:160]}", file=sys.stderr)
    if not out["indices"]:
        raise RuntimeError("所有指数拉取失败, 拒绝写出空文件")
    json.dump(out, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    print(f"[saved] {out_path} {os.path.getsize(out_path)//1024}KB")


if __name__ == "__main__":
    main()
