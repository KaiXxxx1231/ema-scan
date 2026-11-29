"""
Bitget USDT 永续合约扫描器:15m EMA30/60/120 粘合 + 收线突破
依赖: pip install ccxt pandas requests
环境变量: TG_TOKEN, TG_CHAT_ID (不设置则只打印)
运行: python ema_glue_scanner.py          # 每根 15m K 线收盘后自动扫描
      python ema_glue_scanner.py --once   # 只扫一次
"""
import json
import os
import sys
import time
import traceback

import ccxt
import pandas as pd
import requests

# ===== 参数(与 Pine 策略保持一致) =====
TF = "15m"
LEN1, LEN2, LEN3 = 30, 60, 120
ATR_LEN = 14
GLUE_MULT = 0.8        # 三线最大间距 <= ATR * GLUE_MULT 视为粘合
GLUE_BARS = 3          # 突破前 N 根内需处于粘合
SL_BUF = 0.5           # 止损缓冲 ATR 倍数
RR = 2.0
MIN_QUOTE_VOL = 5_000_000   # 24h 成交额下限 (USDT), 过滤小币
MAX_SYMBOLS = 300           # 按成交额取前 N 个
LIMIT = 300                 # 拉取 K 线数量 (>= 3*LEN3 让 EMA 收敛)
SEND_WATCHLIST = True       # 同时推送"当前粘合、尚未突破"的观察名单
WATCH_TOP = 15

TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")

ex = ccxt.bitget({"enableRateLimit": True, "options": {"defaultType": "swap"}})
alerted = set()   # (symbol, bar_ts, side) 去重
STATE_FILE = "state.json"   # GitHub Actions 用 cache 保存,避免重复推送


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            for sym, ts, side in json.load(f):
                alerted.add((sym, ts, side))
    except Exception:
        pass


def save_state():
    cutoff = (time.time() - 86400) * 1000   # 只保留最近 24 小时
    keep = [list(k) for k in alerted if k[1] >= cutoff]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(keep, f)


def tg(text: str):
    print(text)
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=10,
        )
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


def analyze(symbol: str):
    ohlcv = ex.fetch_ohlcv(symbol, TF, limit=LIMIT)
    if len(ohlcv) < LEN3 * 2:
        return None
    df = pd.DataFrame(ohlcv, columns=["ts", "o", "h", "l", "c", "v"])
    df = df.iloc[:-1].reset_index(drop=True)   # 丢掉未收盘的最后一根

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
    close, p_close = c.iloc[i], c.iloc[i - 1]
    long_break = close > hi.iloc[i] and p_close <= hi.iloc[i - 1] and glued_recent_prev
    short_break = close < lo.iloc[i] and p_close >= lo.iloc[i - 1] and glued_recent_prev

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
    signals, watch = [], []
    for sym in symbols:
        try:
            r = analyze(sym)
        except Exception as e:
            print(f"{sym} 失败: {e}")
            continue
        if not r:
            continue
        if r["side"]:
            key = (sym, r["ts"], r["side"])
            if key not in alerted:
                alerted.add(key)
                signals.append(r)
        elif r["glued_now"]:
            watch.append(r)

    t = time.strftime("%m-%d %H:%M")
    for r in signals:
        tg(
            f"🔔 {r['symbol']} {TF} 粘合收线突破【{r['side']}】\n"
            f"收盘 {r['close']:.6g}\n"
            f"止损 {r['sl']:.6g}  止盈 {r['tp']:.6g} (RR {RR})\n"
            f"三线间距 {r['spread_atr']:.2f} ATR | {t}"
        )

    if SEND_WATCHLIST and watch:
        watch.sort(key=lambda x: x["spread_atr"])
        lines = [f"👀 粘合观察名单 ({len(watch)}个, 间距最小前{WATCH_TOP}) {t}"]
        lines += [f"{r['symbol']}  {r['spread_atr']:.2f} ATR" for r in watch[:WATCH_TOP]]
        tg("\n".join(lines))

    if not signals and not watch:
        print("本轮无信号")


def sleep_to_next_bar(delay=5):
    now = time.time()
    nxt = (now // 900 + 1) * 900 + delay   # 15m = 900s, 等收盘后几秒再取数据
    time.sleep(max(1, nxt - now))


if __name__ == "__main__":
    if "--once" in sys.argv:
        load_state()
        scan_once()
        save_state()
    else:
        while True:
            try:
                scan_once()
            except Exception:
                traceback.print_exc()
            sleep_to_next_bar()
