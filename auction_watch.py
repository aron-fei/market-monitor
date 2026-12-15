#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""竞价晋级台：9:15-9:35 盯封单 TOP10，实时给「谁更强、能不能晋级」。

为什么不是一个报告：报告是收盘后写的，滞后一整天。打板的决策点就在开盘那
十分钟 —— 竞价顶不顶一字、量有多大、开盘后有没有回封。所以这里每 15 秒把
结果写进 data/auction_live.json（固定名、原子写），工作台面板直接轮询它。

晋级分（0-100）只由可观测的东西算，不做玄学：
    顶一字 40 / 高开未板 20 / 低开 3
    竞价量比 <15% 加 25、<25% 加 20、<50% 加 10、否则 0
    连板 1 加 6、2 加 12、3 板及以上加 18
    封单占流通 >=8% 加 17、>=4% 加 12、>=2% 加 7、否则 2

用法：
    python3 auction_watch.py            # 抓一次当前状态（盘后就是收盘状态）
    python3 auction_watch.py --watch    # 9:15 起自动开抓，9:35 退出
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime

import config

WATCH_FILE = config.BASE_DIR / "data" / "auction_watch.json"      # auction_pick.py 每日覆盖
WATCH_FALLBACK = config.BASE_DIR / "config" / "auction_watch.example.json"
EXTRA_FILE = config.BASE_DIR / "config" / "auction_extra.json"    # 手工关注池，进库，不被每日覆盖
LIVE_FILE = config.BASE_DIR / "data" / "auction_live.json"        # 工作台读这个
REPORT_DIR = config.BASE_DIR / "reports"

UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
WATCH_START = (9, 15)
WATCH_END = (9, 35)
TICK = 15  # 秒


def secid(code: str) -> str:
    code = str(code)
    return ("1." if code[0] == "6" else "0.") + code


def quote(code: str) -> dict:
    """东财即时行情。f43 最新价、f47 成交量(手)、f48 成交额、f51 涨停价、f60 昨收、f170 涨幅。"""
    url = (
        "https://push2.eastmoney.com/api/qt/stock/get?secid=%s"
        "&fields=f43,f47,f48,f51,f60,f170,f58" % secid(code)
    )
    raw = json.load(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=8))["data"]
    if not raw:
        raise RuntimeError("无行情：%s" % code)
    return {
        "name": raw.get("f58") or "",
        "price": (raw.get("f43") or 0) / 100.0,
        "limit": (raw.get("f51") or 0) / 100.0,
        "prev": (raw.get("f60") or 0) / 100.0,
        "pct": (raw.get("f170") or 0) / 100.0,
        "vol": raw.get("f47") or 0,
        "amt": raw.get("f48") or 0,
    }


def phase_now(now: datetime | None = None) -> str:
    now = now or datetime.now()
    hm = (now.hour, now.minute)
    if WATCH_START <= hm < (9, 25):
        return "auction"
    if (9, 25) <= hm < (9, 30):
        return "pre_open"
    if (9, 30) <= hm <= WATCH_END:
        return "open"
    return "idle"


def grade(q: dict, w: dict, phase: str) -> dict:
    """把一只票的实时行情翻成 晋级分 + 一句结论。"""
    at_limit = abs(q["price"] - q["limit"]) < 0.005 and q["limit"] > 0
    prev_amt = float(w.get("prev_amt") or 0)
    ratio = (q["amt"] / prev_amt) if prev_amt else 0.0
    boards = int(w.get("boards") or 0)
    seal = float(w.get("seal_pct") or 0)

    score = 0.0
    if at_limit:
        score += 40
    elif q["pct"] >= 5:
        score += 20
    elif q["pct"] > 0:
        score += 10
    else:
        score += 3

    if ratio < 0.15:
        score += 25
    elif ratio < 0.25:
        score += 20
    elif ratio < 0.5:
        score += 10

    score += 18 if boards >= 3 else (12 if boards == 2 else 6)
    score += 17 if seal >= 8 else (12 if seal >= 4 else (7 if seal >= 2 else 2))
    score = round(min(score, 100))

    if at_limit and ratio < 0.25:
        verdict, why = "强晋级", "一字锁死 + 竞价量小"
    elif at_limit and ratio < 0.5:
        verdict, why = "可晋级", "一字但竞价有量，看开盘回补"
    elif at_limit:
        verdict, why = "有分歧", "一字却放出大量，随时可能炸"
    elif q["pct"] >= 5:
        verdict, why = "待验证", "高开没顶一字，靠 9:30 后资金拉板"
    elif q["pct"] > 0:
        verdict, why = "走弱", "竞价接不住，弱转强难度大"
    else:
        verdict, why = "放弃", "低开，封单被砸"

    if phase == "idle":
        # 盘后跑出来的"一字"是收盘状态，拿全天成交额当竞价量比会失真，直接不给分
        out = {"at_limit": at_limit, "ratio": 0.0, "score": None,
               "verdict": "待竞价", "why": "9:15 竞价时给晋级结论", "level": "idle"}
        out.update(_expect(w, q, phase))
        return out

    if phase == "open":
        if at_limit:
            verdict, why = "已晋级", "开盘封住涨停"
        else:
            verdict, why = "未晋级", "开盘未封板（%+.2f%%）" % q["pct"]

    # 颜色跟结论走，不跟分数走 —— 否则会出现"85 分红色但写可晋级"这种自相矛盾
    level = {"强晋级": "strong", "已晋级": "strong", "可晋级": "mid", "待验证": "mid",
             "有分歧": "mid", "走弱": "weak", "放弃": "weak", "未晋级": "weak"}.get(verdict, "weak")
    out = {"at_limit": at_limit, "ratio": round(ratio, 3), "score": score, "verdict": verdict, "why": why, "level": level}
    out.update(_expect(w, q, phase))
    return out


