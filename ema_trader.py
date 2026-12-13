#!/usr/bin/env python3
"""
EMA30/60/120 粘合 + 单根K线穿越 —— 模拟盘常驻机器人 (只用 Bitget 公开行情, 不需要 API Key)

规则:
  入场   信号K线收盘价(触发价=成本)挂限价单
  止盈   限价单, 成本价 ± 2% (价格涨跌幅)
  止损   三线另一侧 ± 0.5ATR, 它与成本的距离 = 1R
  撤单   限价单还没成交, 价格先到止盈价 -> 撤销挂单
  保本   持仓浮盈 >= 1R 后, 价格回到成本价(触发价=成本) -> 挂限价平仓单, 委托价 = 成本 ± 2%收益率
         (2% 为保证金收益率, 按 DISPLAY_LEVERAGE 折算成价格; 限价单成交前原止损始终有效)
  风控   每单风险 RISK_PCT, 最多 MAX_POS 单, 单日亏损达 DAILY_LOSS_PCT 停止开新单

依赖: pip install requests   (不需要 pandas / ccxt, 手机 Termux 也能装)
环境变量: TG_TOKEN, TG_CHAT_ID (不设置则只打印)

用法:
  python ema_trader.py --selftest   # 检查接口连通和数据解析
  python ema_trader.py              # 常驻运行 (适合一直开着的手机/小主机/VPS)
  python ema_trader.py --once       # 单次运行: 推进订单 + 扫描一轮 (适合 GitHub Actions 每15分钟触发)
  python ema_trader.py --report     # 查看模拟盘统计
"""
import datetime
import json
import os
import sys
import time
import traceback

import requests

# ===================== 参数 =====================
API = "https://api.bitget.com"
PRODUCT = "USDT-FUTURES"

# --- 信号 (与之前的扫描器一致) ---
LEN1, LEN2, LEN3 = 30, 60, 120
ATR_LEN = 14
GLUE_MULT = 0.8
GLUE_BARS = 3
SL_BUF = 0.5
USE_HTF = True
HTF_LEN = 120
MIN_QUOTE_VOL = 5_000_000
MAX_SYMBOLS = 300

# --- 下单规则 ---
TP_PCT = 0.02            # 止盈: 成本价 ±2% (价格涨跌幅)
MIN_R_PCT = 0.002        # 止损距离小于 0.2% 的信号跳过 (仓位会被放得过大)
MAX_R_PCT = 0.02         # 止损距离大于 2% 的信号跳过 (此时止盈不足 1R, 保本规则也无从触发)
PENDING_TTL_MIN = 0      # 挂单最长等待分钟数, 0 = 不限 (你的规则里没有, 默认关闭)
STALE_SEC = 600          # 信号K线收盘超过这么多秒才处理, 视为过期不挂单

# --- 模拟账户与风控 ---
START_EQUITY = 10000.0
RISK_PCT = 0.01          # 每单风险 = 权益 1%
MAX_LEV = 5.0            # 名义仓位上限 = 权益 x 杠杆
MAX_POS = 5              # 同时挂单+持仓上限
DAILY_LOSS_PCT = 0.03    # 单日已实现亏损达 3% 停止开新单

# --- 费用 (Bitget 合约默认费率, 按实际账户修改) ---
FEE_MAKER = 0.0002
FEE_TAKER = 0.0006
STOP_SLIP = 0.0005       # 止损成交的不利滑点
BE_MODE = "limit"        # "limit": 回到成本价触发后挂限价单(当前规则); "stop": 旧方式, 浮盈1R直接把止损移到保本价
BE_LIMIT_ROI = 0.02      # 保本限价单的委托价 = 成本 ± 此保证金收益率 / 杠杆
BE_COVER_COST = True     # 保本止损 = 成本价 + 往返手续费 + 滑点, 触发后净收益约为 0 (False 则直接放在成本价)

# --- 消息展示 ---
DISPLAY_LEVERAGE = 10    # 展示"保证金收益率"(价格涨跌幅 x 杠杆), 同时用于把 BE_LIMIT_ROI 折算成价格, 不影响仓位计算
SUMMARY_TIME = (23, 45)  # 每天这个时间之后(北京时间)推送一次当日战绩

