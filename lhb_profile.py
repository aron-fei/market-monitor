# -*- coding: utf-8 -*-
"""龙虎榜体检：把"净买 / 净卖"从一句形容词，变成分档可用的概率。

为什么单独一个文件：龙虎榜是复盘里最容易被误读的一块。榜单只告诉你"谁买了多少"，
不告诉你"这个数明天值多少钱"。这里做后一半。

═══ 实测口径（2026-11-24 ~ 12-11，13 个交易日，1058 条）═══
  净买 >1.5 亿     次日 +2.42% / 2日 +2.92% / 红盘 57.9%   ← 唯一稳定正期望
  净买 0.5~1.5 亿  次日 +0.63% / 红盘 56.0%
  净买 <0.5 亿     次日 +0.71% / 红盘 49.2%
  小幅净卖（<1亿） 次日 -1.78% / 红盘 39.0%                ← 最强反向信号
  净卖 >1 亿       次日 -0.49% / 2日 -2.41%
  机构买入         次日 +0.06% / 5日 -3.02%                ← "机构专用"多为假机构

结论只有两句：
  1) 净买不够 1.5 亿的票，别当利好（数据上等于没信号）；
  2) 龙虎榜净卖的票，次日大概率绿——持仓里出现这种，优先减。

数字会变，口径不变；每天 17:35 后 review() 重算一次，日报引用最新结果。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
CACHE = os.path.join(DATA, "lhb_stats.json")
os.makedirs(DATA, exist_ok=True)

BIG_BUY = 1.5          # 亿：唯一稳定正期望档
MID_BUY = 0.5
BIG_SELL = 1.0

BUCKETS = (
    ("净买>1.5亿", BIG_BUY, 99.0),
    ("净买0.5-1.5亿", MID_BUY, BIG_BUY),
    ("净买<0.5亿", 0.0, MID_BUY),
    ("小幅净卖", -BIG_SELL, 0.0),
    ("净卖>1亿", -99.0, -BIG_SELL),
)


def _f(v, d=0.0):
    try:
        if v is None:
            return d
        x = float(v)
        return x if x == x else d          # NaN
    except (TypeError, ValueError):
        return d


def tier(net_yi):
    """净买额（亿）→ 分档标签。"""
    for name, lo, hi in BUCKETS:
        if lo <= net_yi < hi:
            return name
    return "小幅净卖"


def fetch(start, end):
    """拉区间龙虎榜明细，只留有关键字段的行。接口异常返回 []。"""
    try:
        import akshare as ak
        df = ak.stock_lhb_detail_em(start_date=start, end_date=end)
    except Exception as e:
        print(f"[lhb] 取数失败 {start}~{end}: {type(e).__name__}: {e}")
        return []
    if df is None or len(df) == 0:
        return []
    out = []
    for _, r in df.iterrows():
        d = {
            "date": str(r.get("上榜日") or "")[:10],
            "code": str(r.get("代码") or "").zfill(6),
            "name": str(r.get("名称") or ""),
            "pct": round(_f(r.get("涨跌幅")), 2),
            "net_yi": round(_f(r.get("龙虎榜净买额")) / 1e8, 3),
            "buy_yi": round(_f(r.get("龙虎榜买入额")) / 1e8, 3),
            "sell_yi": round(_f(r.get("龙虎榜卖出额")) / 1e8, 3),
            "turnover": round(_f(r.get("换手率")), 1),
            "float_mv_yi": round(_f(r.get("流通市值")) / 1e8, 1),
            "reason": str(r.get("上榜原因") or ""),
            "read": str(r.get("解读") or ""),
            "d1": None if r.get("上榜后1日") is None or _f(r.get("上榜后1日"), -999) == -999
            else round(_f(r.get("上榜后1日")), 2),
        }
        if not d["code"] or not d["date"]:
            continue
        d["tier"] = tier(d["net_yi"])
        d["inst"] = "机构买入" in d["read"]
        out.append(d)
    return out


def _agg(rows, key="d1"):
    vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
    if not vals:
        return None
    n = len(vals)
    return {"n": n,
            "avg": round(sum(vals) / n, 2),
            "win": round(sum(1 for v in vals if v > 0) / n * 100, 1)}


def stats(rows):
    """分档 / 机构 / 上榜原因三张表。rows 需带 d1（上榜后1日）。"""
    graded = [r for r in rows if isinstance(r.get("d1"), (int, float))]
    buckets = []
    for name, _, _ in BUCKETS:
        sub = [r for r in graded if r.get("tier") == name]
        a = _agg(sub)
        if a:
            buckets.append({"name": name, **a})
    ins = [r for r in graded if r.get("inst")]
    non = [r for r in graded if not r.get("inst")]
    return {
        "n": len(graded),
        "buckets": buckets,
        "inst": _agg(ins),
        "non_inst": _agg(non),
    }


def review(days=15, save=True):
    """近 days 自然日龙虎榜体检，落盘 data/lhb_stats.json。"""
    end = datetime.now()
    start = end - timedelta(days=days)
    rows = fetch(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
    res = {"updated_at": datetime.now().strftime("%F %T"),
           "from": start.strftime("%Y%m%d"), "to": end.strftime("%Y%m%d"),
           "stats": stats(rows)}
    # 顺手把"最近一个有榜的交易日"清单也算好存下，15:12 日报直接引用、不重复打请求
    ds = sorted({r["date"] for r in rows if r.get("date")})
    if ds:
        res["brief"] = brief(ds[-1].replace("-", ""), rows=rows)
    if save:
        tmp = CACHE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=1)
            os.replace(tmp, CACHE)
        except Exception as e:
            print(f"[lhb] 缓存写入失败: {type(e).__name__}: {e}")
    return res


def load():
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def brief(date_str, rows=None):
    """某日榜单的可跟 / 回避清单。净买>1.5 亿才算"可跟"，净卖一律回避。"""
    if rows is None:
        rows = fetch(date_str, date_str)
    rows = [r for r in rows if r.get("date", "").replace("-", "") == str(date_str)]
    # 同票多榜（不同上榜原因各一条）只留净买最大那条，否则名单里同一只票出现两次
    uniq = {}
    for r in rows:
        k = r["code"]
        if k not in uniq or r["net_yi"] > uniq[k]["net_yi"]:
            uniq[k] = r
    rows = list(uniq.values())
    follow = sorted([r for r in rows if r["net_yi"] >= BIG_BUY],
                    key=lambda x: -x["net_yi"])
    avoid = sorted([r for r in rows if r["net_yi"] <= -BIG_SELL],
                   key=lambda x: x["net_yi"])
    weak = [r for r in rows if -BIG_SELL < r["net_yi"] < 0]
    return {"date": date_str, "n": len(rows),
            "follow": follow[:8], "avoid": avoid[:8], "weak_sell": len(weak)}


def main(argv=None):
    import sys
    argv = argv or sys.argv[1:]
    days = 15
    for i, a in enumerate(argv):
        if a == "--days" and i + 1 < len(argv):
            days = int(argv[i + 1])
    r = review(days)
    print(f"[lhb] {r['from']}~{r['to']} 样本 {r['stats']['n']} 条")
    for b in r["stats"]["buckets"]:
        print(f"  {b['name']:<12} n={b['n']:<4} 次日 {b['avg']:+.2f}% 红盘 {b['win']}%")
    if r["stats"].get("inst"):
        i = r["stats"]["inst"]
        print(f"  机构买入 n={i['n']} 次日 {i['avg']:+.2f}% 红盘 {i['win']}%")


if __name__ == "__main__":
    main()
