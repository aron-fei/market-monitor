"""涨停事件流 → 确认台实时评审（2026-12-15 用户定稿）

用户原话拆解：
  短线精灵实时扫盘 → 扫到符合标准的票就上报确认台 → 确认台打分
  → 通过就弹确认提示，否决就不弹（但事后要看得出为什么没弹）
  → 炸板后再回封，短线精灵再上班、再上报、确认台再打分，通过就再弹一次
  → 买不买、买几手，人自己判断，人自己下单。

为什么不能再"一天扫一次"：
  09:25–09:45 只扫一轮，等于只认开盘那一刻的封板。10:17 才首封的电子城、
  09:45 才封的巨轮智能全被漏掉；首封炸了、下午回封的，系统更看不见。
  真正的强票经常不是开盘那一刻就定型的，所以要改成状态迁移驱动。

本模块只产出「事件 + 评审结论」，不写库、不下单、不碰外部通道。
落盘：
  data/zt_fsm_<日期>.json     每票状态机（state/ever_sealed/attempts/厚度）
  data/zt_events_<日期>.json  当日事件流（面板直接读）
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import config

DATA_DIR = Path(config.BASE_DIR) / "data"
SCORE_PASS = 52          # 与指令台 SCORE_WATCH 同口径：过线才值得弹出
EVENTS_KEEP = 300        # 当日事件最多留这么多条
MAX_ATTEMPT = 5          # 同一票最多提示 5 次，反复磨的不再喊
SEAL_PCT_MIN = 9.5       # 视为封板的涨幅门槛（与 intel_sentinel.SEAL_PCT 一致）

# ---- 回封强弱口径（2026-12-15 定，市场通行说法 + 盘口常识） ----
# 说法来源基本一致：回封封单要 ≥ 首封的 80% 才算「强回封」；只剩一半就是「弱回封」，
# 弱回封哪怕已挂单也该撤，因为说明做多力量在衰减（蓝鲸/火焱谈股/今日灼见三处口径重合）。
# 但只盯比例会误判：首封 20 亿的大票回封到 50% 仍有 10 亿，比首封 1 亿的小票回封 100% 还厚。
# 所以真正判强弱要看三件事：① 封单剩多少比例 ② 多久回封 ③ 绝对厚度够不够。
RESEAL_STRONG = 0.80     # ≥ 首封 80% → 强回封
RESEAL_MID = 0.50        # 50%~80% → 中性（偏薄，不加减）
                         # < 50%      → 弱回封
RESEAL_FAST = 180        # 3 分钟内回封 = 秒回封（最强信号）
RESEAL_OK = 600          # 10 分钟内回封 = 正常
RESEAL_DEAD = 1800       # 超过 30 分钟才回封 = 基本是假回封
SEAL_FLOW_MIN = 1.0      # 封单占流通市值 < 1% 视为薄封（多个来源用 1% 作开板临界）


def _jd(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _f(v, d=0.0):
    try:
        x = float(v)
        return x if x == x else d
    except (TypeError, ValueError):
        return d


def _paths(day: str):
    return (DATA_DIR / f"zt_fsm_{day}.json", DATA_DIR / f"zt_events_{day}.json")


def _thick(r: dict) -> float:
    """封单厚度 %：买一挂单金额 / 流通市值。与 intel_sentinel.sealed_tick 同口径。"""
    px = float(r.get("price") or 0)
    mv = float(r.get("mv_yi") or 0)
    vol = float(r.get("bid1_vol") or 0)
    if px <= 0 or mv <= 0 or vol <= 0:
        return 0.0
    return round((vol * 100 * px / 1e8) / mv * 100, 2)


def scan(md) -> tuple[dict, dict]:
    """返回 (全量行, 当前封板集合)。"""
    try:
        with md.lock:
            src = list(getattr(md, "full_rows", []) or [])
    except Exception:
        return {}, {}
    rows, sealed = {}, {}
    for r in src:
        code = str(r.get("code") or "")
        if not code:
            continue
        rows[code] = r
        zt = float(r.get("zt_price") or 0)
        px = float(r.get("price") or 0)
        pct = float(r.get("pct") or 0)
        if zt <= 0 or px <= 0 or pct < SEAL_PCT_MIN or px < zt - 0.005:
            continue
        sealed[code] = r
    return rows, sealed


def review(code: str, rows: dict, sealed: dict, pv: dict, auc: dict,
           kind: str, first_thick: float = 0.0,
           reopen_secs: float = 0.0, reopen_n: int = 0) -> dict:
    """确认台打分：以指令台五维分为基础，叠加复盘档位与事件语义。"""
    r = sealed.get(code) or rows.get(code) or {}
    p = pv.get(code) or {}
    a = auc.get(code) or {}

    notes = []
    score = float(p.get("score") or 0)
    if score <= 0:
        score = 58.0 if code in sealed else 30.0
        notes.append("指令台无结论，按封板状态估")

    lv = str(a.get("level") or "")
    if lv == "strong":
        score += 6
        notes.append("复盘TOP10强晋级+6")
    elif lv == "mid":
        score += 3
        notes.append("复盘TOP10有分歧+3")

    th = _thick(r)
    ratio = 1.0
    if kind == "reopen":
        score -= 20
        notes.append("正在炸板-20")
    elif kind == "reseal":
        ratio = (th / first_thick) if first_thick > 0 else 1.0
        if ratio >= RESEAL_STRONG:
            score += 5
            notes.append(f"强回封·封单保留{ratio:.0%}+5")
        elif ratio >= RESEAL_MID:
            notes.append(f"回封偏薄·封单仅剩{ratio:.0%}（不加不扣）")
        else:
            score -= 8
            notes.append(f"弱回封·封单仅剩{ratio:.0%}-8")
        # 回封用时：比比例更有区分度。秒回封往往比一次封死还强，慢回封多是资金在磨。
        if reopen_secs and reopen_secs <= RESEAL_FAST:
            score += 4
            notes.append(f"秒回封{int(reopen_secs)}秒+4")
        elif reopen_secs and reopen_secs <= RESEAL_OK:
            score += 1
            notes.append(f"{int(reopen_secs / 60)}分钟回封+1")
        elif reopen_secs > RESEAL_DEAD:
            score -= 5
            notes.append(f"{int(reopen_secs / 60)}分钟才回封-5")
        # 绝对厚度兜底：小票回封 100% 也可能只有 0.5% 占流通，撑不住
        if 0 < th < SEAL_FLOW_MIN:
            score -= 4
            notes.append(f"回封封单占流通仅{th}%-4")
        # 反复开板逐次降级：第 2 次以后回封质量必然差一档
        if reopen_n >= 2:
            score -= 5
            notes.append(f"第{reopen_n}次开板-5")
        if int(p.get("theme_zt") or 0) >= 3:
            score += 4
            notes.append("题材仍有3家以上涨停+4")

    # ---- 天量换手闸（2026-12-16 实盘）----
    # 成交额/流通市值 ≥25% 意味着一天换掉四分之一筹码，这时候封住的不是"锁仓"，
    # 是别人的兑现盘被暂时接住。当天两只 80 分以上的失败单都是这个形态：
    # 中京电子 29.2%（两次炸板后再没回封）、二六三 28.5%（全天振幅 16.6%）。
    amt = _f(r.get("amount_yi"))
    mv = _f(r.get("mv_yi"))
    flow = round(amt / mv * 100, 1) if mv > 0 else 0.0
    if flow >= 30:
        score -= 12
        notes.append(f"天量换手{flow:.0f}%-12")
    elif flow >= 25:
        score -= 8
        notes.append(f"换手偏高{flow:.0f}%-8")

    # ---- 回封次数硬闸（2026-12-16 实盘）----
    # 只在"这一秒封得好不好"上打分是不够的：第一次炸板后回封，盘口往往还挺漂亮，
    # 但那已经是补丁不是新封。中京电子 11:22 秒回封拿到 80.5「可打」，5 分钟后又炸，
    # 全天没再回封。所以第 2 次及以后的封板一律最高只到「观察」，不再当买入信号。
    cap_watch = False
    if kind == "reseal" and reopen_n >= 1:
        cap_watch = True
        notes.append(f"第{reopen_n + 1}次封板（已炸{reopen_n}次）降为提示")
    if flow >= 30:
        cap_watch = True

    score = round(max(0.0, min(score, 100.0)), 1)

    if kind == "reopen":
        verdict, why, passed = "炸板", "封板已打开，不再追；有排队单先撤", False
    elif code not in sealed:
        verdict, why, passed = "未封", "当前不在涨停价，不上报", False
    elif score >= SCORE_PASS:
        if score >= 70 and not cap_watch:
            verdict, why = "可打", "打分过线，弹确认台"
        else:
            verdict = "观察"
            if cap_watch and flow >= 30:
                why = "天量换手 / 非首次封板，只提示不追"
            elif cap_watch:
                why = "非首次封板，只提示不追"
            else:
                why = "刚过线，提示但不追"
        passed = True
    else:
        verdict, why, passed = "放弃", "打分未过线（与指令台同口径），不弹", False

    return {
        "score": score, "verdict": verdict, "why": why, "passed": passed,
        "adjust": "·".join(notes), "thick": th,
        "ratio": round(ratio, 3), "reopen_secs": int(reopen_secs),
        "reason": str(p.get("reason") or ""),
    }


def step(md, force: bool = False) -> dict:
    """跑一轮：状态机迁移 → 事件 → 评审 → 落盘。返回本轮新事件。"""
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    hm = now.hour * 60 + now.minute
    in_session = (9 * 60 + 15) <= hm <= (11 * 60 + 35) or (13 * 60) <= hm <= (15 * 60 + 5)
    if not force and not in_session:
        return {"events": [], "skipped": "非交易时段"}

    rows, sealed = scan(md)
    if not rows:
        return {"events": [], "skipped": "无快照"}

    pv = _jd(DATA_DIR / f"pulse_verdicts_{day}.json", {}) or {}
    auc_rows = (_jd(DATA_DIR / "auction_live.json", {}) or {}).get("rows") or []
    auc = {str(x.get("code")): x for x in auc_rows if isinstance(x, dict)}

    st_p, ev_p = _paths(day)
    fsm = _jd(st_p, {}) or {}
    ev = _jd(ev_p, {}) or {}
    events = list(ev.get("events") or [])
    new = []

    # 只跟踪「当前封板 ∪ 今天曾封过」的票，不可能封的票不进状态机
    watch = set(sealed) | {c for c, s in fsm.items() if s.get("ever_sealed")}
    for code in watch:
        prev = fsm.get(code) or {}
        was = str(prev.get("state") or "none")
        is_now = code in sealed

        if was == "none" and is_now:
            kind = "reseal" if prev.get("ever_sealed") else "first_seal"
        elif was == "sealed" and not is_now:
            kind = "reopen"
        elif was == "reopened" and is_now:
            kind = "reseal"
        else:
            if is_now:
                prev["thick"] = _thick(sealed[code])
            fsm[code] = prev
            continue

        rr = rows.get(code) or sealed.get(code) or {}
        first_thick = float(prev.get("first_thick") or 0)
        reopen_secs = 0.0
        if kind == "reseal":
            _ra = float(prev.get("reopen_at") or 0)
            if _ra > 0:
                reopen_secs = max(0.0, time.time() - _ra)
        rv = review(code, rows, sealed, pv, auc, kind, first_thick,
                    reopen_secs=reopen_secs,
                    reopen_n=int(prev.get("reopen_n") or 0))

        attempts = int(prev.get("attempts") or 0)
        if rv["passed"] and attempts < MAX_ATTEMPT:
            attempts += 1
        if not first_thick and kind in ("first_seal", "reseal") and is_now:
            first_thick = rv["thick"]

        fsm[code] = {
            "name": rr.get("name") or prev.get("name") or "",
            "state": "sealed" if is_now else "reopened",
            "ever_sealed": bool(prev.get("ever_sealed")) or is_now,
            "first_thick": first_thick,
            "thick": rv["thick"],
            "attempts": attempts,
            "reopen_n": int(prev.get("reopen_n") or 0) + (1 if kind == "reopen" else 0),
            "reopen_at": time.time() if kind == "reopen" else float(prev.get("reopen_at") or 0),
            "last_kind": kind,
            "last_score": rv["score"],
            "last_verdict": rv["verdict"],
            "last_at": now.strftime("%H:%M:%S"),
        }

        e = {
            "ts": now.strftime("%H:%M:%S"), "code": code,
            "name": fsm[code]["name"], "kind": kind,
            "attempt": attempts, "score": rv["score"], "verdict": rv["verdict"],
            "why": rv["why"], "passed": rv["passed"], "adjust": rv["adjust"],
            "reason": rv["reason"], "thick": rv["thick"],
        }
        new.append(e)
        events.append(e)

    if len(events) > EVENTS_KEEP:
        events = events[-EVENTS_KEEP:]

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    st_p.write_text(json.dumps(fsm, ensure_ascii=False, indent=1), encoding="utf-8")
    ev_p.write_text(json.dumps({
        "asof": now.strftime("%Y-%m-%d %H:%M:%S"), "day": day, "events": events,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    if new:
        for e in new:
            flag = "✅" if e["passed"] else "⛔"
            print(f"[zt] {e['ts']} {flag} {e['name']} {e['kind']} "
                  f"{e['score']}分 {e['verdict']}（第{e['attempt']}次）{e['why']}")
    return {"events": new, "n": len(events), "asof": now.strftime("%H:%M:%S")}


# ==================== 分时反查：事件流漏记的炸板（2026-12-16 E 项） ====================
RECONCILE_EVERY = 300      # 每 5 分钟反查一轮
RECONCILE_MAX = 6          # 每轮最多拉 6 只分时（控制外网请求，滚着查完）
RECONCILE_MIN_POINTS = 2   # 分时连续 ≥2 分钟落在涨停价下方才算真破板（1 分钟可能是整点抖动）


def _limit_pct(code):
    c = str(code)
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    if c.startswith(("8", "4", "92")):
        return 0.30
    return 0.10


def reconcile(md, day=None, data_dir=None, limit=RECONCILE_MAX, timeline_mod=None):
    """用当日分时反查「事件流没记到」的炸板，补写 reopen/reseal。

    为什么需要：事件流靠 30s 快照采样，一跳没扫到就整段丢失——当天 43 段破板里
    15 段只有 30–31 秒，正好卡在采样间隔上；兆威机电 10:12–11:16 破了 64 分钟
    事件流也只留了一条 first_seal。分时是逐分钟的全量记录，可以当"事后复核"。
    只补「今天封着、事件流里一次 reopen 都没有」的票，避免和事件流重复计数。
    返回本轮补记的炸板次数。
    """
    if timeline_mod is None:
        try:
            import timeline as timeline_mod
        except Exception as e:
            print(f"[zt] 分时模块不可用，跳过反查: {type(e).__name__}: {e}")
            return 0
    day = day or datetime.now().strftime("%Y-%m-%d")
    snap = {}
    try:
        snap = md.snapshot() or {}
    except Exception as e:
        print(f"[zt] 反查取快照失败: {type(e).__name__}: {e}")
        return 0
    zt = snap.get("zt_pool_all") or snap.get("zt_pool") or []
    if not zt:
        return 0
    old_paths = _paths
    fsm_p, ev_p = old_paths(day)
    if data_dir:
        fsm_p = Path(data_dir) / f"zt_fsm_{day}.json"
        ev_p = Path(data_dir) / f"zt_events_{day}.json"
    ev = _jd(ev_p, {"day": day, "events": []})
    events = list(ev.get("events") or [])
    already = {str(e.get("code")) for e in events if e.get("kind") == "reopen"}
    todo = [r for r in zt if str(r.get("code")) not in already][:limit]
    if not todo:
        return 0
    added_events, n_break = [], 0
    for r in todo:
        code = str(r.get("code") or "")
        if not code:
            continue
        try:
            tl = timeline_mod.build(code)
        except Exception:
            continue
        prev = _f(tl.get("prev_close"))
        pts = tl.get("points") or []
        if prev <= 0 or len(pts) < 3:
            continue
        ztp = round(prev * (1 + _limit_pct(code)), 2)
        # 逐分钟找「连续落在涨停价下方」的段
        seg_start, seg_n, breaks = None, 0, []
        for t, px, _avg in pts:
            below = px < ztp - 0.005
            if below:
                if seg_start is None:
                    seg_start, seg_n = t, 0
                seg_n += 1
            elif seg_start is not None:
                if seg_n >= RECONCILE_MIN_POINTS:
                    breaks.append((seg_start, t))
                seg_start, seg_n = None, 0
        if seg_start is not None and seg_n >= RECONCILE_MIN_POINTS:
            breaks.append((seg_start, pts[-1][0]))
        if not breaks:
            continue
        for t0, t1 in breaks:
            added_events.append({"code": code, "name": r.get("name") or "",
                                 "kind": "reopen", "ts": _norm_ts(t0), "price": ztp,
                                 "src": "reconcile"})
            added_events.append({"code": code, "name": r.get("name") or "",
                                 "kind": "reseal", "ts": _norm_ts(t1), "price": ztp,
                                 "src": "reconcile"})
            n_break += 1
    if not added_events:
        return 0
    events.extend(added_events)
    ev["events"] = events[-EVENTS_KEEP * 2:]
    ev["day"] = day
    try:
        ev_p.parent.mkdir(parents=True, exist_ok=True)
        tmp = ev_p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ev, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(ev_p)
    except Exception as e:
        print(f"[zt] 反查事件写入失败: {type(e).__name__}: {e}")
        return 0
    print(f"[zt] 分时反查补记 {n_break} 次炸板："
          + "、".join(sorted({e["name"] for e in added_events}))[:120])
    return n_break


def _norm_ts(t):
    """'0931' / '931' / '09:31' → '09:31:00'。"""
    s = "".join(ch for ch in str(t or "") if ch.isdigit()).zfill(4)[:4]
    return f"{s[:2]}:{s[2:4]}:00"
