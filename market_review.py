#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
盘后综合行情复盘（market_review.py）—— 2026-11-18 新增，与 15:30 策略复盘（recap_confirm）
互补成双档闭环：

  · 15:30 策略复盘：验证昨日建议、评估规则纪律、给策略调整建议（人审台账）
  · 17:35 行情复盘（本脚本）：龙虎榜披露后，产出「指数/主力资金/板块/个股/龙虎榜」
    全方位行情复盘 + 【明日竞价作战计划】

作战计划同时落两份产物，形成机器可读闭环：
  1. market_review_<日期>.md          —— 人看的完整复盘报告
  2. battle_plan_<次日>.json          —— 调度器供票源「盘后作战」（ADR-0052）读取
     battle_plan_latest.json          —— 固定名副本，调度器兼容读取

铁律：
  · 任何数据源失败 → 该节标注「数据缺失」，绝不阻断整体产出（fail-open）
  · 只输出建议与计划，绝不自动修改策略代码/配置/回测库
  · 网络一律绕过代理；akshare 用 anaconda python3（managed venv 缺 akshare）

用法：
  python3 market_review.py                    # 复盘今日（默认）
  python3 market_review.py --date 2026-11-18  # 指定日期
  python3 market_review.py --selftest         # 离线自检（不拉网络）
