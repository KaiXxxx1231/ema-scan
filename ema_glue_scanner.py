"""
Bitget USDT 永续合约扫描器:15m EMA30/60/120 粘合 + 单根K线实体穿越三线 + 1H 趋势过滤
依赖: pip install ccxt pandas requests
环境变量: TG_TOKEN, TG_CHAT_ID (不设置则只打印)
运行: python ema_glue_scanner.py          # 每根 15m K 线收盘后自动扫描
      python ema_glue_scanner.py --once   # 只扫一次 (GitHub Actions 用)
"""
import datetime
import json
import os
import sys
import time
import traceback

import ccxt
import pandas as pd
import requests

# ===== 策略参数(与 Pine 策略保持一致) =====
TF = "15m"
TF_MS = 15 * 60 * 1000
LEN1, LEN2, LEN3 = 30, 60, 120
ATR_LEN = 14
GLUE_MULT = 0.8        # 三线最大间距 <= ATR * GLUE_MULT 视为粘合
GLUE_BARS = 3          # 突破前 N 根内需处于粘合
SL_BUF = 0.5           # 止损缓冲 ATR 倍数
RR = 2.0

# ===== 1H 趋势过滤 =====
USE_HTF = True
HTF = "1h"
HTF_MS = 60 * 60 * 1000
HTF_LEN = 120          # 1H EMA 周期
HTF_REQUIRE_SLOPE = True   # 还要求 1H EMA 方向与信号一致 (多:上行 空:下行)

# ===== 扫描范围 =====
MIN_QUOTE_VOL = 5_000_000   # 24h 成交额下限 (USDT)
MAX_SYMBOLS = 300           # 按成交额取前 N 个
LIMIT = 300                 # 拉取 K 线数量

# ===== 观察名单推送 =====
SEND_WATCHLIST = True
WATCH_INTERVAL = 3600       # 观察名单最多每小时推一次 (秒)
WATCH_TOP = 15              # 每次最多列出多少个

# ===== 时间显示 =====
LOCAL_TZ = datetime.timezone(datetime.timedelta(hours=8))   # 显示北京时间 (UTC+8)
STALE_MIN = 20              # 信号K线收盘后超过这么多分钟才推送,会标注"已延迟"


def fmt(ts_ms):
    return datetime.datetime.fromtimestamp(ts_ms / 1000, LOCAL_TZ).strftime("%m-%d %H:%M")


TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")

ex = ccxt.bitget({"enableRateLimit": True, "options": {"defaultType": "swap"}})

STATE_FILE = "state.json"   # GitHub Actions 用 cache 保存
STATE = {
    "alerted": [],        # [symbol, bar_ts, side] 突破信号去重
    "last_watch": 0,      # 上次推观察名单的时间
    "prev_glued": [],     # 上一轮处于粘合的品种
    "pending": {},        # 新进入粘合、尚未推送的品种 {symbol: 间距ATR}
}


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):          # 新格式
            STATE.update(data)
        # 旧格式(list)直接忽略,从头开始
    except Exception:
        pass


def save_state():
    cutoff = (time.time() - 86400) * 1000   # 信号去重只保留 24 小时
    STATE["alerted"] = [k for k in STATE["alerted"] if k[1] >= cutoff]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(STATE, f)


def tg(text: str):
    print(text)
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=10,
        )
        if not r.ok:
            print("Telegram 返回错误:", r.status_code, r.text)
    except Exception as e:
        print("Telegram 发送失败:", e)


def get_symbols():
    ex.load_markets()
    tickers = ex.fetch_tickers()
    rows = []
    for sym, m in ex.markets.items():
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active")):
            continue
        t = tickers.get(sym) or {}
        vol = t.get("quoteVolume") or 0
        if vol >= MIN_QUOTE_VOL:
            rows.append((sym, vol))
    rows.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in rows[:MAX_SYMBOLS]]


def fetch_closed(symbol, tf, tf_ms):
    """拉 K 线并只保留已收盘的。"""
    ohlcv = ex.fetch_ohlcv(symbol, tf, limit=LIMIT)
    now_ms = int(time.time() * 1000)
    ohlcv = [x for x in ohlcv if x[0] + tf_ms <= now_ms]
    return pd.DataFrame(ohlcv, columns=["ts", "o", "h", "l", "c", "v"])


def htf_ok(symbol, side):
    """1H 趋势是否支持该方向。返回 (是否通过, 说明)。"""
    df = fetch_closed(symbol, HTF, HTF_MS)
    if len(df) < HTF_LEN + 5:
        return False, "1H 数据不足"
    c = df["c"]
    e = c.ewm(span=HTF_LEN, adjust=False).mean()
    close, e_now, e_prev = c.iloc[-1], e.iloc[-1], e.iloc[-2]
    if side == "多":
        ok = close > e_now and (e_now > e_prev or not HTF_REQUIRE_SLOPE)
        return ok, f"1H收盘{'>' if close > e_now else '<'}EMA{HTF_LEN}, EMA{'上行' if e_now > e_prev else '下行'}"
    ok = close < e_now and (e_now < e_prev or not HTF_REQUIRE_SLOPE)
    return ok, f"1H收盘{'<' if close < e_now else '>'}EMA{HTF_LEN}, EMA{'下行' if e_now < e_prev else '上行'}"


