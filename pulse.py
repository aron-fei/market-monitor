# -*- coding: utf-8 -*-
"""盘中指令引擎（pulse）：把"某只票涨停了"翻译成"为什么涨、能不能打、打多少"。

为什么要有这一层
----------------
工作台里已经有涨停池、题材映射、板块强度、消息催化、冲刺评分，但它们各说各的：
涨停池告诉你"谁封板了"，题材榜告诉你"哪个板块热"，消息流告诉你"有什么新闻"。
真正打板时脑子里问的是三个连在一起的问题，而系统一条都没直接回答：

  1. 它凭什么涨？（题材共振 / 消息催化 / 资金进场 / 纯情绪）
  2. 现在能不能打？（第几板、封得多早、封单厚不厚、在板块里什么地位）
  3. 打了之后盯什么？（触发价、止损、什么时候这个理由失效）

本模块做且只做这三件事，输出一条条可执行的脉冲，供工作台面板和语音播报消费。

设计原则
--------
· 全部输入都是已算好的快照（md.snapshot / 题材组 / 板块组 / 消息热度 / 龙虎榜），
  本模块不打任何网络请求，纯函数，可单测，面板可以每 30 秒调一次。
· 每条结论都必须带数字（家数、封单、时间、快讯条数），不产生"资金强势"这种空话。
· 判不准就说判不准：数据缺失时 verdict 给"数据不足"，不硬给"可打"。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

# 决策阈值（集中一处，方便按回测调参）
EARLY_SEAL = "103000"          # 首封不晚于 10:30 才算早封
TOP_BOARD_SKIP = 5             # 5 板及以上不再给"可打"
SCORE_BUY = 65                 # 2026-12-16 重排权重后同步下调（原 70）
SCORE_WATCH = 52
MIN_THEME_ZT = 3               # 题材内至少 3 家涨停才算共振
# 打分权重（2026-12-16 重排，见 build() 里的复盘注释）
W_THICK = 20                   # 封单占流通市值 —— 新增维度
W_SEAL = 30                    # 封板质量（早封 + 干净）
W_THEME = 25                   # 题材共振家数（原 35，权重过大被今天三只票证伪）
W_ROLE = 15                    # 题材内地位
W_NEWS = 10                    # 消息催化
SEAL_FLOW_MIN = 1.0            # 封单占流通 ≥1% 才算封得住；首封与回封同一口径
MIN_BREAK_SEC = 45             # 破板持续 ≥45s 才算一次真炸板（剔掉单跳抖动）
MAX_ZB_ABANDON = 3             # 炸板 ≥3 次还在板上 = 反复破板，直接放弃（不再标"等回封"）


def _f(v, d=0.0):
    try:
        x = float(v)
        return x if x == x else d
    except (TypeError, ValueError):
        return d


def _mmss(v):
    """'09:35:00' / '093500' / 93500 → '093500'。"""
    s = re.sub(r"\D", "", str(v or ""))
    if not s:
        return ""
    return s.zfill(6)[:6]


def _fmt_time(t):
    t = _mmss(t)
    return f"{t[:2]}:{t[2:4]}" if len(t) == 6 else "--"


def _limit_pct(code):
    c = str(code)
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    if c.startswith(("8", "4", "92")):
        return 0.30
    return 0.10


def _theme_index(groups_theme):
    """code → 该票所属题材组（按涨停家数降序），用于判断"它在哪个板块、板块多强"。"""
    idx = {}
    for g in groups_theme or []:
        for s in g.get("stocks") or []:
            code = str(s.get("code") or "")
            if code:
                idx.setdefault(code, []).append(g)
    for code in idx:
        idx[code].sort(key=lambda g: (-(g.get("count") or 0),
                                      -(g.get("max_lianban") or 0)))
    return idx


def _pick_main_theme(themes):
    """主题材：优先概念/规则（真题材），行业兜底只用来托底。"""
    if not themes:
        return None
    real = [g for g in themes if g.get("kind") != "industry"]
    return (real or themes)[0]


def _seal_thickness(s):
    """封单相对厚度 0~1 + 占流通百分比，两个口径一起给。

    为什么要两个：封成比（封单/成交）说明"今天这板扛没扛住换手"，占流通比说明
    "这个封单在流通盘里到底算不算钱"。国光电器封成 101% 但流通 63 亿、封单只占
    4.9%；广宇集团流通 21 亿、封单占 11.6% —— 后者才是真的买不到。
    只用一个口径，薄票会靠"今日成交小"刷出漂亮的封成比（如某只成交 0.4 亿的票
    封成 361%，但只占流通 3.7%）。
    """
    fund = _f(s.get("fund_yi"))
    amt = _f(s.get("amount_yi"))
    mv = _f(s.get("mv_yi"))
    if fund <= 0:
        return 0.0, 0.0, 0.0
    by_amt = fund / amt if amt > 0 else 0.0
    by_mv = fund / mv * 100 if mv > 0 else 0.0
    a = 1.0 if by_amt >= 0.30 else (0.7 if by_amt >= 0.15 else (0.4 if by_amt >= 0.06 else 0.15))
    if mv > 0:
        m = 1.0 if by_mv >= 8 else (0.85 if by_mv >= 5 else (0.65 if by_mv >= 3
                                   else (0.4 if by_mv >= 1.5 else 0.15)))
    else:
        m = a          # 没有流通市值时只能拿封成比兜底
    return round(0.6 * m + 0.4 * a, 3), round(by_mv, 2), round(by_amt * 100, 0)


def _seal_quality(s, lb):
    """封板质量 0~1：只看"封得多早 + 炸没炸过"。

    封单厚度已经单列一维（_seal_thickness），这里再算一次就是重复加权——
    原式把"封成比"塞进这里，等于厚度被算了 1.3 遍，而占流通比一遍都没有。
    """
    ft = _mmss(s.get("first_time"))
    early = 1.0 if ft and ft <= "100000" else (0.7 if ft and ft <= "113000" else 0.35)
    fund = _f(s.get("fund_yi"))
    amt = _f(s.get("amount_yi"))
    zb = int(_f(s.get("zb_times")))
    clean = 1.0 if zb == 0 else (0.5 if zb == 1 else 0.2)
    thick, by_mv, by_amt = _seal_thickness(s)
    return round(0.6 * early + 0.4 * clean, 3), {
        "early": early, "clean": clean, "thick": thick,
        "thick_pct": by_mv, "seal_amt_pct": by_amt,
        "fund_yi": round(fund, 2), "amt_yi": round(amt, 2), "zb_times": zb}


def _rank_in_theme(s, g):
    """板块地位：龙头（最高板且最早封）/ 同板 / 跟风。"""
    lb = int(_f(s.get("lianban"), 1))
    mx = int(_f(g.get("max_lianban"), 1))
    peers = [x for x in (g.get("stocks") or []) if int(_f(x.get("lianban"), 1)) == lb]
    peers.sort(key=lambda x: _mmss(x.get("first_time")) or "999999")
    first = bool(peers) and str(peers[0].get("code")) == str(s.get("code"))
    if lb >= mx and first:
        return "龙头", 1.0
    if lb >= mx:
        return "同板", 0.75
    if lb >= 2:
        return "中军", 0.6
    return "跟风", 0.35


def load_zb_from_events(day=None, data_dir=None):
    """从当日事件流取「炸板次数」→ {code: n}。

    为什么不直接用快照里的 zb_times：那是"此刻"重算出来的值，票掉出榜单或刷新断档时
    会被写成 0。2026-12-16 兆威机电 10:12–11:16 破板 64 分钟，快照仍报"零炸板"，
    于是「等回封」这条出口永远进不去，反而因为封单薄被判「放弃」——
    用户照着这个结论挂着涨停价单，风险敞口是反的。
    事件流是逐次状态迁移写死的，不会因为快照漂移而回退，所以取两者最大值。
    """
    day = day or datetime.now().strftime("%Y-%m-%d")
    p = Path(data_dir or Path(__file__).parent / "data") / f"zt_events_{day}.json"
    try:
        ev = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}

    def _sec(t):
        t = re.sub(r"\D", "", str(t or ""))[:6]
        if len(t) < 6:
            return 0
        return int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:6])

    out, opened = {}, {}
    for e in (ev.get("events") or []):
        if not isinstance(e, dict):
            continue
        code, kind, ts = str(e.get("code") or ""), e.get("kind"), str(e.get("ts") or "")
        if not code:
            continue
        # 只认连续竞价里的破板。竞价挂涨停又撤单（09:17–09:25）会被状态机记成 reopen，
        # 今天 124 条 reopen 里有 63 条是这种噪声；全算进来，29 只涨停股有 16 只
        # 会被打成「等回封」，「可打」通道直接归零。
        if ts < "09:30:00" or ts > "14:57:00":
            continue
        if kind == "reopen":
            opened.setdefault(code, ts)
        elif kind in ("reseal", "first_seal") and code in opened:
            # 还要再剔一层：快照抖动会让价格某一跳落到涨停价下方 1 分钱，
            # 30 秒后又回来。这种一跳不算炸板——今天 43 段破板里有 15 段只有 30~31 秒。
            # 真破板是能待住的：兆威 64 分钟、中京 60 秒。
            if _sec(ts) - _sec(opened.pop(code)) >= MIN_BREAK_SEC:
                out[code] = out.get(code, 0) + 1
    # 查询时仍处破板状态的，只要破了 MIN_BREAK_SEC 就算一次
    for code, t0 in opened.items():
        if _sec(datetime.now().strftime("%H:%M:%S")) - _sec(t0) >= MIN_BREAK_SEC:
            out[code] = out.get(code, 0) + 1
    return out


def prev_trade_day(d: datetime | None = None):
    """上一交易日（跳过周末；节假日不处理，取不到数据时上层静默降级）。"""
    d = d or datetime.now()
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def load_lhb(date=None, cache_dir=None):
    """上一交易日龙虎榜 → {code: {net_yi, read}}，本地落盘缓存，盘中零网络开销。

    龙虎榜是"哪个游资进去了"的唯一官方口径，因此归因里必须带；但接口只能收盘后取，
    盘中只读昨日结果，这符合打板的真实用法（昨天谁埋的仓，今天更容易被接力）。
    """
    date = date or prev_trade_day()
    cache = Path(cache_dir or Path(__file__).parent / "data") / f"pulse_lhb_{date}.json"
    try:
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[pulse] 龙虎榜缓存读取失败，按空处理: {type(e).__name__}: {e}")
    out = {}
    try:
        import akshare as ak
        df = ak.stock_lhb_detail_em(start_date=date, end_date=date)
        for _, r in df.iterrows():
            code = str(r.get("代码") or "").zfill(6)
            if not code:
                continue
            net = _f(r.get("龙虎榜净买额")) / 1e8
            read = str(r.get("解读") or "")[:40]
            cur = out.get(code)
            if cur:
                cur["net_yi"] = round(cur["net_yi"] + net, 2)
                cur["read"] = cur["read"] or read
            else:
                out[code] = {"net_yi": round(net, 2), "read": read}
        try:
            cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            print(f"[pulse] 龙虎榜缓存写入失败: {type(e).__name__}: {e}")
    except Exception:
        return {}
    return out


def board_scan(groups_theme, prev_map=None, prev_date=None, top=10):
    """板块轮动扫描：谁在启动、谁在加速、谁在退潮、龙头打出空间后谁补涨。

    打板的钱不是均匀分布的：一天里真正能做的只有"刚启动"和"加速中"的板块。
    这一层把"题材榜"从"今天谁热"升级成"今天谁值得接力"：
      · 新启动：今日 ≥3 家、昨日 0 家 → 全新题材，第一天最好打
      · 加速：今日/昨日 ≥1.5 且今日 ≥4 家 → 主升段，做龙头和首板
      · 降温/退潮：ratio ≤0.7 → 只减不加
      · 补涨：龙头 ≥3 板且板块仍在，列出板块内首板票 —— 龙头打出的空间最容易外溢到它们
    """
    prev_map = prev_map or {}
    rows = []
    for g in groups_theme or []:
        name = g.get("name") or ""
        cnt = int(_f(g.get("count")))
        if cnt < 2:
            continue
        prev = prev_map.get(name)
        ratio = round(cnt / prev, 2) if prev else None
        if prev is None and not prev_date:
            state = "基准缺失"      # 没有靠谱的昨日基准，不硬判"新启动"
        elif prev == 0 or (prev is None and cnt >= 3):
            state = "新启动"
        elif ratio is not None and ratio >= 1.5 and cnt >= 4:
            state = "加速"
        elif ratio is not None and ratio <= 0.7:
            state = "退潮" if cnt <= 1 else "降温"
        else:
            state = "持平"
        stocks = g.get("stocks") or []
        lead = next((x.get("name") for x in stocks
                     if int(_f(x.get("lianban"), 1)) == int(_f(g.get("max_lianban"), 1))), None)
        fill = []
        if int(_f(g.get("max_lianban"))) >= 3 and state in ("加速", "持平", "新启动"):
            fill = [x.get("name") for x in stocks
                    if int(_f(x.get("lianban"), 1)) == 1 and x.get("name")][:3]
        note = f"今日 {cnt} 家" + (f" / 昨 {prev} 家" if prev is not None else "（昨无）")
        if fill:
            note += "，补涨候选：" + "、".join(fill)
        rows.append({"theme": name, "zt": cnt, "prev": prev, "ratio": ratio,
                     "state": state, "max_lianban": int(_f(g.get("max_lianban"))),
                     "lead": lead, "fill": fill, "zdf": g.get("zdf"),
                     "note": note})
    order = {"新启动": 0, "加速": 1, "持平": 2, "降温": 3, "退潮": 4, "基准缺失": 5}
    rows.sort(key=lambda x: (order.get(x["state"], 9), -x["zt"], -(x["max_lianban"] or 0)))
    return rows[:top]


def build(snap, groups_theme, groups_ind=None, heat=None, lhb=None,
          stage=None, cap=None, top=12, prev_map=None, prev_date=None):
    """主入口：返回当日脉冲（含机会、退潮、新催化三块）。

    snap        market_review 的实时快照（zt_pool_all 里是当日涨停池）
    groups_theme _build_zt_theme_groups 的结果
    groups_ind  _build_zt_board_groups 的结果（备用，题材缺失时看行业）
    heat        news_catalyst.heat() → {题材: {count, titles}}
    lhb         {code: {"net_yi": float, "read": str}} 上一交易日龙虎榜
    stage       情绪阶段（分歧/主升/退潮…），只用于给结论加一句前提
    cap         当前总仓上限%（来自复盘的三池 posture）
    """
    heat = heat or {}
    lhb = lhb or {}
    zt = snap.get("zt_pool_all") or snap.get("zt_pool") or []
    idx = _theme_index(groups_theme)
    ind_by_name = {g.get("industry"): g for g in (groups_ind or [])}

    ev_zb = load_zb_from_events()
    items = []
    for s in zt:
        code = str(s.get("code") or "")
        if not code:
            continue
        name = str(s.get("name") or "")
        lb = int(_f(s.get("lianban"), 1))
        themes = idx.get(code) or []
        main = _pick_main_theme(themes)
        if main:
            tname = main.get("name") or ""
            n_theme = int(_f(main.get("count")))
            theme_kind = main.get("kind") or ""
            theme_lead = main.get("lead")
        else:
            ind = (s.get("industry") or "未分类").strip()
            g = ind_by_name.get(ind) or {}
            tname, n_theme = ind, int(_f(g.get("count")))
            theme_kind, theme_lead = "industry", g.get("lead")

        h = heat.get(tname) or {}
        news_n = int(_f(h.get("count")))
        news_titles = list(h.get("titles") or [])[:2]

        q, qd = _seal_quality(s, lb)
        role, role_w = _rank_in_theme(s, main or {"max_lianban": lb,
                                                  "stocks": [{"code": code,
                                                              "lianban": lb,
                                                              "first_time": s.get("first_time")}]})
        seat = lhb.get(code) or {}
        net_yi = _f(seat.get("net_yi"))
        seat_read = str(seat.get("read") or "")

        # ---- 打分：封单厚度 20 / 封板质量 30 / 题材 25 / 地位 15 / 消息 10 ----
        # 2026-12-16 盘中证伪：原式「题材35 + 消息20 + 封板25 + 地位20」，封单"厚不厚"
        # 只藏在封板质量的封成比里，占流通比完全没进分。结果 广宇集团（封单占流通
        # 11.6%、封成比 201%、零炸板、09:30 首封）只拿 49.4「放弃」，国光电器 53.8
        # 「观察」，而封单已跌到 0.64% 的电科芯片 78「可打」——排序正好反了。
        # 现在把封单占比单列一维（W_THICK），题材家数 35→25，地位 20→15。
        t_w = min(n_theme, 8) / 8.0
        n_w = min(news_n, 3) / 3.0
        score = round(W_THICK * qd["thick"] + W_SEAL * q + W_THEME * t_w
                      + W_ROLE * role_w + W_NEWS * n_w, 1)
        thin_seal = qd["thick_pct"] > 0 and qd["thick_pct"] < SEAL_FLOW_MIN

        # ---- 决策 ----
        ft = _mmss(s.get("first_time"))
        zb = max(qd["zb_times"], int(ev_zb.get(code) or 0))
        # 现在到底封没封：涨停池里的行都带封单，炸板中封单为 0（2026-12-16）
        # 之前不看这个状态，只要历史上炸过一次就永久写"等回封"，回封之后还挂着"等回封"，用户直接看懵
        sealed_now = bool(qd["fund_yi"])
        if lb >= TOP_BOARD_SKIP:
            verdict = "高位不追"
        elif zb >= MAX_ZB_ABANDON and sealed_now:
            verdict = "放弃"          # 反复破板：贴涨停价挂单等于接盘
        elif zb > 0:
            verdict = "回封" if sealed_now else "等回封"
        elif score >= SCORE_BUY and lb <= 2 and ft and ft <= EARLY_SEAL and not thin_seal:
            # 首封也查封单厚度（2026-12-16）：SEAL_FLOW_MIN 之前只在回封生效，
            # 电科芯片封单只占流通 0.64%（1 亿挂 147 亿流通盘）照样判「可打」，
            # 用户挂涨停价排队等于替人接货。
            verdict = "可打"
        elif score >= SCORE_WATCH:
            verdict = "观察"
        else:
            verdict = "放弃"

        # ---- 一句话归因：只说有数据支撑的部分 ----
        bits = []
        if n_theme >= MIN_THEME_ZT:
            bits.append(f"{tname} {n_theme} 家涨停")
        elif n_theme:
            bits.append(f"{tname} {n_theme} 家（未成共振）")
        else:
            bits.append(f"{tname or '无题材归属'}")
        if news_n:
            bits.append(f"快讯 {news_n} 条" + (f"（{news_titles[0]}）" if news_titles else ""))
        if qd["fund_yi"]:
            bits.append(f"封单 {qd['fund_yi']:.2f}亿/成交 {qd['amt_yi']:.2f}亿")
            if qd["thick_pct"]:
                bits.append(f"占流通 {qd['thick_pct']:.2f}%")
        if thin_seal and verdict != "可打":
            bits.append("封单偏薄")
        bits.append(f"{_fmt_time(ft)}首封" + ("" if zb == 0 else f"炸{zb}次"))
        if zb == 0:
            bits.append("零炸板")
        elif verdict == "回封":
            bits.append("已回封")
        elif verdict == "等回封":
            bits.append("待回封")
        elif verdict == "放弃" and zb >= MAX_ZB_ABANDON:
            bits.append("反复破板")
        bits.append(role)
        if net_yi:
            bits.append(f"昨龙虎榜净买 {net_yi:.2f}亿" + (f"（{seat_read[:16]}）" if seat_read else ""))

        # 涨停池行里的 price 就是当日涨停价（东财「最新价」，票已封板），
        # 不要再乘一次涨幅——那样 10 块的票会算出 12 块，等于把打板价报高两个板。
        px = _f(s.get("price"))
        trig = round(px, 2) if px else None
        items.append({
            "code": code, "name": name, "industry": s.get("industry"),
            "theme": tname, "theme_kind": theme_kind, "theme_zt": n_theme,
            "theme_lead": theme_lead,
            "lianban": lb, "first_time": ft, "first_time_h": _fmt_time(ft),
            "zb_times": zb, "fund_yi": qd["fund_yi"], "amt_yi": qd["amt_yi"],
            "news_n": news_n, "news_titles": news_titles,
            "seat_net_yi": round(net_yi, 2), "seat_read": seat_read,
            "role": role, "score": score, "verdict": verdict,
            "reason": "·".join(bits),
            "trigger_price": trig,
            "stop_price": round(trig * 0.93, 2) if trig else None,
            "size_pct": (min(cap or 20, 20) if score >= 80 else min(cap or 15, 15))
            if verdict == "可打" else None,
            "invalidate": ("板块内出现第二只炸板" if verdict == "可打"
                           else "题材家数不再增加" if verdict == "观察" else "—"),
        })

    items.sort(key=lambda x: (-x["score"], -(x["lianban"] or 1), x["first_time"] or "999999"))
    items_all = items
    items = items[:top]

    # ---- 退潮预警：板块涨停不少，但板块指数在跌 / 跌家数多于涨家数 ----
    fade = []
    for g in (groups_theme or []):
        cnt = int(_f(g.get("count")))
        if cnt < MIN_THEME_ZT:
            continue
        zdf = g.get("zdf")
        up, down = g.get("up_count"), g.get("down_count")
        bad = (zdf is not None and zdf < 0) or (up is not None and down is not None and down > up)
        if bad:
            fade.append({"theme": g.get("name"), "zt": cnt,
                         "zdf": zdf, "up": up, "down": down,
                         "note": f"{g.get('name')} 涨停 {cnt} 家但板块"
                                 + (f"跌 {abs(zdf):.2f}%" if zdf is not None and zdf < 0 else "")
                                 + (f"、跌家数 {down}>{up}" if up is not None and down is not None and down > up else "")
                                 + " —— 内部在分化"})
    fade = fade[:6]

    # ---- 新催化未发酵：有快讯、有题材，但今天还没几只涨停 ----
    hot = []
    theme_cnt = {g.get("name"): int(_f(g.get("count"))) for g in (groups_theme or [])}
    for name, h in (heat or {}).items():
        n_zt = theme_cnt.get(name, 0)
        n_news = int(_f((h or {}).get("count")))
        if n_news >= 2 and n_zt <= 1:
            hot.append({"theme": name, "news_n": n_news, "zt": n_zt,
                        "titles": list((h or {}).get("titles") or [])[:2],
                        "note": f"{name} 有 {n_news} 条快讯但没有涨停 —— 可能是下一个发酵点"})
    hot.sort(key=lambda x: -x["news_n"])
    hot = hot[:6]

    boards = board_scan(groups_theme, prev_map=prev_map, prev_date=prev_date)
    # counts 必须按全集统计（2026-12-16）：items 已经截断到 top=12，
    # 拿截断后的 items 去数档位，界面就会显示"等回封 0"这种假数字——
    # 用户看到"没有等回封的票"和"其实有 4 只在等，只是排序掉出去了"是两个判断。
    return {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "stage": stage, "cap": cap, "zt": len(zt),
        "items": items, "fade": fade, "hot": hot, "boards": boards,
        "items_total": len(items_all), "items_hidden": max(0, len(items_all) - len(items)),
        "counts": {"可打": sum(1 for x in items_all if x["verdict"] == "可打"),
                   "观察": sum(1 for x in items_all if x["verdict"] == "观察"),
                   "回封": sum(1 for x in items_all if x["verdict"] == "回封"),
                   "等回封": sum(1 for x in items_all if x["verdict"] == "等回封"),
                   "放弃": sum(1 for x in items_all if x["verdict"] == "放弃"),
                   "高位不追": sum(1 for x in items_all if x["verdict"] == "高位不追")},
    }


# ============================== 持仓裁决（卖出侧） ==============================
# 为什么需要二次裁决
# ----------------
# 老链路 position_watch 只看个股：低开 -5%、跌破均价、资金流出就喊清仓。
# 用户真实教训：打板仓次日低开，工作台喊清仓，清了当天涨停。根因不是"信号错了"，
# 而是缺了板块环境这一层——个股低开但板块还在发酵，这是洗盘不是退潮。
# 这里不推翻 position_watch，只在它的结论上加一道"板块否决 / 板块加权"，
# 并且始终保留 -7% 硬止损底线，避免"板块强"被拿来死扛。

ACTION_LABEL = {"SELL_ALL": "清仓", "SELL_HALF": "减半",
                "HOLD_TIGHT": "收紧持有", "HOLD": "持有"}
_SELL_RANK = {"SELL_ALL": 0, "SELL_HALF": 1, "HOLD_TIGHT": 2, "HOLD": 3}
HARD_STOP = -7.0          # 板块再强也不容错的硬止损
BOARD_WEAK_ZDF = -1.5     # 板块指数跌超 1.5% 视为转弱


def load_prev_counts(today=None, data_dir=None):
    """上一交易日的行业涨停家数（gene_board.json）。只认相邻日，隔太久就当没有基准。"""
    today = today or datetime.now().strftime("%Y%m%d")
    path = Path(data_dir or Path(__file__).parent / "data") / "gene_board.json"
    try:
        gene = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}, None
    keys = sorted(k for k in gene if re.match(r"^\d{4}-\d{2}-\d{2}$", str(k)))
    iso_today = f"{today[:4]}-{today[4:6]}-{today[6:]}"
    prev = [k for k in keys if k < iso_today]
    if not prev:
        return {}, None
    last = prev[-1]
    try:
        gap = (datetime.strptime(iso_today, "%Y-%m-%d")
               - datetime.strptime(last, "%Y-%m-%d")).days
    except Exception:
        gap = 99
    if gap > 5:                      # 隔了长假/空洞，不拿它当"昨天"
        return {}, None
    v = gene.get(last)
    return (v if isinstance(v, dict) else {}), last


def board_env(code, theme_groups, board_groups=None, prev_map=None, prev_date=None):
    """个股 → 它所在板块今天的真实环境（家数/昨日家数/板块涨跌/涨跌家数/阶段）。"""
    code = str(code)
    main = None
    for g in theme_groups or []:
        if any(str(s.get("code")) == code for s in (g.get("stocks") or [])):
            if main is None or int(_f(g.get("count"))) > int(_f(main.get("count"))):
                main = g
    if not main:
        return {"theme": None, "state": "未知", "zt_today": 0, "zt_prev": None,
                "ratio": None, "zdf": None, "down_gt_up": False, "prev_date": prev_date,
                "note": "该票不在今日涨停题材内，板块无有效基准"}
    name = main.get("name") or ""
    today = int(_f(main.get("count")))
    prev = (prev_map or {}).get(name)
    ratio = round(today / prev, 2) if prev else None
    zdf = main.get("zdf")
    up, down = main.get("up_count"), main.get("down_count")
    down_gt_up = bool(up is not None and down is not None and down > up)
    if ratio is None:
        state = "未知"
    elif ratio >= 1.3:
        state = "发酵"
    elif ratio <= 0.7:
        state = "退潮" if today <= 1 else "降温"
    else:
        state = "持平"
    note = f"{name} 今日 {today} 家" + (f" / 昨 {prev} 家" if prev else "（无昨日基准）")
    if zdf is not None:
        note += f"，板块 {zdf:+.2f}%"
    if down_gt_up:
        note += f"，跌 {down} 家 > 涨 {up} 家"
    return {"theme": name, "state": state, "zt_today": today, "zt_prev": prev,
            "ratio": ratio, "zdf": zdf, "down_gt_up": down_gt_up,
            "prev_date": prev_date, "note": note}


def adjudicate(action, pct, env):
    """个股信号 + 板块环境 → 最终动作。返回 (action, 覆盖理由 or None)。

    三条硬规则，其余一律尊重原信号（不越权乱改）：
      1. -7% 硬止损：板块再好也清；
      2. 原判清仓但板块仍在发酵/持平且未破 -7% → 降为"收紧持有"（不砍在坑里）；
      3. 原判持有但板块转弱（降温/退潮/跌家数>涨家数/板块跌超1.5%）且个股翻绿 → 减半。
    """
    st = env.get("state")
    zdf = env.get("zdf")
    weak = (st in ("降温", "退潮") or env.get("down_gt_up")
            or (zdf is not None and zdf <= BOARD_WEAK_ZDF))
    strong = (st in ("发酵", "持平") and not env.get("down_gt_up")
              and (zdf is None or zdf > -0.5))

    if action == "SELL_ALL":
        if pct is not None and pct <= HARD_STOP:
            return "SELL_ALL", f"跌破 {HARD_STOP:.0f}% 硬止损线，板块环境不改变结论"
        if strong and pct is not None:
            return "HOLD_TIGHT", (f"板块仍在{st}（{env.get('note')}），个股 {pct:+.2f}% 属低开常态，"
                                  f"先看能否站回均价；跌破 {HARD_STOP:.0f}% 或板块转弱立即清")
        return action, None

    if action == "SELL_HALF":
        if strong and pct is not None and pct > -5:
            return "HOLD_TIGHT", f"板块仍在{st}（{env.get('note')}），暂缓减半，收紧盯均价"
        return action, None

    if action in ("HOLD", "HOLD_TIGHT"):
        if weak and pct is not None and pct < 0:
            return "SELL_HALF", (f"板块{st}（{env.get('note')}）且个股 {pct:+.2f}%，"
                                 f"板块转弱先减半防守")
        return action, None
    return action, None


def build_positions(pw_rows, theme_groups, board_groups=None, prev_map=None,
                    prev_date=None):
    """把 position_watch 的每行，按板块环境做二次裁决，输出给面板。"""
    out = []
    for r in pw_rows or []:
        code = str(r.get("code") or r.get("symbol") or "")
        if not code:
            continue
        env = board_env(code, theme_groups, board_groups, prev_map, prev_date)
        base = r.get("action") or "HOLD"
        final, why = adjudicate(base, r.get("pct"), env)
        out.append({
            "code": code, "name": r.get("name"), "pct": r.get("pct"),
            "price": r.get("price"), "pnl_pct": r.get("pnl_pct"),
            "updated": r.get("updated"),
            "base_action": base, "base_label": ACTION_LABEL.get(base, base),
            "final_action": final, "final_label": ACTION_LABEL.get(final, final),
            "overridden": bool(why), "override_reason": why,
            "base_reason": r.get("reason"), "env": env,
            "theme": env.get("theme"), "board_state": env.get("state"),
            "board_note": env.get("note"),
        })
    out.sort(key=lambda x: (_SELL_RANK.get(x["final_action"], 9),
                            -(x.get("pnl_pct") or 0)))
    return out


# ==================== 可打 → 待确认买入单（2026-12-12） ====================
# 用户口径：可打不再止步于排单池，要直接落一张待确认买入单。
# 只写本地 pending 文件，写库仍由人工在确认台点「买入」；不碰任何外部通道。
AUTO_CONFIRM_WINDOWS = ((925, 1135), (1255, 1505))   # HHMM，含端点


def _in_auto_window(now):
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return any(a <= hm <= b for a, b in AUTO_CONFIRM_WINDOWS)


def auto_confirm(payload, build, now=None, seen=None, limit=8):
    """把 payload 里 verdict=可打 的票写成待确认买入单。

    build(code=, name=, price=, theme=, why=, source=) -> (item, err)，由调用方注入
    （app 用 intel_sentinel.build_confirm_items），本函数只管筛选、去重、时间闸门。
    返回 (n, codes)：本次新写的条数与代码列表。
    """
    from datetime import datetime as _dt
    now = now or _dt.now()
    seen = seen if seen is not None else {}
    if not _in_auto_window(now):
        return 0, []
    day = now.strftime("%Y-%m-%d")
    n, codes = 0, []
    for it in payload.get("items") or []:
        if n >= limit:
            break
        if it.get("verdict") != "可打":
            continue
        code = str(it.get("code") or "")
        px = _f(it.get("trigger_price"))
        if not code or px <= 0:
            continue
        key = (day, code)
        if key in seen:
            continue
        seen[key] = 1
        why = (f"可打 {it.get('lianban') or 1}板 封{it.get('first_time_h') or '--'} "
               f"分{it.get('score')}")
        try:
            item, err = build(code=code, name=it.get("name") or code, price=px,
                              theme=str(it.get("theme") or ""), why=why,
                              source="盘中指令台")
        except Exception as e:
            print(f"[pulse] 自动确认单失败 {code}: {type(e).__name__}: {e}")
            continue
        if err or not item:
            print(f"[pulse] 自动确认单被拒 {code}: {err}")
            continue
        n += 1
        codes.append(code)
    return n, codes
