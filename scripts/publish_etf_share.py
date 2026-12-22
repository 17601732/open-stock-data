# -*- coding: utf-8 -*-
"""
ETF份额汇总 × 指数对比数据发布 —— 供 APP 折线图每日更新
================================================================
零第三方依赖(纯标准库), 本地生成兜底 / GitHub Actions 云端每日跑同一脚本.

数据源:
- ETF份额: 非凸科技 v1 免费接口(日频, 2021-12 至今, 沪深均覆盖, 无需 key)
  GET https://market.ft.tech/gateway/api/v1/market/data/fund/fund-share
- 指数日线: 新浪 CN_MarketDataService (2020 至今)

口径:
- 每个指数选取跟踪该指数的主流 ETF(按名称精确核对, 剔除跟踪指数不符的品种)
- 份额汇总 = 当日各成分 ETF 份额之和(亿份)
- 归一化以起点=100; 记录当日有效ETF数; 20日份额变化(亿份)

用法:
  python publish_etf_share.py [--out path] [--keep 1200]
默认输出: data/radar/etf_share.json
"""
import json, os, sys, time, urllib.request, urllib.parse, re
from datetime import datetime

START = 20211231
END = 20261216
KEEP = 1200

# 精确分组: 仅纳入真正跟踪对应指数的 ETF
GROUPS = {
    "cyb": {
        "name": "创业板指", "index": "399006", "sym": "sz399006",
        "etfs": {
            "159915": "易方达创业板ETF", "159952": "广发创业板ETF", "159908": "博时创业板ETF",
            "159958": "创业板ETF工银", "159971": "富国创业板ETF", "159964": "平安创业板ETF",
            "159810": "浦银创业板ETF", "159821": "中银创业板ETF", "159808": "融通创业板ETF",
        },
    },
    "kc50": {
        "name": "科创50", "index": "000688", "sym": "sh000688",
        "etfs": {
            "588000": "华夏科创50ETF", "588080": "易方达科创50ETF", "588090": "华泰柏瑞科创50ETF",
            "588150": "南方科创50ETF", "588180": "国联安科创50ETF",
        },
    },
    "hs300": {
        "name": "沪深300", "index": "000300", "sym": "sh000300",
        "etfs": {
            "510300": "华泰柏瑞300ETF", "510310": "易方达300ETF", "510330": "华夏300ETF",
            "510350": "工银300ETF", "510360": "广发300ETF", "510380": "国寿300ETF",
            "510390": "平安300ETF", "159919": "嘉实300ETF", "159925": "南方300ETF",
            "515130": "博时300ETF",
        },
    },
    "sz50": {
        "name": "上证50", "index": "000016", "sym": "sh000016",
        "etfs": {
            "510050": "华夏50ETF", "510100": "易方达50ETF", "510710": "博时50ETF", "510800": "建信50ETF",
        },
    },
    "zz500": {
        "name": "中证500", "index": "000905", "sym": "sh000905",
        "etfs": {
            "510500": "南方500ETF", "510510": "广发500ETF", "510580": "易方达500ETF",
            "510590": "平安500ETF", "159922": "嘉实500ETF", "159982": "中证500ETF",
        },
    },
    "zz1000": {
        "name": "中证1000", "index": "000852", "sym": "sh000852",
        "etfs": {
            "512100": "南方1000ETF", "560010": "广发1000ETF", "560110": "汇添富1000ETF",
            "159845": "华夏1000ETF", "159629": "富国1000ETF",
        },
    },
    "sccy50": {
        "name": "科创创业50(双创50)", "index": "931643", "sym": "sz399673",
        "note": "指数用创业板50(399673)近似展示; 份额为科创创业50主题ETF",
        "etfs": {
            "159781": "易方达双创50ETF", "159780": "南方双创50ETF", "159782": "双创50ETF",
            "588380": "富国双创50ETF", "588400": "嘉实双创50ETF",
        },
    },
}

FT_BASE = "https://market.ft.tech/gateway/api/v1/market/data/fund/fund-share"


def http_get(url, headers=None, timeout=25, retries=4):
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if headers:
        h.update(headers)
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
        except Exception as e:
            last = e
            time.sleep(0.8 * (i + 1))
    raise last


