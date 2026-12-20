#!/usr/bin/env python3
"""趋势线扫流动性 + 4H突破回踩 监控 (Bitget USDT永续 -> Telegram)

逻辑(全部只用已收盘K线):
  1. 日线大趋势(前提): 日线存在完好的下降趋势线(收盘从未站上),
     线跨度>=D_MIN_SPAN天, 现价自近D_LOOKBACK天高点回落>=D_MIN_DROP, 且价格仍在日线下方(容差D_TOL)
  2. 4H扫损: 突破前出现前低扫损(下影刺破前低后收回)
  3. 4H突破: 完好的4H下降趋势线(跨度>=MIN_SPAN根)被收盘突破, 突破时锁定这条线
  4. 回踩: 价格回踩锁定的线, 线上收阳企稳 -> BUY 警报

用法:
  python scanner.py                 正常扫描并推送
  python scanner.py --test          发一条测试消息
  python scanner.py --history 60    只打印最近60根4H内的信号(核对用, 不推送)
  python scanner.py --history 60 --chart   同时把信号图保存为png
"""
import os
import sys
import json
import bisect
import tempfile
import time
from datetime import datetime, timezone, timedelta

import requests

BITGET = "https://api.bitget.com"
PRODUCT = "USDT-FUTURES"
DAY = 86400000
BAR_MS = {"4H": 4 * 3600000, "1Dutc": DAY}

# ───────── 参数 (可用环境变量覆盖) ─────────
PIV_L = int(os.getenv("PIV_L", "5"))            # 4H pivot 左右K线数
PIV_D = int(os.getenv("PIV_D", "3"))            # 日线 pivot 左右K线数
USE_DAILY = os.getenv("USE_DAILY", "0") == "1"  # 额外要求近期日线扫掠(影线刺破收回), 默认关
D_DAYS = int(os.getenv("D_DAYS", "30"))         # 日线扫掠有效天数
USE_LOWSW = os.getenv("USE_LOWSW", "1") == "1"  # 要求突破前有前低扫损
SWING_N = int(os.getenv("SWING_N", "20"))
LOWSW_WIN = int(os.getenv("LOWSW_WIN", "30"))
BRK_BUF = float(os.getenv("BRK_BUF", "0.1"))    # 突破缓冲 ATR倍数
RET_TOL = float(os.getenv("RET_TOL", "0.3"))    # 回踩容差 ATR倍数
MAX_WAIT = int(os.getenv("MAX_WAIT", "20"))     # 突破后最多等几根K线回踩
SL_ATR = float(os.getenv("SL_ATR", "0.5"))
RR1 = float(os.getenv("RR1", "1.0"))
RR2 = float(os.getenv("RR2", "3.0"))
MIN_SPAN = int(os.getenv("MIN_SPAN", "12"))       # 4H趋势线两个高点至少相隔N根
D_MIN_SPAN = int(os.getenv("D_MIN_SPAN", "10"))  # 日线趋势线两个高点至少相隔N天
D_LOOKBACK = int(os.getenv("D_LOOKBACK", "120"))  # 日线大趋势回看天数
D_MIN_DROP = float(os.getenv("D_MIN_DROP", "0.25"))  # 现价自近N天高点至少回落25%
D_TOL = float(os.getenv("D_TOL", "0.05"))        # 突破时价格不超过日线上方5%
LOOKBACK_BARS = 3                               # 检查最近N根已收盘4H, 防漏跑
NOTIFY_BREAKOUT = os.getenv("NOTIFY_BREAKOUT", "1") == "1"

TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
MIN_VOL = float(os.getenv("MIN_VOL", "500000"))   # ALL模式: 24h成交额(USDT)下限
SKIP = {"BTCUSDT", "ETHUSDT", "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDEUSDT", "DAIUSDT"}
STATE_FILE = "state.json"
SYMBOLS_FILE = "symbols.txt"


# ───────── 数据 ─────────
def http_get(url, params, tries=3):
    for k in range(tries):
        try:
            r = requests.get(url, params=params, timeout=15)
            if r.status_code == 429:
                time.sleep(1.5 * (k + 1))
                continue
            return r.json()
        except Exception as e:
            if k == tries - 1:
                print(f"请求失败 {params}: {e}")
            time.sleep(1)
    return None