def _expect(w: dict, q: dict, phase: str) -> dict:
    """关注池的「预期门槛」：竞价涨幅达到 expect_pct 就算超预期，要弹提示。

    为什么用涨幅门槛而不是综合分：竞价时只有价格和量能两个可观测项，综合分里
    的封单/连板系数是昨日残值，拿来卡"今天强不强"会自相矛盾。门槛必须是事前
    写死的一句话，事后不改 —— 这样弹出的每一条都能被验证对不对。

    2026-12-16 加 expect_down（破位门槛，负数）：像英伟达停供这种「利多利空都能
    解释」的消息，只设向上门槛等于只盯一半 —— 五只科创票大概率低开，向上门槛
    一条都不会响，监控等于没补。跌破 expect_down 也弹，方向标 down，用来确认
    利空真的被定价。
    """
    up, dn = w.get("expect_pct"), w.get("expect_down")
    if up is None and dn is None:
        return {}
    up = None if up is None else float(up)
    dn = None if dn is None else float(dn)
    pct = q["pct"]
    if phase == "idle":
        met = brk = None
    else:
        met = None if up is None else (pct >= up)
        brk = None if dn is None else (pct <= dn)
    return {
        "expect_pct": up,
        "expect_down": dn,
        "expect_note": w.get("expect_note") or "",
        "tag": w.get("tag") or "",
        "beat": met,
        "break_down": brk,
    }


def _read_stocks(p) -> list:
    with open(p, encoding="utf-8") as f:
        return json.load(f).get("stocks") or []


def load_watch() -> list:
    """TOP10 自动清单 + 手工关注池，按代码去重。

    同一只票两边都有时保留 TOP10 那份（封单/连板数据更全），只把预期字段补上。
    """
    rows, seen = [], set()
    for p in (WATCH_FILE, WATCH_FALLBACK):
        if not p.exists():
            continue
        for s in _read_stocks(p):
            c = str(s.get("code") or "")
            if c and c not in seen:
                seen.add(c)
                rows.append({**s, "src": "top"})
        break  # 原来就是「先找到哪个用哪个」，保持语义不变

    if EXTRA_FILE.exists():
        for s in _read_stocks(EXTRA_FILE):
            c = str(s.get("code") or "")
            if not c:
                continue
            if c in seen:
                for r in rows:
                    if str(r.get("code")) == c:
                        for k in ("expect_pct", "expect_down", "expect_note", "tag"):
                            if s.get(k) is not None:
                                r[k] = s[k]
                        r["in_extra"] = True
            else:
                seen.add(c)
                rows.append({**s, "src": "extra"})

    if not rows:
        raise RuntimeError("盯盘清单不存在：%s" % WATCH_FILE)
    return rows


