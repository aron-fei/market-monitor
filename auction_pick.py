#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日收盘后生成「次日竞价盯盘清单」：当日封单额度 TOP N。

为什么按封单额度排：封单是收盘那一刻真实挂在那里的钱，比成交额、比涨幅都更
硬 —— 谁封得最死，第二天竞价就最值得看它顶不顶一字。占流通市值比另算，用来
区分「大盘股 4 亿封单只够挡 1 个点」和「小盘股 3 亿封单锁死 18%」这两种情况。

用法：
    python3 auction_pick.py                 # 取今天
    python3 auction_pick.py 20261214        # 取指定交易日
    python3 auction_pick.py --top 15        # 取前 15 只
    python3 auction_pick.py --keep 002086:东方海洋   # 额外手工塞一只（可重复）
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

import config

WATCH_FILE = config.BASE_DIR / "data" / "auction_watch.json"  # data/ 已 gitignore，日覆盖不产生提交噪音
TOP_N = 10


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def pick(date_fmt: str, top: int = TOP_N) -> list:
    import akshare as ak

    d = ak.stock_zt_pool_em(date=date_fmt.replace("-", ""))
    if d is None or len(d) == 0:
        raise RuntimeError("涨停池为空：%s" % date_fmt)

    rows = []
    for _, r in d.iterrows():
        fund = _num(r.get("封板资金"))
        mcap = _num(r.get("流通市值"))
        rows.append(
            {
                "code": str(r["代码"]),
                "name": str(r["名称"]),
                "seat_fund": int(fund),
                "prev_amt": int(_num(r.get("成交额"))),
                "boards": int(_num(r.get("连板数"))),
                "seal_pct": round(fund / mcap * 100, 1) if mcap else 0.0,
            }
        )
    rows.sort(key=lambda x: -x["seat_fund"])
    return rows[:top]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("date", nargs="?", default=datetime.now().strftime("%Y%m%d"))
    ap.add_argument("--top", type=int, default=TOP_N)
    ap.add_argument("--keep", action="append", default=[], help="手工追加：代码:名称")
    a = ap.parse_args(argv)

    rows = pick(a.date, a.top)
    picked = {r["code"] for r in rows}
    for kv in a.keep:
        code, _, name = kv.partition(":")
        if code and code not in picked:
            rows.append({"code": code, "name": name or code, "seat_fund": 0, "prev_amt": 0, "boards": 0, "seal_pct": 0})
            picked.add(code)

    payload = {
        "_readme": "集合竞价盯盘清单（auction_pick.py 自动生成，收盘后按封单额度 TOP 覆盖）。"
        "seat_fund=当日收盘封单额（元），prev_amt=当日成交额（元），boards=连板数，seal_pct=封单占流通市值%。",
        "date": "%s-%s-%s" % (a.date[:4], a.date[4:6], a.date[6:8]) if len(a.date) == 8 else a.date,
        "source": "封单额度 TOP %d" % a.top,
        "stocks": rows,
    }
    WATCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    WATCH_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    print("写入 %s（%d 只）" % (WATCH_FILE, len(rows)))
    for i, r in enumerate(rows, 1):
        print(
            "  %2d. %s %-6s %s板  封单 %.2f 亿（占流通 %.1f%%）  成交 %.2f 亿"
            % (i, r["code"], r["name"], r["boards"], r["seat_fund"] / 1e8, r.get("seal_pct", 0), r["prev_amt"] / 1e8)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