def analyze(symbol: str):
    df = fetch_closed(symbol, TF, TF_MS)
    if len(df) < LEN3 * 2:
        return None

    c = df["c"]
    e1 = c.ewm(span=LEN1, adjust=False).mean()
    e2 = c.ewm(span=LEN2, adjust=False).mean()
    e3 = c.ewm(span=LEN3, adjust=False).mean()
    hi = pd.concat([e1, e2, e3], axis=1).max(axis=1)
    lo = pd.concat([e1, e2, e3], axis=1).min(axis=1)

    prev_c = c.shift(1)
    tr = pd.concat([df["h"] - df["l"], (df["h"] - prev_c).abs(), (df["l"] - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / ATR_LEN, adjust=False).mean()   # Wilder RMA

    glued = (hi - lo) <= atr * GLUE_MULT
    # 与 Pine 一致: 前一根为止的 GLUE_BARS 根内出现过粘合
    glued_recent_prev = bool(glued.iloc[-1 - GLUE_BARS:-1].any())

    i = len(df) - 1
    close, open_ = c.iloc[i], df["o"].iloc[i]
    # 单根 K 线实体一次穿过三条 EMA: 开盘在三线下方 & 收盘在三线上方 (做空相反)
    long_break = open_ < lo.iloc[i] and close > hi.iloc[i] and glued_recent_prev
    short_break = open_ > hi.iloc[i] and close < lo.iloc[i] and glued_recent_prev

    res = {
        "symbol": symbol,
        "ts": int(df["ts"].iloc[i]),
        "close": float(close),
        "spread_atr": float((hi.iloc[i] - lo.iloc[i]) / atr.iloc[i]),
        "glued_now": bool(glued.iloc[i]),
        "side": None,
    }
    if long_break:
        sl = lo.iloc[i] - atr.iloc[i] * SL_BUF
        res.update(side="多", sl=float(sl), tp=float(close + (close - sl) * RR))
    elif short_break:
        sl = hi.iloc[i] + atr.iloc[i] * SL_BUF
        res.update(side="空", sl=float(sl), tp=float(close - (sl - close) * RR))
    return res


def scan_once():
    symbols = get_symbols()
    print(f"扫描 {len(symbols)} 个合约...")
    alerted = {tuple(k) for k in STATE["alerted"]}
    signals, glued_now, filtered = [], {}, 0

    for sym in symbols:
        try:
            r = analyze(sym)
            if not r:
                continue
            if r["side"]:
                key = (sym, r["ts"], r["side"])
                if key in alerted:
                    continue
                if USE_HTF:
                    ok, note = htf_ok(sym, r["side"])
                    r["htf"] = note
                    if not ok:
                        filtered += 1
                        print(f"{sym} {r['side']} 被 1H 趋势过滤 ({note})")
                        alerted.add(key)    # 被过滤的也记一下,避免下一轮重复判断
                        continue
                alerted.add(key)
                signals.append(r)
            elif r["glued_now"]:
                glued_now[sym] = r["spread_atr"]
        except Exception as e:
            print(f"{sym} 失败: {e}")

    now_ms = time.time() * 1000
    t = fmt(now_ms)

    # ---- 突破信号:实时推送 ----
    for r in signals:
        extra = f"\n{r['htf']}" if r.get("htf") else ""
        bar_close = r["ts"] + TF_MS
        age_min = int((now_ms - bar_close) / 60000)
        late = f"\n⚠️ 信号已延迟 {age_min} 分钟,价格可能已变化" if age_min > STALE_MIN else ""
        tg(
            f"🔔 {r['symbol']} {TF} 粘合收线突破【{r['side']}】\n"
            f"K线收盘 {fmt(bar_close)} (北京时间),{age_min} 分钟前\n"
            f"收盘 {r['close']:.6g}\n"
            f"止损 {r['sl']:.6g}  止盈 {r['tp']:.6g} (RR {RR})\n"
            f"三线间距 {r['spread_atr']:.2f} ATR{extra}{late}"
        )

    # ---- 观察名单:只推新进入粘合的,最多每小时一次 ----
    prev = set(STATE["prev_glued"])
    pending = {s: glued_now[s] for s in STATE["pending"] if s in glued_now}  # 已脱离粘合的剔除
    for s, sp in glued_now.items():
        if s not in prev:
            pending[s] = sp
    STATE["prev_glued"] = list(glued_now)

    if SEND_WATCHLIST and pending and time.time() - STATE["last_watch"] >= WATCH_INTERVAL - 300:
        items = sorted(pending.items(), key=lambda x: x[1])
        lines = [f"👀 新进入粘合 {len(items)} 个 (当前共 {len(glued_now)} 个粘合) {t}"]
        lines += [f"{s}  {sp:.2f} ATR" for s, sp in items[:WATCH_TOP]]
        if len(items) > WATCH_TOP:
            lines.append(f"...另有 {len(items) - WATCH_TOP} 个")
        tg("\n".join(lines))
        pending = {}
        STATE["last_watch"] = time.time()
    STATE["pending"] = pending

    STATE["alerted"] = [list(k) for k in alerted]
    save_state()
    print(f"完成: 信号 {len(signals)}, 被1H过滤 {filtered}, 粘合 {len(glued_now)}, 待推送 {len(pending)}")


def sleep_to_next_bar(delay=5):
    now = time.time()
    nxt = (now // 900 + 1) * 900 + delay   # 15m = 900s, 等收盘后几秒再取数据
    time.sleep(max(1, nxt - now))


if __name__ == "__main__":
    load_state()
    if "--once" in sys.argv:
        scan_once()
    else:
        while True:
            try:
                scan_once()
            except Exception:
                traceback.print_exc()
            sleep_to_next_bar()
