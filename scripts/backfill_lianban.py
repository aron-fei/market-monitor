#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补写时段建议快照里缺失的「昨板」高度（lianban）。

背景（2026-12-01）
------------------
`review.record()` 的字段白名单此前漏了 `lianban`，落盘的 data/suggestions/<date>.json
里根本没有这个字段；工作台回读时 `it.get("lianban", 1)` 退化成 1，
于是「早盘·强者恒强」的「昨板」列在早盘窗口结束（10:10）后一律显示「1板」——
3 连板、4 连板的票全被压成首板。数据源头（akshare 涨停池「连板数」）一直是准的。

修复分两步：
  1. review.py 落盘时补 lianban（新快照自动带）—— 已改；
  2. 本脚本把**已经落盘的旧快照**按当时的前一交易日涨停池补齐（幂等，只补空值）。

用法
----
  python3 scripts/backfill_lianban.py                # 补今天
  python3 scripts/backfill_lianban.py --date 2026-12-01
  python3 scripts/backfill_lianban.py --dry-run      # 只看会补什么，不落盘

取值规则：快照里已有 lianban（>0）→ 不动；缺失/<=0 → 用「快照日的前一交易日」
涨停池的同代码「连板数」补。查不到就保持缺失（工作台显示 "--"），不猜。
"""
import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUG_DIR = ROOT / "data" / "suggestions"


def _prev_pool(target: date):
    """取 target 之前最近一个有涨停池数据的交易日 → {code: 连板数}。"""
    import akshare as ak

    for i in range(1, 8):
        d = target - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        try:
            df = ak.stock_zt_pool_em(date=d.strftime("%Y%m%d"))
        except Exception as e:                                   # 网络/接口异常 → 继续往前找
            print(f"  ! {d} 涨停池获取失败: {e}")
            continue
        if df is None or df.empty:
            continue
        m = {str(r["代码"]).zfill(6): int(r["连板数"] or 0) for _, r in df.iterrows()}
        return d, m
    return None, {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=date.today().isoformat(),
                    help="快照日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--dir", default=str(SUG_DIR), help="快照目录，默认 data/suggestions")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不写盘")
    a = ap.parse_args()

    day = date.fromisoformat(a.date)
    f = Path(a.dir) / f"{day.isoformat()}.json"
    if not f.exists():
        print(f"没有快照文件: {f}")
        return 2

    data = json.loads(f.read_text(encoding="utf-8"))
    need = {}
    for strat, items in data.items():
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            lb = it.get("lianban")
            if isinstance(lb, (int, float)) and lb > 0:
                continue
            need.setdefault(strat, []).append(it)
    if not need:
        print(f"{day} 无需补写：所有条目都已有 lianban。")
        return 0

    pool_day, pool = _prev_pool(day)
    if not pool:
        print("取不到前一交易日涨停池，放弃（未改动任何文件）。")
        return 1
    print(f"参照池: {pool_day} 涨停池 {len(pool)} 只")

    filled = missed = 0
    for strat, items in need.items():
        for it in items:
            code = str(it.get("code") or "").zfill(6)
            lb = pool.get(code)
            if lb and lb > 0:
                it["lianban"] = lb
                it["lianban_backfilled"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                filled += 1
                print(f"  [{strat}] {code} {it.get('name','')} → {lb}板")
            else:
                missed += 1
                print(f"  [{strat}] {code} {it.get('name','')} → 池中无此票，保持缺失（UI 显示 --）")

    if a.dry_run:
        print(f"[dry-run] 会补 {filled} 条，补不到 {missed} 条；未写入。")
        return 0

    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(f)
    print(f"已写回 {f}：补 {filled} 条，补不到 {missed} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