# --- 运行 ---
HEARTBEAT_HOURS = 2      # 每隔这么多小时推一条"运行正常"心跳, 0 = 关闭; 扫描大面积失败时会立即告警
POLL_SEC = 20            # 检查订单的间隔
LOCAL_TZ = datetime.timezone(datetime.timedelta(hours=8))
STATE_FILE = "paper_state.json"
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")

GRAN_MS = {"1m": 60_000, "15m": 900_000, "1H": 3_600_000}
SESSION = requests.Session()
LAST_GLUED = False
LAST_SCAN = {"ran": False, "n": 0, "fails": 0, "glued": 0, "err": ""}

STATE = {
    "equity": START_EQUITY,
    "day": "",
    "day_start_equity": START_EQUITY,
    "next_id": 1,
    "alerted": [],      # [symbol, bar_ts]
    "summary_day": "",
    "stats": {},        # 每日扫描统计 {日期: {...}}
    "trades": [],
}


# ===================== 工具 =====================
def fmt(ts_ms):
    return datetime.datetime.fromtimestamp(ts_ms / 1000, LOCAL_TZ).strftime("%m-%d %H:%M")


def px(x):
    return f"{x:.6g}"


def base(symbol):
    return symbol[:-4] if symbol.endswith("USDT") else symbol


def dur_str(ms):
    m = max(int(ms // 60000), 0)
    h, m = divmod(m, 60)
    return f"{h} hr {m} min" if h else f"{m} min"


def day_of(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, LOCAL_TZ).strftime("%Y-%m-%d")


def tg(text):
    print(text, flush=True)
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    try:
        r = SESSION.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=10,
        )
        if not r.ok:
            print("Telegram 返回错误:", r.status_code, r.text)
    except Exception as e:
        print("Telegram 发送失败:", e)


def migrate_trade(t):
    """给旧版本保存的订单补上新字段, 避免 KeyError。"""
    sgn = 1 if t.get("side") == "long" else -1
    t.setdefault("be_moved", False)
    t.setdefault("be_armed", False)
    t.setdefault("be_trig", False)
    t.setdefault("be_limit_px", t["entry"] * (1 + sgn * BE_LIMIT_ROI / DISPLAY_LEVERAGE))
    t.setdefault("exit_ms", None)
    t.setdefault("result", "")
    t.setdefault("fill_ts", None)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            STATE.update(json.load(f))
        for t in STATE["trades"]:
            migrate_trade(t)
    except FileNotFoundError:
        pass
    except Exception as e:
        print("读取状态失败, 使用新状态:", e)


def save_state():
    cutoff = (time.time() - 3 * 86400) * 1000
    STATE["alerted"] = [k for k in STATE["alerted"] if k[1] >= cutoff]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


# ===================== 行情 =====================
def http_get(path, params=None):
    last = None
    for attempt in range(3):
        try:
            r = SESSION.get(API + path, params=params, timeout=15)
            if r.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            j = r.json()
            if j.get("code") != "00000":
                raise RuntimeError(f"Bitget 错误 {j.get('code')}: {j.get('msg')}")
            return j["data"]
        except Exception as e:
            last = e
            time.sleep(0.5 * (attempt + 1))
    raise last


def get_symbols():
    data = http_get("/api/v2/mix/market/tickers", {"productType": PRODUCT})
    rows = []
    for t in data:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        vol = float(t.get("usdtVolume") or t.get("quoteVolume") or 0)
        if vol >= MIN_QUOTE_VOL:
            rows.append((sym, vol))
    rows.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in rows[:MAX_SYMBOLS]]


def get_candles(symbol, gran, limit=300):
    """返回已收盘 K 线, 旧->新, 每根 (ts, o, h, l, c)。"""
    data = http_get(
        "/api/v2/mix/market/candles",
        {"symbol": symbol, "productType": PRODUCT, "granularity": gran, "limit": str(limit)},
    )
    now_ms = int(time.time() * 1000)
    bar = GRAN_MS[gran]
    out = []
    for r in data:
        ts = int(r[0])
        if ts + bar <= now_ms:
            out.append((ts, float(r[1]), float(r[2]), float(r[3]), float(r[4])))
    out.sort(key=lambda x: x[0])
    return out


# ===================== 指标与信号 =====================
def ema(vals, span):
    a = 2.0 / (span + 1)
    out, prev = [], None
    for v in vals:
        prev = v if prev is None else a * v + (1 - a) * prev
        out.append(prev)
    return out