def snapshot(watch: list, phase: str) -> list:
    ts = datetime.now().strftime("%H:%M:%S")
    rows = []
    for w in watch:
        base = {
            "code": str(w["code"]),
            "name": w.get("name") or "",
            "boards": int(w.get("boards") or 0),
            "seat_fund_yi": round(float(w.get("seat_fund") or 0) / 1e8, 2),
            "seal_pct": float(w.get("seal_pct") or 0),
            "prev_amt_yi": round(float(w.get("prev_amt") or 0) / 1e8, 2),
            "src": w.get("src") or "top",
            "tag": w.get("tag") or "",
            "in_extra": bool(w.get("in_extra")),
            "ts": ts,
        }
        try:
            q = quote(w["code"])
        except Exception as e:  # noqa: BLE001
            rows.append({**base, "err": str(e)})
            continue
        rows.append(
            {
                **base,
                "price": round(q["price"], 2),
                "limit": round(q["limit"], 2),
                "pct": round(q["pct"], 2),
                "amt_yi": round(q["amt"] / 1e8, 3),
                **grade(q, w, phase),
            }
        )
    return rows


def summarize(rows: list, phase: str) -> str:
    ok = [r for r in rows if not r.get("err")]
    if not ok:
        return "全部抓取失败，检查网络或代理"
    atl = sum(1 for r in ok if r.get("at_limit"))
    top = max(ok, key=lambda r: r.get("score") or 0)
    beats = [r for r in ok if r.get("beat") is True]
    beat_txt = ""
    if beats:
        beat_txt = "；超预期 %d 只：%s" % (
            len(beats), "、".join("%s(%+.1f%%)" % (b["name"], b.get("pct") or 0) for b in beats))
    brks = [r for r in ok if r.get("break_down") is True]
    if brks:
        beat_txt += "；破位 %d 只：%s" % (
            len(brks), "、".join("%s(%+.1f%%)" % (b["name"], b.get("pct") or 0) for b in brks))
    if phase == "open":
        return "开盘 %d/%d 已封板；最强 %s（%s，%s板，封单占流通 %.1f%%）%s" % (
            atl, len(ok), top["name"], top["verdict"], top["boards"], top["seal_pct"], beat_txt)
    if phase == "idle":
        hard = max(ok, key=lambda r: r.get("seal_pct") or 0)
        return "非交易时段：展示昨日封单 TOP%d；封单占流通最硬的是 %s（%.1f%%）" % (len(ok), hard["name"], hard["seal_pct"])
    return "竞价 %d/%d 顶一字；最强 %s（%s，量比 %.0f%%，%s板，封单占流通 %.1f%%）%s" % (
        atl, len(ok), top["name"], top["verdict"], top["ratio"] * 100, top["boards"], top["seal_pct"], beat_txt)


def _alert_path(day: str):
    return config.BASE_DIR / "data" / ("auction_alerts_%s.json" % day)


def load_alerts(day: str | None = None) -> list:
    day = day or datetime.now().strftime("%Y-%m-%d")
    p = _alert_path(day)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("alerts") or []
    except Exception:  # noqa: BLE001
        return []


def collect_alerts(rows: list, phase: str) -> list:
    """关注池里「竞价涨幅达到预期门槛」的票，每票每方向每天只弹一次。

    落盘而不是只放在 live.json：live.json 每 15 秒整份覆盖，9:35 收工后又被
    最后一份覆盖，页面晚开几分钟就再也看不到弹过什么。当天已弹清单必须独立存。

    去重键是 code#dir 而不是 code：竞价里价格会来回摆，一只票可能先在 9:16
    跌破破位线、再在 9:24 冲过向上门槛，两个方向都是真信号，都要留痕。
    """
    day = datetime.now().strftime("%Y-%m-%d")
    alerts = load_alerts(day)
    # 只在 9:15-9:30 的竞价窗口判弹：9:30 之后价格是开盘后的价，再叫"竞价超预期"就是骗自己
    if phase not in ("auction", "pre_open"):
        return alerts
    have = {"%s#%s" % (a.get("code"), a.get("dir") or "up") for a in alerts}
    fresh = []
    for r in rows:
        if r.get("err"):
            continue
        c = str(r.get("code"))
        for d, hit in (("up", r.get("beat") is True), ("down", r.get("break_down") is True)):
            key = "%s#%s" % (c, d)
            if not hit or key in have:
                continue
            line = r.get("expect_pct") if d == "up" else r.get("expect_down")
            item = {
                "id": "%s@%s@%s" % (c, d, datetime.now().strftime("%Y%m%d%H%M")),
                "code": c,
                "name": r.get("name") or "",
                "dir": d,
                "pct": r.get("pct"),
                "expect_pct": r.get("expect_pct"),
                "expect_down": r.get("expect_down"),
                "line": line,
                "tag": r.get("tag") or "",
                "src": r.get("src") or "top",
                "note": r.get("expect_note") or "",
                "at": datetime.now().strftime("%H:%M:%S"),
            }
            alerts.append(item)
            fresh.append(item)
            have.add(key)
    if fresh:
        p = _alert_path(day)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"date": day, "alerts": alerts}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, p)
        for a in fresh:
            print("[auction] %s弹提示：%s %s 竞价 %+.2f%%（%s %.1f%%）"
                  % ("超预期" if a["dir"] == "up" else "破位",
                     a["code"], a["name"], a["pct"] or 0,
                     "门槛 ≥+" if a["dir"] == "up" else "破位线 ≤",
                     a["line"] or 0), flush=True)
    return alerts