def fetch_etf_share(code):
    rows, page, total_pages = [], 1, 1
    while page <= total_pages:
        p = {"fund_code": code, "stati_perd": "日", "start_date": START,
             "end_date": END, "page": page, "page_size": 200}
        url = FT_BASE + "?" + urllib.parse.urlencode(p)
        d = json.loads(http_get(url))
        dd = d.get("data") or {}
        items = dd.get("items") or []
        total_pages = dd.get("total_pages") or 1
        for it in items:
            ts = str(it.get("trade_date") or "")
            if len(ts) != 8:
                continue
            try:
                sh = float(it.get("fund_share"))
            except (TypeError, ValueError):
                continue
            rows.append({"d": f"{ts[:4]}-{ts[4:6]}-{ts[6:]}", "sh": sh})
        page += 1
        time.sleep(0.15)
    rows.sort(key=lambda x: x["d"])
    return rows


def fetch_index(sym):
    url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x/CN_MarketDataService.getKLineData"
           f"?symbol={sym}&scale=240&ma=no&datalen=1800")
    raw = http_get(url, headers={"Referer": "https://finance.sina.com.cn"})
    m = re.search(r"\((\[.*\])\)", raw, re.S)
    if not m:
        raise RuntimeError(f"无法解析指数 {sym}")
    rows = []
    for it in json.loads(m.group(1)):
        d = it.get("day", "")[:10]
        try:
            rows.append({"d": d, "c": round(float(it.get("close")), 3)})
        except (TypeError, ValueError):
            pass
    rows.sort(key=lambda x: x["d"])
    return rows


def norm(vals):
    out, first = [], None
    for v in vals:
        if v is None:
            out.append(None); continue
        if first is None:
            first = v
        out.append(round(v / first * 100, 2) if first else None)
    return out


def r(v, d=2):
    return round(v, d) if isinstance(v, (int, float)) else None


def build_group(gkey, g, keep):
    share_rows = {}
    for code in g["etfs"]:
        share_rows[code] = {x["d"]: x["sh"] for x in fetch_etf_share(code)}
    idx_map = {x["d"]: x["c"] for x in fetch_index(g["sym"])}
    s0 = str(START)
    d0 = f"{s0[:4]}-{s0[4:6]}-{s0[6:]}"
    all_dates = sorted(set().union(*[set(v) for v in share_rows.values()]) if share_rows else set())
    dates = [d for d in all_dates if d in idx_map and d >= d0]

    total, cnt, ic = [], [], []
    for d in dates:
        vals = [share_rows[c][d] for c in share_rows if d in share_rows[c]]
        total.append(r(sum(vals) / 1e8) if vals else None)
        cnt.append(len(vals))
        ic.append(idx_map[d])
    chg20 = []
    for i in range(len(total)):
        chg20.append(r(total[i] - total[i - 20]) if i >= 20 and total[i] is not None and total[i - 20] is not None else None)

    s = max(0, len(dates) - keep)
    sl = lambda a: a[s:]
    return {
        "name": g["name"], "index_code": g["index"], "index_sym": g["sym"],
        "note": g.get("note", ""),
        "etfs": [{"code": c, "name": n} for c, n in g["etfs"].items()],
        "dates": sl(dates), "index_close": sl(ic), "index_norm": sl(norm(ic)),
        "total_shares": sl(total), "shares_norm": sl(norm(total)),
        "shares_chg20": sl(chg20), "etf_count": sl(cnt),
    }


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--keep", type=int, default=KEEP)
    args = ap.parse_args()

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_path = args.out or os.path.join(root, "data", "radar", "etf_share.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    out = {
        "meta": {
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "source": "ETF份额=非凸科技v1免费接口; 指数=新浪日线",
            "share_unit": "亿份",
            "note": "份额汇总=当日各成分ETF份额之和; 归一化以各自起点=100; 20日份额变化为亿份",
            "disclaimer": "历史数据, 仅供研究, 不构成投资建议。",
        },
        "groups": {},
    }
    for gkey, g in GROUPS.items():
        try:
            d = build_group(gkey, g, args.keep)
            out["groups"][gkey] = d
            print(f"{g['name']}: {d['dates'][0]}~{d['dates'][-1]} {len(d['dates'])}日 "
                  f"份额 {d['total_shares'][0]}~{d['total_shares'][-1]}亿份", flush=True)
        except Exception as e:
            print(f"{g['name']} FAILED: {repr(e)[:160]}", file=sys.stderr, flush=True)
    if not out["groups"]:
        raise RuntimeError("所有指数拉取失败, 拒绝写出空文件")
    json.dump(out, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    print(f"[saved] {out_path} {os.path.getsize(out_path)//1024}KB", flush=True)


if __name__ == "__main__":
    main()
