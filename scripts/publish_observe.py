# -*- coding: utf-8 -*-
"""生成 APP 用的精简"大盘顶底观察点 + 沪深300K线"数据。

输入: data/radar/snapshot.json (仓库每日更新) + 新浪沪深300日线
输出: data/radar/observe.json (~700KB, 供 APP WebView 拉取)

口径与本地回测一致:
- 500日滚动历史分位, <=10% 极值低, >=90% 极值高, 60日冷却期去重
- 共振分 = 7个方向稳定指标等权分位均值, >=75 看多, <=25 看空
- 收益 T->T+h 沪深300收盘价, 超额减去全样本基准
无前视: 分位只用当日及之前数据。
"""
import json, os, sys, time, urllib.request

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAP = os.path.join(ROOT, 'data', 'radar', 'snapshot.json')
OUT = os.path.join(ROOT, 'data', 'radar', 'observe.json')

H = [20, 60, 120]
WINDOW, LO, HI, COOL = 500, 10.0, 90.0, 60

INDICATORS = [
    ('erp','股债利差ERP','high','ERP=1/PE−国债收益率；越高越便宜'),
    ('hs300_pe','沪深300 PE','low','PE越低越便宜'),
    ('hs300_pb','沪深300 PB','low','PB越低越便宜'),
    ('turnover','换手率','low','地量见地价'),
    ('amount_floatcap','成交额/流通市值','low','量能占比，越低越冷'),
    ('margin_ratio','融资余额占比','low','杠杆密度，越低越冷'),
    ('adv_pct_5d','上涨家数占比','low','广度，越低越超卖'),
    ('above_ma60','站上60日线比例','low','趋势宽度，越低越超卖'),
    ('nh_nl','新高−新低家数','low','宽度差，越低越恐慌'),
    ('trin_30d','阿姆士TRIN','high','口径依数据源，>1常判超卖'),
    ('bias_yearline','年线乖离率','low','越负越偏离年线'),
    ('vol20','20日波动率','other','恐慌高波 vs 低波'),
    ('pcr_5d','期权PCR','high','越高越恐慌'),
    ('limit_net','涨跌停净额','other','方向不定'),
    ('net_increase_20w','股东户数20周增','other','散户进场程度'),
    ('holder_net','股东户数净增','other','方向不定'),
    ('breadth_ema5','广度EMA5','low','宽度平滑，越低越超卖'),
]

# 共振成员(与回测一致: IC20/IC60同号且|IC60|>=0.05)
RES_MEMBERS = ['margin_ratio','adv_pct_5d','above_ma60','trin_30d','bias_yearline','vol20','pcr_5d']
# 各成员归一方向: +1=分位越高越看多, -1=越低越看多(用100-分位)
RES_SIGN = {'margin_ratio':-1,'adv_pct_5d':-1,'above_ma60':-1,'trin_30d':1,
            'bias_yearline':-1,'vol20':1,'pcr_5d':1}


def fetch_kline():
    """新浪沪深300日线 OHLCV。失败时回退到仓库 snapshot 的 hs300 收盘价(构造平值OHLC)。"""
    url = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
           'CN_MarketData.getKLineData?symbol=sh000300&scale=240&ma=no&datalen=4000')
    try:
        req = urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0'})
        arr = json.loads(urllib.request.urlopen(req, timeout=30).read())
        out = {}
        for x in arr:
            out[x['day']] = [float(x['open']), float(x['close']), float(x['low']),
                             float(x['high']), float(x['volume'])]
        print('K线新浪', len(out), '条', min(out), '~', max(out))
        return out
    except Exception as e:
        print('K线新浪失败', repr(e)[:120], '-> 回退收盘价', file=sys.stderr)
        return {}


def rolling_pct(arr, n, window=WINDOW):
    out = np.full(n, np.nan)
    for i in range(window, n):
        v = arr[i]
        if np.isnan(v):
            continue
        w = arr[i-window+1:i+1]; w = w[~np.isnan(w)]
        if len(w) < window*0.8:
            continue
        out[i] = np.mean(w <= v)*100
    return out


def pick(pct, n, side):
    mask = (pct <= LO) if side == 'low' else (pct >= HI)
    sel, last = [], -10**6
    for i in range(n):
        if mask[i] and np.isfinite(pct[i]) and i-last >= COOL:
            sel.append(i); last = i
    return sel