def atr_series(h, l, c, n):
    a = 1.0 / n
    out, prev = [], None
    for i in range(len(c)):
        tr = h[i] - l[i] if i == 0 else max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        prev = tr if prev is None else a * tr + (1 - a) * prev
        out.append(prev)
    return out


def analyze(symbol):
    cs = get_candles(symbol, "15m", 300)
    if len(cs) < LEN3 * 2:
        return None
    o = [x[1] for x in cs]
    h = [x[2] for x in cs]
    l = [x[3] for x in cs]
    c = [x[4] for x in cs]
    e1, e2, e3 = ema(c, LEN1), ema(c, LEN2), ema(c, LEN3)
    atr = atr_series(h, l, c, ATR_LEN)

    def hi_(k): return max(e1[k], e2[k], e3[k])
    def lo_(k): return min(e1[k], e2[k], e3[k])
    def glued(k): return (hi_(k) - lo_(k)) <= atr[k] * GLUE_MULT

    i = len(c) - 1
    global LAST_GLUED
    LAST_GLUED = glued(i)
    glued_recent = any(glued(k) for k in range(i - GLUE_BARS, i))
    hi, lo = hi_(i), lo_(i)
    # 单根K线实体一次穿过三条EMA
    long_sig = o[i] < lo and c[i] > hi and glued_recent
    short_sig = o[i] > hi and c[i] < lo and glued_recent
    if not (long_sig or short_sig):
        return None
    side = "long" if long_sig else "short"
    sl = lo - atr[i] * SL_BUF if side == "long" else hi + atr[i] * SL_BUF
    return {
        "symbol": symbol, "side": side, "bar_ts": cs[i][0],
        "bar_close_ms": cs[i][0] + GRAN_MS["15m"],
        "entry": c[i], "sl": sl,
    }


def htf_ok(symbol, side):
    cs = get_candles(symbol, "1H", 300)
    if len(cs) < HTF_LEN + 5:
        return False
    c = [x[4] for x in cs]
    e = ema(c, HTF_LEN)
    if side == "long":
        return c[-1] > e[-1] and e[-1] > e[-2]
    return c[-1] < e[-1] and e[-1] < e[-2]


# ===================== 模拟交易 =====================
def active_trades():
    return [t for t in STATE["trades"] if t["status"] in ("pending", "open")]


def today_str():
    return datetime.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")


def roll_day():
    d = today_str()
    if STATE["day"] != d:
        STATE["day"] = d
        STATE["day_start_equity"] = STATE["equity"]


def daily_paused():
    lost = STATE["day_start_equity"] - STATE["equity"]
    return lost >= DAILY_LOSS_PCT * STATE["day_start_equity"]


def today_stats(day):
    ts = [t for t in STATE["trades"] if t["status"] == "closed" and t.get("exit_ms") and day_of(t["exit_ms"]) == day]
    w = [t for t in ts if t.get("result") == "win"]
    l = [t for t in ts if t.get("result") == "loss"]
    b = [t for t in ts if t.get("result") == "be"]
    rate = f"{len(w) / (len(w) + len(l)) * 100:.0f}%" if (w or l) else "—"
    return {
        "n": len(ts), "w": len(w), "l": len(l), "b": len(b), "rate": rate,
        "r": sum(t["r_mult"] for t in ts), "pnl": sum(t["pnl"] for t in ts),
        "best": max((t["r_mult"] for t in ts), default=0.0),
        "worst": min((t["r_mult"] for t in ts), default=0.0),
    }


def footer():
    s_ = today_stats(today_str())
    be = f"{s_['b']}平 " if s_["b"] else ""
    return f"今日 {s_['w']}胜{s_['l']}负 {be}胜率 {s_['rate']}"


def daily_summary(day):
    s_ = today_stats(day)
    created = [t for t in STATE["trades"] if day_of(t["created_ms"]) == day]
    canc = sum(t["status"] == "cancelled" for t in created)
    left = len(active_trades())
    base_eq = STATE["day_start_equity"] or START_EQUITY
    return (
        f"📊 模拟盘当日战绩 {day}\n"
        f"已平仓 {s_['n']} 笔: ✅止盈 {s_['w']} | ❌止损 {s_['l']} | ➖保本 {s_['b']}\n"
        f"胜率 {s_['rate']} (不含保本)\n"
        f"合计 {s_['r']:+.2f}R ({s_['pnl']:+.1f} USDT, {s_['pnl'] / base_eq * 100:+.2f}%)\n"
        f"最好 {s_['best']:+.2f}R | 最差 {s_['worst']:+.2f}R\n"
        f"撤单 {canc} | 未了结 {left}\n"
        f"{stats_line(day)}\n"
        f"模拟权益 {STATE['equity']:.1f}"
    )


