#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""集合竞价盯盘：9:15-9:25 每分钟抓一次快照，9:25 定稿给结论。

为什么单独做这个：一字板第二天能不能续，全看竞价那十分钟 —— 价格在不在
涨停价、竞价量有多大（量越大说明想跑的人越多），这两个数用日线是看不到的。

用法：
    python3 auction_watch.py            # 抓一次当前快照（盘后也能跑，就是收盘状态）
    python3 auction_watch.py --watch    # 挂到 9:15 自动开抓，9:25:30 出结论
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta

import config

WATCH_FILE = config.BASE_DIR / "data" / "auction_watch.json"   # auction_pick.py 每日覆盖
WATCH_FALLBACK = config.BASE_DIR / "config" / "auction_watch.example.json"
OUT_DIR = config.BASE_DIR / "data"
REPORT_DIR = config.BASE_DIR / "reports"

UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}


def secid(code: str) -> str:
    code = str(code)
    return ("1." if code[0] == "6" else "0.") + code


def quote(code: str) -> dict:
    """东财即时行情。f43 最新价、f47 成交量(手)、f48 成交额、f51 涨停价、f60 昨收、f170 涨幅。"""
    url = (
        "https://push2.eastmoney.com/api/qt/stock/get?secid=%s"
        "&fields=f43,f47,f48,f51,f60,f170,f58" % secid(code)
    )
    req = urllib.request.Request(url, headers=UA)
    raw = json.load(urllib.request.urlopen(req, timeout=10))["data"]
    if not raw:
        raise RuntimeError("无行情：%s" % code)
    scale = 100.0
    return {
        "code": str(raw.get("f57") or code),
        "name": raw.get("f58") or "",
        "price": (raw.get("f43") or 0) / scale,
        "limit": (raw.get("f51") or 0) / scale,
        "prev": (raw.get("f60") or 0) / scale,
        "pct": (raw.get("f170") or 0) / 100.0,
        "vol": raw.get("f47") or 0,          # 手
        "amt": raw.get("f48") or 0,          # 元
    }


def judge(q: dict, prev_amt: float) -> dict:
    """把行情翻译成人话。量比 = 竞价成交额 / 昨日全天成交额。"""
    at_limit = abs(q["price"] - q["limit"]) < 0.005
    ratio = (q["amt"] / prev_amt) if prev_amt else 0
    if at_limit:
        if ratio >= 0.5:
            state, note = "一字(量很大)", "分歧盘：昨天想跑的人今天在竞价走，开盘容易炸"
        elif ratio >= 0.25:
            state, note = "一字(量偏大)", "有换手，看开盘后封单回补速度"
        else:
            state, note = "一字(锁得死)", "量很小，承接没问题"
    elif q["pct"] >= 5:
        state, note = "高开未板", "没顶一字，9:30 看能不能快速拉板"
    elif q["pct"] > 0:
        state, note = "微高开", "分歧明显，弱转强要靠盘中资金"
    elif q["pct"] == 0:
        state, note = "平开", "承接偏弱，谨慎"
    else:
        state, note = "低开", "昨天封单被砸，先看能不能回封"
    return {"state": state, "ratio": round(ratio, 3), "note": note, "at_limit": at_limit}


def load_watch() -> list:
    for p in (WATCH_FILE, WATCH_FALLBACK):
        if p.exists():
            with open(p, encoding="utf-8") as f:
                return json.load(f)["stocks"]
    raise RuntimeError("盯盘清单不存在：%s" % WATCH_FILE)


def snapshot(watch: list) -> list:
    now = datetime.now()
    in_auction = (9, 15) <= (now.hour, now.minute) <= (9, 25)
    rows = []
    for w in watch:
        try:
            q = quote(w["code"])
        except Exception as e:  # noqa: BLE001
            rows.append({**w, "err": str(e), "ts": now.strftime("%H:%M:%S")})
            continue
        j = judge(q, w.get("prev_amt", 0))
        if not in_auction:
            # 盘后跑出来的"一字"是收盘状态，注释里的分歧判断只对竞价有效，不能混着用
            j = {"state": "盘后快照", "ratio": 0.0, "note": "竞价结论以 9:15-9:25 实时快照为准", "at_limit": j["at_limit"]}
        rows.append(
            {
                "code": w["code"],
                "name": w["name"],
                "boards": w.get("boards"),
                "ts": now.strftime("%H:%M:%S"),
                "in_auction": in_auction,
                "price": q["price"],
                "limit": q["limit"],
                "pct": round(q["pct"], 2),
                "amt": q["amt"],
                "amt_yi": round(q["amt"] / 1e8, 3),
                "prev_amt_yi": round(w.get("prev_amt", 0) / 1e8, 2),
                "seat_fund_yi": round(w.get("seat_fund", 0) / 1e8, 2),
                **j,
            }
        )
    return rows


def render(rows: list, title: str) -> str:
    lines = [title, ""]
    for r in rows:
        if r.get("err"):
            lines.append("- **%s（%s）** 抓取失败：%s" % (r["name"], r["code"], r["err"]))
            continue
        if r.get("in_auction"):
            amount = "竞价额 %.3f 亿" % r["amt_yi"]
            ratio_txt = "量比 %.0f%%" % (r["ratio"] * 100)
        else:
            # 盘后/盘前快照，成交额是全天量，拿它算竞价量比没意义
            amount = "成交额 %.3f 亿" % r["amt_yi"]
            ratio_txt = "量比 —（非竞价时段）"
        lines.append(
            "- **%s（%s）%s板** %s 现价 %.2f（%+.2f%%，涨停 %.2f）｜%s / 昨封单 %.2f 亿 / 昨成交 %.2f 亿"
            " → **%s**，%s —— %s"
            % (
                r["name"],
                r["code"],
                r["boards"],
                r["ts"],
                r["price"],
                r["pct"],
                r["limit"],
                amount,
                r["seat_fund_yi"],
                r["prev_amt_yi"],
                r["state"],
                ratio_txt,
                r["note"],
            )
        )
    return "\n".join(lines)


def dump(rows: list, tag: str) -> str:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    p = OUT_DIR / ("auction_watch_%s.json" % tag)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"asof": datetime.now().isoformat(timespec="seconds"), "rows": rows}, f, ensure_ascii=False, indent=1)
    return str(p)


def watch_mode() -> int:
    now = datetime.now()
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    end = now.replace(hour=9, minute=25, second=30, microsecond=0)
    if now < start:
        print("等待 9:15 开盘竞价…", flush=True)
        time.sleep((start - now).total_seconds())
    watch = load_watch()
    seq = []
    while datetime.now() <= end:
        rows = snapshot(watch)
        seq.append({"ts": datetime.now().strftime("%H:%M:%S"), "rows": rows})
        print(render(rows, "【竞价 %s】" % seq[-1]["ts"]), flush=True)
        if datetime.now() >= end:
            break
        time.sleep(30)
    tag = datetime.now().strftime("%Y-%m-%d")
    dump({"seq": seq}, tag)
    final = seq[-1]["rows"] if seq else []
    txt = render(final, "# 集合竞价结果 %s 9:25" % tag)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rp = REPORT_DIR / ("auction_%s.md" % tag)
    rp.write_text(txt, encoding="utf-8")
    print("\n" + txt, flush=True)
    print("\n落盘：%s" % rp, flush=True)
    return 0


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if "--watch" in argv:
        return watch_mode()
    rows = snapshot(load_watch())
    print(render(rows, "# 竞价快照 %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    dump(rows, datetime.now().strftime("%Y-%m-%d"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