def main():
    snap = json.load(open(SNAP, encoding='utf-8'))
    DATES = snap['indicator_daily']['dates']
    VALS = snap['indicator_daily']['values']
    dpos = {d:i for i,d in enumerate(DATES)}
    kraw = fetch_kline()

    # 对齐: 用snapshot日期轴, K线优先新浪, 否则用series里的hs300收盘价
    series_hs = {r['date']: r.get('hs300') for r in snap.get('series', []) if isinstance(r, dict)}
    IDX, kline = [], []
    for d in DATES:
        if d in kraw:
            o,c,l,h,v = kraw[d]
        elif d in series_hs and series_hs[d]:
            c = float(series_hs[d]); o=c; l=c; h=c; v=0
        else:
            continue
        IDX.append(d); kline.append([d, o, c, l, h, v])
    n = len(IDX)
    close = np.array([x[2] for x in kline], float)
    print('对齐', n, '天', IDX[0], '~', IDX[-1])
    if n < WINDOW + 100:
        raise RuntimeError('对齐天数不足, 拒绝生成')

    RETS = {}
    for h in H:
        r = np.full(n, np.nan); r[:n-h] = close[h:]/close[:n-h] - 1
        RETS[h] = r
    BASEL = {h: float(np.nanmean(RETS[h]))*100 for h in H}

    signals = []
    pct_cache = {}
    for key, name, direction, desc in INDICATORS:
        raw = VALS.get(key)
        if not raw:
            continue
        arr = np.array([raw[dpos[d]] if dpos.get(d) is not None and raw[dpos[d]] is not None
                        else np.nan for d in IDX], float)
        pct = rolling_pct(arr, n); pct_cache[key] = pct
        for side in ['low','high']:
            for i in pick(pct, n, side):
                signals.append({
                    'd':IDX[i], 'k':key, 'n':name, 's':side,
                    'v':round(float(arr[i]),4) if np.isfinite(arr[i]) else None,
                    'p':round(float(pct[i]),1),
                    'r20':round(float(RETS[20][i])*100,2) if np.isfinite(RETS[20][i]) else None,
                    'r60':round(float(RETS[60][i])*100,2) if np.isfinite(RETS[60][i]) else None,
                    'r120':round(float(RETS[120][i])*100,2) if np.isfinite(RETS[120][i]) else None,
                    'e60':round(float(RETS[60][i])*100-BASEL[60],2) if np.isfinite(RETS[60][i]) else None,
                })
    signals.sort(key=lambda x:(x['d'], x['k']))
    print('信号点', len(signals))

    # 共振
    comp = np.zeros(n); cnt = 0
    for key in RES_MEMBERS:
        p = pct_cache.get(key)
        if p is None: continue
        s = p if RES_SIGN[key] > 0 else (100-p)
        comp += np.nan_to_num(s, nan=50.0); cnt += 1
    comp /= max(cnt,1)
    resonance = []
    for side, mask in [('hot', comp>=75), ('cold', comp<=25)]:
        sel, last = [], -10**6
        for i in range(n):
            if mask[i] and np.isfinite(comp[i]) and i-last >= COOL:
                sel.append(i); last = i
        for i in sel:
            resonance.append({
                'd':IDX[i], 's':side, 'n':'多指标共振', 'k':'res', 'p':round(float(comp[i]),1),
                'r20':round(float(RETS[20][i])*100,2) if np.isfinite(RETS[20][i]) else None,
                'r60':round(float(RETS[60][i])*100,2) if np.isfinite(RETS[60][i]) else None,
                'r120':round(float(RETS[120][i])*100,2) if np.isfinite(RETS[120][i]) else None,
                'e60':round(float(RETS[60][i])*100-BASEL[60],2) if np.isfinite(RETS[60][i]) else None,
            })
    resonance.sort(key=lambda x:x['d'])
    print('共振点', len(resonance))

    # 事件曲线(信号后0~60日平均累计超额)
    curves = {}
    for key, name, direction, desc in INDICATORS:
        if key not in pct_cache: continue
        for side in ['low','high']:
            sel = pick(pct_cache[key], n, side)
            path = []
            for t in range(0, 61, 5):
                vals = [(close[i+t]/close[i]-1)*100 - (BASEL[60]/60)*t
                        for i in sel if i+t < n]
                path.append(round(float(np.mean(vals)),2) if vals else None)
            curves[key+'_'+side] = {'name':name,'side':side,'n':len(sel),'path':path}
    for side, mask in [('hot',comp>=75),('cold',comp<=25)]:
        sel,last=[],-10**6
        for i in range(n):
            if mask[i] and np.isfinite(comp[i]) and i-last>=COOL:
                sel.append(i); last=i
        path=[]
        for t in range(0,61,5):
            vals=[(close[i+t]/close[i]-1)*100-(BASEL[60]/60)*t for i in sel if i+t<n]
            path.append(round(float(np.mean(vals)),2) if vals else None)
        curves['res_'+side] = {'name':'多指标共振','side':side,'n':len(sel),'path':path}

    # 分位序列(供副图; 量化到整数0.1以压缩)
    pct_out = {k:[round(float(x),1) if np.isfinite(x) else None for x in p]
               for k,p in pct_cache.items()}

    out = {
        'meta': {
            'generated': time.strftime('%Y-%m-%d %H:%M'),
            'range': f'{IDX[0]}~{IDX[-1]}', 'days': n,
            'latest': IDX[-1], 'window':WINDOW, 'pct_lo':LO, 'pct_hi':HI, 'cooldown':COOL,
            'baseline':{str(h):round(BASEL[h],2) for h in H},
            'res_members':RES_MEMBERS,
            'source':'open-stock-data/radar + sina sh000300',
            'disclaimer':'历史统计，不构成投资建议。',
        },
        'kline': kline,
        'indicators':[{'k':k,'n':nm,'d':dr,'desc':de} for k,nm,dr,de in INDICATORS if k in pct_cache],
        'signals':signals,
        'resonance':resonance,
        'curves':curves,
        'pct':pct_out,
    }
    json.dump(out, open(OUT,'w',encoding='utf-8'), ensure_ascii=False, separators=(',',':'))
    sz = os.path.getsize(OUT)
    print('written', OUT, sz//1024, 'KB', 'latest=', IDX[-1])


if __name__ == '__main__':
    main()