def day_stats(day):
    st = STATE["stats"].setdefault(day, {"scans": 0, "raw": 0, "htf": 0, "placed": 0, "glued": 0})
    for old in sorted(STATE["stats"])[:-7]:
        STATE["stats"].pop(old, None)
    return st


def stats_line(day):
    st = STATE["stats"].get(day)
    if not st:
        return "📡 今日尚无扫描记录"
    return (f"📡 扫描 {st['scans']} 轮 | 出现信号 {st['raw']} | 1H过滤 {st['htf']} | "
            f"挂单 {st['placed']} | 最近一轮粘合 {st['glued']}")


def maybe_daily_summary():
    now = datetime.datetime.now(LOCAL_TZ)
    d = now.strftime("%Y-%m-%d")
    if (now.hour, now.minute) >= SUMMARY_TIME and STATE.get("summary_day") != d:
        STATE["summary_day"] = d
        tg(daily_summary(d))
        save_state()


def tag(t):
    return f"[模拟] #{t['id']} {t['symbol']} {'做多' if t['side'] == 'long' else '做空'}"


def open_order(sig):
    """按规则创建限价挂单。返回 True 表示已挂单。"""
    entry, sl, side = sig["entry"], sig["sl"], sig["side"]
    r_dist = abs(entry - sl)
    r_pct = r_dist / entry
    if r_pct < MIN_R_PCT or r_pct > MAX_R_PCT:
        print(f"{sig['symbol']} 止损距离 {r_pct * 100:.2f}% 不在 [{MIN_R_PCT * 100:.1f}%, {MAX_R_PCT * 100:.1f}%], 跳过")
        return False
    eq = STATE["equity"]
    risk_amt = eq * RISK_PCT
    notional = min(risk_amt / r_pct, eq * MAX_LEV)
    risk_amt = notional * r_pct   # 若被杠杆上限压低, 实际风险按比例减小
    sgn = 1 if side == "long" else -1
    t = {
        "id": STATE["next_id"], "symbol": sig["symbol"], "side": side, "status": "pending",
        "entry": entry, "sl0": sl, "sl": sl, "tp": entry * (1 + sgn * TP_PCT),
        "r_dist": r_dist, "be_px": entry + sgn * r_dist, "be_moved": False,
        "be_armed": False, "be_trig": False,
        "be_limit_px": entry * (1 + sgn * BE_LIMIT_ROI / DISPLAY_LEVERAGE),
        "notional": notional, "risk_amt": risk_amt,
        "created_ms": int(time.time() * 1000),
        "proc_ts": int(time.time() // 60 * 60 * 1000),   # 只处理挂单创建之后的 1m K 线
        "fill_ts": None, "exit_ms": None, "result": "", "exit_px": None, "exit_reason": "", "pnl": 0.0, "r_mult": 0.0,
    }
    STATE["next_id"] += 1
    STATE["trades"].append(t)
    dir_ = "🟢做多" if side == "long" else "🔴做空"
    tg(
        f"{dir_}{sig['symbol']}.P 入场: {px(entry)} 目标: {px(t['tp'])} 止损: {px(sl)}\n"
        f"(限价挂单 #{t['id']}, 目标 {'+' if sgn > 0 else '-'}{TP_PCT * 100:.0f}%, R={r_pct * 100:.2f}%)\n"
        + (("保本: 止盈价不足 1R, 本单不会触发保本\n" if (sgn * (t["tp"] - t["be_px"]) <= 0)
            else f"保本: 浮盈1R({px(t['be_px'])})后回到成本, 挂限价 {px(t['be_limit_px'])}\n")
           if BE_MODE == "limit" else f"保本触发 {px(t['be_px'])} (浮盈1R)\n")
        + f"仓位 {notional:.0f} USDT, 风险 {risk_amt:.1f}\n"
        f"信号K线收盘 {fmt(sig['bar_close_ms'])} [模拟]"
    )
    return True


def close_trade(t, exit_px, reason, taker, exit_ms):
    sgn = 1 if t["side"] == "long" else -1
    if taker:   # 止损类: 不利滑点
        exit_px = exit_px * (1 - sgn * STOP_SLIP)
    gross = sgn * (exit_px / t["entry"] - 1)
    fee = FEE_MAKER + (FEE_TAKER if taker else FEE_MAKER)
    pnl = t["notional"] * (gross - fee)
    if reason == "止盈":
        result = "win"
    elif reason == "保本限价" or t["be_moved"]:
        result = "be"
    else:
        result = "loss"
    t.update(status="closed", exit_px=exit_px, exit_reason=reason, pnl=pnl, exit_ms=exit_ms, result=result,
             r_mult=pnl / t["risk_amt"] if t["risk_amt"] else 0.0)
    STATE["equity"] += pnl
    roi = (gross - fee) * DISPLAY_LEVERAGE * 100
    name = f"#{base(t['symbol'])}/USDT"
    if result == "win":
        head = f"{name} Take-Profit ✅\nProfit: {roi:.4f}% 📈"
    elif reason == "保本限价":
        head = f"{name} 保本限价成交 🔒\nProfit: {roi:.4f}%"
    elif result == "be":
        head = f"{name} 保本出场 ➖\nProfit: {roi:.4f}%"
    else:
        head = f"{name} Stop-Loss ❌\nLoss: {roi:.4f}% 📉"
    hold = exit_ms - (t["fill_ts"] or exit_ms)
    tg(
        f"{head} ({DISPLAY_LEVERAGE}x)\n"
        f"Period: {dur_str(hold)} ⏰\n"
        f"{t['r_mult']:+.2f}R | 价格 {gross * 100:+.2f}% | 出场 {px(exit_px)}\n"
        f"{footer()} [模拟]"
    )


def process_trade(t, candles):
    """用已收盘的 1m K 线推进一笔订单。candles 旧->新。"""
    migrate_trade(t)
    long_ = t["side"] == "long"
    for ts, o, h, l, c in candles:
        t["proc_ts"] = ts
        if t["status"] == "pending":
            filled = (l <= t["entry"]) if long_ else (h >= t["entry"])
            hit_tp = (h >= t["tp"]) if long_ else (l <= t["tp"])
            if filled:
                t["status"] = "open"
                t["fill_ts"] = ts
                tg(f"🔔 #{base(t['symbol'])}/USDT 限价成交 @ {px(t['entry'])} [模拟 #{t['id']}]")
                # 保守处理: 成交这一根里若同时触及止损, 按止损处理
                if (l <= t["sl"]) if long_ else (h >= t["sl"]):
                    close_trade(t, t["sl"], "止损", True, ts + 60_000)
                    return
                continue
            if hit_tp:
                t["status"] = "cancelled"
                t["exit_reason"] = "价格先到止盈价, 未成交, 撤单"
                tg(f"🚫 #{base(t['symbol'])}/USDT 挂单撤销: {t['exit_reason']} [模拟 #{t['id']}]")
                return
            if PENDING_TTL_MIN and ts - t["created_ms"] > PENDING_TTL_MIN * 60_000:
                t["status"] = "cancelled"
                t["exit_reason"] = f"挂单超过 {PENDING_TTL_MIN} 分钟未成交, 撤单"
                tg(f"❌ {tag(t)} {t['exit_reason']}")
                return
        elif t["status"] == "open":
            stop_hit = (l <= t["sl"]) if long_ else (h >= t["sl"])
            tp_hit = (h >= t["tp"]) if long_ else (l <= t["tp"])
            be_hit = (h >= t["be_px"]) if long_ else (l <= t["be_px"])
            nm = f"#{base(t['symbol'])}/USDT"
            if BE_MODE == "stop" or t.get("be_moved"):
                # 旧方式: 浮盈1R直接把止损移到保本价
                if stop_hit:   # 同一根里止损与止盈都触及时, 保守按止损
                    close_trade(t, t["sl"], "保本止损" if t["be_moved"] else "止损", True, ts + 60_000)
                    return
                if tp_hit:
                    close_trade(t, t["tp"], "止盈", False, ts + 60_000)
                    return
                if be_hit and not t["be_moved"]:
                    t["be_moved"] = True
                    sgn = 1 if long_ else -1
                    if BE_COVER_COST:
                        t["sl"] = t["entry"] * (1 + sgn * (FEE_MAKER + FEE_TAKER)) / (1 - sgn * STOP_SLIP)
                    else:
                        t["sl"] = t["entry"]
                    tg(f"🛡 {nm} 浮盈达 1R, 止损移到保本价 {px(t['sl'])} "
                       f"(成本 {px(t['entry'])} + 手续费滑点) [模拟 #{t['id']}]")
                continue

            # ---- 新规则: 触发价=成本, 触发后挂限价单(成本 ± 2%收益率) ----
            if stop_hit:   # 原止损始终有效 (保守: 同一根里先按止损)
                close_trade(t, t["sl"], "止损", True, ts + 60_000)
                return
            if t["be_trig"]:   # 限价单已挂出, 从下一根起判断成交
                lim_hit = (h >= t["be_limit_px"]) if long_ else (l <= t["be_limit_px"])
                if lim_hit:
                    close_trade(t, t["be_limit_px"], "保本限价", False, ts + 60_000)
                    return
            if tp_hit:
                close_trade(t, t["tp"], "止盈", False, ts + 60_000)
                return
            if not t["be_armed"]:
                if be_hit:
                    t["be_armed"] = True
                    tg(f"🛡 {nm} 浮盈达 1R, 保本单就绪: 价格回到成本 {px(t['entry'])} 时触发, "
                       f"挂限价 {px(t['be_limit_px'])} [模拟 #{t['id']}]")
            elif not t["be_trig"]:
                back = (l <= t["entry"]) if long_ else (h >= t["entry"])
                if back:
                    t["be_trig"] = True
                    tg(f"🛡 {nm} 回到成本价, 已挂保本限价单 @ {px(t['be_limit_px'])} "
                       f"(成交前原止损 {px(t['sl'])} 仍有效) [模拟 #{t['id']}]")


def monitor():
    changed = False
    for t in active_trades():
        try:
            cs = get_candles(t["symbol"], "1m", 300)
        except Exception as e:
            print(f"{t['symbol']} 取 1m K线失败: {e}")
            continue
        new = [x for x in cs if x[0] > t["proc_ts"]]
        if new:
            process_trade(t, new)
            changed = True
    if changed:
        save_state()


# ===================== 扫描 =====================
def scan():
    roll_day()
    if daily_paused():
        print("已触发单日亏损上限, 今日不再开新单")
        return
    try:
        symbols = get_symbols()
    except Exception as e:
        print("获取合约列表失败:", e)
        LAST_SCAN.update(ran=True, n=0, fails=0, glued=0, err=f"获取合约列表失败: {e}")
        return
    LAST_SCAN.update(ran=True, n=len(symbols), fails=0, glued=0, err="")
    print(f"{fmt(time.time() * 1000)} 扫描 {len(symbols)} 个合约...")
    alerted = {tuple(k) for k in STATE["alerted"]}
    last_mon = time.time()
    placed = 0
    st = day_stats(today_str())
    st["scans"] += 1
    glued_cnt = 0
    for sym in symbols:
        if time.time() - last_mon >= POLL_SEC:
            monitor()
            last_mon = time.time()
        if len(active_trades()) >= MAX_POS:
            print("持仓+挂单已达上限, 本轮停止扫描")
            break
        if any(t["symbol"] == sym for t in active_trades()):
            continue
        try:
            sig = analyze(sym)
            glued_cnt += 1 if LAST_GLUED else 0
            time.sleep(0.06)
            if not sig:
                continue
            key = (sym, sig["bar_ts"])
            if key in alerted:
                continue
            alerted.add(key)
            st["raw"] += 1
            if time.time() * 1000 - sig["bar_close_ms"] > STALE_SEC * 1000:
                print(f"{sym} 信号已过期, 跳过")
                continue
            if USE_HTF and not htf_ok(sym, sig["side"]):
                print(f"{sym} {sig['side']} 被 1H 趋势过滤")
                st["htf"] += 1
                continue
            if open_order(sig):
                placed += 1
                st["placed"] += 1
        except Exception as e:
            print(f"{sym} 失败: {e}")
            LAST_SCAN["fails"] += 1
            if not LAST_SCAN["err"]:
                LAST_SCAN["err"] = f"{sym}: {e}"
    LAST_SCAN["glued"] = glued_cnt
    st["glued"] = glued_cnt
    STATE["alerted"] = [list(k) for k in alerted]
    save_state()
    print(f"本轮: 粘合 {glued_cnt} 个, 新挂单 {placed} 个, 当前活动订单 {len(active_trades())} 个")


# ===================== 报告 / 自检 / 主循环 =====================
def report():
    tr = STATE["trades"]
    closed = [t for t in tr if t["status"] == "closed"]
    wins = [t for t in closed if t["pnl"] > 0]
    pend = sum(t["status"] == "pending" for t in tr)
    opened = sum(t["status"] == "open" for t in tr)
    canc = sum(t["status"] == "cancelled" for t in tr)
    total_r = sum(t["r_mult"] for t in closed)
    print(daily_summary(today_str()))
    print()
    print(f"模拟权益 {STATE['equity']:.1f} (起始 {START_EQUITY:.0f})")
    print(f"挂单 {pend} | 持仓 {opened} | 已平 {len(closed)} | 已撤单 {canc}")
    if closed:
        print(f"胜率 {len(wins) / len(closed) * 100:.0f}% | 平均 {total_r / len(closed):+.2f}R | 合计 {total_r:+.2f}R")
        for t in closed[-10:]:
            print(f"  #{t['id']} {t['symbol']} {t['side']} {t['exit_reason']} {t['r_mult']:+.2f}R")


def selftest():
    syms = get_symbols()
    print(f"合约数(成交额>={MIN_QUOTE_VOL:,.0f}): {len(syms)}, 前5: {syms[:5]}")
    for g in ("15m", "1H", "1m"):
        cs = get_candles("BTCUSDT", g, 300)
        print(f"BTCUSDT {g}: {len(cs)} 根已收盘, 最后一根 {fmt(cs[-1][0])} 收盘价 {cs[-1][4]}")
    print("BTCUSDT 当前信号:", analyze("BTCUSDT"))
    print("自检完成")


def once():
    """单次运行: 先推进已有订单, 再扫描新信号, 再推进一次, 最后存档。"""
    load_state()
    roll_day()
    monitor()
    scan()
    monitor()
    maybe_daily_summary()
    maybe_heartbeat()
    save_state()


def maybe_heartbeat():
    now = time.time()
    n, fails = LAST_SCAN["n"], LAST_SCAN["fails"]
    if LAST_SCAN["ran"] and (n == 0 or fails > max(5, n * 0.3)):
        if now - STATE.get("last_err_alert", 0) >= 3600:
            STATE["last_err_alert"] = now
            tg(f"⚠️ 扫描异常 {fmt(now * 1000)}\n扫描 {n} 个, 失败 {fails} 个\n首个错误: {LAST_SCAN['err'][:200]}")
            save_state()
        return
    if HEARTBEAT_HOURS and now - STATE.get("last_heartbeat", 0) >= HEARTBEAT_HOURS * 3600:
        STATE["last_heartbeat"] = now
        s_ = today_stats(today_str())
        if LAST_SCAN["ran"]:
            scan_txt = f"最近一轮: 扫描 {n} 个, 失败 {fails} 个, 粘合 {LAST_SCAN['glued']} 个"
        else:
            scan_txt = "今日已触发亏损上限, 暂停开新单"
        tg(
            f"💓 模拟盘运行正常 {fmt(now * 1000)}\n{scan_txt}\n"
            f"活动订单 {len(active_trades())} | 今日 {s_['w']}胜{s_['l']}负 | 权益 {STATE['equity']:.1f}"
        )
        save_state()


def next_boundary(now):
    return (now // 900 + 1) * 900 + 8   # 每根15m K线收盘后 8 秒


def main():
    load_state()
    roll_day()
    tg(f"🤖 模拟盘机器人启动 | 权益 {STATE['equity']:.1f} | 活动订单 {len(active_trades())}")
    nxt = next_boundary(time.time())
    while True:
        try:
            monitor()
            maybe_daily_summary()
            if time.time() >= nxt:
                scan()
                maybe_heartbeat()
                nxt = next_boundary(time.time())
        except Exception:
            traceback.print_exc()
        time.sleep(POLL_SEC)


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
