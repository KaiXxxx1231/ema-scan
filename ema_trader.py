
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EMA30/60/120 粘合 + 单根K线穿越
模拟盘常驻机器人

策略：
1. 15m EMA30/60/120粘合 + 单根K线实体穿越
2. 1H MA5价格过滤
3. 1H + 4H EMA30/60趋势排列过滤
4. 只使用已收盘K线

交易管理：
1. 限价模拟挂单
2. 2%价格止盈
3. 原始止损
4. 浮盈达到1R，限价减仓70%
5. 剩余30%继续执行原保本策略
6. 手续费及滑点
7. 仓位和风险控制
8. 不设置每日亏损熔断
9. Telegram通知
10. 状态持久化

依赖：
pip install requests

环境变量：
TG_TOKEN
TG_CHAT_ID

运行：
python ema_trader.py --selftest
python ema_trader.py
python ema_trader.py --once
python ema_trader.py --report
"""

import datetime
import json
import os
import sys
import time
import traceback

import requests


# =====================================================
# 一、基础参数
# =====================================================

API = "https://api.bitget.com"
PRODUCT = "USDT-FUTURES"

# ---------------- 信号参数 ----------------

LEN1 = 30
LEN2 = 60
LEN3 = 120

ATR_LEN = 14
GLUE_MULT = 0.8
GLUE_BARS = 3
SL_BUF = 0.5

MIN_QUOTE_VOL = 5_000_000
MAX_SYMBOLS = 300

# ---------------- 高周期过滤 ----------------

USE_HTF = True

MA_FILTER_LEN = 5

TREND_EMA_FAST = 30
TREND_EMA_SLOW = 60

# ---------------- 下单规则 ----------------

TP_PCT = 0.02

MIN_R_PCT = 0.002
MAX_R_PCT = 0.02

PENDING_TTL_MIN = 0

STALE_SEC = 600

# ---------------- 模拟账户 ----------------

START_EQUITY = 10000.0

RISK_PCT = 0.01
MAX_LEV = 5.0

MAX_POS = 5

# 取消每日亏损熔断
DAILY_LOSS_PCT = 0

# ---------------- 1R限价减仓 ----------------

PARTIAL_CLOSE_PCT = 0.70

# ---------------- 交易费用 ----------------

FEE_MAKER = 0.0002
FEE_TAKER = 0.0006

STOP_SLIP = 0.0005

# ---------------- 保本设置 ----------------

BE_MODE = "limit"

BE_LIMIT_ROI = 0.02
BE_COVER_COST = True

# ---------------- 消息展示 ----------------

DISPLAY_LEVERAGE = 10

SUMMARY_TIME = (23, 45)

# ---------------- 运行参数 ----------------

HEARTBEAT_HOURS = 2

POLL_SEC = 20

LOCAL_TZ = datetime.timezone(
    datetime.timedelta(hours=8)
)

STATE_FILE = "paper_state.json"

TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")


# =====================================================
# 二、K线周期
# =====================================================

GRAN_MS = {
    "1m": 60_000,
    "15m": 900_000,
    "1H": 3_600_000,
    "4H": 14_400_000,
}

SESSION = requests.Session()

LAST_GLUED = False

LAST_SCAN = {
    "ran": False,
    "n": 0,
    "fails": 0,
    "glued": 0,
    "err": "",
}


# =====================================================
# 三、模拟账户状态
# =====================================================

STATE = {
    "equity": START_EQUITY,
    "day": "",
    "day_start_equity": START_EQUITY,
    "next_id": 1,
    "alerted": [],
    "summary_day": "",
    "stats": {},
    "trades": [],
}


# =====================================================
# 四、基础工具
# =====================================================

def fmt(ts_ms):
    return datetime.datetime.fromtimestamp(
        ts_ms / 1000,
        LOCAL_TZ
    ).strftime("%m-%d %H:%M")


def px(x):
    return f"{x:.6g}"


def base(symbol):
    return (
        symbol[:-4]
        if symbol.endswith("USDT")
        else symbol
    )


def dur_str(ms):
    m = max(int(ms // 60000), 0)

    h, m = divmod(m, 60)

    return (
        f"{h} hr {m} min"
        if h
        else f"{m} min"
    )


def day_of(ms):
    return datetime.datetime.fromtimestamp(
        ms / 1000,
        LOCAL_TZ
    ).strftime("%Y-%m-%d")


def tg(text):
    print(text, flush=True)

    if not (TG_TOKEN and TG_CHAT_ID):
        return

    try:
        r = SESSION.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT_ID,
                "text": text
            },
            timeout=10
        )

        if not r.ok:
            print(
                "Telegram 返回错误:",
                r.status_code,
                r.text
            )

    except Exception as e:
        print("Telegram 发送失败:", e)


# =====================================================
# 五、状态管理
# =====================================================

def migrate_trade(t):

    sgn = (
        1
        if t.get("side") == "long"
        else -1
    )

    t.setdefault("be_moved", False)
    t.setdefault("be_armed", False)
    t.setdefault("be_trig", False)

    t.setdefault(
        "be_limit_px",
        t["entry"] * (
            1 + sgn * BE_LIMIT_ROI / DISPLAY_LEVERAGE
        )
    )

    t.setdefault("exit_ms", None)
    t.setdefault("result", "")
    t.setdefault("fill_ts", None)

    # -------------------------
    # 兼容旧订单的1R减仓字段
    # -------------------------

    t.setdefault(
        "partial_closed",
        False
    )

    t.setdefault(
        "partial_pnl",
        0.0
    )

    t.setdefault(
        "partial_exit_px",
        None
    )

    t.setdefault(
        "partial_exit_ms",
        None
    )

    t.setdefault(
        "original_notional",
        t.get("notional", 0.0)
    )


def load_state():

    try:

        with open(
            STATE_FILE,
            encoding="utf-8"
        ) as f:

            STATE.update(json.load(f))

        for t in STATE["trades"]:
            migrate_trade(t)

    except FileNotFoundError:
        pass

    except Exception as e:

        print(
            "读取状态失败, 使用新状态:",
            e
        )


def save_state():

    cutoff = (
        time.time() - 3 * 86400
    ) * 1000

    STATE["alerted"] = [
        k
        for k in STATE["alerted"]
        if k[1] >= cutoff
    ]

    tmp = STATE_FILE + ".tmp"

    with open(
        tmp,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            STATE,
            f,
            ensure_ascii=False
        )

    os.replace(tmp, STATE_FILE)


# =====================================================
# 六、Bitget公开行情接口
# =====================================================

def http_get(path, params=None):

    last = None

    for attempt in range(3):

        try:

            r = SESSION.get(
                API + path,
                params=params,
                timeout=15
            )

            if r.status_code == 429:

                time.sleep(
                    1.5 * (attempt + 1)
                )

                continue

            r.raise_for_status()

            j = r.json()

            if j.get("code") != "00000":

                raise RuntimeError(
                    f"Bitget错误 {j.get('code')}: "
                    f"{j.get('msg')}"
                )

            return j["data"]

        except Exception as e:

            last = e

            time.sleep(
                0.5 * (attempt + 1)
            )

    raise last


def get_symbols():

    data = http_get(
        "/api/v2/mix/market/tickers",
        {
            "productType": PRODUCT
        }
    )

    rows = []

    for t in data:

        sym = t.get("symbol", "")

        if not sym.endswith("USDT"):
            continue

        vol = float(
            t.get("usdtVolume")
            or t.get("quoteVolume")
            or 0
        )

        if vol >= MIN_QUOTE_VOL:

            rows.append(
                (sym, vol)
            )

    rows.sort(
        key=lambda x: x[1],
        reverse=True
    )

    return [
        s
        for s, _ in rows[:MAX_SYMBOLS]
    ]


def get_candles(symbol, gran, limit=300):
    """
    返回已经收盘的K线。
    顺序：旧 -> 新
    格式：(ts, open, high, low, close)
    """

    data = http_get(
        "/api/v2/mix/market/candles",
        {
            "symbol": symbol,
            "productType": PRODUCT,
            "granularity": gran,
            "limit": str(limit)
        }
    )

    now_ms = int(
        time.time() * 1000
    )

    bar = GRAN_MS[gran]

    out = []

    for r in data:

        ts = int(r[0])

        if ts + bar <= now_ms:

            out.append(
                (
                    ts,
                    float(r[1]),
                    float(r[2]),
                    float(r[3]),
                    float(r[4])
                )
            )

    out.sort(
        key=lambda x: x[0]
    )

    return out


# =====================================================
# 七、技术指标
# =====================================================

def ema(vals, span):

    a = 2.0 / (span + 1)

    out = []

    prev = None

    for v in vals:

        prev = (
            v
            if prev is None
            else a * v + (1 - a) * prev
        )

        out.append(prev)

    return out


def sma(vals, span):

    out = []

    for i in range(len(vals)):

        if i + 1 < span:

            out.append(None)

        else:

            out.append(
                sum(vals[i + 1 - span:i + 1])
                / span
            )

    return out


def atr_series(h, l, c, n):

    a = 1.0 / n

    out = []

    prev = None

    for i in range(len(c)):

        if i == 0:

            tr = h[i] - l[i]

        else:

            tr = max(
                h[i] - l[i],
                abs(h[i] - c[i - 1]),
                abs(l[i] - c[i - 1])
            )

        prev = (
            tr
            if prev is None
            else a * tr + (1 - a) * prev
        )

        out.append(prev)

    return out


# =====================================================
# 八、15分钟 EMA粘合及穿越信号
# =====================================================

def analyze(symbol):

    cs = get_candles(
        symbol,
        "15m",
        300
    )

    if len(cs) < LEN3 * 2:
        return None

    o = [x[1] for x in cs]
    h = [x[2] for x in cs]
    l = [x[3] for x in cs]
    c = [x[4] for x in cs]

    e1 = ema(c, LEN1)
    e2 = ema(c, LEN2)
    e3 = ema(c, LEN3)

    atr = atr_series(
        h,
        l,
        c,
        ATR_LEN
    )

    def hi_(k):
        return max(
            e1[k],
            e2[k],
            e3[k]
        )

    def lo_(k):
        return min(
            e1[k],
            e2[k],
            e3[k]
        )

    def glued(k):

        return (
            hi_(k) - lo_(k)
        ) <= atr[k] * GLUE_MULT

    i = len(c) - 1

    global LAST_GLUED

    LAST_GLUED = glued(i)

    glued_recent = any(
        glued(k)
        for k in range(i - GLUE_BARS, i)
    )

    hi = hi_(i)
    lo = lo_(i)

    long_sig = (
        o[i] < lo
        and c[i] > hi
        and glued_recent
    )

    short_sig = (
        o[i] > hi
        and c[i] < lo
        and glued_recent
    )

    if not (
        long_sig or short_sig
    ):
        return None

    side = (
        "long"
        if long_sig
        else "short"
    )

    sl = (
        lo - atr[i] * SL_BUF
        if side == "long"
        else hi + atr[i] * SL_BUF
    )

    return {
        "symbol": symbol,
        "side": side,
        "bar_ts": cs[i][0],
        "bar_close_ms": (
            cs[i][0] + GRAN_MS["15m"]
        ),
        "entry": c[i],
        "sl": sl
    }


# =====================================================
# 九、1H MA5 + 1H/4H EMA30/60过滤
# =====================================================

def htf_ok(symbol, side, signal_price):

    try:

        cs_1h = get_candles(
            symbol,
            "1H",
            300
        )

        cs_4h = get_candles(
            symbol,
            "4H",
            300
        )

        if (
            len(cs_1h) < 65
            or len(cs_4h) < 65
        ):

            print(
                f"{symbol} 高周期K线数量不足"
            )

            return False

        close_1h = [
            x[4]
            for x in cs_1h
        ]

        close_4h = [
            x[4]
            for x in cs_4h
        ]

        # 1H MA5

        ma5_1h = sma(
            close_1h,
            MA_FILTER_LEN
        )[-1]

        if ma5_1h is None:
            return False

        # 1H EMA

        ema30_1h = ema(
            close_1h,
            TREND_EMA_FAST
        )[-1]

        ema60_1h = ema(
            close_1h,
            TREND_EMA_SLOW
        )[-1]

        # 4H EMA

        ema30_4h = ema(
            close_4h,
            TREND_EMA_FAST
        )[-1]

        ema60_4h = ema(
            close_4h,
            TREND_EMA_SLOW
        )[-1]

        if side == "long":

            price_ok = (
                signal_price > ma5_1h
            )

            trend_1h_ok = (
                ema30_1h > ema60_1h
            )

            trend_4h_ok = (
                ema30_4h > ema60_4h
            )

        elif side == "short":

            price_ok = (
                signal_price < ma5_1h
            )

            trend_1h_ok = (
                ema30_1h < ema60_1h
            )

            trend_4h_ok = (
                ema30_4h < ema60_4h
            )

        else:

            return False

        result = (
            price_ok
            and trend_1h_ok
            and trend_4h_ok
        )

        print(
            f"{symbol} {side} HTF过滤: "
            f"价格={price_ok}, "
            f"1H趋势={trend_1h_ok}, "
            f"4H趋势={trend_4h_ok}, "
            f"结果={result}"
        )

        return result

    except Exception as e:

        print(
            f"{symbol} 高周期过滤异常: {e}"
        )

        return False


# =====================================================
# 十、模拟交易基础
# =====================================================

def active_trades():

    return [
        t
        for t in STATE["trades"]
        if t["status"] in (
            "pending",
            "open"
        )
    ]


def today_str():

    return datetime.datetime.now(
        LOCAL_TZ
    ).strftime("%Y-%m-%d")


def roll_day():

    d = today_str()

    if STATE["day"] != d:

        STATE["day"] = d

        STATE["day_start_equity"] = (
            STATE["equity"]
        )


# 每日亏损熔断已取消
def daily_paused():

    return False


# =====================================================
# 十一、统计
# =====================================================

def today_stats(day):

    ts = [
        t
        for t in STATE["trades"]
        if (
            t["status"] == "closed"
            and t.get("exit_ms")
            and day_of(t["exit_ms"]) == day
        )
    ]

    w = [
        t for t in ts
        if t.get("result") == "win"
    ]

    l = [
        t for t in ts
        if t.get("result") == "loss"
    ]

    b = [
        t for t in ts
        if t.get("result") == "be"
    ]

    rate = (
        f"{len(w) / (len(w) + len(l)) * 100:.0f}%"
        if (w or l)
        else "—"
    )

    return {
        "n": len(ts),
        "w": len(w),
        "l": len(l),
        "b": len(b),
        "rate": rate,
        "r": sum(
            t["r_mult"]
            for t in ts
        ),
        "pnl": sum(
            t["pnl"]
            for t in ts
        ),
        "best": max(
            (
                t["r_mult"]
                for t in ts
            ),
            default=0.0
        ),
        "worst": min(
            (
                t["r_mult"]
                for t in ts
            ),
            default=0.0
        )
    }


def footer():

    s_ = today_stats(
        today_str()
    )

    be = (
        f"{s_['b']}平 "
        if s_["b"]
        else ""
    )

    return (
        f"今日 {s_['w']}胜"
        f"{s_['l']}负 {be}"
        f"胜率 {s_['rate']}"
    )


def day_stats(day):

    st = STATE["stats"].setdefault(
        day,
        {
            "scans": 0,
            "raw": 0,
            "htf": 0,
            "placed": 0,
            "glued": 0
        }
    )

    for old in sorted(
        STATE["stats"]
    )[:-7]:

        STATE["stats"].pop(
            old,
            None
        )

    return st


def stats_line(day):

    st = STATE["stats"].get(day)

    if not st:

        return "📡 今日尚无扫描记录"

    return (
        f"📡 扫描 {st['scans']} 轮 | "
        f"出现信号 {st['raw']} | "
        f"趋势过滤未通过 {st['htf']} | "
        f"挂单 {st['placed']} | "
        f"最近一轮粘合 {st['glued']}"
    )


# =====================================================
# 十二、每日总结
# =====================================================

def daily_summary(day):

    s_ = today_stats(day)

    created = [
        t
        for t in STATE["trades"]
        if day_of(t["created_ms"]) == day
    ]

    canc = sum(
        t["status"] == "cancelled"
        for t in created
    )

    left = len(active_trades())

    base_eq = (
        STATE["day_start_equity"]
        or START_EQUITY
    )

    return (
        f"📊 模拟盘当日战绩 {day}\n"
        f"已平仓 {s_['n']} 笔: "
        f"✅止盈 {s_['w']} | "
        f"❌止损 {s_['l']} | "
        f"➖保本 {s_['b']}\n"
        f"胜率 {s_['rate']} (不含保本)\n"
        f"合计 {s_['r']:+.2f}R "
        f"({s_['pnl']:+.1f} USDT, "
        f"{s_['pnl'] / base_eq * 100:+.2f}%)\n"
        f"最好 {s_['best']:+.2f}R | "
        f"最差 {s_['worst']:+.2f}R\n"
        f"撤单 {canc} | 未了结 {left}\n"
        f"{stats_line(day)}\n"
        f"模拟权益 {STATE['equity']:.1f}"
    )


def maybe_daily_summary():

    now = datetime.datetime.now(
        LOCAL_TZ
    )

    d = now.strftime("%Y-%m-%d")

    if (
        (now.hour, now.minute) >= SUMMARY_TIME
        and STATE.get("summary_day") != d
    ):

        STATE["summary_day"] = d

        tg(
            daily_summary(d)
        )

        save_state()


# =====================================================
# 十三、创建模拟挂单
# =====================================================

def tag(t):

    return (
        f"[模拟] #{t['id']} "
        f"{t['symbol']} "
        f"{'做多' if t['side'] == 'long' else '做空'}"
    )


def open_order(sig):

    entry = sig["entry"]
    sl = sig["sl"]
    side = sig["side"]

    r_dist = abs(
        entry - sl
    )

    r_pct = (
        r_dist / entry
    )

    if (
        r_pct < MIN_R_PCT
        or r_pct > MAX_R_PCT
    ):

        print(
            f"{sig['symbol']} "
            f"止损距离 {r_pct * 100:.2f}% "
            f"不在 "
            f"[{MIN_R_PCT * 100:.1f}%, "
            f"{MAX_R_PCT * 100:.1f}%], 跳过"
        )

        return False

    eq = STATE["equity"]

    risk_amt = (
        eq * RISK_PCT
    )

    notional = min(
        risk_amt / r_pct,
        eq * MAX_LEV
    )

    risk_amt = (
        notional * r_pct
    )

    sgn = (
        1
        if side == "long"
        else -1
    )

    t = {

        "id": STATE["next_id"],

        "symbol": sig["symbol"],

        "side": side,

        "status": "pending",

        "entry": entry,

        "sl0": sl,

        "sl": sl,

        "tp": (
            entry * (
                1 + sgn * TP_PCT
            )
        ),

        "r_dist": r_dist,

        "be_px": (
            entry + sgn * r_dist
        ),

        "be_moved": False,

        "be_armed": False,

        "be_trig": False,

        "be_limit_px": (
            entry * (
                1
                + sgn
                * BE_LIMIT_ROI
                / DISPLAY_LEVERAGE
            )
        ),

        "notional": notional,

        "original_notional": notional,

        "partial_closed": False,

        "partial_pnl": 0.0,

        "partial_exit_px": None,

        "partial_exit_ms": None,

        "risk_amt": risk_amt,

        "created_ms": int(
            time.time() * 1000
        ),

        "proc_ts": int(
            time.time() // 60
            * 60 * 1000
        ),

        "fill_ts": None,

        "exit_ms": None,

        "result": "",

        "exit_px": None,

        "exit_reason": "",

        "pnl": 0.0,

        "r_mult": 0.0
    }

    STATE["next_id"] += 1

    STATE["trades"].append(t)

    dir_ = (
        "🟢做多"
        if side == "long"
        else "🔴做空"
    )

    tg(
        f"{dir_}{sig['symbol']}.P "
        f"入场: {px(entry)} "
        f"目标: {px(t['tp'])} "
        f"止损: {px(sl)}\n"
        f"(限价挂单 #{t['id']}, "
        f"目标 {'+' if sgn > 0 else '-'}"
        f"{TP_PCT * 100:.0f}%, "
        f"R={r_pct * 100:.2f}%)\n"
        f"1R减仓: {PARTIAL_CLOSE_PCT * 100:.0f}%\n"
        +
        (
            (
                "保本: 止盈价不足1R, "
                "本单不会触发保本\n"
            )
            if (
                sgn * (
                    t["tp"] - t["be_px"]
                ) <= 0
            )
            else (
                f"保本: 浮盈1R "
                f"({px(t['be_px'])})后回到成本, "
                f"挂限价 {px(t['be_limit_px'])}\n"
            )
        )
        +
        f"仓位 {notional:.0f} USDT, "
        f"风险 {risk_amt:.1f}\n"
        f"信号K线收盘 "
        f"{fmt(sig['bar_close_ms'])} [模拟]"
    )

    return True


# =====================================================
# 十四、1R限价减仓70%
# =====================================================

def partial_close_trade(t, exit_px, exit_ms):
    """
    浮盈达到1R后：
    限价减仓原始仓位的70%。

    剩余30%继续执行原来的保本、
    止盈和止损逻辑。
    """

    if t.get("partial_closed"):
        return

    if t["status"] != "open":
        return

    original_notional = t.get(
        "original_notional",
        t["notional"]
    )

    close_notional = (
        original_notional
        * PARTIAL_CLOSE_PCT
    )

    close_notional = min(
        close_notional,
        t["notional"]
    )

    if close_notional <= 0:
        return

    sgn = (
        1
        if t["side"] == "long"
        else -1
    )

    # 1R限价减仓，按Maker成交
    gross = (
        sgn
        * (
            exit_px / t["entry"] - 1
        )
    )

    # 本次减仓对应的入场手续费和出场手续费
    fee = (
        FEE_MAKER
        + FEE_MAKER
    )

    pnl = close_notional * (
        gross - fee
    )

    # 立即计入模拟账户权益
    STATE["equity"] += pnl

    # 保存部分平仓信息
    t["partial_closed"] = True

    t["partial_pnl"] = pnl

    t["partial_exit_px"] = exit_px

    t["partial_exit_ms"] = exit_ms

    # 扣除已经减掉的仓位
    t["notional"] -= close_notional

    tg(
        f"💰 #{base(t['symbol'])}/USDT "
        f"1R限价减仓成交\n"
        f"减仓比例: {PARTIAL_CLOSE_PCT * 100:.0f}%\n"
        f"减仓金额: {close_notional:.2f} USDT\n"
        f"成交价格: {px(exit_px)}\n"
        f"本次已实现: {pnl:+.2f} USDT\n"
        f"剩余仓位: {t['notional']:.2f} USDT\n"
        f"剩余30%继续执行原保本策略 "
        f"[模拟 #{t['id']}]"
    )

    save_state()


# =====================================================
# 十五、平仓处理
# =====================================================

def close_trade(
    t,
    exit_px,
    reason,
    taker,
    exit_ms
):

    sgn = (
        1
        if t["side"] == "long"
        else -1
    )

    if taker:

        exit_px = (
            exit_px
            * (
                1 - sgn * STOP_SLIP
            )
        )

    gross = (
        sgn
        * (
            exit_px / t["entry"] - 1
        )
    )

    fee = (
        FEE_MAKER
        + (
            FEE_TAKER
            if taker
            else FEE_MAKER
        )
    )

    # 剩余仓位的盈亏
    remaining_pnl = (
        t["notional"]
        * (
            gross - fee
        )
    )

    # 累计之前70%减仓的已实现盈亏
    partial_pnl = t.get(
        "partial_pnl",
        0.0
    )

    total_pnl = (
        partial_pnl
        + remaining_pnl
    )

    if reason == "止盈":

        result = "win"

    elif (
        reason == "保本限价"
        or t["be_moved"]
    ):

        result = "be"

    else:

        result = "loss"

    t.update(
        status="closed",
        exit_px=exit_px,
        exit_reason=reason,
        pnl=total_pnl,
        exit_ms=exit_ms,
        result=result,
        r_mult=(
            total_pnl / t["risk_amt"]
            if t["risk_amt"]
            else 0.0
        )
    )

    # 只增加剩余仓位的平仓盈亏
    # 部分减仓盈亏此前已经计入权益
    STATE["equity"] += remaining_pnl

    roi = (
        gross - fee
    ) * DISPLAY_LEVERAGE * 100

    name = (
        f"#{base(t['symbol'])}/USDT"
    )

    if result == "win":

        head = (
            f"{name} Take-Profit ✅\n"
            f"Profit: {roi:.4f}% 📈"
        )

    elif reason == "保本限价":

        head = (
            f"{name} 保本限价成交 🔒\n"
            f"Profit: {roi:.4f}%"
        )

    elif result == "be":

        head = (
            f"{name} 保本出场 ➖\n"
            f"Profit: {roi:.4f}%"
        )

    else:

        head = (
            f"{name} Stop-Loss ❌\n"
            f"Loss: {roi:.4f}% 📉"
        )

    hold = (
        exit_ms
        - (
            t["fill_ts"]
            or exit_ms
        )
    )

    partial_info = ""

    if t.get("partial_closed"):

        partial_info = (
            f"1R减仓收益: {partial_pnl:+.2f} USDT\n"
        )

    tg(
        f"{head} ({DISPLAY_LEVERAGE}x)\n"
        f"Period: {dur_str(hold)} ⏰\n"
        f"{partial_info}"
        f"本次剩余仓位盈亏: "
        f"{remaining_pnl:+.2f} USDT\n"
        f"整笔交易累计: {total_pnl:+.2f} USDT\n"
        f"{t['r_mult']:+.2f}R | "
        f"价格 {gross * 100:+.2f}% | "
        f"出场 {px(exit_px)}\n"
        f"{footer()} [模拟]"
    )

    save_state()


# =====================================================
# 十六、订单推进
# =====================================================

def process_trade(t, candles):

    migrate_trade(t)

    long_ = (
        t["side"] == "long"
    )

    for ts, o, h, l, c in candles:

        t["proc_ts"] = ts

        # -------------------------
        # 挂单状态
        # -------------------------

        if t["status"] == "pending":

            filled = (
                l <= t["entry"]
                if long_
                else h >= t["entry"]
            )

            hit_tp = (
                h >= t["tp"]
                if long_
                else l <= t["tp"]
            )

            if filled:

                t["status"] = "open"

                t["fill_ts"] = ts

                tg(
                    f"🔔 #{base(t['symbol'])}/USDT "
                    f"限价成交 @ {px(t['entry'])} "
                    f"[模拟 #{t['id']}]"
                )

                stop_same = (
                    l <= t["sl"]
                    if long_
                    else h >= t["sl"]
                )

                if stop_same:

                    close_trade(
                        t,
                        t["sl"],
                        "止损",
                        True,
                        ts + 60_000
                    )

                    return

                continue

            if hit_tp:

                t["status"] = "cancelled"

                t["exit_reason"] = (
                    "价格先到止盈价, 未成交, 撤单"
                )

                tg(
                    f"🚫 #{base(t['symbol'])}/USDT "
                    f"挂单撤销: {t['exit_reason']} "
                    f"[模拟 #{t['id']}]"
                )

                return

            if (
                PENDING_TTL_MIN
                and ts - t["created_ms"]
                > PENDING_TTL_MIN * 60_000
            ):

                t["status"] = "cancelled"

                t["exit_reason"] = (
                    f"挂单超过 {PENDING_TTL_MIN} "
                    "分钟未成交, 撤单"
                )

                tg(
                    f"❌ {tag(t)} "
                    f"{t['exit_reason']}"
                )

                return

        # -------------------------
        # 持仓状态
        # -------------------------

        elif t["status"] == "open":

            stop_hit = (
                l <= t["sl"]
                if long_
                else h >= t["sl"]
            )

            tp_hit = (
                h >= t["tp"]
                if long_
                else l <= t["tp"]
            )

            be_hit = (
                h >= t["be_px"]
                if long_
                else l <= t["be_px"]
            )

            nm = (
                f"#{base(t['symbol'])}/USDT"
            )

            # -------------------------
            # 旧版保本模式
            # -------------------------

            if (
                BE_MODE == "stop"
                or t.get("be_moved")
            ):

                if stop_hit:

                    close_trade(
                        t,
                        t["sl"],
                        (
                            "保本止损"
                            if t["be_moved"]
                            else "止损"
                        ),
                        True,
                        ts + 60_000
                    )

                    return

                if tp_hit:

                    close_trade(
                        t,
                        t["tp"],
                        "止盈",
                        False,
                        ts + 60_000
                    )

                    return

                if (
                    be_hit
                    and not t["be_moved"]
                ):

                    # 达到1R，先减仓70%
                    partial_close_trade(
                        t,
                        t["be_px"],
                        ts + 60_000
                    )

                    t["be_moved"] = True

                    sgn = (
                        1
                        if long_
                        else -1
                    )

                    if BE_COVER_COST:

                        t["sl"] = (
                            t["entry"]
                            * (
                                1
                                + sgn
                                * (
                                    FEE_MAKER
                                    + FEE_TAKER
                                )
                            )
                            / (
                                1 - sgn * STOP_SLIP
                            )
                        )

                    else:

                        t["sl"] = t["entry"]

                    tg(
                        f"🛡 {nm} 浮盈达1R, "
                        f"止损移到保本价 "
                        f"{px(t['sl'])} "
                        f"(成本 {px(t['entry'])} "
                        f"+ 手续费滑点) "
                        f"[模拟 #{t['id']}]"
                    )

                continue

            # -------------------------
            # 新版保本限价模式
            # -------------------------

            # 原始止损始终有效
            if stop_hit:

                close_trade(
                    t,
                    t["sl"],
                    "止损",
                    True,
                    ts + 60_000
                )

                return

            # 保本限价单已挂出
            # 从下一根K线开始判断

            if t["be_trig"]:

                lim_hit = (
                    h >= t["be_limit_px"]
                    if long_
                    else l <= t["be_limit_px"]
                )

                if lim_hit:

                    close_trade(
                        t,
                        t["be_limit_px"],
                        "保本限价",
                        False,
                        ts + 60_000
                    )

                    return

            # 如果此前已经达到1R，
            # 当前K线触及止盈，剩余仓位止盈
            if tp_hit:

                close_trade(
                    t,
                    t["tp"],
                    "止盈",
                    False,
                    ts + 60_000
                )

                return

            # -------------------------
            # 第一步：浮盈达到1R
            # -------------------------

            if not t["be_armed"]:

                if be_hit:

                    # 标记保本策略启动
                    t["be_armed"] = True

                    # 1R限价减仓70%
                    partial_close_trade(
                        t,
                        t["be_px"],
                        ts + 60_000
                    )

                    tg(
                        f"🛡 {nm} 浮盈达1R，保本策略启动\n"
                        f"已完成70%限价减仓\n"
                        f"剩余30%继续持有\n"
                        f"价格回到成本 "
                        f"{px(t['entry'])} 时触发保本\n"
                        f"保本限价: "
                        f"{px(t['be_limit_px'])} "
                        f"[模拟 #{t['id']}]"
                    )

            # -------------------------
            # 第二步：回到成本价
            # -------------------------

            elif not t["be_trig"]:

                back = (
                    l <= t["entry"]
                    if long_
                    else h >= t["entry"]
                )

                if back:

                    t["be_trig"] = True

                    tg(
                        f"🛡 {nm} 回到成本价, "
                        f"已挂保本限价单 "
                        f"@ {px(t['be_limit_px'])} "
                        f"(成交前原止损 "
                        f"{px(t['sl'])} 仍有效) "
                        f"[模拟 #{t['id']}]"
                    )


# =====================================================
# 十七、订单监控
# =====================================================

def monitor():

    changed = False

    for t in active_trades():

        try:

            cs = get_candles(
                t["symbol"],
                "1m",
                300
            )

        except Exception as e:

            print(
                f"{t['symbol']} "
                f"取1m K线失败: {e}"
            )

            continue

        new = [
            x
            for x in cs
            if x[0] > t["proc_ts"]
        ]

        if new:

            process_trade(
                t,
                new
            )

            changed = True

    if changed:
        save_state()


# =====================================================
# 十八、扫描交易信号
# =====================================================

def scan():

    roll_day()

    # 已取消每日亏损熔断

    try:

        symbols = get_symbols()

    except Exception as e:

        print(
            "获取合约列表失败:",
            e
        )

        LAST_SCAN.update(
            ran=True,
            n=0,
            fails=0,
            glued=0,
            err=f"获取合约列表失败: {e}"
        )

        return

    LAST_SCAN.update(
        ran=True,
        n=len(symbols),
        fails=0,
        glued=0,
        err=""
    )

    print(
        f"{fmt(time.time() * 1000)} "
        f"扫描 {len(symbols)} 个合约..."
    )

    alerted = {
        tuple(k)
        for k in STATE["alerted"]
    }

    last_mon = time.time()

    placed = 0

    st = day_stats(
        today_str()
    )

    st["scans"] += 1

    glued_cnt = 0

    for sym in symbols:

        if (
            time.time() - last_mon
            >= POLL_SEC
        ):

            monitor()

            last_mon = time.time()

        if len(active_trades()) >= MAX_POS:

            print(
                "持仓+挂单已达上限, "
                "本轮停止扫描"
            )

            break

        if any(
            t["symbol"] == sym
            for t in active_trades()
        ):

            continue

        try:

            # 第一步：15分钟信号

            sig = analyze(sym)

            glued_cnt += (
                1
                if LAST_GLUED
                else 0
            )

            time.sleep(0.06)

            if not sig:
                continue

            key = (
                sym,
                sig["bar_ts"]
            )

            if key in alerted:
                continue

            alerted.add(key)

            st["raw"] += 1

            # 第二步：过期过滤

            if (
                time.time() * 1000
                - sig["bar_close_ms"]
                > STALE_SEC * 1000
            ):

                print(
                    f"{sym} 信号已过期, 跳过"
                )

                continue

            # 第三步：高周期过滤

            if USE_HTF:

                if not htf_ok(
                    sym,
                    sig["side"],
                    sig["entry"]
                ):

                    print(
                        f"{sym} {sig['side']} "
                        "未通过高周期趋势过滤"
                    )

                    st["htf"] += 1

                    continue

            # 第四步：创建模拟订单

            if open_order(sig):

                placed += 1

                st["placed"] += 1

        except Exception as e:

            print(
                f"{sym} 失败: {e}"
            )

            LAST_SCAN["fails"] += 1

            if not LAST_SCAN["err"]:

                LAST_SCAN["err"] = (
                    f"{sym}: {e}"
                )

    LAST_SCAN["glued"] = glued_cnt

    st["glued"] = glued_cnt

    STATE["alerted"] = [
        list(k)
        for k in alerted
    ]

    save_state()

    print(
        f"本轮: 粘合 {glued_cnt} 个, "
        f"新挂单 {placed} 个, "
        f"当前活动订单 "
        f"{len(active_trades())} 个"
    )


# =====================================================
# 十九、模拟盘报告
# =====================================================

def report():

    tr = STATE["trades"]

    closed = [
        t
        for t in tr
        if t["status"] == "closed"
    ]

    wins = [
        t
        for t in closed
        if t["pnl"] > 0
    ]

    pend = sum(
        t["status"] == "pending"
        for t in tr
    )

    opened = sum(
        t["status"] == "open"
        for t in tr
    )

    canc = sum(
        t["status"] == "cancelled"
        for t in tr
    )

    total_r = sum(
        t["r_mult"]
        for t in closed
    )

    print(
        daily_summary(today_str())
    )

    print()

    print(
        f"模拟权益 {STATE['equity']:.1f} "
        f"(起始 {START_EQUITY:.0f})"
    )

    print(
        f"挂单 {pend} | "
        f"持仓 {opened} | "
        f"已平 {len(closed)} | "
        f"已撤单 {canc}"
    )

    if closed:

        print(
            f"胜率 {len(wins) / len(closed) * 100:.0f}% "
            f"| 平均 {total_r / len(closed):+.2f}R "
            f"| 合计 {total_r:+.2f}R"
        )

        for t in closed[-10:]:

            partial_info = ""

            if t.get("partial_closed"):

                partial_info = (
                    f" 1R减仓:{t['partial_pnl']:+.2f}U"
                )

            print(
                f"  #{t['id']} "
                f"{t['symbol']} "
                f"{t['side']} "
                f"{t['exit_reason']} "
                f"{t['r_mult']:+.2f}R "
                f"累计:{t['pnl']:+.2f}U"
                f"{partial_info}"
            )


# =====================================================
# 二十、自检
# =====================================================

def selftest():

    syms = get_symbols()

    print(
        f"合约数(成交额>={MIN_QUOTE_VOL:,.0f}): "
        f"{len(syms)}, 前5: {syms[:5]}"
    )

    for g in (
        "15m",
        "1H",
        "4H",
        "1m"
    ):

        cs = get_candles(
            "BTCUSDT",
            g,
            300
        )

        if not cs:

            print(
                f"BTCUSDT {g}: 无已收盘K线"
            )

            continue

        print(
            f"BTCUSDT {g}: "
            f"{len(cs)} 根已收盘, "
            f"最后一根 {fmt(cs[-1][0])} "
            f"收盘价 {cs[-1][4]}"
        )

    print(
        "BTCUSDT 当前信号:",
        analyze("BTCUSDT")
    )

    cs = get_candles(
        "BTCUSDT",
        "15m",
        2
    )

    if cs:

        print(
            "BTCUSDT 做多过滤测试:",
            htf_ok(
                "BTCUSDT",
                "long",
                cs[-1][4]
            )
        )

    print("自检完成")


# =====================================================
# 二十一、单次运行
# =====================================================

def once():

    load_state()

    roll_day()

    monitor()

    scan()

    monitor()

    maybe_daily_summary()

    maybe_heartbeat()

    save_state()


# =====================================================
# 二十二、心跳监控
# =====================================================

def maybe_heartbeat():

    now = time.time()

    n = LAST_SCAN["n"]

    fails = LAST_SCAN["fails"]

    if (
        LAST_SCAN["ran"]
        and (
            n == 0
            or fails > max(5, n * 0.3)
        )
    ):

        if (
            now
            - STATE.get("last_err_alert", 0)
            >= 3600
        ):

            STATE["last_err_alert"] = now

            tg(
                f"⚠️ 扫描异常 "
                f"{fmt(now * 1000)}\n"
                f"扫描 {n} 个, "
                f"失败 {fails} 个\n"
                f"首个错误: "
                f"{LAST_SCAN['err'][:200]}"
            )

            save_state()

        return

    if (
        HEARTBEAT_HOURS
        and now
        - STATE.get("last_heartbeat", 0)
        >= HEARTBEAT_HOURS * 3600
    ):

        STATE["last_heartbeat"] = now

        s_ = today_stats(
            today_str()
        )

        if LAST_SCAN["ran"]:

            scan_txt = (
                f"最近一轮: 扫描 {n} 个, "
                f"失败 {fails} 个, "
                f"粘合 {LAST_SCAN['glued']} 个"
            )

        else:

            scan_txt = (
                "等待下一轮扫描"
            )

        tg(
            f"💓 模拟盘运行正常 "
            f"{fmt(now * 1000)}\n"
            f"{scan_txt}\n"
            f"活动订单 {len(active_trades())} | "
            f"今日 {s_['w']}胜{s_['l']}负 | "
            f"权益 {STATE['equity']:.1f}"
        )

        save_state()


# =====================================================
# 二十三、15分钟扫描边界
# =====================================================

def next_boundary(now):

    return (
        (now // 900 + 1) * 900 + 8
    )


# =====================================================
# 二十四、主程序
# =====================================================

def main():

    load_state()

    roll_day()

    tg(
        f"🤖 模拟盘机器人启动 | "
        f"权益 {STATE['equity']:.1f} | "
        f"活动订单 {len(active_trades())}\n"
        f"过滤器: 1H MA5 + "
        f"1H EMA30/60 + "
        f"4H EMA30/60\n"
        f"做多: 价格在MA5上方, "
        f"1H/4H EMA30>EMA60\n"
        f"做空: 价格在MA5下方, "
        f"1H/4H EMA30<EMA60\n"
        f"1R管理: 限价减仓70%, "
        f"剩余30%执行原保本策略\n"
        f"每日亏损熔断: 已关闭"
    )

    nxt = next_boundary(
        time.time()
    )

    while True:

        try:

            monitor()

            maybe_daily_summary()

            if time.time() >= nxt:

                scan()

                maybe_heartbeat()

                nxt = next_boundary(
                    time.time()
                )

        except Exception:

            traceback.print_exc()

        time.sleep(POLL_SEC)


# =====================================================
# 二十五、程序入口
# =====================================================

if __name__ == "__main__":

    if "--selftest" in sys.argv:

        selftest()

    elif "--once" in sys.argv:

        once()

    elif "--report" in sys.argv:

        load_state()

        report()

    else:

        main()
