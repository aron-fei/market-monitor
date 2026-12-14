# -*- coding: utf-8 -*-
"""游资 / 席位维度龙虎榜复盘。

回答一个问题：**今天哪个游资、哪个营业部、买了什么、买了多少。**
不是"哪只票被净买多少"——那是 lhb_profile.py 的活儿，两者互补。

═══ 数据源 ═══
  ak.stock_lhb_detail_em          当日上榜个股清单
  ak.stock_lhb_stock_detail_em    单票的营业部买卖明细（买入/卖出两榜）
  营业部全名 → 游资外号：config/seat_alias.json（Tushare 游资名录整理，非官方）

═══ 口径 ═══
  · 同一席位同一票若在多个上榜原因里出现，金额取最大一次，不重复累加
  · 一个游资常动用多个营业部，所以除了"按席位"还给"按游资合并"视图
  · 中小投资者 / 其他自然人 是交易所的分类口径，不是真实席位，剔除

输出：reports/lhb_seats_YYYY-MM-DD.{json,md}

用法：
  python3 lhb_seats.py              # 今天
  python3 lhb_seats.py 20261214     # 指定日
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config", "seat_alias.json")
OUT = os.path.join(HERE, "reports")
os.makedirs(OUT, exist_ok=True)

YI = 1e8
MIN_SHOW = 0.1          # 明细里低于 0.1 亿的不列
FAKE_SEATS = ("中小投资者", "其他自然人", "其他", "非机构")


# ───────────────────────── 别名匹配 ─────────────────────────
def _load_alias():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"broker_family": {}, "aliases": []}


ALIAS_CFG = _load_alias()
FAMILY = ALIAS_CFG.get("broker_family", {})
ALIASES = [a for a in ALIAS_CFG.get("aliases", []) if not a.get("special")]


def split_seat(full: str):
    """东财营业部全名 → (券商族, 地点)。"""
    s = (full or "").strip()
    if not s:
        return "", ""
    parts = s.split("证券", 1)
    broker = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    rest = re.sub(r"(股份有限公司|有限责任公司|有限公司)", "", rest)
    rest = rest.replace("证券营业部", "").replace("营业部", "").replace("证券", "")
    return FAMILY.get(broker, broker), rest.strip()


def match_alias(full: str):
    """返回该营业部命中的游资外号列表。"""
    fam, place = split_seat(full)
    if not fam or not place:
        return []
    hit = []
    for a in ALIASES:
        for f, p in a.get("seats", []):
            if FAMILY.get(f, f) != fam:
                continue
            if len(p) < 4:
                continue
            if p in place or place in p:
                hit.append(a["alias"])
                break
    return hit


def short_name(full: str) -> str:
    s = full or ""
    for junk in ("股份有限公司", "有限责任公司", "有限公司", "证券营业部", "营业部"):
        s = s.replace(junk, "")
    return s.strip()


# ───────────────────────── 取数 ─────────────────────────
def _retry(fn, n=4, **kw):
    import time as _t

    last = None
    for i in range(n):
        try:
            return fn(**kw)
        except Exception as e:  # noqa: BLE001
            last = e
            _t.sleep(1.2 * (i + 1))
    raise last


def fetch(date: str):
    import akshare as ak

    det = _retry(ak.stock_lhb_detail_em, start_date=date, end_date=date)
    cols = list(det.columns)
    code_col = next((c for c in cols if c in ("代码", "股票代码")), None)
    name_col = next((c for c in cols if c in ("名称", "股票简称")), None)
    if not code_col or not name_col:
        raise SystemExit("龙虎榜清单列名异常: %s" % cols)
    stocks = (
        det[[code_col, name_col]]
        .dropna()
        .drop_duplicates()
        .rename(columns={code_col: "code", name_col: "name"})
    )
    stocks["code"] = stocks["code"].astype(str).str.zfill(6)

    rows, fail = [], []
    for _, r in stocks.iterrows():
        for flag in ("买入", "卖出"):
            try:
                d = _retry(ak.stock_lhb_stock_detail_em, symbol=r["code"], date=date, flag=flag, n=3)
            except Exception as e:  # noqa: BLE001
                fail.append((r["code"], r["name"], flag, str(e)[:60]))
                continue
            if d is None or len(d) == 0:
                continue
            for _, x in d.iterrows():
                seat = str(x.get("交易营业部名称") or "").strip()
                if not seat:
                    continue
                rows.append(
                    {
                        "code": r["code"],
                        "name": r["name"],
                        "seat": seat,
                        "buy": float(x.get("买入金额") or 0),
                        "sell": float(x.get("卖出金额") or 0),
                    }
                )
        time.sleep(0.15)
    return stocks, rows, fail


# ───────────────────────── 聚合 ─────────────────────────
def build(stocks, rows, date_fmt):
    import pandas as pd

    df = pd.DataFrame(rows)
    if df.empty:
        return {"date": date_fmt, "n_stocks": len(stocks), "n_seats": 0, "seats": [], "aliases": []}

    # 同一席位同一票去重（多上榜原因），取最大值
    agg = df.groupby(["seat", "code", "name"], as_index=False).agg(
        buy=("buy", "max"), sell=("sell", "max")
    )

    seats = []
    for seat, g in agg.groupby("seat"):
        if any(b in seat for b in FAKE_SEATS):
            continue
        buys = g[g["buy"] > 0].sort_values("buy", ascending=False)
        sells = g[g["sell"] > 0].sort_values("sell", ascending=False)
        seats.append(
            {
                "seat": seat,
                "seat_short": short_name(seat),
                "aliases": match_alias(seat),
                "buy_total": round(float(g["buy"].sum()) / YI, 2),
                "sell_total": round(float(g["sell"].sum()) / YI, 2),
                "net": round(float(g["buy"].sum() - g["sell"].sum()) / YI, 2),
                "buys": [
                    {"code": x["code"], "name": x["name"], "amt": round(float(x["buy"]) / YI, 2)}
                    for _, x in buys.iterrows()
                    if x["buy"] >= 1e7
                ],
                "sells": [
                    {"code": x["code"], "name": x["name"], "amt": round(float(x["sell"]) / YI, 2)}
                    for _, x in sells.iterrows()
                    if x["sell"] >= 1e7
                ],
            }
        )
    seats.sort(key=lambda s: s["net"], reverse=True)

    # 按游资合并：同一外号下的多个营业部相加
    pool = {}
    for s in seats:
        for a in s["aliases"] or []:
            d = pool.setdefault(a, {"alias": a, "seats": [], "buy": {}, "sell": {}})
            d["seats"].append(s["seat_short"])
            for kind, arr in (("buy", s["buys"]), ("sell", s["sells"])):
                for x in arr:
                    key = (x["code"], x["name"])
                    d[kind][key] = round(d[kind].get(key, 0) + x["amt"], 2)

    alias_view = []
    for a, d in pool.items():
        buy_total = sum(v for v in d["buy"].values())
        sell_total = sum(v for v in d["sell"].values())
        alias_view.append(
            {
                "alias": a,
                "seats": d["seats"],
                "buy_total": round(buy_total, 2),
                "sell_total": round(sell_total, 2),
                "net": round(buy_total - sell_total, 2),
                "buys": sorted(
                    [{"code": c, "name": n, "amt": v} for (c, n), v in d["buy"].items()],
                    key=lambda x: -x["amt"],
                ),
                "sells": sorted(
                    [{"code": c, "name": n, "amt": v} for (c, n), v in d["sell"].items()],
                    key=lambda x: -x["amt"],
                ),
            }
        )
    alias_view.sort(key=lambda x: -x["net"])

    return {
        "date": date_fmt,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "n_stocks": len(stocks),
        "n_seats": len(seats),
        "seats": seats,
        "aliases": alias_view,
    }


# ───────────────────────── 渲染 ─────────────────────────
def _label(s):
    if s["aliases"]:
        return "**%s**（%s）" % (s["aliases"][0], s["seat_short"])
    return s["seat_short"]


def render(payload):
    L = []
    L.append("# 游资 / 席位龙虎榜复盘 · %s" % payload["date"])
    L.append("")
    L.append(
        "> 数据源：东方财富龙虎榜营业部明细。上榜 %d 只，真实交易席位 %d 个，识别出 %d 路游资。"
        % (payload["n_stocks"], payload["n_seats"], len(payload["aliases"]))
    )
    L.append("> 金额单位：亿元。游资外号为社区归纳（config/seat_alias.json），非官方口径，仅供盘后体感。")
    L.append("")

    # 一、按游资合并
    L.append("## 一、游资动向（同一游资多席位已合并）")
    L.append("")
    main_alias = [a for a in payload["aliases"] if abs(a["net"]) >= 0.1 or a["buy_total"] >= 0.2]
    tiny = [a for a in payload["aliases"] if a not in main_alias]
    if not main_alias:
        L.append("*今日未识别出有规模的游资席位。*")
    else:
        L.append("| 游资 | 净额 | 买入 | 卖出 | 今日买入明细 |")
        L.append("|---|---|---|---|---|")
        for a in main_alias:
            b = "、".join("%s %+.2f" % (x["name"], x["amt"]) for x in a["buys"][:8]) or "—"
            L.append(
                "| %s | **%+.2f** | %.2f | %.2f | %s |"
                % (a["alias"], a["net"], a["buy_total"], a["sell_total"], b)
            )
        L.append("")
        L.append("### 明细")
        L.append("")
        for a in main_alias:
            L.append("**%s** ｜ 净 %+.2f 亿 ｜ 席位：%s" % (a["alias"], a["net"], "、".join(a["seats"])))
            for x in a["buys"][:10]:
                L.append("- 买 **%s**（%s）%+.2f 亿" % (x["name"], x["code"], x["amt"]))
            for x in a["sells"][:6]:
                L.append("- 卖 %s（%s）%.2f 亿" % (x["name"], x["code"], x["amt"]))
            L.append("")
        if tiny:
            L.append(
                "*另有 %d 路游资净额在 ±0.1 亿内或仅小额上榜，未单列：%s*"
                % (len(tiny), "、".join(a["alias"] for a in tiny))
            )
            L.append("")

    # 二、净买 TOP20 席位
    L.append("## 二、净买入 TOP 20 席位（含未识别游资的营业部）")
    L.append("")
    L.append("| # | 席位 | 净买 | 买入 | 卖出 | 今日买入（≥0.1亿） |")
    L.append("|---|---|---|---|---|---|")
    for i, s in enumerate([x for x in payload["seats"] if x["net"] > 0][:20], 1):
        b = "、".join("%s %+.2f" % (x["name"], x["amt"]) for x in s["buys"][:6]) or "—"
        L.append(
            "| %d | %s | **%+.2f** | %.2f | %.2f | %s |"
            % (i, _label(s), s["net"], s["buy_total"], s["sell_total"], b)
        )
    L.append("")

    # 三、净卖 TOP10
    L.append("## 三、净卖出 TOP 10 席位")
    L.append("")
    L.append("| # | 席位 | 净额 | 今日卖出（≥0.1亿） |")
    L.append("|---|---|---|---|")
    for i, s in enumerate(sorted([x for x in payload["seats"] if x["net"] < 0], key=lambda x: x["net"])[:10], 1):
        sv = "、".join("%s %.2f" % (x["name"], x["amt"]) for x in s["sells"][:6]) or "—"
        L.append("| %d | %s | %+.2f | %s |" % (i, _label(s), s["net"], sv))
    L.append("")
    L.append("---")
    L.append("*仅整理交易所公开龙虎榜数据，作盘后资料沉淀，不构成投资建议。*")
    return "\n".join(L)


def main(argv=None):
    argv = argv or sys.argv[1:]
    date = argv[0] if argv else datetime.now().strftime("%Y%m%d")
    date_fmt = "%s-%s-%s" % (date[:4], date[4:6], date[6:8])
    print("[1/2] 取数 …", flush=True)
    stocks, rows, fail = fetch(date)
    print("      上榜 %d 只，明细 %d 条，失败 %d 只次" % (len(stocks), len(rows), len(fail)), flush=True)
    print("[2/2] 聚合 + 渲染 …", flush=True)
    payload = build(stocks, rows, date_fmt)
    payload["fail"] = fail[:20]
    with open(os.path.join(OUT, "lhb_seats_%s.json" % date_fmt), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    with open(os.path.join(OUT, "lhb_seats_%s.md" % date_fmt), "w", encoding="utf-8") as f:
        f.write(render(payload))
    print(
        "完成：reports/lhb_seats_%s.{json,md}  席位 %d · 游资 %d"
        % (date_fmt, payload["n_seats"], len(payload["aliases"])),
        flush=True,
    )
    return payload


if __name__ == "__main__":
    main()
