"""影子账本：确认台弹过的每一单都按 50 万账户虚拟成交，次日结算，反推确认台质量。

用户 2026-12-15 定的支线（原话拆解）：
  确认台弹出的每一笔操作提示都要记录 → 按 50 万账户算账
  = 假设我照弹的提示执行了，算进去
  第二天什么时候卖，操作台也要弹出来（卖点提示，人判断）
  旁系机器人算账：这笔亏了多少 → 给确认台弹出的质量打分
  目的：不执行也能知道推票策略到底是正期望还是负期望，
        知道哪一段分数可信、哪一段是噪音，阈值才敢动。

三条硬口径：
  1. 所有弹过的单都记，包括「默认 0 手」的放弃档 —— 那是对照组，用来证明阈值该不该调。
  2. 记账价用确认台弹出那一刻的建议价，不看收盘价（否则等于事后美化）。
  3. 卖出用 T+1 开盘价（打板最保守口径，只赚隔夜溢价）；同时记当日最高/收盘，
     用来回答「如果拿住能多赚多少」这个问题。

落盘：
  data/shadow_pops_<日期>.json   当日弹单流水（幂等，同票同日同源一条）
  data/shadow_book.json          主账本（跨日累积，结算后就地更新）
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime
from pathlib import Path

import config

DATA_DIR = Path(config.BASE_DIR) / "data"
REPORTS_DIR = Path(config.BASE_DIR) / "reports"
BOOK = DATA_DIR / "shadow_book.json"

CASH_INIT = 500000.0     # 账户本金
SELL_RULE = "t1_open"    # 结算口径：次日开盘价卖出


def _pops_path(day: str) -> Path:
    return DATA_DIR / f"shadow_pops_{day}.json"


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _jd(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _js(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _lot(code: str) -> int:
    return 200 if str(code).startswith("688") else 100


def _sec(code: str) -> str:
    return ("sh" if str(code).startswith("6") else "sz") + str(code)


# ---------------- 行情 ----------------
def quote(codes) -> dict:
    """腾讯批量行情（东财 push2 对家用 IP 限流）。返回 {code: {open,high,low,last,prev}}。"""
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ.pop(k, None)
    codes = [c for c in dict.fromkeys(codes) if c]
    out = {}
    for i in range(0, len(codes), 40):
        batch = codes[i:i + 40]
        url = "http://qt.gtimg.cn/q=" + ",".join(_sec(c) for c in batch)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk", "ignore")
        except Exception as e:
            print(f"[shadow] 行情失败 {type(e).__name__}: {e}")
            continue
        for line in raw.split(";"):
            line = line.strip()
            if "=" not in line or "~" not in line:
                continue
            f = line.split("=", 1)[1].strip().strip('"').split("~")
            if len(f) < 40:
                continue
            try:
                out[f[2]] = {
                    "name": f[1], "last": float(f[3] or 0), "prev": float(f[4] or 0),
                    "open": float(f[5] or 0), "high": float(f[33] or 0), "low": float(f[34] or 0),
                }
            except Exception:
                continue
    return out


# ---------------- 记录 ----------------
def record(code, name, px, lots, score=0.0, verdict="", level="", note="",
           source="confirm", day=None, ts=None) -> dict | None:
    """记一笔确认台弹出。同票同日同源幂等。"""
    day = day or _today()
    code = str(code or "")
    try:
        px = float(px or 0)
    except Exception:
        return None
    if not code or px <= 0:
        return None
    if not score:
        p_ = _pv_cached(day).get(code) or {}
        score, verdict = p_.get("score") or 0, verdict or (p_.get("verdict") or "")
    lots = int(lots or 0)
    path = _pops_path(day)
    d = _jd(path, {}) or {}
    rows = list(d.get("rows") or [])
    for r in rows:
        if r.get("code") == code and r.get("source") == source:
            # 已有则只补更强的信息（手数从 0 变正、分数补齐）
            if lots > int(r.get("lots") or 0):
                r["lots"] = lots
                r["shares"] = lots * _lot(code)
                r["amount"] = round(px * r["shares"], 2)
            if not r.get("score") and score:
                r["score"], r["verdict"] = float(score), verdict
            _js(path, d)
            return r
    shares = lots * _lot(code)
    row = {
        "code": code, "name": name or "", "px": round(px, 3),
        "lots": lots, "shares": shares, "amount": round(px * shares, 2),
        "score": float(score or 0), "verdict": verdict or "", "level": level or "",
        "note": note or "", "source": source,
        "ts": ts or datetime.now().strftime("%H:%M:%S"),
        "tradable": lots > 0,
    }
    rows.append(row)
    d = {"date": day, "rows": rows}
    _js(path, d)
    print(f"[shadow] 记单 {row['ts']} {row['name']}({code}) {lots}手 @{row['px']} 分{row['score']}")
    return row


def _pv_map(day: str) -> dict:
    d = _jd(DATA_DIR / f"pulse_verdicts_{day}.json", {}) or {}
    return d if isinstance(d, dict) else {}


_PV_CACHE = {"day": "", "data": {}}


def _pv_cached(day: str) -> dict:
    """带缓存：record 在一轮里会被调很多次，不能每次都读文件。"""
    if _PV_CACHE["day"] != day:
        _PV_CACHE["day"] = day
        _PV_CACHE["data"] = _pv_map(day)
    return _PV_CACHE["data"]


def _lv_map(day: str) -> dict:
    rows = (_jd(DATA_DIR / "auction_live.json", {}) or {}).get("rows") or []
    return {str(x.get("code")): str(x.get("level") or "") for x in rows if isinstance(x, dict)}


def collect(day: str | None = None) -> int:
    """扫当日所有待确认买入单，把看到的条目都记进流水。返回新增条数。"""
    day = day or _today()
    pv, lv = _pv_map(day), _lv_map(day)
    n0 = len((_jd(_pops_path(day), {}) or {}).get("rows") or [])
    for p in sorted(REPORTS_DIR.glob(f"pending_buy_confirm_*_{day}*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for it in d.get("items") or []:
            code = str(it.get("symbol") or "")
            p_ = pv.get(code) or {}
            record(code, it.get("name") or "", it.get("suggest_price") or 0,
                   it.get("suggest_lots") or 0,
                   score=p_.get("score") or 0, verdict=p_.get("verdict") or "",
                   level=lv.get(code) or "",
                   note=str(it.get("note") or "")[:120], source="confirm", day=day)
    n1 = len((_jd(_pops_path(day), {}) or {}).get("rows") or [])
    return max(0, n1 - n0)


def backfill(day: str | None = None) -> int:
    """从封板账本 data/sealed_<ymd>.json 的 pending 补历史弹单（每轮覆盖写，只留最后一轮）。"""
    day = day or _today()
    p = DATA_DIR / f"sealed_{day.replace('-', '')}.json"
    d = _jd(p, {}) or {}
    pv, lv = _pv_map(day), _lv_map(day)
    n = 0
    for it in d.get("pending") or []:
        code = str(it.get("symbol") or "")
        p_ = pv.get(code) or {}
        if record(code, it.get("name") or "", it.get("suggest_price") or 0,
                  it.get("suggest_lots") or 0, score=p_.get("score") or 0,
                  verdict=p_.get("verdict") or "", level=lv.get(code) or "",
                  note=str(it.get("note") or "")[:120], source="sealed", day=day):
            n += 1
    return n


# ---------------- 结算 ----------------
def settle(day: str | None = None, force: bool = False) -> int:
    """把 open_date < day 的未结算单，按次日开盘价卖出并结算。返回结算笔数。"""
    day = day or _today()
    book = _jd(BOOK, {}) or {}
    trades = list(book.get("trades") or [])
    pending = [t for t in trades if t.get("status") == "open" and t.get("open_date", "") < day]
    if not pending:
        return 0
    q = quote([t["code"] for t in pending])
    n = 0
    for t in pending:
        s = q.get(t["code"]) or {}
        px = float(s.get("open") or 0)
        if px <= 0:
            continue
        cost = float(t.get("amount") or 0)
        gross = px * float(t.get("shares") or 0)
        fee = max(5.0, gross * 0.00025) + gross * 0.0005   # 佣金万2.5(低5) + 卖出印花税千0.5
        pnl = round(gross - fee - cost, 2)
        t.update({
            "status": "closed", "close_date": day, "exit_px": round(px, 3),
            "exit_rule": SELL_RULE, "pnl": pnl,
            "pnl_pct": round(pnl / cost * 100, 2) if cost > 0 else 0.0,
            "day_high": s.get("high"), "day_low": s.get("low"), "day_last": s.get("last"),
            "close_pct": round((float(s.get("last") or 0) - px) / px * 100, 2) if px else 0.0,
        })
        n += 1
        print(f"[shadow] 结算 {t['name']}({t['code']}) 开{px} 成本{cost:.0f} 盈亏{pnl:+.0f} ({t['pnl_pct']:+.2f}%)")
    book["trades"] = trades
    book["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _js(BOOK, book)
    return n


def sync(day: str | None = None) -> dict:
    """把当日流水合并进主账本（未结算的新单）。"""
    day = day or _today()
    pops = (_jd(_pops_path(day), {}) or {}).get("rows") or []
    book = _jd(BOOK, {}) or {"trades": [], "cash_init": CASH_INIT}
    trades = list(book.get("trades") or [])
    have = {(t.get("open_date"), t.get("code"), t.get("source")) for t in trades}
    used = sum(float(t.get("amount") or 0) for t in trades if t.get("open_date") == day and t.get("status") == "open")
    added = 0
    for r in pops:
        key = (day, r.get("code"), r.get("source"))
        if key in have:
            continue
        lots = int(r.get("lots") or 0)
        if lots <= 0:
            # 放弃档：作为对照组记账，但不动用资金
            trades.append({
                "open_date": day, "open_ts": r.get("ts"), "code": r.get("code"),
                "name": r.get("name"), "px": r.get("px"), "lots": 0, "shares": 0,
                "amount": 0.0, "score": r.get("score"), "verdict": r.get("verdict"),
                "level": r.get("level"), "note": r.get("note"), "source": r.get("source"),
                "status": "control", "pnl": 0.0, "pnl_pct": 0.0,
                "hypo_pct": _hypo_pct(r.get("code"), r.get("px")),
            })
            have.add(key)
            added += 1
            continue
        # 资金约束：按 50 万本金顺序占用
        lot = _lot(r["code"])
        afford = int(max(0.0, CASH_INIT - used) / (float(r["px"]) * lot))
        lots = min(lots, afford)
        if lots <= 0:
            trades.append({
                "open_date": day, "open_ts": r.get("ts"), "code": r.get("code"),
                "name": r.get("name"), "px": r.get("px"), "lots": 0, "shares": 0,
                "amount": 0.0, "score": r.get("score"), "verdict": r.get("verdict"),
                "level": r.get("level"), "note": r.get("note"), "source": r.get("source"),
                "status": "skipped", "pnl": 0.0, "pnl_pct": 0.0,
                "why": "资金不足",
            })
        else:
            amount = round(float(r["px"]) * lots * lot, 2)
            used += amount
            trades.append({
                "open_date": day, "open_ts": r.get("ts"), "code": r.get("code"),
                "name": r.get("name"), "px": r.get("px"), "lots": lots,
                "shares": lots * lot, "amount": amount,
                "score": r.get("score"), "verdict": r.get("verdict"),
                "level": r.get("level"), "note": r.get("note"), "source": r.get("source"),
                "status": "open", "pnl": 0.0, "pnl_pct": 0.0,
            })
        have.add(key)
        added += 1
    # 补分：先前落在 0 分的条目（当时指令台还没结论）用最新缓存补上，
    # 否则分档统计会多出一个「0 分组」，把校准结论带偏。
    _pv = _pv_cached(day)
    for t in trades:
        if t.get("open_date") == day and not t.get("score"):
            _p = _pv.get(str(t.get("code"))) or {}
            if _p.get("score"):
                t["score"] = _p["score"]
                if not t.get("verdict"):
                    t["verdict"] = _p.get("verdict") or ""
    book["trades"] = trades
    book["cash_init"] = CASH_INIT
    book["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _js(BOOK, book)
    return {"added": added, "open": sum(1 for t in trades if t.get("status") == "open")}


def _hypo_pct(code, px) -> float:
    """对照组的假设收益：按当日现价算，让「没买的票」也有数可比。"""
    try:
        s = quote([code]).get(code) or {}
        last = float(s.get("last") or 0)
        return round((last - float(px)) / float(px) * 100, 2) if last > 0 and float(px) > 0 else 0.0
    except Exception:
        return 0.0


# ---------------- 次日卖点提示 ----------------
def plan_sell(day: str | None = None) -> int:
    """次日 09:32 给影子持仓弹卖点：写 pending_sell_confirm_<day>.json，确认台会直接弹出来。

    用户口径：卖不卖、卖几手由人判断，系统只负责在正确的时间把提示推到确认台。
    分档依据是隔夜跳空，因为打板赚的就是这一口溢价：
      高开 > +4%  → 强势，建议先卖一半锁定，剩下看能不能封板
      高开 0~+4%  → 常规溢价，建议开盘全卖
      低开 0~-3%  → 别急着砸，等 9:35–9:40 反抽
      低开 < -3%  → 竞价就走，别等，弱转强是小概率
    """
    day = day or _today()
    book = _jd(BOOK, {}) or {}
    trades = list(book.get("trades") or [])
    pend = [t for t in trades if t.get("status") == "open" and (t.get("open_date") or "") < day]
    if not pend:
        return 0
    q = quote([t["code"] for t in pend])
    # 不写 pending_sell_confirm_*：那条通道确认后会真平 50 万模拟盘的仓，
    # 影子持仓本来就没成交，走那条路会污染账户。影子卖点单独落盘，工作台只读展示。
    path = REPORTS_DIR / f"shadow_sell_plan_{day}.json"
    items = []
    for t in pend:
        s = q.get(t["code"]) or {}
        prev = float(s.get("prev") or 0) or float(t.get("px") or 0)
        op = float(s.get("open") or 0) or prev
        gap = (op - prev) / prev * 100 if prev > 0 else 0.0
        if gap > 4:
            act, note = "SELL_HALF", f"影子｜高开{gap:+.1f}%，先卖一半锁溢价，剩下看能否封板"
        elif gap >= 0:
            act, note = "SELL_ALL", f"影子｜高开{gap:+.1f}%，开盘全卖（打板只赚隔夜这一口）"
        elif gap > -3:
            act, note = "SELL_LATER", f"影子｜低开{gap:+.1f}%，别砸在开盘，等 9:35–9:40 反抽"
        else:
            act, note = "SELL_ALL", f"影子｜低开{gap:+.1f}%，竞价就走，弱转强是小概率"
        prev_it = {}
        items.append({
            "name": t.get("name") or "", "symbol": t.get("code"),
            "action": act,
            "held_lots": int(t.get("lots") or 0),
            "held_shares": int(t.get("shares") or 0),
            "recommend_sell_lots": int(t.get("lots") or 0) if act != "SELL_HALF" else max(1, int(t.get("lots") or 0) // 2),
            "recommend_sell_shares": int(t.get("shares") or 0) if act != "SELL_HALF" else max(100, int(t.get("shares") or 0) // 2),
            "price": round(op, 3), "pct": round(gap, 2),
            "note": note,
            "actual_sell": False, "actual_lots": 0, "actual_shares": 0, "actual_sell_price": 0.0,
        })
    data = {
        "date": day, "deadline": "15:00", "status": "pending",
        "instruction": ("影子卖点提示：按隔夜跳空给的参考动作，只做提示，不触发真实平仓。"
                        "执行与否你自己判断。"),
        "items": items,
    }
    _js(path, data)
    print(f"[shadow] 卖点提示 {len(items)} 项 -> {path}")
    return len(items)


# ---------------- 打分 ----------------
BANDS = [("放弃组 <52", 0, 52), ("52-60", 52, 60), ("60-70", 60, 70), ("70-80", 70, 80), ("80+", 80, 101)]


def scorecard(write: bool = True) -> str:
    book = _jd(BOOK, {}) or {}
    trades = [t for t in (book.get("trades") or []) if t.get("status") == "closed"]
    lines = []
    lines.append(f"# 确认台质量打分 · 截至 {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append("")
    if not trades:
        lines.append("还没有已结算的样本（T+1 开盘价口径，需隔日才有数）。")
        return "\n".join(lines)
    tot_pnl = sum(float(t.get("pnl") or 0) for t in trades)
    wins = [t for t in trades if float(t.get("pnl") or 0) > 0]
    lines.append(f"样本 {len(trades)} 笔 · 胜率 {len(wins) / len(trades):.1%} · "
                 f"累计 {tot_pnl:+.0f} 元 · 单笔期望 {tot_pnl / len(trades):+.0f} 元 · "
                 f"平均 {sum(float(t.get('pnl_pct') or 0) for t in trades) / len(trades):+.2f}%")
    lines.append("")
    lines.append("| 分数段 | 笔数 | 胜率 | 平均收益 | 累计盈亏 | 判定 |")
    lines.append("|---|---|---|---|---|---|")
    for label, lo, hi in BANDS:
        grp = [t for t in trades if lo <= float(t.get("score") or 0) < hi]
        if not grp:
            continue
        w = len([t for t in grp if float(t.get("pnl") or 0) > 0])
        avg = sum(float(t.get("pnl_pct") or 0) for t in grp) / len(grp)
        pnl = sum(float(t.get("pnl") or 0) for t in grp)
        verdict = "正期望" if pnl > 0 else "负期望·该收紧"
        lines.append(f"| {label} | {len(grp)} | {w / len(grp):.0%} | {avg:+.2f}% | {pnl:+.0f} | {verdict} |")
    lines.append("")
    # 逐笔
    lines.append("## 逐笔")
    lines.append("")
    lines.append("| 开仓日 | 时间 | 票 | 分 | 判定 | 买入 | 卖出 | 收益 | 拿住到收盘 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for t in sorted(trades, key=lambda x: (x.get("open_date"), x.get("open_ts")))[-40:]:
        lines.append(f"| {t.get('open_date')} | {t.get('open_ts')} | {t.get('name')} | "
                     f"{t.get('score')} | {t.get('verdict')} | {t.get('px')} | {t.get('exit_px')} | "
                     f"{float(t.get('pnl_pct') or 0):+.2f}% | {float(t.get('close_pct') or 0):+.2f}% |")
    out = "\n".join(lines)
    if write:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        p = REPORTS_DIR / "shadow_scorecard.md"
        p.write_text(out, encoding="utf-8")
        print(f"[shadow] 打分报告 -> {p}")
    return out


def daily(day: str | None = None) -> dict:
    """一键：补采 → 合账 → 结算昨日 → 出打分报告。"""
    day = day or _today()
    a = collect(day)
    b = backfill(day)
    s = sync(day)
    n = settle(day)
    scorecard()
    return {"collect": a, "backfill": b, "sync": s, "settle": n}


if __name__ == "__main__":
    import sys
    if "--collect" in sys.argv:
        print(collect())
    elif "--sync" in sys.argv:
        print(sync())
    elif "--settle" in sys.argv:
        print(settle())
    elif "--card" in sys.argv:
        print(scorecard())
    else:
        print(json.dumps(daily(), ensure_ascii=False))
