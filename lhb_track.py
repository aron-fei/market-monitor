# -*- coding: utf-8 -*-
"""游资存续追踪：谁还在、谁走了、走了之后票怎么走。

═══ 为什么单独一个文件 ═══
  lhb_seats.py 回答"今天谁买了什么"（横截面）。
  但打板真正要判断的是时间维度：这个游资在这只票里待了几天？今天是加仓还是走人？
  他一走，票还能不能撑？——这需要单个席位的历史轨迹，不是当日榜单能给。

═══ 数据源 ═══
  ak.stock_lhb_hyyyb_em(d1, d2)          当日活跃营业部 → 营业部代码
  ak.stock_lhb_yyb_detail_em(代码)       该席位全历史上榜记录（含 1/2/3/5/10 日后涨幅）

═══ 三个指标 ═══
  1) 存续（streak）    该席位在某票上连续上榜的天数（连续交易日）
  2) 态度（action）    加仓 / 减仓 / 离场 / 做T —— 用累计净额与今日净额交叉判断
  3) 质量（hit）       该席位历史上"上榜净买"之后 1 日胜率与均涨，即这个人的买点好不好

═══ 口径 ═══
  · 同一席位同一票同日多条记录（不同上榜原因）取净额最大的一条，不重复累加
  · 存续判定允许中间空 1 个交易日（停一天不算走），超过 2 个交易日视为中断
  · 只统计净额 > 0 的记录算"买点质量"，净卖记录的后续走势不进样本

输出：
  reports/lhb_track_<date>.md
  data/lhb_track.json      （工作台读取）
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from datetime import datetime

# ak.stock_lhb_yyb_detail_em 内部 requests 不带超时，东财一挂就永久阻塞。
# 这里设全局 socket 超时兜底，单个席位最坏 15s × 重试次数，不会把整轮卡死。
socket.setdefaulttimeout(15)

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "reports")
DATA = os.path.join(HERE, "data")
os.makedirs(OUT, exist_ok=True)
os.makedirs(DATA, exist_ok=True)

YI = 1e8
LOOKBACK_DAYS = 20          # 存续回看窗口（交易日）
PROFILE_N = 40              # 画像样本条数
GAP_TOLERANCE = 1           # 允许中间空 1 个交易日


def _retry(fn, n=3, **kw):
    last = None
    for i in range(n):
        try:
            return fn(**kw)
        except Exception as e:  # noqa: BLE001
            last = e
            # 2026-12-15：数据形状类错误（接口返回 None 后下标报错）重试也没用，
            # 硬重试会把整轮拖死 —— stock_lhb_stock_detail_em 已失效，返回 None，
            # 5 只票 × 20 天 × 2 方向 × (2 次重试 + sleep) ≈ 15 分钟。
            if isinstance(e, (TypeError, AttributeError, KeyError, ValueError, IndexError)):
                raise
            time.sleep(1.5 * (i + 1))
    raise last


CACHE_DIR = os.path.join(DATA, "lhb_seat_hist")
os.makedirs(CACHE_DIR, exist_ok=True)


def seat_codes(date: str) -> dict:
    """当日活跃营业部 → {全名: 代码}"""
    import akshare as ak

    h = _retry(ak.stock_lhb_hyyyb_em, start_date=date, end_date=date)
    return {str(r["营业部名称"]): str(r["营业部代码"]) for _, r in h.iterrows()}


def seat_history(code: str, date: str):
    """单席位全历史 → DataFrame(去重后)。按营业部代码落盘缓存，同一天重跑不再请求。"""
    import pandas as pd

    cache = os.path.join(CACHE_DIR, "%s.json" % code)
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                c = json.load(f)
            if str(c.get("asof", "")) >= date:
                d = pd.DataFrame(c["rows"])
                for col in ("净额", "1日后涨跌幅", "3日后涨跌幅", "5日后涨跌幅"):
                    if col in d.columns:
                        d[col] = pd.to_numeric(d[col], errors="coerce")
                return d
        except Exception:  # noqa: BLE001
            pass

    import akshare as ak

    d = _retry(ak.stock_lhb_yyb_detail_em, symbol=code)
    if d is None or len(d) == 0:
        return pd.DataFrame()
    d = d.copy()
    d["交易日期"] = d["交易日期"].astype(str).str.replace("-", "")
    for c in ("买入金额", "卖出金额", "净额", "涨跌幅",
              "1日后涨跌幅", "2日后涨跌幅", "3日后涨跌幅", "5日后涨跌幅", "10日后涨跌幅"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    # 同席位同票同日多上榜原因 → 取净额最大
    if "上榜原因" in d.columns:
        d = (
            d.sort_values("净额", ascending=False)
            .drop_duplicates(subset=["交易日期", "股票代码"], keep="first")
        )
    d = d.sort_values("交易日期")

    keep = ["交易日期", "股票代码", "股票名称", "净额",
            "1日后涨跌幅", "3日后涨跌幅", "5日后涨跌幅"]
    keep = [c for c in keep if c in d.columns]
    try:
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(
                {"asof": date, "rows": d[keep].to_dict("records")},
                f, ensure_ascii=False,
            )
    except Exception:  # noqa: BLE001
        pass
    return d


def profile(d, n: int = PROFILE_N) -> dict:
    """席位买点质量：只看净买入样本，统计后续涨幅。"""
    if d.empty:
        return {}
    buy = d[d["净额"].fillna(0) > 0].tail(n)
    if buy.empty:
        return {"n": 0}

    def _stat(col):
        if col not in buy.columns:
            return (None, None)
        s = buy[col].dropna()
        if s.empty:
            return (None, None)
        return (round(float(s.mean()), 2), round(float((s > 0).mean() * 100), 1))

    d1_avg, d1_win = _stat("1日后涨跌幅")
    d3_avg, d3_win = _stat("3日后涨跌幅")
    d5_avg, d5_win = _stat("5日后涨跌幅")

    # 风格判定
    style = "样本不足"
    if d1_avg is not None and d5_avg is not None:
        if d5_avg > d1_avg + 1.5:
            style = "锁仓型"
        elif d5_avg < d1_avg - 1.5:
            style = "隔日兑现型"
        else:
            style = "波段型"
    return {
        "n": int(len(buy)),
        "d1_avg": d1_avg, "d1_win": d1_win,
        "d3_avg": d3_avg, "d5_avg": d5_avg, "d5_win": d5_win,
        "style": style,
        "avg_amt": round(float(buy["净额"].mean()) / YI, 2),
    }


def streak_on(d, stock_code: str, today: str, cal: list) -> dict:
    """该席位在某票上的存续状态。"""
    sub = d[d["股票代码"].astype(str).str.zfill(6) == stock_code].copy()
    if sub.empty:
        return {}
    sub = sub[sub["交易日期"] <= today].sort_values("交易日期")
    sub = sub.tail(LOOKBACK_DAYS)

    dates_seen = set(sub["交易日期"].tolist())
    # 从 today 往前数连续上榜交易日（允许空 GAP_TOLERANCE 天）
    prev = [x for x in cal if x <= today][-LOOKBACK_DAYS:]
    days = 0
    gap = 0
    for dt in reversed(prev):
        if dt in dates_seen:
            days += 1
            gap = 0
        else:
            gap += 1
            if gap > GAP_TOLERANCE:
                break

    today_row = sub[sub["交易日期"] == today]
    today_net = float(today_row["净额"].sum()) / YI if not today_row.empty else 0.0
    cum_net = float(sub["净额"].sum()) / YI

    if not today_row.empty:
        if today_net > 0:
            action = "加仓"
        elif today_net < 0 and cum_net > 0:
            action = "减仓"
        elif today_net < 0 and cum_net <= 0:
            action = "离场"
        else:
            action = "做T"
    else:
        action = "今日未上榜"

    return {
        "days": days,
        "seen": int(sub["交易日期"].nunique()),
        "today_net": round(today_net, 2),
        "cum_net": round(cum_net, 2),
        "first_seen": sub["交易日期"].iloc[0],
        "last_seen": sub["交易日期"].iloc[-1],
        "action": action,
    }


def stock_track(code: str, name: str, date: str, cal: list, days: int = 20) -> dict:
    """个股视角：近 N 个交易日，谁在这只票上进进出出。

    席位维度回答不了"这只票是谁在做"，因为高换手票往往有 20+ 个席位轮流上榜。
    这个函数倒过来按票看：流动性中枢（买卖都大、天数最多）和方向性资金（净额大）分开列。
    """
    import akshare as ak
    import pandas as pd

    ds = [x for x in cal if x <= date][-days:]
    rows = []
    for d in ds:
        for flag in ("买入", "卖出"):
            try:
                df = _retry(ak.stock_lhb_stock_detail_em, symbol=code, date=d, flag=flag, n=2)
            except Exception:  # noqa: BLE001
                continue
            if df is None or len(df) == 0:
                continue
            for _, x in df.iterrows():
                seat = str(x.get("交易营业部名称") or "").strip()
                if not seat:
                    continue
                rows.append(
                    {
                        "date": d,
                        "seat": seat,
                        "buy": float(x.get("买入金额") or 0),
                        "sell": float(x.get("卖出金额") or 0),
                    }
                )
        time.sleep(0.1)

    if not rows:
        return {}

    df = pd.DataFrame(rows)
    g = df.groupby("seat").agg(
        days=("date", "nunique"), buy=("buy", "sum"), sell=("sell", "sum")
    )
    g["net"] = g["buy"] - g["sell"]
    g["turn"] = g["buy"] + g["sell"]
    out = []
    for seat, r in g.iterrows():
        from lhb_seats import match_alias, short_name  # 复用别名表

        alias = match_alias(seat)
        out.append(
            {
                "seat": seat,
                "seat_short": short_name(seat),
                "aliases": alias,
                "days": int(r["days"]),
                "buy": round(float(r["buy"]) / YI, 2),
                "sell": round(float(r["sell"]) / YI, 2),
                "net": round(float(r["net"]) / YI, 2),
                "turn": round(float(r["turn"]) / YI, 2),
            }
        )
    out.sort(key=lambda x: -x["net"])
    # 最近 3 个上榜日的方向，判断"还在不在"
    last3 = sorted(df["date"].unique())[-3:]
    for o in out:
        recent = df[(df["seat"] == o["seat"]) & (df["date"].isin(last3))]
        o["recent_net"] = round(float(recent["buy"].sum() - recent["sell"].sum()) / YI, 2) if len(recent) else 0.0
        o["last_seen"] = max(df[df["seat"] == o["seat"]]["date"].tolist())
    return {"code": code, "name": name, "days": len(ds), "seats": out}


def auto_stocks(date_fmt: str, n: int = 5) -> list:
    """自动挑今天值得看游资的票：高度 + 换手，两条腿各取几只。

    只按"当日席位净买总额"挑会漏掉最典型的高换手妖股 —— 东方海洋今天净买
    −2.16 亿（卖大于买）照样涨停，按净买根本选不进来。打板看的是承接结构，
    所以改成：先取连板高度最高的 3 只，再取成交额 10 亿以上、换手率最高的 2 只。
    """
    import akshare as ak
    import pandas as pd

    try:
        zt = _retry(ak.stock_zt_pool_em, date=date_fmt.replace("-", ""))
    except Exception as e:  # noqa: BLE001
        print("涨停池取数失败：%s" % e, flush=True)
        return []
    if zt is None or len(zt) == 0:
        return []

    zt = zt.copy()
    for c in ("连板数", "换手率", "成交额"):
        if c in zt.columns:
            zt[c] = pd.to_numeric(zt[c], errors="coerce").fillna(0)

    picks = []
    # 腿一：连板高度（最高板 + 次高，真妖股都在这里）
    for _, r in zt.sort_values(["连板数", "换手率"], ascending=False).head(3).iterrows():
        picks.append((str(r["代码"]), str(r["名称"])))
    # 腿二：超高换手且成交额够大（换手 20%+ 说明筹码在换人，是接力还是出货全靠游资态度）
    used = {c for c, _ in picks}
    hot = zt[(zt["成交额"] >= 1e9) & (~zt["代码"].astype(str).isin(used))]
    for _, r in hot.sort_values("换手率", ascending=False).head(max(0, n - len(picks))).iterrows():
        picks.append((str(r["代码"]), str(r["名称"])))
    return ["%s:%s" % (c, nm) for c, nm in picks[:n]]


def run(date: str, stocks: list | None = None) -> dict:
    import akshare as ak
    import pandas as pd

    date_fmt = "%s-%s-%s" % (date[:4], date[4:6], date[6:8])

    # 今日席位清单（来自 lhb_seats 的产物）
    src = os.path.join(OUT, "lhb_seats_%s.json" % date_fmt)
    if not os.path.exists(src):
        raise SystemExit("缺少 %s，请先跑 lhb_seats.py %s" % (src, date))
    with open(src, encoding="utf-8") as f:
        seats = json.load(f)["seats"]

    # 只追重点：今日净买≥1 亿、净卖≥0.5 亿、或已识别出游资外号。
    # 全量 243 个席位每个都要翻 10 页历史，跑一次半小时，没有性价比。
    targets = [
        s for s in seats
        if s["net"] >= 1.0 or s["net"] <= -0.5 or s.get("aliases")
    ]
    print("待追踪席位 %d 个（今日共 %d 个）" % (len(targets), len(seats)), flush=True)

    codes = seat_codes(date)
    cal_df = ak.tool_trade_date_hist_sina()
    cal = [str(x).replace("-", "") for x in cal_df["trade_date"].astype(str)]
    cal = [x for x in cal if x <= date]

    out_seats, fail = [], []
    from concurrent.futures import ThreadPoolExecutor

    def _one(s):
        code = codes.get(s["seat"])
        if not code:
            return ("fail", s["seat_short"], "无营业部代码")
        try:
            d = seat_history(code, date)
        except Exception as e:  # noqa: BLE001
            return ("fail", s["seat_short"], str(e)[:50])
        if d.empty:
            return None
        prof = profile(d)
        holds = []
        for b in s["buys"][:5]:
            st = streak_on(d, b["code"], date, cal)
            if st:
                holds.append({"code": b["code"], "name": b["name"], **st})
        return ("ok", {
            "seat": s["seat"],
            "seat_short": s["seat_short"],
            "aliases": s.get("aliases", []),
            "today_net": s["net"],
            "profile": prof,
            "holds": holds,
        })

    # 2026-12-15：并发从 4 降到 1。
    # 4 线程共享 akshare 的底层连接，对本机代理/东财会堆出一串 ESTABLISHED 后卡死
    # （实测 19 分钟零进展、CPU 0%、13 条 localhost 连接全挂着）。
    # 串行单席位实测 1.7 秒，39 路约 1~2 分钟，比卡死划算。
    with ThreadPoolExecutor(max_workers=1) as ex:
        for i, r in enumerate(ex.map(_one, targets), 1):
            if r is None:
                continue
            if r[0] == "fail":
                fail.append((r[1], r[2]))
            else:
                out_seats.append(r[1])
            if i % 5 == 0:
                print("  %d/%d …" % (i, len(targets)), flush=True)

    out_seats.sort(key=lambda x: -x["today_net"])

    stock_views = []
    for sc in (stocks or []):
        code, _, sname = sc.partition(":")
        print("  个股 %s %s …" % (code, sname), flush=True)
        try:
            v = stock_track(code, sname or code, date, cal, LOOKBACK_DAYS)
        except Exception as e:  # noqa: BLE001
            print("    失败: %s" % e, flush=True)
            continue
        if v:
            stock_views.append(v)

    payload = {
        "date": date_fmt,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "n_seats": len(out_seats),
        "seats": out_seats,
        "stocks": stock_views,
        "fail": fail[:20],
    }
    with open(os.path.join(DATA, "lhb_track.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    return payload


def render(p: dict) -> str:
    L = []
    L.append("# 游资存续追踪 · %s" % p["date"])
    L.append("")
    L.append("> 追踪 %d 个席位。连续 = 该席位在该票上连续上榜的交易日数（允许中间空 1 天）。" % p["n_seats"])
    L.append("> 质量 = 该席位历史净买样本的后续涨幅，用来判断这个人的买点靠不靠谱。")
    L.append("")

    # 一、多日连续持仓（最有价值：谁真的在拿）
    L.append("## 一、连续持仓榜（该席位在同一只票上待了 ≥3 个交易日）")
    L.append("")
    L.append("| 席位列 / 游资 | 个股 | 连续 | 累计净额 | 今日净额 | 态度 | 该席位历史1日胜率 |")
    L.append("|---|---|---|---|---|---|---|")
    rows = []
    for s in p["seats"]:
        for h in s["holds"]:
            if h["days"] >= 3:
                rows.append((h["days"], s, h))
    rows.sort(key=lambda x: -x[0])
    for days, s, h in rows[:30]:
        label = (s["aliases"][0] if s["aliases"] else s["seat_short"])
        w = s["profile"].get("d1_win")
        L.append(
            "| %s | %s（%s） | %d 天 | %+.2f | %+.2f | %s | %s |"
            % (label, h["name"], h["code"], days, h["cum_net"], h["today_net"], h["action"],
               ("%.1f%%" % w) if w is not None else "—")
        )
    L.append("")

    # 二、今日态度：离场 / 减仓
    L.append("## 二、走人信号（今日净卖，或今日在大额卖出）")
    L.append("")
    L.append("| 席位 / 游资 | 今日净额 | 在哪些票上卖 | 该席位近40次1日均涨 |")
    L.append("|---|---|---|---|")
    for s in p["seats"]:
        if s["today_net"] >= 0:
            continue
        chg = s["profile"].get("d1_avg")
        L.append(
            "| %s | %+.2f | %s | %s |"
            % (
                (s["aliases"][0] if s["aliases"] else s["seat_short"]),
                s["today_net"],
                "、".join(h["name"] + "(%.2f亿)" % h["today_net"] for h in s["holds"][:4]) or "—",
                ("%+.2f%%" % chg) if chg is not None else "—",
            )
        )
    L.append("")

    # 三、游资画像
    L.append("## 三、游资画像（历史买点质量，近 %d 次净买样本）" % PROFILE_N)
    L.append("")
    L.append("| 席位 / 游资 | 样本 | 1日均涨 | 1日胜率 | 3日均涨 | 5日均涨 | 风格 |")
    L.append("|---|---|---|---|---|---|---|")
    ranked = [s for s in p["seats"] if s["profile"].get("n", 0) >= 10]
    ranked.sort(key=lambda x: -(x["profile"].get("d1_avg") or -99))
    for s in ranked[:20]:
        q = s["profile"]
        L.append(
            "| %s | %d | %+.2f%% | %.1f%% | %+.2f%% | %+.2f%% | %s |"
            % (
                (s["aliases"][0] if s["aliases"] else s["seat_short"]),
                q["n"], q.get("d1_avg") or 0, q.get("d1_win") or 0,
                q.get("d3_avg") or 0, q.get("d5_avg") or 0, q.get("style", ""),
            )
        )
    L.append("")
    L.append("")
    # 四、个股游资地图
    if p.get("stocks"):
        L.append("## 四、个股游资地图（近 %d 个交易日）" % LOOKBACK_DAYS)
        L.append("")
        L.append("> 高换手票往往有 20+ 个席位轮流上榜，看单个席位的净买没意义。")
        L.append("> 这里按「上榜天数」找流动性中枢（做T的、接盘的），按「累计净额」找方向性资金。")
        L.append("")
        for sv in p["stocks"]:
            L.append("### %s（%s）" % (sv["name"], sv["code"]))
            L.append("")
            L.append("| 席位 / 游资 | 上榜天数 | 累计买 | 累计卖 | 累计净额 | 最近3日净额 | 最后出现 |")
            L.append("|---|---|---|---|---|---|---|")
            for s in sv["seats"][:12]:
                label = (s["aliases"][0] if s["aliases"] else s["seat_short"])
                L.append(
                    "| %s | %d | %.2f | %.2f | %+.2f | %+.2f | %s |"
                    % (label, s["days"], s["buy"], s["sell"], s["net"], s["recent_net"], s["last_seen"][4:])
                )
            L.append("")
            hub = max(sv["seats"], key=lambda x: x["days"]) if sv["seats"] else None
            if hub:
                L.append(
                    "- 流动性中枢：**%s**，%d 天上榜、买卖来回 %.2f 亿，是这只票的成交主承接口"
                    % (
                        (hub["aliases"][0] if hub["aliases"] else hub["seat_short"]),
                        hub["days"], hub["turn"],
                    )
                )
            drv = [s for s in sv["seats"] if s["net"] > 0][:2]
            if drv:
                L.append(
                    "- 净买主力："
                    + "、".join(
                        "%s %+.2f 亿（最近3日 %+.2f，%s）"
                        % (
                            (s["aliases"][0] if s["aliases"] else s["seat_short"]),
                            s["net"], s["recent_net"], s["last_seen"][4:],
                        )
                        for s in drv
                    )
                )
            L.append("")

    L.append("---")
    L.append("*游资外号为社区归纳，席位归属可能随年份迁移；后续涨幅为东财口径历史统计，不构成投资建议。*")
    return "\n".join(L)


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    stocks = []
    if "--stocks" in argv:
        i = argv.index("--stocks")
        if i + 1 < len(argv):
            stocks = [x for x in argv[i + 1].split(",") if x.strip()]
            del argv[i:i + 2]
    date = argv[0] if argv else datetime.now().strftime("%Y%m%d")
    date_fmt = "%s-%s-%s" % (date[:4], date[4:6], date[6:8])
    if not stocks:
        stocks = auto_stocks(date_fmt)
        print("自动选票：%s" % ("、".join(stocks) or "无"), flush=True)
    payload = run(date, stocks)
    with open(os.path.join(OUT, "lhb_track_%s.md" % date_fmt), "w", encoding="utf-8") as f:
        f.write(render(payload))
    print(
        "完成：reports/lhb_track_%s.md · data/lhb_track.json  席位 %d · 个股 %d"
        % (date_fmt, payload["n_seats"], len(payload.get("stocks") or []))
    )
    return payload


if __name__ == "__main__":
    main()
