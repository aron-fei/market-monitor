# -*- coding: utf-8 -*-
"""复盘闭环内核（review_core.py）—— 2026-12-11 新增。

补的是项目最短的一块：**有眼睛，没记性，没账本**。

三件事，每天收盘后自动跑：

  ① emotion_snapshot / collect —— 情绪六件套 + 时序沉淀
     涨停 / 跌停 / 炸板率 / 封板率 / 最高板 / 昨日涨停溢价（含红盘率、晋板率）
     + 两市成交额 + 周期阶段（复用 mood_engine.cycle_judge 的规则）
     落 data/emotion_history.jsonl，一天一条，永不覆盖历史。

  ② build_plan —— 次日三池（if-then 可执行计划，不是候选名单）
     A 修复池：今日炸板回封 + 跌停超跌反抽
     B 接力池：首板质量（首封早/零炸板/封单厚/板块有梯队）打 1进2
     C 事件池：龙虎榜净买 + 消息催化
     每只票必带：触发价 / 买法 / 止损价 / 仓位上限 / 失效条件。
     落 data/review_plans/<for_date>.json（for_date = 下一个交易日）。

  ③ settle —— 计划对账
     拿 plan 里的每只票，去查它自己那天的高低收，判断触发没触发、
     触发后赚没赚、止损没止损，写 data/review_ledger.jsonl。
     对账是这套东西唯一能"学习"的环节，没有它，复盘永远停在写作文。

CLI:
  python3 review_core.py --collect                 # 采集今天(或最近交易日)
  python3 review_core.py --collect --date 20261210
  python3 review_core.py --plan                    # 用今天数据出次日三池
  python3 review_core.py --settle 20261211         # 对账：某日的计划 vs 该日实际
  python3 review_core.py --backfill 15             # 回补最近 15 个交易日的情绪时序
  python3 review_core.py --daily                   # = settle(今天) + collect(今天) + plan(次日)
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date as _date, datetime, timedelta

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
HIST = os.path.join(DATA, "emotion_history.jsonl")
PLAN_DIR = os.path.join(DATA, "review_plans")
LEDGER = os.path.join(DATA, "review_ledger.jsonl")
os.makedirs(PLAN_DIR, exist_ok=True)

_HDR = {"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"}
_IDX = (("sh000001", "上证指数"), ("sz399001", "深证成指"))

# 情绪位置 → 总仓上限(%)。打板模式下的"敢不敢开仓"。
POS_CAP = {"冰点": 10, "启动": 20, "确认": 30, "发酵": 40, "加速": 20,
           "分歧": 30, "反包": 20, "退潮": 0, "观察": 20}


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def _f(v, d=0.0):
    try:
        if v is None or v == "" or v == "-":
            return d
        return float(v)
    except (TypeError, ValueError):
        return d


def _code6(v):
    m = re.search(r"(\d{6})", str(v))
    return m.group(1) if m else ""


def _sym(code):
    """代码 → 行情源前缀。

    坑：9 开头不能一律当沪市 —— 92xxxx 是北交所新代码段（920670 数字人），
    先判 bj 再判 sh，否则北交所票会被拼成 sh920670，行情永远取不到。
    """
    c = str(code)
    if c.startswith(("92", "8", "4")):
        return "bj" + c
    if c.startswith(("6", "9")):
        return "sh" + c
    return "sz" + c


def _limit_pct(code):
    """次日涨停幅度：创业板/科创 20%，北交所 30%，其余 10%。"""
    c = str(code)
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    if c.startswith(("8", "4", "92")):
        return 0.30
    return 0.10


def trade_days_back(n=15, end=None):
    """最近 n 个自然工作日（粗略，不含节假日；akshare 池子空日期会被跳过）。"""
    d = end or datetime.now()
    if isinstance(d, str):
        d = datetime.strptime(d, "%Y%m%d")
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
    return sorted(out)


def next_trade_date(date_str):
    try:
        import market_review as mr
        nd = mr.next_trade_date(date_str)
        if nd:
            return nd.replace("-", "")
    except Exception as e:
        # 交易日历不可用（离线/接口变动）时退回"跳过周末"的粗推算，但必须留痕
        print(f"[review] 交易日历不可用，退回工作日推算: {type(e).__name__}: {e}")
    d = datetime.strptime(date_str, "%Y%m%d") + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y%m%d")


# --------------------------------------------------------------------------
# ① 情绪六件套
# --------------------------------------------------------------------------
def _pool(kind, date_str):
    """取涨停/炸板/跌停/昨日涨停 四池，归一化成 dict 列表。异常返回 []。"""
    import akshare as ak
    fns = {"zt": ak.stock_zt_pool_em, "zb": ak.stock_zt_pool_zbgc_em,
           "dt": ak.stock_zt_pool_dtgc_em, "prev": ak.stock_zt_pool_previous_em}
    try:
        df = fns[kind](date=date_str)
    except Exception as e:
        print(f"[review] 取池失败 {kind} {date_str}: {type(e).__name__}: {e}")
        return []
    if df is None or len(df) == 0:
        return []
    rows = []
    for _, r in df.iterrows():
        d = {
            "code": _code6(r.get("代码")), "name": str(r.get("名称") or ""),
            "pct": round(_f(r.get("涨跌幅")), 2), "price": _f(r.get("最新价")),
            "amount": _f(r.get("成交额")), "float_mv": _f(r.get("流通市值")),
            "turnover": round(_f(r.get("换手率")), 2),
            "industry": str(r.get("所属行业") or ""),
        }
        if kind in ("zt", "prev"):
            d["seal_amt"] = _f(r.get("封板资金"))
            d["first_seal"] = str(r.get("首次封板时间") or "")
            d["last_seal"] = str(r.get("最后封板时间") or "")
            d["zb_times"] = int(_f(r.get("炸板次数")))
            d["lianban"] = int(_f(r.get("连板数"), 1))
            d["zt_stat"] = str(r.get("涨停统计") or "")
        if kind == "zb":
            d["zt_price"] = _f(r.get("涨停价"))
            d["first_seal"] = str(r.get("首次封板时间") or "")
            d["zb_times"] = int(_f(r.get("炸板次数")))
            d["amp"] = round(_f(r.get("振幅")), 2)
        if kind == "dt":
            d["seal_amt"] = _f(r.get("封单资金"))
            d["open_times"] = int(_f(r.get("开板次数")))
            d["lianban"] = int(_f(r.get("连续跌停"), 1))
            d["amp"] = round(_f(r.get("振幅")), 2)
        if kind == "prev":
            d["amp"] = round(_f(r.get("振幅")), 2)
            d["prev_board"] = int(_f(r.get("昨日连板数"), 1))
        rows.append(d)
    return rows


def _turnover_yi(date_str=None):
    """两市成交额(亿)：腾讯分时累计成交额。历史日无分时 → None。"""
    total = 0.0
    ok = False
    for sym, _ in _IDX:
        try:
            u = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=" + sym
            j = requests.get(u, headers=_HDR, timeout=8).json()["data"][sym]
            d = j.get("data") or {}
            if date_str and str(d.get("date")) != str(date_str):
                continue
            rows = d.get("data") or []
            if rows:
                total += _f(rows[-1].split()[3] if len(rows[-1].split()) > 3 else 0)
                ok = True
        except Exception:
            continue
    return round(total / 1e8) if ok else None


def _latest_trade_day():
    """粗略判断"最新交易日"：周末回退到上周五（节假日靠宽度数据自带的日期兜底）。"""
    d = datetime.now()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def _breadth_cache_path(date_str):
    return os.path.join(DATA, f"breadth_{date_str}.json")


def market_breadth(with_dist=True):
    """市场宽度：涨跌家数（乐咕，0.2s）+ 大面/大涨家数（新浪全A，约 10s）。

    为什么单独做：情绪六件套里"涨停家数"只看得见最热的一端，看不见另一端的疼。
    大面数（跌超 5% 家数）才是"亏钱效应"的直接读数 —— 涨停 57 家同时大面 200 家，
    那是分化市；涨停 57 家大面 20 家，那才是健康的分歧。

    只能给「最新交易日」用（乐咕/新浪都是快照，历史日取不到），
    所以结果按日期缓存到 data/breadth_<date>.json，历史行永不改写。
    """
    today = datetime.now().strftime("%Y%m%d")
    # 乐咕的「统计日期」就是它代表的交易日；周一凌晨仍会显示上周五
    try:
        import akshare as ak
        act = ak.stock_market_activity_legu()
        kv = dict(zip(act["item"].astype(str), act["value"]))
        stamp = str(kv.get("统计日期") or "")[:10].replace("-", "")
        out = {
            "date": stamp or today,
            "up": int(_f(kv.get("上涨"))), "down": int(_f(kv.get("下跌"))),
            "flat": int(_f(kv.get("平盘"))),
            "limit_up": int(_f(kv.get("真实涨停") or kv.get("涨停"))),
            "limit_down": int(_f(kv.get("真实跌停") or kv.get("跌停"))),
            "activity": kv.get("活跃度"),
            "src": "legu",
        }
    except Exception as e:
        print(f"[review] 涨跌家数取数失败: {type(e).__name__}: {e}")
        return {}

    if with_dist:
        try:
            import akshare as ak
            df = ak.stock_zh_a_spot()          # 新浪全A，5582 只，约 10s
            pct = [_f(x) for x in df["涨跌幅"].tolist() if x is not None]
            pct = [x for x in pct if x == x]
            out["big_loss"] = sum(1 for x in pct if x <= -5)      # 大面数
            out["big_win"] = sum(1 for x in pct if x >= 5)
            out["up"] = out.get("up") or sum(1 for x in pct if x > 0)
            out["down"] = out.get("down") or sum(1 for x in pct if x < 0)
            out["n_all"] = len(pct)
        except Exception as e:
            print(f"[review] 全A分布取数失败(大面数留空): {type(e).__name__}: {e}")

    d = out.get("down") or 0
    out["adv_dec"] = round((out.get("up") or 0) / d, 2) if d else None
    try:
        with open(_breadth_cache_path(out["date"]), "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print(f"[review] 宽度缓存写失败: {type(e).__name__}: {e}")
    return out


_BREADTH_KEYS = ("up", "down", "flat", "adv_dec", "limit_up", "limit_down",
                 "big_loss", "big_win", "n_all", "activity", "src")


def load_breadth(date_str):
    """读某日宽度缓存（历史行也能带上，只要当时采过）。"""
    p = _breadth_cache_path(date_str)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def emotion_snapshot(date_str, pools=None, with_turnover=True):
    """某交易日的情绪六件套快照（纯函数，pools 可注入便于测试）。"""
    p = pools or {}
    zt = p.get("zt") if "zt" in p else _pool("zt", date_str)
    zb = p.get("zb") if "zb" in p else _pool("zb", date_str)
    dt = p.get("dt") if "dt" in p else _pool("dt", date_str)
    pv = p.get("prev") if "prev" in p else _pool("prev", date_str)
    if not zt and not zb and not pv:
        return {}

    n_zt, n_zb, n_dt = len(zt), len(zb), len(dt)
    seal_rate = round(n_zt / max(n_zt + n_zb, 1) * 100, 1)
    zb_rate = round(n_zb / max(n_zt + n_zb, 1) * 100, 1)
    boards = [int(x.get("lianban") or 1) for x in zt] or [0]
    dist = {}
    for b in boards:
        dist[b] = dist.get(b, 0) + 1
    max_board = max(boards)
    gap = sum(1 for lvl in range(max_board - 1, 1, -1) if lvl not in dist)

    # 昨日涨停今日表现：全市场最灵敏的温度计
    prem = [x["pct"] for x in pv]
    premium = round(sum(prem) / len(prem), 2) if prem else None
    red_rate = round(sum(1 for x in prem if x > 0) / len(prem) * 100, 1) if prem else None
    # 晋板率：昨日涨停今天还能封板（近似 涨跌幅 >= 9.7）
    zt_rate = round(sum(1 for x in prem if x >= 9.7) / len(prem) * 100, 1) if prem else None

    snap = {
        "date": date_str,
        "zt": n_zt, "dt": n_dt, "zb": n_zb,
        "seal_rate": seal_rate, "zb_rate": zb_rate,
        "max_board": max_board, "dist": {str(k): v for k, v in sorted(dist.items())},
        "gap": gap,
        "prev_zt_n": len(pv), "prev_zt_premium": premium,
        "prev_zt_red_rate": red_rate, "prev_zt_zt_rate": zt_rate,
        "turnover_yi": _turnover_yi(date_str) if with_turnover else None,
        "top_industries": _top_industries(zt, 5),
        "collected_at": datetime.now().strftime("%F %T"),
    }
    snap["stage"] = stage_of(snap)
    return snap


def _top_industries(zt, n=5):
    """涨停最多的行业 —— 当天资金聚在哪，第二天主线大概率还在这几个里。"""
    cnt = {}
    for x in zt:
        ind = x.get("industry") or "其他"
        cnt[ind] = cnt.get(ind, 0) + 1
    return [{"industry": k, "zt": v} for k, v in
            sorted(cnt.items(), key=lambda kv: -kv[1])[:n]]


def stage_of(snap):
    """周期阶段：优先复用 mood_engine 的规则（同一套口径，不另发明）。"""
    try:
        import types
        import mood_engine as me
        md = types.SimpleNamespace(
            zt_pool=[{"lianban": int(k)} for k, v in (snap.get("dist") or {}).items() for _ in range(v)],
            zb_pool=[{}] * int(snap.get("zb") or 0),
            dt_pool=[{}] * int(snap.get("dt") or 0),
            breadth={},
        )
        return me.cycle_judge(md).get("stage") or "观察"
    except Exception as e:
        # mood_engine 不可用 → 走下面的兜底规则，但要把原因打出来（不让阶段静默漂移）
        print(f"[review] mood_engine 判阶段失败，改用兜底规则: {type(e).__name__}: {e}")
    # 兜底（mood_engine 不可用时）：只用六件套里最硬的三个信号
    zt, mb, zr = int(snap.get("zt") or 0), int(snap.get("max_board") or 0), _f(snap.get("zb_rate"))
    if zr >= 40 or int(snap.get("dt") or 0) >= 50:
        return "退潮"
    if zt < 20 and mb <= 3:
        return "冰点"
    if zt >= 90 and mb >= 6 and zr < 25:
        return "加速"
    if zt >= 45 and mb >= 3 and zr < 30:
        return "发酵"
    if zr >= 32:
        return "分歧"
    if zt < 45 and mb <= 2:
        return "启动"
    return "观察"


def collect(date_str=None, save=True, force=False):
    """采集并落盘一条情绪时序（同日重复采集覆盖当天那条，历史永不丢）。

    盘中不落盘（2026-12-11 修）：09:35 跑一次会把"涨停3家"写进历史，
    时序立刻失真。只在收盘后（>=15:05）或补历史日期时才写。
    """
    date_str = date_str or datetime.now().strftime("%Y%m%d")
    now = datetime.now()
    closed = force or date_str < now.strftime("%Y%m%d") or (now.hour * 60 + now.minute) >= 15 * 60 + 5
    snap = emotion_snapshot(date_str)
    if not snap:
        print(f"[review] {date_str} 无池子数据（非交易日或接口失败），跳过")
        return {}
    if not closed:
        snap["partial"] = True
        print(f"[review] {date_str} 盘中数据未收盘（涨停{snap['zt']}家），不落盘，等 15:12 再采")
        return snap
    # 宽度只对最新交易日有效：先看缓存，没有就现采（乐咕 0.2s + 新浪 10s，一天一次）
    b = load_breadth(date_str)
    if not b and date_str >= _latest_trade_day():
        b = market_breadth()
        if b and b.get("date") and b["date"] != date_str:
            print(f"[review] 宽度数据属于 {b['date']}（非 {date_str}），不并入该日")
            b = {}
    if b:
        snap.update({k: b.get(k) for k in _BREADTH_KEYS if k in b})
    if save:
        _upsert_hist(snap)
    print(f"[review] {date_str} 情绪：涨停{snap['zt']} 跌停{snap['dt']} 炸板率{snap['zb_rate']}% "
          f"最高板{snap['max_board']} 昨涨停溢价{snap['prev_zt_premium']}% "
          f"涨跌{snap.get('up') or '--'}/{snap.get('down') or '--'} "
          f"大面{snap.get('big_loss') if snap.get('big_loss') is not None else '--'} "
          f"阶段={snap['stage']}")
    return snap


def _upsert_hist(snap):
    lines = []
    if os.path.exists(HIST):
        with open(HIST, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    keep, replaced = [], False
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("date") == snap["date"]:
            keep.append(json.dumps(snap, ensure_ascii=False))
            replaced = True
        else:
            keep.append(ln)
    if not replaced:
        keep.append(json.dumps(snap, ensure_ascii=False))
    keep.sort(key=lambda s: (json.loads(s).get("date") or ""))
    tmp = HIST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(keep) + "\n")
    os.replace(tmp, HIST)


def series(n=20):
    if not os.path.exists(HIST):
        return []
    out = []
    with open(HIST, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
    out.sort(key=lambda x: x.get("date") or "")
    return out[-n:]


def _avg(xs, k):
    v = [x.get(k) for x in xs if isinstance(x.get(k), (int, float))]
    return round(sum(v) / len(v), 2) if v else None


def series_summary(n=20):
    """时序摘要：当前值 vs 近 5 日均，判断"在变好还是变坏"。"""
    s = series(n)
    if not s:
        return {}
    last = s[-1]
    prev5 = s[-6:-1] or s[:-1]
    keys = ["zt", "zb_rate", "max_board", "prev_zt_premium", "seal_rate", "dt"]
    delta = {k: (round(_f(last.get(k)) - _f(_avg(prev5, k)), 2) if _avg(prev5, k) is not None else None)
             for k in keys}
    return {"last": last, "avg5": {k: _avg(prev5, k) for k in keys}, "delta": delta,
            "n": len(s), "from": s[0].get("date"), "to": last.get("date")}


# --------------------------------------------------------------------------
# ② 次日三池
# --------------------------------------------------------------------------
def _limit_price(close, code):
    return round(_f(close) * (1 + _limit_pct(code)), 2)


def build_plan(date_str=None, pools=None, lhb=None, save=True):
    """用 date_str 收盘数据，产下一个交易日的三池 if-then 计划。"""
    date_str = date_str or datetime.now().strftime("%Y%m%d")
    p = pools or {}
    zt = p.get("zt") if "zt" in p else _pool("zt", date_str)
    zb = p.get("zb") if "zb" in p else _pool("zb", date_str)
    dt = p.get("dt") if "dt" in p else _pool("dt", date_str)
    pv = p.get("prev") if "prev" in p else _pool("prev", date_str)
    # 龙虎榜先取（C 池）；只有龙虎榜没有池子时也允许出计划（盘后行情接口抖动时仍能落地）
    if lhb is None:
        try:
            import market_review as mr
            d = mr.fetch_lhb(date_str) or {}
            # fetch_lhb 返回 {'netbuy_top': [...], 'netsell_top': [...], ...}，
            # 不是 list —— 这里只吃净买榜（净卖榜是风险信号，不进买入池）
            lhb = d.get("netbuy_top") if isinstance(d, dict) else (d or [])
        except Exception as e:
            print(f"[review] 龙虎榜取数失败(跳过 C 池): {type(e).__name__}: {e}")
            lhb = []
    if not zt and not zb and not dt and not lhb:
        print(f"[review] {date_str} 三池：无数据，跳过")
        return {}
    # 盘中守卫（2026-12-11 修）：今天还没收盘就取今天的池子 → 池子只有一两只、
    # 炸板率 100%、阶段误判成"退潮"，会把昨天定好的今日计划覆盖成一张废纸。
    if save and date_str == datetime.now().strftime("%Y%m%d") and \
            datetime.now().hour * 60 + datetime.now().minute < 15 * 60 + 5:
        print(f"[review] {date_str} 尚未收盘（涨停{len(zt)}家），不生成次日计划，避免覆盖")
        return {}

    snap = emotion_snapshot(date_str, pools={"zt": zt, "zb": zb, "dt": dt, "prev": pv},
                            with_turnover=False)
    stage = snap.get("stage") or "观察"
    cap = POS_CAP.get(stage, 20)
    for_date = next_trade_date(date_str)

    ind_zt = {}
    for x in zt:
        ind_zt[x["industry"]] = ind_zt.get(x["industry"], 0) + 1

    # A 修复池：今天被砸、明天有修复动能的
    pool_a = []
    for x in zb:
        if x["pct"] >= 4 and x["turnover"] >= 6 and x["zb_times"] <= 2 and x["zt_price"] > 0:
            pool_a.append({
                "code": x["code"], "name": x["name"], "pool": "A", "tag": "炸板回封",
                "thesis": f"炸板{x['zb_times']}次/收{x['pct']}%/换手{x['turnover']}%/首封{x['first_seal'][:4]}",
                "_score": x["pct"] * 1.5 + x["turnover"] * 0.3,
                "trigger_price": round(x["zt_price"], 2), "trigger_note": "触及今日涨停价=回封信号",
                "buy_method": "打回封（9:35 后第二次上板再挂，不打第一次冲板）",
                "stop_price": round(x["zt_price"] * 0.93, 2), "size_pct": min(cap, 15),
                "invalidate": "低开破昨收 或 板块内无第二只红盘",
            })
    for x in dt:
        if x.get("open_times", 0) >= 1 and x.get("amp", 0) >= 6:
            pool_a.append({
                "code": x["code"], "name": x["name"], "pool": "A", "tag": "跌停反抽",
                "thesis": f"跌停开板{x['open_times']}次/振幅{x['amp']}%/连跌{x.get('lianban', 1)}天",
                "_score": x["amp"] * 0.5 + x["open_times"] * 3,
                "trigger_price": round(x["price"] * 1.01, 2), "trigger_note": "站上今日收盘价1%",
                "buy_method": "半路（分时站上均价线且量能递增）",
                "stop_price": round(x["price"] * 0.95, 2), "size_pct": min(cap, 10),
                "invalidate": "竞价继续大幅低开（<-3%）说明抛压未消",
            })

    # A 池只留最强 8 只（15 只的池子等于没池子，实盘根本盯不过来）
    pool_a.sort(key=lambda r: -_f(r.get("_score")))
    for r in pool_a:
        r.pop("_score", None)
    pool_a = pool_a[:8]

    # B 接力池：首板质量 + 板块梯队
    pool_b = []
    for x in zt:
        if x["lianban"] != 1:
            continue
        early = x["first_seal"][:4] <= "1000" if len(x["first_seal"]) >= 4 else False
        strong = (early and x["zb_times"] == 0 and x["seal_amt"] >= 0.8e8
                  and ind_zt.get(x["industry"], 0) >= 2)
        if not strong:
            continue
        pool_b.append({
            "code": x["code"], "name": x["name"], "pool": "B", "tag": "1进2",
            "thesis": (f"首封{int(x['first_seal'][:2])}:{x['first_seal'][2:4]} 零炸板 "
                       f"封单{x['seal_amt']/1e8:.1f}亿 板块「{x['industry']}」涨停"
                       f"{ind_zt.get(x['industry'], 0)}家"),
            "trigger_price": _limit_price(x["price"], x["code"]),
            "trigger_note": "明日涨停价（打板触发）",
            "buy_method": "1进2 打板：9:30-10:00 放量上板挂单，10:00 后不打",
            "stop_price": round(_limit_price(x["price"], x["code"]) * 0.93, 2),
            "size_pct": min(cap, 15),
            "invalidate": "竞价高开>6%但不放量 或 板块内首板集体低开",
        })

    # C 事件池：龙虎榜净买（收盘后才有，17:35 之前为空是正常的）
    # C 池 v1.1（2026-12-12 依据 12-11 对账收敛）：
    #   旧口径「净买榜前 6 名一律低吸、触发价 = 今收 +2%」实测 4/6 触发、全亏、均 -3.27%。
    #   两个错：① 净买却在跌的票是接盘，不是资金做多；② 低吸却把买点设在收盘上方 2%，
    #   等于"低吸的名字、追高的价钱"。新口径：
    #     · 净买 ≥ 1.5 亿（小单不进池）
    #     · 当日涨幅 ≥ 3%（资金买+票在涨，才是共振；跌的一律剔除）
    #     · 换手 ≤ 25%（高位巨量换筹次日最容易被砸）
    #     · 买点回到"今收 -1.5%"（真回踩才买），止损今收 -5%
    pool_c = []

    def _c_key(x):
        # 20 日 1146 条实测：机构买入次日 +0.22%、红盘 45%，弱于普通席位 → 同分时排后面
        r = str(x.get("read") or "")
        return (1 if "机构买入" in r else 0, -_f(x.get("netbuy") or x.get("净买额")))

    for x in sorted((lhb or []), key=_c_key):
        code = _code6(x.get("code") or x.get("代码"))
        close = _f(x.get("close") or x.get("收盘价") or x.get("price"))
        netbuy = _f(x.get("netbuy") or x.get("净买额"))
        pct = _f(x.get("pct"))
        tv = _f(x.get("turnover"))
        if not code or not close:
            continue
        if netbuy and netbuy < 1.5e8:
            continue
        if pct is not None and pct < 3:
            continue
        if tv and tv > 25:
            continue
        if len(pool_c) >= 6:
            break
        pool_c.append({
            "code": code, "name": x.get("name") or x.get("名称") or "",
            "pool": "C", "tag": "龙虎榜净买·回踩低吸",
            "thesis": (x.get("thesis") or
                       f"净买{netbuy/1e8:.2f}亿｜涨{pct:.1f}%｜换手{tv:.0f}%｜{x.get('read') or '席位未知'}"),
            "trigger_price": round(close * 0.985, 2), "trigger_note": "回踩今收 -1.5% 且不破分时均价线",
            "buy_method": "低吸：等回踩 -1.5% 承接，不追高开",
            "stop_price": round(close * 0.95, 2), "size_pct": min(cap, 10),
            "invalidate": "高开>5% 直接放弃（追高不接）或跌破今收 -5%",
        })

    plan = {
        "version": 2, "kind": "review_three_pools",
        "for_date": for_date, "source_date": date_str,
        "generated_at": datetime.now().strftime("%F %T"),
        "posture": {
            "stage": stage, "position_cap_pct": cap,
            "mood": {k: snap.get(k) for k in
                     ("zt", "dt", "zb_rate", "seal_rate", "max_board",
                      "prev_zt_premium", "prev_zt_red_rate", "prev_zt_zt_rate")},
            "note": f"情绪={stage} → 次日总仓上限 {cap}%（节奏优先于选股）",
        },
        "pools": {"A": pool_a, "B": pool_b, "C": pool_c},
        "counts": {"A": len(pool_a), "B": len(pool_b), "C": len(pool_c)},
        "exit_rules": [
            f"单票上限 {min(cap, 15)}%，总仓 ≤ {cap}%",
            "打板票次日不板即走（10:30 前未封板减半，14:30 未封清掉）",
            "任一票亏 5% 硬止损，不摊不平",
            f"情绪若在盘中跌破「{stage}」→ 当日不再开新仓",
        ],
    }
    if save:
        path = os.path.join(PLAN_DIR, f"{for_date}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=1)
        with open(os.path.join(PLAN_DIR, "latest.json"), "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=1)
    print(f"[review] 三池 {date_str} → {for_date}: A{len(pool_a)} B{len(pool_b)} C{len(pool_c)} "
          f"（总仓上限 {cap}%）")
    return plan


def load_plan(for_date):
    path = os.path.join(PLAN_DIR, f"{for_date}.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


# --------------------------------------------------------------------------
# ③ 计划对账
# --------------------------------------------------------------------------
def _bar(code, date_str):
    """取某只票某日的日K（开/收/高/低）。腾讯 fqkline，单只一次请求。"""
    sym = _sym(code)
    d = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    u = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{d},{d},1,qfq")
    try:
        j = requests.get(u, headers=_HDR, timeout=8).json()
        node = (j.get("data") or {}).get(sym) or {}
        rows = node.get("qfqday") or node.get("day") or []
        if rows:
            r = rows[-1]
            bar = {"open": _f(r[1]), "close": _f(r[2]), "high": _f(r[3]), "low": _f(r[4])}
            if bar["close"]:
                return bar
    except Exception as e:
        print(f"[review] 腾讯日K取失败 {code}: {type(e).__name__}: {e}")
    # 腾讯 fqkline 不认北交所 92xxxx（实测 bj920670 返回空），回落新浪日线；
    # 顺带兜住腾讯偶发空返回 —— 少了这一步，北交所票在对账里永远显示"无行情"。
    return _bar_sina(code, date_str)


def _bar_sina(code, date_str):
    """新浪日线备用源（北交所唯一可用源）。取最近 20 根，挑目标日期那根。"""
    sym = _sym(code)
    d = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    u = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
         f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen=30")
    try:
        rows = requests.get(u, headers={**_HDR, "Referer": "https://finance.sina.com.cn"},
                            timeout=8).json() or []
        for r in reversed(rows):
            if str(r.get("day"))[:10] == d:
                return {"open": _f(r.get("open")), "close": _f(r.get("close")),
                        "high": _f(r.get("high")), "low": _f(r.get("low"))}
    except Exception as e:
        print(f"[review] 新浪日K取失败 {code}: {type(e).__name__}: {e}")
    return {}


def _err_type(row):
    """给每条对账归档"错在哪"——没有错因分类的台账，只能记住赚亏，学不到东西。

    口径（打板体系）：
      数据缺失     取不到当日 K 线，别下结论
      差一点       最高价距触发价 ≤2%，票是走了但没打到 → 触发价定太高
      当日走弱     收盘跌破开盘 3%，压根没启动 → 选股错
      未启动       横着走，量能不足 → 观察名单再放
      封板失败     摸到触发价（打板成交）但收盘跌回触发价 2% 以下 → 炸板被埋
      追高被埋     成交后一路阴跌，未破止损
      止损已破     跌破止损位，纪律上该走（若没走是执行问题）
      无趋势       振幅内来回，白干
      成功         收益 ≥2%
    """
    v = row.get("verdict") or ""
    if v == "无行情":
        return "数据缺失"
    trig = _f(row.get("trigger_price"))
    if not row.get("hit"):
        hi = _f(row.get("high"))
        gap = (hi - trig) / trig * 100 if trig else -99
        if gap > -2:
            return "差一点·触发价偏高"
        if _f(row.get("close")) < _f(row.get("open")) * 0.97:
            return "当日走弱·选股失败"
        return "未启动·量能不足"
    ret = row.get("ret_pct")
    if ret is None:
        return "数据缺失"
    if ret <= -2:
        if _f(row.get("high")) >= trig and _f(row.get("close")) < trig * 0.98:
            return "封板失败·炸板回落"
        if _f(row.get("low")) <= _f(row.get("stop_price")):
            return "止损已破·执行滞后"
        return "追高被埋"
    if ret >= 2:
        return "成功"
    return "无趋势·洗盘"


def _pool_stats(rows):
    """分池统计：A/B/C 哪个池真赚钱，是复盘最该回答的问题。"""
    out = {}
    for pool in ("A", "B", "C"):
        rs = [r for r in rows if r.get("pool") == pool]
        tg = [r for r in rs if r.get("hit")]
        rets = [r.get("ret_pct") for r in tg if r.get("ret_pct") is not None]
        if not rs:
            continue
        out[pool] = {
            "n": len(rs), "triggered": len(tg),
            "trigger_rate": round(len(tg) / len(rs) * 100, 1),
            "hit_rate": round(sum(1 for x in rets if x >= 2) / len(rets) * 100, 1) if rets else None,
            "avg_ret": round(sum(rets) / len(rets), 2) if rets else None,
        }
    return out


def _direction_judge(plan, target_date):
    """方向层：计划假设（阶段+仓位上限）vs 次日实际市场。

    选股再准，方向反了也是亏。这一层专门抓两类致命错：
    「该空仓时开仓」和「该上仓时空仓」——以前的错因体系完全看不见它们。
    """
    cap = (plan.get("posture") or {}).get("position_cap_pct")
    mood0 = ((plan.get("posture") or {}).get("mood") or {})
    zt0 = mood0.get("zt") or 0
    stage0 = (plan.get("posture") or {}).get("stage")
    if not zt0:
        return {"verdict": "无数据", "note": "计划缺少基准涨停数，方向无法判定",
                "cap": cap, "stage_src": stage0}
    try:
        snap = next((r for r in series(20) if r.get("date") == target_date), None)
        if not snap:
            snap = emotion_snapshot(target_date, with_turnover=False)
    except Exception:
        snap = None
    if not snap:
        return {"verdict": "无数据", "note": "次日情绪缺失，方向无法判定"}
    zt1 = snap.get("zt") or 0
    stage1 = snap.get("stage")
    ratio = round(zt1 / zt0, 2) if zt0 else None
    if ratio is not None and ratio <= 0.7 and (cap or 0) > 0:
        verdict = "方向错·逆势开仓"
    elif ratio is not None and ratio >= 1.3 and not cap:
        verdict = "方向错·踏空"
    elif ratio is None:
        verdict = "无数据"
    else:
        verdict = "方向对"
    note = f"涨停 {zt0}→{zt1}（{ratio}x）· 阶段 {stage0}→{stage1} · 计划仓位上限 {cap}%"
    return {"verdict": verdict, "zt_src": zt0, "zt_now": zt1, "ratio": ratio,
            "stage_src": stage0, "stage_now": stage1, "cap": cap, "note": note}


def _position_judge(rows):
    """仓位层：重仓的到底赚没赚。加权收益 vs 等权收益，差值是仓位配置的贡献。

    这条能抓到一种典型亏法：票选得还行（等权不亏），但钱都压在最差那只上。
    """
    hit = [r for r in rows if r.get("hit") and isinstance(r.get("ret_pct"), (int, float))]
    hit = [r for r in hit if (r.get("size_pct") or 0) > 0]
    if not hit:
        return {"verdict": "无数据", "note": "无触发单，仓位层无样本"}
    w = sum(r["size_pct"] for r in hit)
    weighted = sum(r["size_pct"] * r["ret_pct"] for r in hit) / w
    equal = sum(r["ret_pct"] for r in hit) / len(hit)
    diff = round(weighted - equal, 2)
    if diff <= -0.5:
        verdict = "仓位错·重仓拖累"
    elif diff >= 0.5:
        verdict = "仓位对·重仓占优"
    else:
        verdict = "仓位中性"
    return {"verdict": verdict, "weighted_ret": round(weighted, 2),
            "equal_ret": round(equal, 2), "diff": diff,
            "note": f"加权 {round(weighted, 2)}% / 等权 {round(equal, 2)}%（差 {diff}pt）"}


def settle(target_date, plan=None):
    """对账：plan(for_date=target_date) 的每条 if-then vs 该日实际走势。"""
    plan = plan or load_plan(target_date)
    if not plan:
        print(f"[review] {target_date} 无计划可对账（前置计划不存在）")
        return {}
    rows = []
    for pool, items in (plan.get("pools") or {}).items():
        for it in items:
            bar = _bar(it["code"], target_date)
            if not bar:
                rows.append({**{k: it[k] for k in ("code", "name", "pool", "tag")},
                             "verdict": "无行情", "ret_pct": None,
                             "trigger_price": it.get("trigger_price"), "hit": False,
                             "error_type": "数据缺失"})
                continue
            trig = _f(it.get("trigger_price"))
            method = it.get("buy_method") or ""
            # 打板类：高点必须摸到触发价；低吸类：价格回到触发价即视为可成交
            if "打板" in method or "回封" in method:
                hit = bar["high"] >= trig - 1e-6
            else:
                hit = bar["low"] <= trig + 1e-6
            ret = None
            verdict = "未触发"
            if hit:
                ret = round((bar["close"] - trig) / trig * 100, 2)
                stopped = bar["low"] <= _f(it.get("stop_price")) + 1e-6
                if ret >= 2:
                    verdict = "盈利"
                elif ret <= -2:
                    verdict = "亏损"
                else:
                    verdict = "平"
                if stopped and ret > -2:
                    verdict += "·止损过"
            row = {
                "code": it["code"], "name": it["name"], "pool": pool, "tag": it.get("tag"),
                "trigger_price": trig, "buy_method": method,
                "open": bar["open"], "high": bar["high"], "low": bar["low"], "close": bar["close"],
                "hit": bool(hit), "ret_pct": ret, "verdict": verdict,
                "stop_price": it.get("stop_price"), "size_pct": it.get("size_pct"),
            }
            row["error_type"] = _err_type(row)
            rows.append(row)
    trig_rows = [r for r in rows if r.get("hit")]
    wins = [r for r in trig_rows if (r.get("ret_pct") or 0) >= 2]
    losses = [r for r in trig_rows if (r.get("ret_pct") or 0) <= -2]
    stats = {
        "n": len(rows), "triggered": len(trig_rows),
        "trigger_rate": round(len(trig_rows) / len(rows) * 100, 1) if rows else None,
        "hit_rate": round(len(wins) / len(trig_rows) * 100, 1) if trig_rows else None,
        "avg_ret": round(sum((r.get("ret_pct") or 0) for r in trig_rows) / len(trig_rows), 2) if trig_rows else None,
        "avg_win": round(sum(r["ret_pct"] for r in wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(r["ret_pct"] for r in losses) / len(losses), 2) if losses else None,
    }
    stats["by_pool"] = _pool_stats(rows)
    dir_judge = _direction_judge(plan, target_date)
    pos_judge = _position_judge(rows)
    stats["direction"] = dir_judge
    stats["position"] = pos_judge
    # 一句话体检：复盘报告/面板直接引用，不用人肉读 16 行
    segs = [f"触发 {stats['triggered']}/{stats['n']}（{stats['trigger_rate']}%）"]
    if stats["triggered"]:
        segs.append(f"胜率 {stats['hit_rate']}% 均收益 {stats['avg_ret']}%")
    bp = {k: v for k, v in stats["by_pool"].items() if v.get("avg_ret") is not None}
    if bp:
        best = max(bp.items(), key=lambda kv: kv[1]["avg_ret"])
        worst = min(bp.items(), key=lambda kv: kv[1]["avg_ret"])
        segs.append(f"最优 {best[0]}池 {best[1]['avg_ret']}% / 最差 {worst[0]}池 {worst[1]['avg_ret']}%")
    errs = {}
    for r in rows:
        et = r.get("error_type")
        if et and et != "成功":
            errs[et] = errs.get(et, 0) + 1
    if errs:
        top = sorted(errs.items(), key=lambda kv: -kv[1])[:2]
        segs.append("主要错因：" + "、".join(f"{k}×{v}" for k, v in top))
    if dir_judge.get("verdict") not in (None, "方向对", "无数据"):
        segs.append(f"方向 {dir_judge['verdict']}（命中 {dir_judge.get('ratio')}x）")
    elif dir_judge.get("verdict") == "方向对" and dir_judge.get("ratio") is not None:
        segs.append(f"方向对（涨停 {dir_judge.get('ratio')}x）")
    if pos_judge.get("verdict") not in (None, "仓位中性", "无数据"):
        segs.append(f"仓位：{pos_judge['verdict']}（{pos_judge.get('note')}）")
    rec = {"settle_date": target_date, "source_date": plan.get("source_date"),
           "stage": (plan.get("posture") or {}).get("stage"), "stats": stats,
           "conclusion": "；".join(segs),
           "rows": rows, "settled_at": datetime.now().strftime("%F %T")}
    _upsert_ledger(rec)
    with open(os.path.join(PLAN_DIR, f"{target_date}_settled.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    print(f"[review] 对账 {target_date}: 触发 {stats['triggered']}/{stats['n']} "
          f"胜率 {stats['hit_rate']}% 均收益 {stats['avg_ret']}%")
    print(f"[review] 结论：{rec['conclusion']}")
    return rec


def _upsert_ledger(rec):
    lines = []
    if os.path.exists(LEDGER):
        with open(LEDGER, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    keep, done = [], False
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("settle_date") == rec["settle_date"]:
            keep.append(json.dumps(rec, ensure_ascii=False))
            done = True
        else:
            keep.append(ln)
    if not done:
        keep.append(json.dumps(rec, ensure_ascii=False))
    keep.sort(key=lambda s: (json.loads(s).get("settle_date") or ""))
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(keep) + "\n")
    os.replace(tmp, LEDGER)


def ledger(n=20):
    if not os.path.exists(LEDGER):
        return []
    out = []
    with open(LEDGER, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
    out.sort(key=lambda x: x.get("settle_date") or "")
    return out[-n:]


def ledger_summary(n=20):
    recs = ledger(n)
    if not recs:
        return {}
    tot = sum(r["stats"]["n"] for r in recs)
    trig = sum(r["stats"]["triggered"] for r in recs)
    rets = [row["ret_pct"] for r in recs for row in r.get("rows", [])
            if row.get("hit") and isinstance(row.get("ret_pct"), (int, float))]
    by_pool = {}
    for r in recs:
        for row in r.get("rows", []):
            p = row.get("pool") or "?"
            b = by_pool.setdefault(p, {"n": 0, "trig": 0, "ret": []})
            b["n"] += 1
            if row.get("hit"):
                b["trig"] += 1
                if isinstance(row.get("ret_pct"), (int, float)):
                    b["ret"].append(row["ret_pct"])
    return {
        "days": len(recs), "from": recs[0]["settle_date"], "to": recs[-1]["settle_date"],
        "plans": tot, "triggered": trig,
        "trigger_rate": round(trig / tot * 100, 1) if tot else None,
        "avg_ret": round(sum(rets) / len(rets), 2) if rets else None,
        "by_pool": {k: {"n": v["n"], "triggered": v["trig"],
                        "avg_ret": round(sum(v["ret"]) / len(v["ret"]), 2) if v["ret"] else None}
                    for k, v in sorted(by_pool.items())},
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# ④ 复盘日报（一页纸）
# --------------------------------------------------------------------------
REPORTS = os.path.join(HERE, "reports")


CACHE_SIG = os.path.join(DATA, "signal_perf.json")


def _sealed_events(date_str):
    """首板雷达当日封板事件（sprite 落盘：reports/logs/fb_samples/fb_<date>.jsonl）。"""
    p = os.path.join(REPORTS, "logs", "fb_samples", f"fb_{date_str}.jsonl")
    if not os.path.exists(p):
        return []
    out = []
    with open(p, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                continue
            if o.get("event") == "sealed" and o.get("code"):
                out.append(o)
    return out


def _sig_one(date_str, ev, cache):
    """单条信号 → 次日表现：封板当日收盘为基准，次日开/高/收为结果。"""
    code = str(ev.get("code"))
    key = f"{date_str}:{code}"
    if key in cache:
        return cache[key]
    nxt = next_trade_date(date_str)
    b0 = _bar(code, date_str)
    b1 = _bar(code, nxt)
    if not b0 or not b1 or not b0.get("close"):
        return None
    base = b0["close"]
    rec = {
        "date": date_str, "next": nxt, "code": code, "name": ev.get("name"),
        "lianban": int(ev.get("lianban") or 1),
        "seal_time": str(ev.get("first_time") or "").zfill(6),
        "industry": ev.get("industry"),
        "open_prem": round((b1["open"] / base - 1) * 100, 2),
        "high_prem": round((b1["high"] / base - 1) * 100, 2),
        "close_ret": round((b1["close"] / base - 1) * 100, 2),
        "red": b1["close"] > base,
        "zt_again": (b1["close"] / base - 1) >= _limit_pct(code) - 0.003,
    }
    cache[key] = rec
    return rec


def _sig_agg(rows):
    if not rows:
        return None
    n = len(rows)
    return {
        "n": n,
        "red_rate": round(sum(1 for r in rows if r["red"]) / n * 100, 1),
        "open_prem": round(sum(r["open_prem"] for r in rows) / n, 2),
        "close_ret": round(sum(r["close_ret"] for r in rows) / n, 2),
        "zt_rate": round(sum(1 for r in rows if r["zt_again"]) / n * 100, 1),
    }


def signal_attribution(days=10, save=True):
    """信号体检：首板雷达封板事件在次日的真实表现（红盘率/溢价/连板率）。

    "提示到底准不准"只有这一种诚实答法。按封板时段分层——早盘封的和尾盘
    偷袭封的，次日溢价是两回事，混在一起统计等于没统计。
    """
    fb = os.path.join(REPORTS, "logs", "fb_samples")
    if not os.path.isdir(fb):
        return {}
    ds = sorted(f[3:11] for f in os.listdir(fb)
                if f.startswith("fb_") and f.endswith(".jsonl") and f[3:11].isdigit())
    ds = ds[-days:]
    cache = {}
    if os.path.exists(CACHE_SIG):
        try:
            with open(CACHE_SIG, encoding="utf-8") as f:
                cache = json.load(f).get("items") or {}
        except Exception:
            cache = {}
    items, miss, pending = [], 0, 0
    latest = _latest_trade_day()
    for d in ds:
        if d >= latest:                 # 当日信号要等下一交易日才有结果，别空打请求
            pending += len(_sealed_events(d))
            continue
        for ev in _sealed_events(d):
            r = _sig_one(d, ev, cache)
            if r:
                items.append(r)
            else:
                miss += 1
    if save:
        keep = set(sorted({v.get("date") for v in cache.values() if v.get("date")})[-20:])
        cache = {k: v for k, v in cache.items() if v.get("date") in keep}   # 只留 20 日，防膨胀
        tmp = CACHE_SIG + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated_at": datetime.now().strftime("%F %T"),
                           "items": cache}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, CACHE_SIG)
        except Exception as e:
            print(f"[review] 信号缓存写入失败: {type(e).__name__}: {e}")
    by_date = {d: _sig_agg([r for r in items if r["date"] == d]) for d in ds}
    by_slot = {
        "早盘(≤10:30)": _sig_agg([r for r in items if r["seal_time"] <= "103000"]),
        "午盘(10:30-14:00)": _sig_agg([r for r in items if "103000" < r["seal_time"] <= "140000"]),
        "尾盘(≥14:00)": _sig_agg([r for r in items if r["seal_time"] > "140000"]),
    }
    return {"days": ds, "items": items, "missing": miss, "pending": pending,
            "summary": _sig_agg(items), "by_date": by_date,
            "by_slot": {k: v for k, v in by_slot.items() if v}}


def industry_streak(n=10):
    """近 n 日主线持续性：某行业连续多少天涨停 ≥3 家（全行业口径，来自基因归档）。

    打板最怕"昨天的主线、今天的坑"。连续 3 天 ≥3 家 = 资金没走；
    只出现 1 天 = 一日游概率大，次日接力要降一档仓位。

    只用「从最近交易日起连续有归档」的那一段：中间缺一天就截断，
    不拿 3 天前的数据凑连续（那是自欺）。
    """
    g = _load_gene()
    d = datetime.strptime(_latest_trade_day(), "%Y%m%d")
    seq = []
    while len(seq) < n:
        if d.weekday() < 5:
            iso = d.strftime("%Y-%m-%d")
            v = g.get(iso)
            if not isinstance(v, dict):
                break
            seq.append({k: c for k, c in v.items() if (c or 0) >= 3})
        d -= timedelta(days=1)
    if len(seq) >= 2:
        streak, seen = {}, {}
        for m in reversed(seq):                 # 从旧到新累计
            for ind in list(streak.keys()):
                if ind not in m:
                    streak[ind] = 0             # 断榜清零
            for ind, cnt in m.items():
                streak[ind] = (streak.get(ind) or 0) + 1
                seen[ind] = cnt
        out = [{"industry": k, "streak": v, "zt": seen.get(k)}
               for k, v in streak.items() if v >= 2]
        if out:
            out.sort(key=lambda x: (-x["streak"], -(x["zt"] or 0)))
            return out
    # 回退：基因归档不足 2 天时，用情绪行的前 5 行业（口径更窄，但聊胜于无）
    s = series(n)
    streak, seen = {}, {}
    for row in s:
        inds = {x.get("industry"): x.get("zt") for x in (row.get("top_industries") or [])}
        for ind in list(streak.keys()):
            if ind not in inds:
                streak[ind] = 0            # 断榜清零
        for ind, cnt in inds.items():
            streak[ind] = (streak.get(ind) or 0) + 1
            seen[ind] = cnt
    out = [{"industry": k, "streak": v, "zt": seen.get(k)}
           for k, v in streak.items() if v and v >= 2]
    out.sort(key=lambda x: (-x["streak"], -(x["zt"] or 0)))
    return out


GENE = os.path.join(DATA, "gene_board.json")


def _load_gene():
    """板块涨停基因：{YYYY-MM-DD: {行业: 涨停家数}}，与 mood_engine 共用一份文件。"""
    try:
        with open(GENE, encoding="utf-8") as f:
            g = json.load(f)
        return g if isinstance(g, dict) else {}
    except Exception:
        return {}


def _gene_upsert(date_str, counts):
    """把当日全行业家数并入基因归档。读-改-写，不覆盖别人已写的日期。"""
    if not counts:
        return
    iso = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    g = _load_gene()
    if g.get(iso) == counts:
        return
    g[iso] = counts
    tmp = GENE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(g, f, ensure_ascii=False, indent=1)
        os.replace(tmp, GENE)
    except Exception as e:
        print(f"[review] 基因归档写入失败: {type(e).__name__}: {e}")


def _prev_counts(gene, date_str):
    """上一交易日的行业家数。只认真正相邻的那一天：隔了周末/空洞就算无基准。

    若拿 3 天前的家数当"昨天"，6→4 会被判成降温，实际可能是发酵 —— 宁缺毋滥。
    """
    ds = trade_days_back(2, end=date_str)
    prev = ds[0] if len(ds) > 1 and ds[-1] == date_str else None
    if not prev:
        return {}, None
    iso = f"{prev[:4]}-{prev[4:6]}-{prev[6:]}"
    v = gene.get(iso)
    return (v, iso) if isinstance(v, dict) else ({}, None)


def mainline_brief(date_str=None, zt=None, top=6, turnover=None, save_gene=True):
    """板块主线：梯队完整度 + 扩散方向 + 资金集中度（口径对齐 review_deep.mainline）。

    打板真正要的答案不是"今天涨停 57 家"，而是"电力 4 家、昨 6 家（降温）、
    断 3 板没有中军" —— 这决定明天这个板块打不打、打哪一档。
    """
    date_str = date_str or datetime.now().strftime("%Y%m%d")
    zt = zt if zt is not None else _pool("zt", date_str)
    if not zt:
        return {"date": date_str, "items": [], "total_zt": 0, "prev_date": None}
    counts = {}
    for x in zt:
        ind = x.get("industry") or "其他"
        counts[ind] = counts.get(ind, 0) + 1
    gene = _load_gene()
    prev, prev_iso = _prev_counts(gene, date_str)
    if save_gene:
        _gene_upsert(date_str, counts)
    total_zt = len(zt)
    by = {}
    for x in zt:
        by.setdefault(x.get("industry") or "其他", []).append(x)
    out = []
    for name, arr in by.items():
        n = len(arr)
        if n < 3:                      # 不足 3 家不算主线，最多算异动
            continue
        boards = sorted(int(x.get("lianban") or 1) for x in arr)
        mx = max(boards)
        lv = {b for b in boards if b >= 2}
        gap = sum(1 for l in range(2, mx) if l not in lv)
        lead = sorted(arr, key=lambda x: (-int(x.get("lianban") or 1),
                                          str(x.get("first_seal") or "999999")))[0]
        amt = sum((x.get("amount") or 0) for x in arr) / 1e8
        base = prev.get(name)
        if not prev:
            tag, delta = "无对比基准", None
        elif base is None:
            tag, delta = "新题材", n
        elif n > base:
            tag, delta = "发酵", n - base
        elif n == base:
            tag, delta = "持平", 0
        else:
            tag, delta = "降温", n - base
        out.append({
            "industry": name, "zt": n, "max_board": mx, "gap": gap,
            "ladder_ok": gap == 0 and mx >= 2,
            "leader": {"code": lead.get("code"), "name": lead.get("name"),
                       "lianban": int(lead.get("lianban") or 1)},
            "amount_yi": round(amt, 1),
            "amt_share_pct": round(amt / turnover * 100, 2) if turnover else None,
            "zt_share_pct": round(n / total_zt * 100, 1) if total_zt else None,
            "prev_zt": base, "delta": delta, "tag": tag,
            "members": [{"code": x.get("code"), "name": x.get("name"),
                         "lianban": int(x.get("lianban") or 1),
                         "first_seal": x.get("first_seal")}
                        for x in sorted(arr, key=lambda y: -int(y.get("lianban") or 1))[:6]],
        })
    out.sort(key=lambda x: (-x["zt"], x["gap"], -x["max_board"]))
    return {"date": date_str, "items": out[:top], "total_zt": total_zt,
            "turnover_yi": turnover, "prev_date": prev_iso}


def _md_row(cells):
    return "| " + " | ".join(str(c) for c in cells) + " |\n"


def _md_normalize(txt):
    """Markdown 渲染要求：标题/表格/引用块前必须有空行，否则整段被当成普通文字。"""
    out = []
    for ln in txt.splitlines():
        gap = ln.startswith("## ")
        if not gap and ln.startswith(("| ", "> ", "**")):
            # 表格/引用/加粗块：前一行也是同类就不断开，否则插空行
            gap = not out[-1].startswith(("| ", "> ")) if out else False
        if gap and out and out[-1].strip():
            out.append("")
        out.append(ln)
    res = "\n".join(out)
    while "\n\n\n" in res:
        res = res.replace("\n\n\n", "\n\n")
    return res + "\n"


def daily_report(date_str=None):
    """把六件套 / 三池 / 对账 / 主线持续性合成一页纸。

    这是"复盘"的落点：数字要能被人 30 秒读完，且第二天开盘前能照着做。
    """
    date_str = date_str or datetime.now().strftime("%Y%m%d")
    s = series(20)
    me = next((x for x in s if x.get("date") == date_str), {}) or collect(date_str, save=False)
    plan = load_plan(next_trade_date(date_str)) or {}
    rec = {}
    try:
        recs = [r for r in ledger(5) if r.get("settle_date") == date_str]
        rec = recs[-1] if recs else {}
    except Exception as e:
        print(f"[review] 读对账失败: {type(e).__name__}: {e}")
    streak = industry_streak(10)
    ml = mainline_brief(date_str, turnover=(me or {}).get("turnover_yi"), top=6)

    L = []
    L.append(f"# 复盘日报 {date_str}\n")
    L.append(f"> 生成 {datetime.now().strftime('%F %T')} · 数据源：东财涨停/炸板/跌停池 + 乐咕宽度 + 新浪全A\n")
    if me:
        L.append(f"## 一、今日定论：{me.get('stage') or '观察'}\n")
        L.append(_md_row(["指标", "数值", "解读"]))
        L.append(_md_row(["---", "---", "---"]))
        L.append(_md_row(["涨停/跌停", f"{me.get('zt')}/{me.get('dt')}",
                          "涨停多跌停少=赚钱效应在" if (me.get("zt") or 0) > (me.get("dt") or 0) * 3 else "分化明显"]))
        L.append(_md_row(["炸板率/封板率", f"{me.get('zb_rate')}% / {me.get('seal_rate')}%",
                          "炸板率高=承接差，打板要降仓位" if (me.get("zb_rate") or 0) >= 30 else "封板质量尚可"]))
        L.append(_md_row(["最高板/断层", f"{me.get('max_board')}板 / {me.get('gap')}",
                          "有断层=高标孤单，不宜追高" if (me.get("gap") or 0) >= 2 else "梯队连续"]))
        L.append(_md_row(["昨涨停溢价", f"{me.get('prev_zt_premium')}%",
                          "溢价>3%=接力有肉" if (me.get("prev_zt_premium") or 0) >= 3 else "溢价薄，接力求稳"]))
        L.append(_md_row(["红盘率/晋板率", f"{me.get('prev_zt_red_rate')}% / {me.get('prev_zt_zt_rate')}%",
                          "红盘率>60%=昨涨停今天还给机会" if (me.get("prev_zt_red_rate") or 0) >= 60 else "昨涨停大面积绿盘，谨慎接力"]))
        if me.get("up"):
            L.append(_md_row(["涨跌家数", f"{me.get('up')}/{me.get('down')}（{me.get('adv_dec')}）",
                              "普涨" if (me.get("adv_dec") or 0) >= 1.2 else "普跌/分化"]))
        if me.get("big_loss") is not None:
            L.append(_md_row(["大面数（跌>5%）", f"{me.get('big_loss')} 家",
                              "亏钱效应重，别做低吸" if me.get("big_loss") >= 120 else "亏钱效应可控"]))
        L.append("\n")
    if ml.get("items"):
        L.append("## 二、主线梯队与扩散（≥3 家涨停入榜）\n")
        L.append(_md_row(["板块", "涨停", "较上一交易日", "最高板", "梯队", "龙头",
                          "涨停票成交额(亿)", "占全市场"]))
        L.append(_md_row(["---"] * 8))
        for x in ml["items"]:
            arrow = "" if not x.get("delta") else ("↑" if x["delta"] > 0 else "↓")
            if x.get("tag") == "新题材":
                hist = f"0→{x['zt']}"
            else:
                hist = "—" if x.get("prev_zt") is None else f"{x['prev_zt']}→{x['zt']}"
            ladder = ("连续" if x["ladder_ok"]
                      else (f"缺{x['gap']}层" if x["max_board"] >= 2 else "全首板"))
            share = f"{x['amt_share_pct']}%" if x.get("amt_share_pct") else "--"
            L.append(_md_row([x["industry"], x["zt"], f"{hist} {x['tag']}{arrow}",
                              x["max_board"], ladder,
                              f"{x['leader']['name']}（{x['leader']['lianban']}板）",
                              x["amount_yi"], share]))
        L.append("\n")
        t1 = ml["items"][0]
        sent = f"> 最强主线 **{t1['industry']}**：{t1['zt']} 家涨停（占比 {t1.get('zt_share_pct')}%），{t1['tag']}"
        sent += ("，梯队连续 → 次日可打板块龙头" if t1["ladder_ok"]
                 else f"，缺 {t1['gap']} 层中军 → 只做首板/二板，不追高标")
        L.append(sent + "\n\n")
        weak = [x for x in ml["items"] if x.get("tag") == "降温"]
        if weak:
            L.append(f"> 降温预警：{'、'.join(x['industry'] for x in weak)} —— 昨日强势今日家数缩水，"
                     "板块内个股只减仓不加仓。\n\n")
    if streak:
        L.append("### 近 10 日主线连续在榜\n")
        L.append(_md_row(["板块", "连续天数", "今日涨停家数", "含义"]))
        L.append(_md_row(["---", "---", "---", "---"]))
        for x in streak[:6]:
            L.append(_md_row([x["industry"], x["streak"], x["zt"],
                              "主线，可做龙头" if x["streak"] >= 3 else "刚起来，观察一天"]))
        L.append("\n")
    if plan:
        pools = plan.get("pools") or {}
        L.append(f"## 三、明日（{plan.get('for_date')}）三池 if-then\n")
        L.append(f"> 情绪 {((plan.get('posture') or {}).get('stage'))} · 总仓上限 "
                 f"{((plan.get('posture') or {}).get('position_cap_pct'))}%\n")
        names = {"A": "A 修复池（炸板回封/跌停反抽）", "B": "B 接力池（首板 1进2）",
                 "C": "C 事件池（龙虎榜净买·回踩低吸）"}
        for k in ("A", "B", "C"):
            items = pools.get(k) or []
            L.append(f"**{names[k]}** —— {len(items)} 只\n")
            for it in items:
                L.append(f"- {it.get('name')}（{it.get('code')}）：触发 **{it.get('trigger_price')}**"
                         f" · 止损 {it.get('stop_price')} · 仓位≤{it.get('size_pct')}% ·"
                         f" {it.get('buy_method')} · 失效：{it.get('invalidate')}\n")
            L.append("\n")
        L.append("**纪律**\n")
        for r in (plan.get("exit_rules") or []):
            L.append(f"- {r}\n")
        L.append("\n")
    if rec:
        st = rec.get("stats") or {}
        L.append(f"## 四、昨日计划对账（{rec.get('settle_date')}）\n")
        L.append(f"> {rec.get('conclusion') or ''}\n\n")
        rows = rec.get("rows") or []
        if rows:
            L.append(_md_row(["池", "标的", "触发", "收益%", "错因"]))
            L.append(_md_row(["---", "---", "---", "---", "---"]))
            for r in rows:
                L.append(_md_row([r.get("pool"), f"{r.get('name')} {r.get('code')}",
                                  "✅" if r.get("hit") else "—",
                                  r.get("ret_pct") if r.get("ret_pct") is not None else "--",
                                  r.get("error_type") or "--"]))
        L.append("\n")
    sig = {}
    try:
        sig = signal_attribution(10)
    except Exception as e:
        print(f"[review] 信号体检失败: {type(e).__name__}: {e}")
    if (sig or {}).get("summary"):
        L.append("## 五、信号体检（首板雷达封板 → 次日）\n")
        L.append("> 口径：以封板当日收盘为成本，取次日开/收/最高为结果；再涨停按各板 10/20/30% 判定\n\n")
        L.append(_md_row(["日期", "信号数", "次日红盘率", "次日开盘溢价", "次日收盘", "再涨停率"]))
        L.append(_md_row(["---"] * 6))
        for d, a in (sig.get("by_date") or {}).items():
            if a:
                L.append(_md_row([d, a["n"], f"{a['red_rate']}%", f"{a['open_prem']}%",
                                  f"{a['close_ret']}%", f"{a['zt_rate']}%"]))
        L.append("\n")
        s = sig["summary"]
        L.append(f"> 合计 {s['n']} 条：次日红盘 {s['red_rate']}%、开盘溢价 {s['open_prem']}%、"
                 f"收盘 {s['close_ret']}%、再涨停 {s['zt_rate']}%\n\n")
        slots = sig.get("by_slot") or {}
        if len(slots) >= 2:
            L.append(_md_row(["封板时段", "信号数", "次日红盘率", "次日开盘溢价", "次日收盘"]))
            L.append(_md_row(["---"] * 5))
            for k, a in slots.items():
                L.append(_md_row([k, a["n"], f"{a['red_rate']}%", f"{a['open_prem']}%",
                                  f"{a['close_ret']}%"]))
            L.append("\n")
        if sig.get("pending"):
            L.append(f"> 另有 {sig['pending']} 条当日信号待下一交易日收盘后自动验证。\n\n")
        if sig.get("missing"):
            L.append(f"> {sig['missing']} 条因次日行情取数失败未计入。\n\n")
    lb = {}
    try:
        import lhb_profile as lp
        lb = lp.load()
    except Exception as e:
        print(f"[review] 龙虎榜体检读取失败: {type(e).__name__}: {e}")
    lstat = (lb or {}).get("stats") or {}
    if lstat.get("n"):
        L.append(f"## 六、龙虎榜体检（{lb.get('from', '')}~{lb.get('to', '')}，{lstat['n']} 条）\n")
        L.append(_md_row(["净买档位", "样本", "次日平均", "次日红盘率"]))
        L.append(_md_row(["---"] * 4))
        for b in lstat.get("buckets") or []:
            L.append(_md_row([b["name"], b["n"], f"{b['avg']:+.2f}%", f"{b['win']}%"]))
        L.append("\n")
        big = next((b for b in (lstat.get("buckets") or []) if b["name"].startswith("净买>1.5")), None)
        weak = next((b for b in (lstat.get("buckets") or []) if b["name"] == "小幅净卖"), None)
        if big and weak:
            L.append(f"> 唯一稳定正期望：净买>1.5亿（次日 {big['avg']:+.2f}%，红盘 {big['win']}%）；"
                     f"最强反指：小幅净卖（次日 {weak['avg']:+.2f}%，红盘 {weak['win']}%）。\n\n")
        ins = lstat.get("inst")
        if ins:
            L.append(f"> 机构买入 {ins['n']} 条，次日 {ins['avg']:+.2f}%、红盘 {ins['win']}% —— "
                     "「机构专用」不是买入理由。\n\n")
        br = (lb or {}).get("brief") or {}
        if br.get("date"):
            fol = br.get("follow") or []
            avd = br.get("avoid") or []
            L.append(f"**{br['date']} 可跟（净买>1.5 亿）**："
                     + ("、".join(f"{x['name']} {x['net_yi']}亿" for x in fol) if fol else "无") + "\n\n")
            if avd:
                L.append("**回避（净卖>1 亿）**："
                         + "、".join(f"{x['name']} {x['net_yi']}亿" for x in avd[:5]) + "\n\n")
            if br.get("weak_sell"):
                L.append(f"> 另有 {br['weak_sell']} 只小幅净卖（次日红盘率仅 ~39%）——"
                         "若在持仓里，优先减。\n\n")
    L.append("## 七、明日三条动作\n")
    if plan:
        cap = (plan.get("posture") or {}).get("position_cap_pct")
        L.append(f"1. 总仓不超过 **{cap}%**，单票不超过 {min(cap or 0, 15)}%。\n")
        b = (plan.get("pools") or {}).get("B") or []
        L.append(f"2. {'盯 ' + '、'.join(x['name'] for x in b[:3]) + ' 的 1进2，站上涨停价才打。' if b else 'B 池今日无票，不勉强打板。'}\n")
        L.append("3. 情绪若盘中转弱（涨停家数掉一半 / 炸板率上 40%），当日不再开新仓。\n")
    txt = _md_normalize("".join(L))
    os.makedirs(REPORTS, exist_ok=True)
    path = os.path.join(REPORTS, f"review_daily_{date_str}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt)
    print(f"[review] 复盘日报 → {path}")
    return path


def daily(date_str=None, settle_date=None):
    """收盘后一条龙：对账(今日计划) → 采情绪 → 出次日三池。"""
    today = date_str or datetime.now().strftime("%Y%m%d")
    s = settle(settle_date or today)
    c = collect(today)
    p = build_plan(today)
    try:
        daily_report(today)
    except Exception as e:
        # 日报失败不能拖垮对账/采集/计划这三件真正的账
        print(f"[review] 复盘日报生成失败: {type(e).__name__}: {e}")
    return {"settle": (s or {}).get("stats"), "mood": c, "plan": (p or {}).get("counts")}


def main(argv):
    a = argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if "--daily" in a:
        d = a[a.index("--daily") + 1] if len(a) > a.index("--daily") + 1 else None
        print(json.dumps(daily(d), ensure_ascii=False, indent=1))
        return 0
    if "--collect" in a:
        i = a.index("--collect")
        d = a[i + 1] if len(a) > i + 1 and not a[i + 1].startswith("--") else None
        if "--date" in a:
            d = a[a.index("--date") + 1]
        print(json.dumps(collect(d), ensure_ascii=False, indent=1))
        return 0
    if "--plan" in a:
        d = a[a.index("--plan") + 1] if len(a) > a.index("--plan") + 1 and not a[a.index("--plan") + 1].startswith("--") else None
        p = build_plan(d)
        print(json.dumps({"for_date": p.get("for_date"), "counts": p.get("counts")}, ensure_ascii=False))
        return 0
    if "--settle" in a:
        rec = settle(a[a.index("--settle") + 1])
        print(json.dumps((rec or {}).get("stats"), ensure_ascii=False))
        return 0
    if "--backfill" in a:
        n = int(a[a.index("--backfill") + 1]) if len(a) > a.index("--backfill") + 1 else 15
        for d in trade_days_back(n):
            try:
                collect(d)
            except Exception as e:
                print(f"[review] 回补 {d} 失败: {type(e).__name__}: {e}")
            time.sleep(0.3)
        print(json.dumps(series_summary(), ensure_ascii=False, indent=1))
        return 0
    if "--series" in a:
        print(json.dumps(series_summary(), ensure_ascii=False, indent=1))
        return 0
    print("未知参数，用 --help 查看用法")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