def fetch(inst, bar, limit=300):
    """Bitget v2 合约K线, 返回已收盘K线 [(ts,o,h,l,c)] 升序"""
    j = http_get(f"{BITGET}/api/v2/mix/market/candles",
                 dict(symbol=inst, productType=PRODUCT, granularity=bar, limit=limit))
    if not j or j.get("code") != "00000":
        return []
    # [ts, o, h, l, c, baseVol, quoteVol]
    rows = sorted((int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]))
                  for x in j["data"])
    period = BAR_MS[bar]
    now = int(time.time() * 1000)
    return [r for r in rows if r[0] + period <= now]   # 丢掉未收盘的最后一根


def load_symbols():
    syms, excl = [], set()
    if os.path.exists(SYMBOLS_FILE):
        for line in open(SYMBOLS_FILE, encoding="utf-8"):
            x = line.split("#")[0].strip()
            if not x:
                continue
            if x.startswith("-"):
                excl.add(x[1:].strip().upper())
            elif x.upper().startswith("ALL"):
                n = int(x.split(":")[1]) if ":" in x else 100
                syms += top_swaps(n)
            else:
                syms.append(x)
    return [x for x in dict.fromkeys(syms) if x.upper() not in excl]


def top_swaps(n):
    j = http_get(f"{BITGET}/api/v2/mix/market/tickers", dict(productType=PRODUCT))
    if not j or j.get("code") != "00000":
        return []
    arr = []
    for t in j["data"]:
        try:
            v = float(t.get("usdtVolume") or t.get("quoteVolume") or 0)
            if v >= MIN_VOL and t["symbol"] not in SKIP:
                arr.append((v, t["symbol"]))
        except Exception:
            pass
    arr.sort(reverse=True)
    return [x[1] for x in arr[:n]]