def write_live(rows: list, phase: str) -> None:
    # 2026-12-15：09:35:44 一次抓取全失败，把 09:26 那份健康数据覆盖成「全部抓取失败」，
    # 工作台面板和确认台的 TOP10 并集当场变瞎。宁可停在最后一次成功，也不让失败覆盖。
    if not [r for r in rows if not r.get("err")]:
        print("[auction] 本轮全部抓取失败，保留上一份 auction_live.json 不覆盖")
        return
    payload = {
        "asof": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": datetime.now().strftime("%Y-%m-%d"),
        "phase": phase,
        "summary": summarize(rows, phase),
        "n": len(rows),
        "rows": rows,
        "alerts": collect_alerts(rows, phase),
    }
    LIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIVE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, LIVE_FILE)  # 原子替换，页面不会读到半个文件


def to_md(rows: list, phase: str, title: str) -> str:
    out = [title, "", summarize(rows, phase), "",
           "| 票 | 板 | 封单/流通 | 竞价 | 量比 | 晋级分 | 预期 | 结论 |",
           "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if r.get("err"):
            out.append("| %s %s | - | - | 抓取失败 | - | - | - | %s |" % (r["name"], r["code"], r["err"]))
            continue
        parts = []
        if r.get("expect_pct") is not None:
            up = r["expect_pct"]
            if r.get("beat") is None:
                parts.append("≥%+.1f%% 待竞价" % up)
            else:
                parts.append("≥%+.1f%% %s" % (up, "✅超预期" if r.get("beat") else "未达"))
        if r.get("expect_down") is not None:
            dn = r["expect_down"]
            if r.get("break_down") is None:
                parts.append("≤%+.1f%% 待竞价" % dn)
            else:
                parts.append("≤%+.1f%% %s" % (dn, "⚠破位" if r.get("break_down") else "未破"))
        exp_txt = " / ".join(parts) if parts else "—"
        tag = ("[%s] " % r["tag"]) if r.get("tag") else ""
        out.append(
            "| %s%s %s | %s | %.2f亿 / %.1f%% | %.2f（%+.2f%%） | %.0f%% | %.0f | %s | %s（%s） |"
            % (tag, r["name"], r["code"], r["boards"], r["seat_fund_yi"], r["seal_pct"],
               r["price"], r["pct"], r["ratio"] * 100, r["score"] if r["score"] is not None else -1,
               exp_txt, r["verdict"], r["why"]))
    return "\n".join(out)


def watch_mode() -> int:
    now = datetime.now()
    start = now.replace(hour=WATCH_START[0], minute=WATCH_START[1], second=0, microsecond=0)
    end = now.replace(hour=WATCH_END[0], minute=WATCH_END[1], second=30, microsecond=0)
    if now < start:
        print("等待 %02d:%02d 开抓…" % WATCH_START, flush=True)
        time.sleep((start - now).total_seconds())
    watch = load_watch()
    last_phase = None
    while datetime.now() <= end:
        phase = phase_now()
        rows = snapshot(watch, phase)
        write_live(rows, phase)
        if phase != last_phase:
            print("[%s] 阶段 → %s" % (datetime.now().strftime("%H:%M:%S"), phase), flush=True)
            last_phase = phase
        time.sleep(TICK)
    # 收尾：再写一次最终状态，并留一份 md 存档（页面才是主入口，md 只是留痕）
    rows = snapshot(load_watch(), "open")
    write_live(rows, phase_now())
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rp = REPORT_DIR / ("auction_%s.md" % datetime.now().strftime("%Y-%m-%d"))
    rp.write_text(to_md(rows, phase_now(), "# 竞价结果 %s" % datetime.now().strftime("%Y-%m-%d")), encoding="utf-8")
    print("\n" + rp.read_text(encoding="utf-8"), flush=True)
    return 0


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if "--watch" in argv:
        return watch_mode()
    phase = phase_now()
    rows = snapshot(load_watch(), phase)
    write_live(rows, phase)
    print(to_md(rows, phase, "# 竞价快照 %s（%s）" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), phase)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