"""

import os
import sys
import json
import time
import datetime as _dt

# ---- 网络环境：绕过代理（qt.gtimg/东财均直连）----
for _k in list(os.environ):
    if "proxy" in _k.lower():
        os.environ.pop(_k, None)

# 2026-11-30：默认值原来是 ~/Work/reports（老机软链），新机上会写到仓库外、工作台看不见。
# 改为 <仓库>/reports，REPORTS_DIR 环境变量仍可覆盖。
REPORTS_DIR = os.environ.get("REPORTS_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "reports")
MONITOR_DIR = os.path.dirname(os.path.abspath(__file__))

INDEX_CODES = ["sh000001", "sz399001", "sz399006", "sh000688"]
INDEX_NAMES = {"sh000001": "上证指数", "sz399001": "深证成指",
               "sz399006": "创业板指", "sh000688": "科创50"}

try:
    import requests
except ImportError:
    requests = None

# ---- 强制 IPv4（2026-12-16 实测）：本机 IPv6 出口到东财在 TLS 握手后 0 字节断连，
# ---- 而同一域名走 IPv4 正常（push2ex 涨停池 -4 通、-6 挂）。全进程锁 AF_INET。
import socket as _socket

_GAI = _socket.getaddrinfo


def _gai_ipv4(host, port, family=0, type=0, proto=0, flags=0):
    return _GAI(host, port, _socket.AF_INET, type, proto, flags)


_socket.getaddrinfo = _gai_ipv4

# ---- 东财通道顺序（2026-12-16 晚重排）：原生 requests 优先，curl_cffi 只当兜底。
# ---- 原因：curl_cffi 在本机对东财任何域名都是 0.03s 内 curl(92) 立即失败（六种指纹全挂），
# ---- 而原生请求打 push2ex / datacenter-web 都正常，说明 curl_cffi 的 TLS/h2 栈与东财边缘不兼容。
# ---- 另：push2.eastmoney.com 的 /api/qt/* 今晚对本机出口 IP 整段封禁（详见 fund_flow_src 注释），
# ---- 该情形下两个通道都会失败，由 fetch_sector_flow / fetch_stock_flow 降级到新浪/同花顺。
if requests is not None:
    try:
        from curl_cffi import requests as _cr
    except ImportError:
        _cr = None

    _orig_get = requests.get
    _state = {"cffi_dead": False}

    def _get_by_host(url, *a, **kw):
        if "eastmoney.com" not in url:
            return _orig_get(url, *a, **kw)
        kw.pop("proxies", None)
        kw.pop("verify", None)
        kw.setdefault("timeout", 10)
        try:
            return _orig_get(url, *a, **kw)
        except Exception as e_native:
            if _cr is None or _state["cffi_dead"]:
                raise
            ckw = {k: v for k, v in kw.items()
                   if k in ("headers", "params", "timeout", "cookies")}
            try:
                return _cr.get(url, *a, impersonate="chrome", **ckw)
            except Exception as e_cffi:
                _state["cffi_dead"] = True
                print("[WARN] 东财双通道皆断 native=%s / cffi=%s（%s）"
                      % (type(e_native).__name__, str(e_cffi)[:40], url.split("?")[0][-40:]))
                raise e_native

    requests.get = _get_by_host

try:
    import akshare as ak
except ImportError:
    ak = None

import channel_pool as _cp


def _fail(section, e):
    return {"_error": "%s: %s" % (type(e).__name__, str(e)[:120])}


def _safe_fetch(label, fn, *args, _retries=4):
    """带重试的抓取包装：东财接口频繁瞬断（RemoteDisconnected/ConnectionError），
    最多 _retries 次递增退避；全部失败 → 该节 _fail 降级，绝不阻断整体产出（fail-open）。"""
    last = None
    for i in range(_retries):
        try:
            return fn(*args)
        except Exception as e:
            last = e
            if i < _retries - 1:
                time.sleep([3, 8, 15, 25][min(i, 3)])  # 东财对突发连发限流，需长退避
    print("  [warn] %s 重试 %d 次仍失败：%s" % (label, _retries, str(last)[:80]))
    return _fail(label, last)


def _fmt_yi(v):
    """元 → 亿元字符串"""
    try:
        return "%.2f亿" % (float(v) / 1e8)
    except (TypeError, ValueError):
        return "—"


def _norm_code(c):
    s = str(c or "").strip()
    if s.endswith(".SS") or s.endswith(".SZ"):
        s = s[:-3]
    return s.zfill(6) if s.isdigit() else s


def is_trading_day(date_str):
    """akshare 官方交易日历；异常时按周一~周五放行（fail-open）。"""
    try:
        df = ak.tool_trade_date_hist_sina()
        days = set(str(d).replace("-", "") for d in df["trade_date"])
        return date_str.replace("-", "") in days
    except Exception:
        return _dt.datetime.strptime(date_str, "%Y-%m-%d").weekday() < 5


def next_trade_date(date_str):
    df = ak.tool_trade_date_hist_sina()
    days = sorted(str(d).replace("-", "") for d in df["trade_date"])
    cur = date_str.replace("-", "")
    later = [d for d in days if d > cur]
    if not later:
        return None
    d = later[0]
    return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])


# ---------------------------------------------------------------- 指数与日内节奏
def fetch_indices():
    if requests is None:
        return _fail("指数", "no requests")
    r = requests.get(
        "https://qt.gtimg.cn/q=" + ",".join(INDEX_CODES),
        timeout=10, proxies={"http": None, "https": None})
    r.encoding = "gbk"
    out = {}
    for line in r.text.split(";"):
        if '="' not in line:
            continue
        key, payload = line.split('="', 1)
        code = key.replace("v_", "").strip()
        f = payload.rstrip('"').split("~")
        if len(f) < 40:
            continue
        out[code] = {"name": f[1], "close": float(f[3]), "prev": float(f[4]),
                     "open": float(f[5]), "high": float(f[33]), "low": float(f[34]),
                     "amount_亿": float(f[37]) / 1e4 if float(f[37] or 0) > 0 else None}
    # 日内节奏：10:40 位置（上证）
    try:
        r2 = requests.get(
            "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh000001",
            timeout=10, proxies={"http": None, "https": None})
        mins = r2.json()["data"]["sh000001"]["data"]["data"]
        p1040 = None
        for m in mins:
            t, p = m.split()[0], float(m.split()[1])
            if t == "1040":
                p1040 = p
        q = out.get("sh000001")
        if q and p1040 and q["high"] != q["low"]:
            q["p1040"] = p1040
            q["pos1040"] = (q["high"] - p1040) / (q["high"] - q["low"]) * 100
            q["chg_after_1040"] = (q["close"] / p1040 - 1) * 100
    except Exception as e:
        out["_1040_error"] = str(e)[:80]
    return out


# ---------------------------------------------------------------- 两市主力资金
def fetch_market_flow(date_str):
    if ak is None:
        return _fail("两市资金", "no akshare")
    df = ak.stock_market_fund_flow()
    dates = [str(x)[:10] for x in df["日期"]]
    if date_str not in dates:
        return _fail("两市资金", "当日数据未披露")
    row = df.iloc[dates.index(date_str)].to_dict()
    trend = [{"date": str(r["日期"])[:10], "main_yi": float(r["主力净流入-净额"]) / 1e8}
             for _, r in df.tail(6).iterrows()]
    return {"main_yi": float(row["主力净流入-净额"]) / 1e8,
            "main_pct": float(row["主力净流入-净占比"]),
            "xl_yi": float(row["超大单净流入-净额"]) / 1e8,
            "trend": trend}


# ---------------------------------------------------------------- 板块资金流
def _sector_from_east():
    df = ak.stock_sector_fund_flow_rank(indicator="今日", sector_type="行业资金流")
    df2 = ak.stock_sector_fund_flow_rank(indicator="今日", sector_type="概念资金流")
    def _top(d, n, asc):
        d = d.dropna(subset=["今日主力净流入-净额"])
        d = d.sort_values("今日主力净流入-净额", ascending=asc).head(n)
        # 两级行业名去重（「银行」与「银行Ⅱ」同源）：短名是长名前缀时丢弃短名
        names = [r["名称"] for _, r in d.iterrows()]
        keep = [n for n in names
                if not any(o != n and o.startswith(n) for o in names)]
        return [{"name": r["名称"], "pct": float(r["今日涨跌幅"]),
                 "main_yi": float(r["今日主力净流入-净额"]) / 1e8,
                 "lead": r.get("今日主力净流入最大股", "")}
                for _, r in d.iterrows() if r["名称"] in keep]
    return {"in": _top(df, 10, False), "out": _top(df, 5, True),
            "concept_in": _top(df2, 5, False), "source": "东财 push2"}


@_cp.register("sector_flow", "east", priority=10)
def _sector_chan_east():
    if ak is None:
        raise RuntimeError("no akshare")
    return _sector_from_east()


@_cp.register("sector_flow", "sina", priority=20)
def _sector_chan_sina():
    import fund_flow_src as ff
    ind = ff.sector_flow_sina("industry", num=100)
    con = ff.sector_flow_sina("concept", num=100)
    if not ind:
        raise RuntimeError("新浪板块返回空")
    ind.sort(key=lambda x: -x["main_yi"])
    return {"in": ind[:10], "out": list(reversed(ind))[:5],
            "concept_in": con[:5],
            "source": "新浪（东财 push2 被封，口径为全单净额，数值比东财大单口径偏大）"}


def fetch_sector_flow():
    """走通道池：东财坏了立刻切新浪，东财恢复自动切回。source 透传到报告。"""
    try:
        return _cp.call("sector_flow")[0]
    except _cp.PoolExhausted as e:
        return _fail("板块资金", e)


# ---------------------------------------------------------------- 个股资金流
def _stock_from_east():
    df = ak.stock_individual_fund_flow_rank(indicator="今日")
    df["今日主力净流入-净额"] = __import__("pandas").to_numeric(
        df["今日主力净流入-净额"], errors="coerce")
    df["今日涨跌幅"] = __import__("pandas").to_numeric(
        df["今日涨跌幅"], errors="coerce")
    df = df.dropna(subset=["今日主力净流入-净额"])
    def _pick(d, n, max_pct=None, min_pct=None, asc=False):
        d = d.sort_values("今日主力净流入-净额", ascending=asc)
        rows = []
        for _, r in d.iterrows():
            pct = r["今日涨跌幅"]
            if max_pct is not None and pct > max_pct:
                continue
            if min_pct is not None and pct < min_pct:
                continue
            rows.append({"code": _norm_code(r["代码"]), "name": r["名称"],
                         "close": r["最新价"], "pct": float(pct),
                         "main_yi": float(r["今日主力净流入-净额"]) / 1e8,
                         "main_pct": float(r["今日主力净流入-净占比"])})
            if len(rows) >= n:
                break
        return rows
    return {"in_top": _pick(df, 12),
            "absorbable": _pick(df, 6, max_pct=7.0),   # 未涨停可低吸
            "out_top": _pick(df, 8, asc=True),
            "source": "东财 push2"}


@_cp.register("stock_flow", "east", priority=10)
def _stock_chan_east():
    if ak is None:
        raise RuntimeError("no akshare")
    return _stock_from_east()


@_cp.register("stock_flow", "ths", priority=20)
def _stock_chan_ths():
    import fund_flow_src as ff
    rows = ff.stock_flow_ths(ak)
    if not rows:
        raise RuntimeError("同花顺个股资金返回空")

    def _pick(seq, n, max_pct=None):
        out = []
        for r in seq:
            if max_pct is not None and r["pct"] > max_pct:
                continue
            out.append({"code": r["code"], "name": r["name"], "close": r["close"],
                        "pct": r["pct"], "main_yi": r["main_yi"],
                        "main_pct": r["main_pct"]})
            if len(out) >= n:
                break
        return out
    return {"in_top": _pick(rows, 12),
            "absorbable": _pick(rows, 6, max_pct=7.0),
            "out_top": _pick(list(reversed(rows)), 8),
            "source": "同花顺（东财 push2 被封，净额为全单口径，比东财主力口径偏大）"}


def fetch_stock_flow():
    """走通道池：东财坏了立刻切同花顺，东财恢复自动切回。"""
    try:
        return _cp.call("stock_flow")[0]
    except _cp.PoolExhausted as e:
        return _fail("个股资金", e)


# ---------------------------------------------------------------- 龙虎榜
def fetch_lhb(date_str):
    if ak is None:
        return _fail("龙虎榜", "no akshare")
    ymd = date_str.replace("-", "")
    df = ak.stock_lhb_detail_em(start_date=ymd, end_date=ymd)
    if df.empty:
        return _fail("龙虎榜", "当日未披露（通常 17:00 后）")
    df = df[df["龙虎榜净买额"].notna()]
    # 按代码去重：取净买额绝对值最大的那条上榜原因
    best = {}
    for _, r in df.iterrows():
        code = _norm_code(r["代码"])
        v = float(r["龙虎榜净买额"])
        if code not in best or abs(v) > abs(best[code]["netbuy"]):
            best[code] = {"code": code, "name": r["名称"],
                          "close": float(r["收盘价"]), "pct": float(r["涨跌幅"]),
                          "netbuy": v, "reason": str(r["上榜原因"])[:24],
                          "read": str(r["解读"])[:40], "turnover": float(r["换手率"])}
    rows = sorted(best.values(), key=lambda x: -x["netbuy"])
    return {"all_n": len(rows),
            "netbuy_top": rows[:10],
            "netsell_top": sorted(rows, key=lambda x: x["netbuy"])[:5]}


# ---------------------------------------------------------------- 涨停梯队
def fetch_zt_pool(date_str):
    if ak is None:
        return _fail("涨停梯队", "no akshare")
    try:
        # 走通道池：东财 push2ex 断 → 同花顺涨停池（2026-12-16 已对表 32/32 一致）
        import zt_fallback
        _rows, _zch = zt_fallback.fetch_zt_rows(date_str.replace("-", ""))
        reasons_pre = _fetch_reasons(date_str)
        rows = [{"code": _norm_code(r["code"]), "name": r["name"],
                 "pct": float(r["pct"]), "boards": int(r["lianban"]),
                 "first_time": str(r["first_time"]),
                 "seal_亿": float(r["fund_yi"]),
                 "breaks": int(r["break_count"]),
                 "reason": str(r.get("industry") or "")[:16],
                 "reason_ths": (reasons_pre.get(r["code"]) or "")[:24]}
                for r in _rows]
        zt_source = _zch
    except Exception as e:
        return _fail("涨停梯队", e)
    ladders = {}
    for r in rows:
        ladders.setdefault(r["boards"], []).append(r)
    try:
        prev = ak.stock_zt_pool_previous_em(date=date_str.replace("-", ""))
        prev_pcts = [float(p) for p in prev["涨跌幅"].dropna()]
    except Exception as e:      # 昨日涨停池独立降级，不能拖垮今日梯队
        import pandas as _pd
        prev = _pd.DataFrame()
        prev_pcts = []
        print("[WARN] 昨日涨停池取数失败：%s" % str(e)[:60])

    # 2026-12-16：晋级/断板必须写进复盘。今天中旗新材昨日 2 板、今日摸 3 板后炸开
    # 收 +4.01%，空间高度断在 3 板 —— 原复盘只写"3 板 1 只"，把这个信号整个漏掉了。
    sealed_codes = {r["code"] for r in rows}
    zb_codes = set()
    try:
        zbf = ak.stock_zt_pool_zbgc_em(date=date_str.replace("-", ""))
        zb_codes = {_norm_code(c) for c in zbf["代码"]}
    except Exception:
        zb_codes = set()
    prev_rows, broken_high = [], []
    for _, p in prev.iterrows():
        try:
            pr = {"code": _norm_code(p["代码"]), "name": str(p["名称"]),
                  "pct": float(p["涨跌幅"]),
                  "prev_boards": int(p.get("昨日连板数") or 1)}
        except Exception:
            continue
        prev_rows.append(pr)
        pr["sealed_today"] = pr["code"] in sealed_codes
        pr["touched_today"] = pr["code"] in zb_codes
        if pr["prev_boards"] >= 2 and not pr["sealed_today"]:
            broken_high.append(pr)
    broken_high.sort(key=lambda x: (-x["prev_boards"], x["pct"]))
    promoted = [r for r in prev_rows if r.get("sealed_today")]
    reasons = _fetch_reasons(date_str)
    return {"count": len(rows),
            "ladders": {k: sorted(v, key=lambda x: -x["seal_亿"])
                        for k, v in sorted(ladders.items(), reverse=True)},
            "max_board": max((r["boards"] for r in rows), default=0),
            "prev_zt_avg_pct": sum(prev_pcts) / len(prev_pcts) if prev_pcts else None,
            "prev_total": len(prev_rows), "promoted": len(promoted),
            "broken_high": broken_high[:6], "source": zt_source,
            "reason_top": _reason_cluster(rows, reasons), "reasons": reasons}


def _fetch_reasons(date_str):
    """同花顺涨停原因（东财涨停池只有「所属行业」，没有原因）。取不到就空，不编。"""
    try:
        import zt_fallback as _zf
        return {r["code"]: r["industry"]
                for r in _zf.ths_limit_up(date_str.replace("-", ""), with_amount=False)
                if r.get("industry")}
    except Exception as e:
        print("[WARN] 同花顺涨停原因取数失败：%s" % str(e)[:60])
        return {}


# 归因要归到「主线」，不能一字不差地照抄原因（否则人形机器人/灵巧手/宇树会被拆成三条线）
_TAG_ALIAS = [
    (("机器人", "灵巧手", "宇树", "丝杠", "减速器", "丝杠"), "人形机器人"),
    (("航天", "卫星", "SAR", "火箭"), "商业航天"),
    (("算力", "光模块", "CPO", "液冷", "AI服务器", "PCB"), "算力/光模块"),
    (("锂", "固态电池", "钠电"), "锂电"),
    (("光伏", "多晶硅", "硅料", "组件"), "光伏"),
    (("汽车", "智能驾驶", "智驾", "车路"), "汽车/智驾"),
    (("半导体", "芯片", "晶圆", "封测"), "半导体"),
    (("AI应用", "AI眼镜", "多模态", "大模型", "智能体"), "AI应用"),
    (("军工", "导弹", "无人机", "低空"), "军工/低空"),
]


def _norm_tag(tag):
    for keys, name in _TAG_ALIAS:
        for k in keys:
            if k in tag:
                return name
    return tag


def _reason_cluster(rows, reasons, top=6):
    """按涨停原因主标签聚类：别人复盘写「机器人 5 家涨停」，这里给同一件事的实数。"""
    if not reasons:
        return []
    cnt = {}
    for r in rows:
        why = reasons.get(r["code"])
        if not why:
            continue
        main = str(why).split("+")[0].split("、")[0].strip()
        if main:
            cnt.setdefault(_norm_tag(main), []).append(r["name"])
    return sorted(({"tag": k, "n": len(v), "names": v} for k, v in cnt.items()),
                  key=lambda x: -x["n"])[:top]


# ---------------------------------------------------------------- 今日派单票（竞价复核名单）
def load_today_order_picks(date_str):
    picks, seen = [], set()
    for stage in ("0925", "1340", "1440"):
        p = os.path.join(REPORTS_DIR, "order_plan_%s.json" % stage)
        try:
            j = json.load(open(p, encoding="utf-8"))
            for c in (j.get("buy_candidates") or []):
                code = _norm_code(c.get("symbol"))
                if code and code not in seen:
                    seen.add(code)
                    picks.append({"code": code, "name": c.get("name"),
                                  "price": c.get("price"), "stage": stage[:2] + ":" + stage[2:]})
        except Exception:
            continue
    return picks


# ---------------------------------------------------------------- 闸门焦点池
def load_gate_focus():
    p = os.path.join(REPORTS_DIR, "trade_gate_current.json")
    try:
        g = json.load(open(p, encoding="utf-8"))
        return {"asof": g.get("asof"), "stage": g.get("stage"),
                "hard_block": g.get("hard_block"),
                "cap": g.get("position_cap_pct"), "max_picks": g.get("max_picks"),
                "focus": [{"code": _norm_code(f.get("symbol")), "name": f.get("name"),
                           "board_days": f.get("board_days"), "why": (f.get("why") or "")[:50]}
                          for f in (g.get("focus") or [])]}
    except Exception as e:
        return _fail("焦点池", e)


# ---------------------------------------------------------------- 作战计划构造
def build_battle_plan(date_str, next_date, indices, lhb, stock_flow, sector_flow,
                      zt, order_picks, focus):
    """规则透明的盯盘票清单。选票规则全部写死、可解释，n 小防灌水。"""
    picks, seen = [], set()
    hard = bool((focus or {}).get("hard_block"))
    prem = (zt or {}).get("prev_zt_avg_pct")
    weak_premium = prem is not None and prem < 1.0

    def _plan(default, pct=None, turnover=None, low_buy=True):
        """2026-12-16 修：原来所有票共用「高开 2~5% 放量承接可低吸」一句模板，
        凡拓数创昨日 -9.88% 也照给买点、昨日涨停溢价仅 0.44% 也照给买点。
        现在按 闸门 > 个股大面 > 天量分歧 > 市场溢价 逐级收口。"""
        if hard:
            return "⛔ 退潮硬阻断：只观察不开仓，竞价弱直接删自选"
        if pct is not None and pct <= -5:
            return ("昨日 %+.1f%% 大面：不接飞刀，只有高开站稳昨收且放量才重评，否则删自选"
                    % pct)
        if (turnover or 0) >= 25:
            return "换手 %.0f%% 天量分歧：不追不低吸，缩量企稳再评" % turnover
        if weak_premium and low_buy:
            return "昨日涨停溢价仅 %.2f%%（<1%%）：低吸胜率低，只看不买" % prem
        return default

    def add(code, name, tag, thesis, plan, source_weight):
        code = _norm_code(code)
        if not code or len(code) != 6 or code in seen:
            return
        seen.add(code)
        picks.append({"code": code, "name": name, "tag": tag,
                      "thesis": thesis, "plan": plan, "source_weight": source_weight})

    # 1) 龙虎榜净买 TOP（净买 ≥5000 万，非 ST）：主力真金白银承接
    for r in (lhb.get("netbuy_top") or []):
        if r["netbuy"] < 5e7 or "ST" in r["name"].upper():
            continue
        add(r["code"], r["name"], "龙虎榜净买",
            "净买 %s｜换手 %.0f%%｜%s" % (_fmt_yi(r["netbuy"]), r["turnover"], r["read"]),
            _plan("竞价高开 2~5% 放量承接 → 可轻仓低吸；高开 >7% 或低开破昨收 → 放弃",
                  pct=r.get("pct"), turnover=r.get("turnover")),
            3)
        if len([p for p in picks if p["tag"] == "龙虎榜净买"]) >= 4:
            break

    # 2) 主力净流入可低吸票（未涨停 ≤7%、板块净流入 TOP 背景不强求）
    sector_in_names = {s["lead"] for s in (sector_flow.get("in") or [])}
    for r in (stock_flow.get("absorbable") or []):
        if "ST" in r["name"].upper():
            continue
        tag = "主力净流入" + ("·板块共振" if r["name"] in sector_in_names else "")
        add(r["code"], r["name"], tag,
            "主力净流入 %.2f亿（占比 %.1f%%）｜涨 %.1f%%" % (r["main_yi"], r["main_pct"], r["pct"]),
            _plan("不追高：竞价平开~小高开回踩不破均价 → 分批；跌破昨收 −2% → 放弃",
                  pct=r.get("pct"), turnover=r.get("turnover")),
            2)
        if len([p for p in picks if p["tag"].startswith("主力净流入")]) >= 3:
            break

    # 3) 今日派单票复核（含 skip 票：次日竞价表现决定 skip 台账去留）
    for p in order_picks:
        add(p["code"], p["name"], "今日建议·竞价复核",
            "今日 %s 建议价 %.2f，用户未成交" % (p["stage"], p["price"] or 0),
            _plan("竞价强承接（高开 1~4% 且量能齐）→ 按打板/低吸规则重评；弱开 → 观察",
                  pct=p.get("pct"), turnover=p.get("turnover"), low_buy=False),
            1)

    # 4) 闸门焦点池可成交票（明日 15:35 闸门为准，此处只列风向标）
    for f in (focus.get("focus") or [])[:4]:
        add(f["code"], f["name"], "复盘重点",
            "%d 板风向标｜%s" % (f.get("board_days") or 1, f["why"]),
            _plan("一字不可成交只作情绪标尺；非一字换手接力看竞价承接",
                  low_buy=False),
            1)

    plan = {
        "version": 1,
        "for_date": next_date,
        "source_review_date": date_str,
        "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "market_posture": {
            "gate_asof": focus.get("asof"), "gate_stage": focus.get("stage"),
            "hard_block": focus.get("hard_block"),
            "position_cap_pct": focus.get("cap"),
            "note": "以上为今日收盘口径闸门姿态；明日以 15:35 生成的 asof=次日闸门为准，"
                    "盘中若实时温度≥60 逃生阀可降级硬阻断。",
        },
        "auction_watch": [
            "三指数竞价涨幅与红盘比（红盘比 <40% → 全天防守）",
            "最高板 %s 晋级/断板（空间高度风向标）" % _max_board_name(zt),
            "昨日涨停今日溢价 %.1f%%（接力热度）" % zt["prev_zt_avg_pct"] if zt.get("prev_zt_avg_pct") is not None else "昨日涨停溢价数据缺失",
            "温度读数：09:25 报告温度若 ≥60 且收盘口径为退潮 → 逃生阀降级，仍只做轻仓",
        ],
        "picks": picks,
        "exit_rules": [
            "T+1：今日买入明日才可卖，买入即锁定，勿用\"当日买当日卖\"幻想",
            "10:40 持仓处理为唯一卖出决策点：pct≥9.5 HOLD；4~9.5 温度≥50 HOLD 否则全清；"
            "−2~4 温度≥55 半仓否则全清；≤−5 或温度<45 全清",
            "打板排单票：封单流失 30% 立即撤单，成交后 10:40 按强弱出清",
            "低吸票：跌破买入逻辑位（昨收 −2% / 均价失守）→ 次日 10:40 优先处理",
        ],
    }
    return plan


def _max_board_name(zt):
    try:
        top = zt["ladders"][zt["max_board"]]
        return "%s（%d板）" % (top[0]["name"], zt["max_board"])
    except Exception:
        return "数据缺失"


# ---------------------------------------------------------------- 渲染
def render_md(date_str, next_date, indices, mkt_flow, sector_flow, stock_flow,
              lhb, zt, order_picks, focus, plan, highs_items=None, news_chain=None):
    L = []
    L.append("# A股盘后综合行情复盘 · %s\n" % date_str)
    L.append("> 龙虎榜档（17:35 后披露数据）+ 明日竞价作战计划。策略侧复盘见 recap_%s.md。\n" % date_str)

    # 1 指数
    L.append("\n## 一、指数与日内节奏\n")
    L.append("| 指数 | 收盘 | 涨跌 | 开盘 | 最高 | 最低 | 成交(亿) |")
    L.append("|---|---|---|---|---|---|---|")
    for c in INDEX_CODES:
        q = indices.get(c)
        if not q:
            L.append("| %s | 数据缺失 | | | | | |" % INDEX_NAMES[c])
            continue
        pct = (q["close"] / q["prev"] - 1) * 100
        L.append("| %s | %.2f | %+.2f%% | %.2f | %.2f | %.2f | %s |" % (
            q["name"], q["close"], pct, q["open"], q["high"], q["low"],
            ("%.0f" % q["amount_亿"]) if q.get("amount_亿") else "—"))
    q = indices.get("sh000001")
    if q and q.get("p1040"):
        L.append("\n- 上证 10:40 = %.2f（日内回落分位 %.0f%%），10:40 后 **%+.2f%%** → "
                 "10:40 按强弱出清规则今日%s。" % (
                     q["p1040"], q.get("pos1040", 0), q.get("chg_after_1040", 0),
                     "吃亏方向（午后修复）" if q.get("chg_after_1040", 0) > 0.3
                     else "占优方向（午后走弱）" if q.get("chg_after_1040", 0) < -0.3
                     else "中性"))

    # 2 两市资金
    L.append("\n## 二、两市主力资金\n")
    if "_error" in mkt_flow:
        L.append("- 数据缺失：%s" % mkt_flow["_error"])
    else:
        L.append("- 今日主力净流入 **%+.2f 亿**（占比 %+.2f%%），超大单 %+.2f 亿。"
                 % (mkt_flow["main_yi"], mkt_flow["main_pct"], mkt_flow["xl_yi"]))
        t = " → ".join("%s %+.1f" % (x["date"][5:], x["main_yi"]) for x in mkt_flow["trend"])
        L.append("- 近 6 日主力净流入轨迹（亿）：`%s`" % t)

    # 3 板块
    L.append("\n## 三、板块资金流向\n")
    if "_error" in sector_flow:
        L.append("- 数据缺失：%s" % sector_flow["_error"])
    else:
        if sector_flow.get("source"):
            L.append("> 数据源：%s\n" % sector_flow["source"])
        L.append("**净流入 TOP10（行业）**\n")
        L.append("| 板块 | 涨跌 | 主力净流入 | 领涨股 |")
        L.append("|---|---|---|---|")
        for s in sector_flow["in"]:
            L.append("| %s | %+.2f%% | %+.2f亿 | %s |" % (s["name"], s["pct"], s["main_yi"], s["lead"]))
        L.append("\n**净流出 TOP5（行业）**\n")
        L.append("| 板块 | 涨跌 | 主力净流出 |")
        L.append("|---|---|---|")
        for s in sector_flow["out"]:
            L.append("| %s | %+.2f%% | %.2f亿 |" % (s["name"], s["pct"], s["main_yi"]))
        ci = sector_flow.get("concept_in") or []
        if ci:
            L.append("\n**概念净流入 TOP5**：%s" % "、".join(
                "%s(%+.1f亿)" % (s["name"], s["main_yi"]) for s in ci))

    # 4 个股
    L.append("\n## 四、个股主力资金\n")
    if "_error" in stock_flow:
        L.append("- 数据缺失：%s" % stock_flow["_error"])
    else:
        if stock_flow.get("source"):
            L.append("> 数据源：%s\n" % stock_flow["source"])
        L.append("**主力净流入 TOP12**\n")
        L.append("| 代码 | 名称 | 收盘 | 涨跌 | 主力净流入 | 净占比 |")
        L.append("|---|---|---|---|---|---|")
        for r in stock_flow["in_top"]:
            L.append("| %s | %s | %s | %+.2f%% | %+.2f亿 | %+.1f%% |" % (
                r["code"], r["name"], r["close"], r["pct"], r["main_yi"], r["main_pct"]))
        L.append("\n**主力净流出 TOP8**：%s" % "、".join(
            "%s(%.1f亿)" % (r["name"], r["main_yi"]) for r in stock_flow["out_top"]))

    # 5 龙虎榜
    L.append("\n## 五、龙虎榜复盘（东财口径，近似开盘啦）\n")
    if "_error" in lhb:
        L.append("- 数据缺失：%s" % lhb["_error"])
    else:
        L.append("上榜 %d 只。**净买额 TOP10**：\n" % lhb["all_n"])
        L.append("| 代码 | 名称 | 收盘 | 涨跌 | 净买额 | 换手 | 解读 | 上榜原因 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for r in lhb["netbuy_top"]:
            L.append("| %s | %s | %s | %+.2f%% | %+.2f亿 | %.0f%% | %s | %s |" % (
                r["code"], r["name"], r["close"], r["pct"], r["netbuy"] / 1e8,
                r["turnover"], r["read"], r["reason"]))
        ns = lhb["netsell_top"]
        if ns:
            L.append("\n**净卖出 TOP5**：%s" % "、".join(
                "%s(%.2f亿)" % (r["name"], r["netbuy"] / 1e8) for r in ns))

    # 6 涨停梯队
    L.append("\n## 六、涨停梯队与晋级\n")
    if "_error" in zt:
        L.append("- 数据缺失：%s" % zt["_error"])
    else:
        L.append("- 涨停 %d 只，最高 %d 板，昨日涨停今日溢价 %.2f%%。" % (
            zt["count"], zt["max_board"],
            zt["prev_zt_avg_pct"] if zt.get("prev_zt_avg_pct") is not None else 0))
        for b, rows in zt["ladders"].items():
            def _t(s):
                s = s.zfill(6)
                return s[:2] + ":" + s[2:4]
            line = "- **%d 板（%d 只）**：%s" % (b, len(rows), "、".join(
                "%s(封%.1f亿/%s/%d次炸)" % (r["name"], r["seal_亿"], _t(r["first_time"]), r["breaks"])
                for r in rows[:6]))
            if len(rows) > 6:
                line += "；其余 %d 只：%s" % (len(rows) - 6,
                                            "、".join(r["name"] for r in rows[6:]))
            L.append(line)

        # 晋级率 + 高位断板（空间高度是否上台阶）
        if zt.get("prev_total"):
            L.append("- **晋级与断板**：昨日涨停 %d 只 → 今日再封 %d 只（晋级率 %.0f%%）。" % (
                zt["prev_total"], zt["promoted"],
                zt["promoted"] / zt["prev_total"] * 100))
        if zt.get("reason_top"):
            L.append("- **涨停归因（同花顺原因，按主标签聚类）**：%s" % "、".join(
                "%s %d 只(%s)" % (x["tag"], x["n"], "/".join(x["names"][:3]))
                for x in zt["reason_top"]))
        for r in zt.get("broken_high") or []:
            touch = "，今日曾封板后炸开" if r.get("touched_today") else "，今日未再封板"
            L.append("- ⚠ **空间断板**：%s（昨日 %d 板）今日收 %+.2f%%%s → "
                     "高度未能上台阶，接力难度加大。" % (
                         r["name"], r["prev_boards"], r["pct"], touch))

    # 6.5 今日创新高（对标别人复盘的「今日盘中创新高」）
    L.append("\n**今日盘中创 %d 日新高**（腾讯最高价 vs 本地日K缓存，含冲高回落收绿的票）："
             % (highs_items[0]["days"] if highs_items else 60))
    if highs_items:
        L.append("| 代码 | 名称 | 今日涨幅 | 今日最高 | 前高 | 前高日期 | 换手 | 备注 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for x in highs_items[:15]:
            L.append("| %s | %s | %+.2f%% | %.2f | %.2f | %s | %s | %s |" % (
                x["code"], x["name"], x["pct"], x["high"], x["prev_high"],
                x["prev_high_date"], ("%.1f%%" % x["turnover"]) if x.get("turnover") else "—",
                "历史新高" if x.get("hist_new") else ""))
        hist = [x for x in highs_items if x.get("hist_new")]
        if hist:
            L.append("\n其中历史新高 %d 只：%s。" % (
                len(hist), "、".join(x["name"] for x in hist[:8])))
    else:
        L.append("- 今日无个股创新高（或无缓存数据，未用估算代替）。")

    # 6.6 消息 → 受益链条（盘中兑现度 + 盘后次日预期）
    L.append("\n**消息 → 受益链条**（快讯：东财/财联社/同花顺；关键词表：config.FB_THEME_KEYWORDS）\n")
    if not news_chain:
        L.append("- 快讯源不可用，本节留空（不编新闻）。")
    elif not news_chain["intraday"] and not news_chain["after"]:
        L.append("- 今日快讯窗口内无可归类条目。")
    else:
        if news_chain["intraday"]:
            L.append("| 主线 | 盘中消息 | 今日该主线涨停 | 链条成员（龙头优先） | 结论 |")
            L.append("|---|---|---|---|---|")
            for x in news_chain["intraday"]:
                chain = "、".join(c["name"] for c in x["chain"][:4]) or "—"
                verdict = ("已被交易（%d 只涨停：%s）" % (x["zt_n"], "、".join(x["zt_names"][:3]))
                           if x["traded"] else "今日未交易")
                L.append("| %s | %d 条 | %s | %s | %s |" % (
                    x["theme"], x["n_news"],
                    ("%d 只" % x["zt_n"]) if x["zt_n"] else "0", chain, verdict))
        else:
            L.append("- 盘中窗口（09:15–15:10）暂无归档快讯：接口每次只回最近约 200 条，"
                     "盘后拉不到全天。已加盘中归档线程，从次日起该窗口为全天真实数据。")
        if news_chain["after"]:
            L.append("\n**盘后消息 → 次日预期**（消息落在哪条线、这条线今天是否已走强）\n")
            L.append("| 主线 | 盘后消息 | 今日已涨停 | 链条成员 | 次日意味 |")
            L.append("|---|---|---|---|---|")
            for x in news_chain["after"][:8]:
                chain = "、".join(c["name"] for c in x["chain"][:4]) or "—"
                mean = ("主线今天已走强，次日看能否加速" if x["traded"]
                        else "主线今天没动，注意是否新方向")
                L.append("| %s | %d 条（例：%s） | %s | %s | %s |" % (
                    x["theme"], x["n_news"], (x["titles"][0] or "")[:34],
                    ("%d 只" % x["zt_n"]) if x["zt_n"] else "0", chain, mean))

    # 7 焦点池
    L.append("\n## 七、复盘焦点池（今日收盘闸门口径 asof=%s · %s）\n" % (
        focus.get("asof", "—"), focus.get("stage", "—")))
    if "_error" in focus:
        L.append("- 数据缺失：%s" % focus["_error"])
    else:
        for f in focus["focus"]:
            L.append("- %s（%d板）：%s" % (f["name"], f.get("board_days") or 1, f["why"]))

    # 8 作战计划
    L.append("\n## 八、明日（%s）竞价作战计划\n" % next_date)
    L.append("**姿态**：%s｜仓位上限 %s%%｜hard_block=%s（逃生阀：实时温度≥60 降级）" % (
        plan["market_posture"]["gate_stage"] or "—",
        plan["market_posture"]["position_cap_pct"],
        plan["market_posture"]["hard_block"]))
    L.append("\n**竞价看什么**：")
    for w in plan["auction_watch"]:
        L.append("- %s" % w)
    L.append("\n**盯盘票清单（来源规则透明、共 %d 只）**：\n" % len(plan["picks"]))
    L.append("| 股票 | 标签 | 依据 | 操作计划 |")
    L.append("|---|---|---|---|")
    for p in plan["picks"]:
        L.append("| %s %s | %s | %s | %s |" % (p["code"], p["name"], p["tag"], p["thesis"], p["plan"]))
    L.append("\n**如何买**：竞价不追高开 >7% 的票；打板票 09:25 挂涨停价排单（封单流失 30% 撤单）；"
             "低吸票分批、破位放弃。仓位服从明日闸门 cap（上表），单票再受闸门预算约束。")
    L.append("\n**退票逻辑**：")
    for r in plan["exit_rules"]:
        L.append("- %s" % r)
    L.append("\n**闭环说明**：本清单已落 `battle_plan_%s.json`，下一交易日调度器以"
             "「盘后作战」供票源接入 09:25/13:40/14:40 候选池（ADR-0052，fail-open）；"
             "09:25 报告的时段建议即在此基础上叠加竞价实时温度与闸门过滤。\n" % next_date)

    L.append("\n---\n*只输出建议，未修改任何策略代码/配置/回测库。数据源：腾讯行情 + 东方财富（akshare）。*")
    return "\n".join(L)


# ---------------------------------------------------------------- main
def main():
    date_arg = None
    selftest = "--selftest" in sys.argv
    if "--date" in sys.argv:
        date_arg = sys.argv[sys.argv.index("--date") + 1]
    date_str = date_arg or _dt.date.today().strftime("%Y-%m-%d")

    if selftest:
        # 离线自检：渲染函数用合成数据跑通即可
        fake = {"netbuy_top": [], "netsell_top": [], "all_n": 0}
        plan = {"market_posture": {"gate_stage": "退潮", "position_cap_pct": 10,
                                   "hard_block": True},
                "auction_watch": ["x"], "picks": [], "exit_rules": ["y"]}
        md = render_md("2026-01-01", "2026-01-02", {}, {"_error": "selftest"},
                       {"_error": "selftest"}, {"_error": "selftest"},
                       fake, {"_error": "selftest"}, [], {"_error": "selftest"}, plan)
        assert "盘后综合行情复盘" in md and "竞价作战计划" in md
        print("[selftest] OK")
        return 0

    if not is_trading_day(date_str):
        print("非交易日（%s），跳过" % date_str)
        return 0

    print("[1/8] 指数…");      indices = _safe_fetch("指数", fetch_indices)
    print("[2/8] 两市资金…");  mkt_flow = _safe_fetch("两市资金", fetch_market_flow, date_str)
    print("[3/8] 板块资金…");  sector_flow = _safe_fetch("板块资金", fetch_sector_flow)
    print("[4/8] 个股资金…");  stock_flow = _safe_fetch("个股资金", fetch_stock_flow)
    print("[5/8] 龙虎榜…");    lhb = _safe_fetch("龙虎榜", fetch_lhb, date_str)
    print("[6/8] 涨停梯队…");  zt = _safe_fetch("涨停梯队", fetch_zt_pool, date_str)
    order_picks = load_today_order_picks(date_str)
    focus = load_gate_focus()
    try:
        next_date = next_trade_date(date_str)
    except Exception:
        next_date = ( _dt.date.fromisoformat(date_str) + _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    print("[6.5] 今日创新高…")
    highs_items = None
    try:
        import highs as _highs
        import data_fetcher as _dfm
        _snap = _dfm.MarketData()._fetch_tencent_full_market()
        highs_items = _highs.scan(_snap, date_str)
        print("  命中 %d 只（口径 %s）" % (len(highs_items),
                                     highs_items[0]["days"] if highs_items else 60))
    except Exception as e:
        print("  [warn] 新高扫描失败（不估算）：%s" % str(e)[:90])

    print("[6.6] 消息 → 受益链条…")
    news_chain_data = None
    try:
        import news_chain as _ncl
        _flat = []
        if "_error" not in zt:
            for _b in (zt.get("ladders") or {}).values():
                for r in _b:
                    _flat.append({"code": r["code"], "name": r["name"],
                                  "industry": r.get("reason", ""),
                                  "reason_ths": r.get("reason_ths", ""),
                                  "stat": r.get("stat", "")})
        news_chain_data = _ncl.build(date_str, _flat)
        print("  盘中 %d 条 / 盘后 %d 条" % (
            news_chain_data["meta"]["intraday_items"],
            news_chain_data["meta"]["after_items"]))
    except Exception as e:
        print("  [warn] 消息链条失败（不编新闻）：%s" % str(e)[:90])

    print("[7/8] 构造作战计划…")
    plan = build_battle_plan(date_str, next_date, indices, lhb, stock_flow,
                             sector_flow, zt, order_picks, focus)
    print("[8/8] 渲染…")
    md = render_md(date_str, next_date, indices, mkt_flow, sector_flow,
                   stock_flow, lhb, zt, order_picks, focus, plan,
                   highs_items=highs_items, news_chain=news_chain_data)

    md_path = os.path.join(REPORTS_DIR, "market_review_%s.md" % date_str)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    # 战斗计划：日期名 + latest 双写（调度器读 latest 并校验 for_date）
    bp_path = os.path.join(REPORTS_DIR, "battle_plan_%s.json" % next_date)
    latest_path = os.path.join(REPORTS_DIR, "battle_plan_latest.json")
    for p, obj in ((bp_path, plan), (latest_path, plan)):
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    print("OK → %s | %s | %s" % (md_path, bp_path, latest_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