# ───────── 指标 ─────────
def atr_series(h, l, c, n=14):
    out = [None] * len(c)
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
                          for i in range(1, len(c))]
    if len(c) < n:
        return out
    a = sum(tr[:n]) / n
    out[n - 1] = a
    for i in range(n, len(c)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def trend_series(h, ln):
    """递降 pivot high 连线. 返回 (每根K线的线值, 每根K线的(p2,i2,slope,p1,i1))"""
    n = len(h)
    line = [None] * n
    state = [None] * n
    p1 = i1 = p2 = i2 = None
    for i in range(n):
        j = i - ln
        if j - ln >= 0 and h[j] >= max(h[j - ln:j]) and h[j] > max(h[j + 1:i + 1]):  # 等高时取最后一根, 避免重复pivot
            ph = h[j]
            if p2 is not None and ph < p2:
                p1, i1 = p2, i2
            else:
                p1 = i1 = None
            p2, i2 = ph, j
        slope = None
        if p1 is not None:
            s_ = (p2 - p1) / (i2 - i1)
            if s_ < 0:
                slope = s_
                line[i] = p2 + s_ * (i - i2)
        state[i] = (p2, i2, slope, p1, i1)
    return line, state


# ───────── 核心逻辑 ─────────
def analyze(inst):
    k4 = fetch(inst, "4H", 300)
    kd = fetch(inst, "1Dutc", 300)
    if len(k4) < 100 or len(kd) < 40:
        return None
    ts = [x[0] for x in k4]
    o = [x[1] for x in k4]
    h = [x[2] for x in k4]
    l = [x[3] for x in k4]
    c = [x[4] for x in k4]
    n = len(c)

    dts = [x[0] for x in kd]
    dh = [x[2] for x in kd]
    dc = [x[4] for x in kd]
    dline, dstate = trend_series(dh, PIV_D)
    # 日线扫掠(可选过滤/图上标记): 影线刺破日线趋势线, 收盘回到线下
    d_sweeps = [dts[i] + DAY for i in range(len(kd))
                if dline[i] is not None and dh[i] > dline[i] and dc[i] < dline[i]]

    def daily_ctx(t):
        """日线是否处于大下降趋势. 是 -> (线参数, 此刻线值, 跨度天, 回落比例); 否 -> None"""
        d = (t - dts[0]) // DAY
        k = min(d - 1, len(kd) - 1)            # 只用已收盘日线
        if k < 0:
            return None
        p2, i2, sl, p1, i1 = dstate[k]
        if sl is None or i2 - i1 < D_MIN_SPAN:
            return None
        for j in range(i1, k + 1):              # 线必须完好: 日线收盘从未站上
            if dc[j] > p2 + sl * (j - i2):
                return None
        hi = max(dh[max(0, k - D_LOOKBACK):k + 1])      # 近N天高点
        drop = (hi - dc[k]) / hi
        if drop < D_MIN_DROP:
            return None
        return (p2, i2, sl, p1, i1), p2 + sl * (d - i2), i2 - i1, drop

    def dline_at(dln, t):
        return dln[0] + dln[2] * ((t - dts[0]) // DAY - dln[1])

    l4, l4state = trend_series(h, PIV_L)
    at = atr_series(h, l, c)

    events = []
    state = 0
    brk_i = None
    frozen = None
    dctx = None
    last_low_sw = None
    low_sw = []
    for i in range(1, n):
        if i >= SWING_N:
            sl_ = min(l[i - SWING_N:i])
            if l[i] < sl_ and c[i] > sl_:
                last_low_sw = i
                low_sw.append(i)
        if at[i] is None:
            continue
        a = at[i]

        if state == 0:
            if l4[i - 1] is None:
                continue
            p2, i2, sl, p1, i1 = l4state[i - 1]   # 突破前一根时存在的线
            line = p2 + sl * (i - i2)
            if not (c[i] > line + a * BRK_BUF and c[i - 1] <= l4[i - 1]):
                continue
            if i2 - i1 < MIN_SPAN:
                continue
            if any(c[j] > p2 + sl * (j - i2) for j in range(i1, i)):
                continue                           # 线不完好(之前收盘穿过)
            ctx = daily_ctx(ts[i])                 # 前提: 日线在大下降趋势里
            if ctx is None or c[i] > ctx[1] * (1 + D_TOL):
                continue
            if USE_DAILY and not any(e_ <= ts[i] and ts[i] - e_ <= D_DAYS * DAY
                                     for e_ in d_sweeps):
                continue
            if USE_LOWSW and not (last_low_sw is not None and i - last_low_sw <= LOWSW_WIN):
                continue
            state, brk_i = 1, i
            frozen, dctx = (p2, i2, sl, p1, i1), ctx
            events.append(dict(type="brk", i=i, ts=ts[i], price=c[i], l4=line,
                               ld=dline_at(ctx[0], ts[i]), ln=frozen, dln=ctx[0],
                               span=i2 - i1, dspan=ctx[2], ddrop=ctx[3]))
        else:
            waited = i - brk_i
            p2, i2, sl, p1, i1 = frozen
            line = p2 + sl * (i - i2)
            if c[i] < line - a * BRK_BUF or waited > MAX_WAIT:
                state = 0
            elif waited >= 1 and l[i] <= line + a * RET_TOL and c[i] > line and c[i] > o[i]:
                sl_p = min(l[i], line) - a * SL_ATR
                risk = c[i] - sl_p
                state = 0
                if risk > 0:
                    events.append(dict(type="buy", i=i, brk_i=brk_i, ts=ts[i], price=c[i],
                                       sl=sl_p, tp1=c[i] + risk * RR1, tp2=c[i] + risk * RR2,
                                       l4=line, ld=dline_at(dctx[0], ts[i]), ln=frozen,
                                       dln=dctx[0], span=i2 - i1, dspan=dctx[2],
                                       ddrop=dctx[3]))
    return dict(events=events, n=n, ts=ts, o=o, h=h, l=l, c=c, dts0=dts[0],
                low_sw=low_sw, d_sweeps=d_sweeps)


# ───────── 消息 / 推送 ─────────
def fp(x):
    return "-" if x is None else f"{x:.6g}"


def fmt_time(ms):
    # K线收盘时间, 显示 UTC+8
    t = datetime.fromtimestamp(ms / 1000, timezone.utc) + timedelta(hours=8, seconds=4 * 3600)
    return t.strftime("%m-%d %H:%M")


def build_msg(inst, e):
    name = inst
    if e["type"] == "brk":
        return (f"🔶 {name} 4H 突破下降趋势线 (过滤条件已通过)\n"
                f"日线大下降趋势: 线跨{e['dspan']}天, 自近期高点回落{e['ddrop']*100:.0f}%\n"
                f"收盘 {fp(e['price'])} | 4H线 {fp(e['l4'])}(跨{e['span']}根) | 日线 {fp(e['ld'])}\n"
                f"等待回踩确认, 最多 {MAX_WAIT} 根4H\n"
                f"K线收盘 {fmt_time(e['ts'])} (UTC+8)")
    pct = (e["sl"] / e["price"] - 1) * 100
    return (f"🟢 {name} 4H 突破回踩 买入信号\n"
            f"入场参考 {fp(e['price'])}\n"
            f"止损 {fp(e['sl'])} ({pct:.2f}%)\n"
            f"TP1 {fp(e['tp1'])} ({RR1:g}R, 平一半+保本)\n"
            f"TP2 {fp(e['tp2'])} ({RR2:g}R)\n"
            f"日线大下降趋势: 线跨{e['dspan']}天, 自高点回落{e['ddrop']*100:.0f}% | 日线 {fp(e['ld'])}\n"
            f"4H线 {fp(e['l4'])} (跨{e['span']}根)\n"
            f"K线收盘 {fmt_time(e['ts'])} (UTC+8)")


# ───────── 画图 ─────────
def make_chart(inst, res, e, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ts, o, h, l, c = (res[k] for k in ("ts", "o", "h", "l", "c"))
    n = res["n"]
    a, b = max(0, e["i"] - 100), n
    idx = list(range(a, b))

    ylo, yhi = min(l[a:b]), max(h[a:b])
    if e["type"] == "buy":
        ylo, yhi = min(ylo, e["sl"]), max(yhi, e["tp1"])
    pad = (yhi - ylo) * 0.06
    ylo, yhi = ylo - pad, yhi + pad
    off = (yhi - ylo) * 0.025

    fig, ax = plt.subplots(figsize=(10, 6), dpi=110)
    for i in idx:
        col = "#26a69a" if c[i] >= o[i] else "#ef5350"
        ax.vlines(i, l[i], h[i], color=col, lw=1)
        body = max(abs(c[i] - o[i]), (h[i] - l[i]) * 0.01)
        ax.bar(i, body, bottom=min(o[i], c[i]), width=0.7, color=col)

    p2, i2, sl, p1, i1 = e["ln"]
    xs4 = list(range(max(i1, a), b))
    ax.plot(xs4, [p2 + sl * (x - i2) for x in xs4], color="#1e66f5", lw=1.8, label="4H trendline")
    dp2, di2, dsl, dp1, di1 = e["dln"]
    dxs = [x for x in idx if (ts[x] - res["dts0"]) // DAY >= di1]
    ax.plot(dxs, [dp2 + dsl * ((ts[x] - res["dts0"]) / DAY - di2) for x in dxs],
            color="#fe8019", lw=1.8, label="Daily trendline")

    ls = [i for i in res["low_sw"] if a <= i < b]
    if ls:
        ax.scatter(ls, [l[i] - off for i in ls], marker="D", s=28, color="#8839ef", label="Low sweep")
    ds = []
    for t in res["d_sweeps"]:
        k = bisect.bisect_left(ts, t) - 1          # 扫掠当日最后一根4H
        if a <= k < b:
            ds.append(k)
    if ds:
        ax.scatter(ds, [h[i] + off for i in ds], marker="x", s=40, color="#fe8019", label="Daily sweep")

    bi = e["i"] if e["type"] == "brk" else e.get("brk_i")
    if bi is not None and a <= bi < b:
        ax.scatter([bi], [l[bi] - off], marker="^", s=70, color="#179299", label="Breakout")
    if e["type"] == "buy":
        ax.scatter([e["i"]], [l[e["i"]] - off], marker="^", s=130, color="#40a02b",
                   edgecolors="black", zorder=5, label="BUY")
        x1 = b + 6
        for val, col, name in ((e["sl"], "#d20f39", "SL"), (e["tp1"], "#40a02b", "TP1"),
                               (e["tp2"], "#40a02b", "TP2")):
            if ylo <= val <= yhi:
                ax.hlines(val, e["i"], x1, color=col, ls="--", lw=1.2)
                ax.text(x1 + 0.5, val, f"{name} {fp(val)}", color=col, va="center", fontsize=8)

    ax.set_ylim(ylo, yhi)
    ax.set_xlim(a - 1, b + 16)
    ticks = list(range(a, b, 30))
    ax.set_xticks(ticks)
    ax.set_xticklabels([(datetime.fromtimestamp(ts[i] / 1000, timezone.utc)
                         + timedelta(hours=8)).strftime("%m-%d %H:%M") for i in ticks], fontsize=8)
    ax.grid(alpha=0.2)
    ax.legend(loc="upper left", fontsize=8)
    kind = "BUY signal (breakout retest)" if e["type"] == "buy" else "Breakout"
    ax.set_title(f"{inst}  4H  {kind}   close {fp(e['price'])}   (UTC+8)", fontsize=11)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def send_tg(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("[未配置TG]\n" + text)
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data=dict(chat_id=TG_CHAT_ID, text=text), timeout=15)
        if r.status_code != 200:
            print("TG失败:", r.text)
    except Exception as ex:
        print("TG异常:", ex)


def send_photo(path, caption):
    if not TG_TOKEN or not TG_CHAT_ID:
        print(f"[未配置TG] 图片 {path}\n{caption}")
        return True
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                              data=dict(chat_id=TG_CHAT_ID, caption=caption[:1000]),
                              files=dict(photo=f), timeout=30)
        if r.status_code != 200:
            print("TG图片失败:", r.text)
            return False
        return True
    except Exception as ex:
        print("TG图片异常:", ex)
        return False


def send_event(inst, res, e):
    text = build_msg(inst, e)
    ok = False
    try:
        path = os.path.join(tempfile.gettempdir(), f"{inst}_{e['ts']}.png")
        make_chart(inst, res, e, path)
        ok = send_photo(path, text)
    except Exception as ex:
        print("画图失败:", ex)
    if not ok:
        send_tg(text)


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(st):
    cutoff = time.time() - 7 * 86400
    st = {k: v for k, v in st.items() if v > cutoff}
    json.dump(st, open(STATE_FILE, "w"), indent=1)


# ───────── 入口 ─────────
def main():
    argv = sys.argv[1:]
    if "--test" in argv:
        send_tg("✅ 趋势线扫描器测试消息")
        return

    symbols = load_symbols()
    print(f"扫描 {len(symbols)} 个合约")

    if "--history" in argv:
        N = int(argv[argv.index("--history") + 1])
        for inst in symbols:
            res = analyze(inst)
            if not res:
                continue
            for e in res["events"]:
                if e["i"] >= res["n"] - N:
                    print("\n" + build_msg(inst, e))
                    if "--chart" in argv:
                        p = f"chart_{inst}_{e['ts']}.png"
                        make_chart(inst, res, e, p)
                        print("图:", p)
        return

    st = load_state()
    sent = 0
    from concurrent.futures import ThreadPoolExecutor

    def work(inst):
        try:
            r = analyze(inst)
        except Exception as ex:
            print("分析失败", inst, ex)
            r = None
        time.sleep(0.05)
        return inst, r

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(work, symbols))
    for inst, res in results:
        if not res:
            continue
        for e in res["events"]:
            if e["i"] < res["n"] - LOOKBACK_BARS:
                continue
            if e["type"] == "brk" and not NOTIFY_BREAKOUT:
                continue
            key = f"{inst}|{e['type']}|{e['ts']}"
            if key in st:
                continue
            send_event(inst, res, e)
            st[key] = time.time()
            sent += 1
    save_state(st)
    print(f"完成, 推送 {sent} 条")


if __name__ == "__main__":
    main()
