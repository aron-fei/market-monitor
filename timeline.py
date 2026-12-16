#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个股当日分时 + 5 日线位置（2026-12-16）。

为什么要有：确认台弹出的每一张买入单，都是在"这只票现在处于什么位置"这个前提下做的
决定，而卡片上只有建议价和建议手数——看不到它是往上走还是往下砸、是不是刚破了 5 日线。
人得另开行情软件查一遍，一秒钟的窗口就过去了。这个模块让前端能在卡片里直接画出来。

数据源（都是腾讯，和 recap_confirm.py 同一套）：
    分时  https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sz003032
    日K  https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param=sz003032,day,,,12,
          ⚠️ 必须不复权：分时是真实价，用 qfq 前复权价算 MA5，除权票会和现价差一大截。

MA5 口径（关键，别搞错）：
    常规分时图上的「5 日均线」是 (前4日收盘 + 现价)/5，随现价变动而变动。它和现价比较时：
        现价 > (S4 + 现价)/5  ⟺  4·现价 > S4  ⟺  现价 > S4/4
    所以「站上 5 日线」等价于「现价 > 前 4 日收盘均值」，一条不变的水平线就能判定，
    不必跟着价格抖。ma5_line 就是这个临界价，ma5_prev 是昨收时的 MA5（给人看位置差多少）。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from urllib.request import Request, urlopen

_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"}
_CACHE: dict[str, tuple[float, dict]] = {}
_LOCK = threading.Lock()
_TTL = 20.0          # 盘中 20 秒内的重复点开直接吃缓存


def qt_symbol(symbol: str) -> str:
    """003032 / 003032.SZ / 600410.SS / sh600410 → sh600410 / sz003032"""
    s = str(symbol or "").strip().lower()
    if s.startswith(("sh", "sz", "bj")):
        return s
    code, _, mkt = s.partition(".")
    mkt = mkt.upper()
    if mkt in ("SZ",):
        return "sz" + code
    if mkt in ("SS", "SH"):
        return "sh" + code
    if code.startswith("6"):
        return "sh" + code
    if code.startswith(("4", "8", "92")):
        return "bj" + code
    return "sz" + code


def _get(url: str) -> bytes:
    req = Request(url, headers=_UA)
    with urlopen(req, timeout=12) as r:
        return r.read()


def _minute(sec: str) -> dict:
    raw = _get("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=%s" % sec)
    d = json.loads(raw.decode("utf-8", "ignore"))
    node = (d.get("data") or {}).get(sec) or {}
    return node


def _day_k(sec: str, n: int = 14) -> list:
    """不复权日 K：[[日期, 开, 收, 高, 低, 量(手), {}, 换手%, 额(万)], ...]"""
    url = ("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
           "?param=%s,day,,,%d," % (sec, n))
    d = json.loads(_get(url).decode("utf-8", "ignore"))
    node = (d.get("data") or {}).get(sec) or {}
    return node.get("day") or node.get("qfqday") or []


def _f(x, default=None):
    try:
        v = float(x)
        return v
    except (TypeError, ValueError):
        return default


def build(symbol: str) -> dict:
    """组装一只票的当日分时 + 5 日线位置。任何异常都抛给调用方，由路由转成 error 字段。"""
    sec = qt_symbol(symbol)
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(sec)
        if hit and now - hit[0] < _TTL:
            return hit[1]

    node = _minute(sec)
    dnode = node.get("data") or {}
    day = str(dnode.get("date") or "")
    rows = dnode.get("data") or []
    qt = (node.get("qt") or {}).get(sec) or []

    # 分时行格式："0930 9.50 491 159575.00" → 时间 / 价 / 累计量(手) / 累计额(元)
    points, vols = [], []
    last_cum = 0.0
    for r in rows:
        p = str(r).split()
        if len(p) < 2:
            continue
        t = p[0]
        px = _f(p[1])
        if px is None:
            continue
        cum = _f(p[2], last_cum) or last_cum
        amt = _f(p[3], 0.0) or 0.0
        avg = (amt / (cum * 100.0)) if cum > 0 and amt > 0 else px
        points.append([t, round(px, 3), round(avg, 3)])
        vols.append(max(0.0, cum - last_cum))
        last_cum = cum
    if not points:
        raise RuntimeError("分时无数据（可能停牌或代码不对：%s）" % sec)

    price = _f(qt[3]) if len(qt) > 3 else None
    prev_close = _f(qt[4]) if len(qt) > 4 else None
    open_px = _f(qt[5]) if len(qt) > 5 else None
    high = _f(qt[33]) if len(qt) > 33 else None
    low = _f(qt[34]) if len(qt) > 34 else None
    amt_wan = _f(qt[37]) if len(qt) > 37 else None       # 成交额（万元）
    turnover = _f(qt[38]) if len(qt) > 38 else None      # 换手%
    vol_ratio = _f(qt[49]) if len(qt) > 49 else None     # 量比
    name = qt[1] if len(qt) > 1 else ""

    price = price or points[-1][1]
    prev_close = prev_close or (points[0][1] if points else price)
    avg_now = points[-1][2]

    # 日 K：只取「今日之前」的收盘，今日那根盘中是不完整的
    closes = []
    for r in _day_k(sec):
        try:
            dstr = str(r[0])
            if day and dstr.replace("-", "") >= day:
                continue
            c = _f(r[2])
            if c:
                closes.append(c)
        except (IndexError, TypeError):
            continue
    s4 = closes[-4:]
    ma5_line = round(sum(s4) / len(s4), 3) if len(s4) == 4 else None
    s5 = closes[-5:]
    ma5_prev = round(sum(s5) / len(s5), 3) if len(s5) == 5 else None

    pct = (price / prev_close - 1) * 100 if prev_close else 0.0
    vs_avg = (price / avg_now - 1) * 100 if avg_now else 0.0
    above = (price >= ma5_line) if ma5_line else None
    gap = ((price / ma5_line - 1) * 100) if ma5_line else None

    # 当日方向：现价 vs 均价（黄线上方=当日偏强），再叠一个最近 30 分钟变化
    trend = "up" if vs_avg > 0.05 else ("down" if vs_avg < -0.05 else "flat")
    last30 = None
    if len(points) > 30:
        last30 = round(price - points[-31][1], 3)

    out = {
        "ok": True,
        "code": sec[2:],
        "sym": symbol,
        "name": name,
        "date": day,
        "prev_close": round(prev_close, 3),
        "open": round(open_px, 3) if open_px else None,
        "high": round(high, 3) if high else None,
        "low": round(low, 3) if low else None,
        "price": round(price, 3),
        "pct": round(pct, 2),
        "avg": round(avg_now, 3),
        "vs_avg": round(vs_avg, 2),
        "trend": trend,
        "last30": last30,
        "ma5_line": ma5_line,
        "ma5_prev": ma5_prev,
        "above_ma5": above,
        "gap_ma5": round(gap, 2) if gap is not None else None,
        "closes": closes[-6:],
        "amt_yi": round(amt_wan / 10000.0, 2) if amt_wan else None,
        "turnover": round(turnover, 2) if turnover else None,
        "vol_ratio": round(vol_ratio, 2) if vol_ratio else None,
        "points": points,
        "vols": [round(v, 0) for v in vols],
        "updated": datetime.now().strftime("%H:%M:%S"),
    }
    with _LOCK:
        _CACHE[sec] = (now, out)
    return out


if __name__ == "__main__":
    import sys
    print(json.dumps(build(sys.argv[1] if len(sys.argv) > 1 else "003032.SZ"),
                     ensure_ascii=False)[:1200])
