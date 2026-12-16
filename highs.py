# -*- coding: utf-8 -*-
"""今日盘中创新高（2026-12-16，对标「别人复盘」的最后一块）。

口径：今日最高价 > 之前 60 个交易日的最高价 → 记「创 60 日新高」；
若这个前高本身就是缓存里全部历史（约 240 日）的最高 → 额外标「历史新高（缓存口径）」。

数据来源全部本地/实盘，不估算、不补数据：
  今日最高价  ← 腾讯全A快照（data_fetcher._fetch_tencent_full_market 的 high）
  历史最高    ← data/bottom_kline_cache/<sh|sz|bj><code>.json（本机 5150+ 只日K缓存）

只对候选算（涨幅 >= min_pct 或涨停或成交额达标），避免每次读 5000 个 JSON。
"""
import json
import time
from pathlib import Path

DATA = Path(__file__).parent / "data"
CACHE_DIR = DATA / "bottom_kline_cache"


def _cache_path(code6):
    c = str(code6).zfill(6)
    if c.startswith(("6", "9")):
        return CACHE_DIR / ("sh" + c + ".json")
    if c.startswith(("0", "3", "2")):
        return CACHE_DIR / ("sz" + c + ".json")
    return CACHE_DIR / ("bj" + c + ".json")


def _rows(code6):
    p = _cache_path(code6)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("rows") or []
    except Exception:
        return []


def prev_high(code6, today, days=60):
    """返回 (前N日最高, 该最高对应日期, 缓存总长度)。今日及以后的行先剔除。"""
    rows = [r for r in _rows(code6) if str(r.get("date", "")) < today]
    if not rows:
        return None, None, 0
    window = rows[-days:]
    hi, hi_d = -1.0, None
    for r in window:
        try:
            v = float(r["high"])
        except (KeyError, TypeError, ValueError):
            continue
        if v > hi:
            hi, hi_d = v, r.get("date")
    if hi <= 0:
        return None, None, len(rows)
    return hi, hi_d, len(rows)


def scan(today_rows, date_str, days=60, min_pct=3.0, min_amount_yi=3.0,
         limit=20, max_scan=1200):
    """today_rows: 全A快照行（含 code/name/pct/price/high/amount_yi/turnover）。

    返回按涨幅降序的新高清单；每行标 60 日口径 / 前高 / 前高日期 / 是否历史新高。
    """
    def _intraday_gain(r):
        try:
            return (float(r["high"]) / float(r["prev_close"]) - 1) * 100
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return 0.0

    # 候选口径：盘中曾涨 >= min_pct（含冲高回落收绿的票，别人复盘里就有这种）
    # 或成交额够大（大票创新高往往涨幅温和）
    cand = [r for r in today_rows
            if r.get("high") and (_intraday_gain(r) >= min_pct
                                  or (r.get("amount_yi") or 0) >= min_amount_yi)]
    cand.sort(key=lambda r: -_intraday_gain(r))
    out = []
    for r in cand[:max_scan]:
        try:
            hi_today = float(r["high"])
        except (KeyError, TypeError, ValueError):
            continue
        code6 = str(r["code"]).zfill(6)
        rows = [x for x in _rows(code6) if str(x.get("date", "")) < date_str]
        if not rows:
            continue                      # 无缓存（新股/北交所缺档）→ 不下结论
        hi, hi_d = -1.0, None
        for x in rows[-days:]:
            try:
                v = float(x["high"])
            except (KeyError, TypeError, ValueError):
                continue
            if v > hi:
                hi, hi_d = v, x.get("date")
        if hi <= 0 or hi_today <= hi:
            continue
        all_high = max((float(x["high"]) for x in rows if x.get("high")), default=0) or 0
        out.append({
            "code": code6, "name": r.get("name"),
            "pct": round(float(r.get("pct") or 0), 2),
            "price": r.get("price"), "high": round(hi_today, 2),
            "turnover": r.get("turnover"), "amount_yi": r.get("amount_yi"),
            "prev_high": round(hi, 2), "prev_high_date": hi_d, "days": days,
            "hist_new": bool(all_high and hi_today > all_high),
            "hist_days": len(rows),
        })
        if len(out) >= limit:
            break
    return out


def summary_line(items, days=60):
    if not items:
        return "今日无个股创 %d 日新高（口径：腾讯最高价 vs 本地日K缓存）。" % days
    hist = [x for x in items if x["hist_new"]]
    s = "创 %d 日新高 %d 只" % (days, len(items))
    if hist:
        s += "（其中历史新高 %d 只：%s）" % (
            len(hist), "、".join(x["name"] for x in hist[:6]))
    return s + "。"
