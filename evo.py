"""evo.py — 进化环：把「信号结果」回灌成「参数判断」。

闭环的最后一环。前面三环只负责记录，这里负责让系统知道自己哪里瞎了、哪里吵了。

三档能力（与架构盘点一致）：
  1) 影子留痕：每帧把「够格的冲刺候选」按当日峰值记一条（含分项因子）。
  2) 次日结算：用下一交易日的收盘快照回填 close_ret / high_ret / zt_again。
  3) 扫描建议：阈值扫描 + 漏报解剖 + 因子对比 → data/evo_report.json（只建议，不自动改）。

铁律：本模块**只读不写 config**。自动改值要等样本 ≥60 且单调，届时另开开关。
风控类参数（仓位/只数/连板）永远只出建议。

落盘：
  data/signal_events.jsonl      一票一天一行（峰值帧）
  data/evo_day_<YYYYMMDD>.json  当日收盘快照（code → pct/high/close）
  data/evo_report.json          最新扫描结论（前端「进化」面板读）
  data/evo_params.json          参数注册表（当前值 / 建议值 / 样本量 / 开关）
"""
import json
import os
import time
from datetime import datetime

import config

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
EVENTS = os.path.join(DATA, "signal_events.jsonl")
REPORT = os.path.join(DATA, "evo_report.json")
PARAMS = os.path.join(DATA, "evo_params.json")

# 只有这些参数允许被"建议"；风控类（cap/single/picks/max_board/hard）不在表内
TUNABLE = {
    "DASH_TIER_HOT": {"lo": 62, "hi": 88, "step": 1, "kind": "capture",
                      "desc": "冲刺临界档（语音+弹窗）"},
    "DASH_TIER_FAST": {"lo": 46, "hi": 70, "step": 2, "kind": "capture",
                       "desc": "加速档（面板高亮）"},
    "DASH_MIN_AMOUNT": {"lo": 0.5, "hi": 3.0, "step": 0.1, "kind": "capture",
                        "desc": "冲刺最低成交额（亿）"},
}

# 目标函数权重：漏报罚远重于噪声罚（打板场景，错过 > 多响）
LAMBDA_MISS = 0.6
MU_NOISE = 0.15
MIN_SAMPLE = 60          # 少于这个样本不出建议
MAX_DELTA_PCT = 0.15     # 单次建议幅度上限


def _now_date():
    return datetime.now().strftime("%Y%m%d")


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 影子留痕
class DashTracker:
    """当日冲刺候选峰值记录器。

    每帧只喂 tier 非空的候选；同一票只保留「当日最高分」那一帧。
    单日规模：几十到两百条，收盘 flush 一次即可。
    """

    def __init__(self):
        self._day = {}
        self._date = _now_date()

    def note(self, code, name, score, tier, parts, pct, prog, ts, emitted=False):
        if not code or not tier:
            return
        d = self._day
        cur = d.get(code)
        if cur is None:
            d[code] = {
                "date": self._date, "code": code, "name": name,
                "score": round(float(score), 1), "tier": tier,
                "pct": round(float(pct or 0), 2), "prog": round(float(prog or 0), 3),
                "ts": _hhmmss(ts), "first_ts": _hhmmss(ts),
                "emitted": bool(emitted), "hits": 1,
                "parts": {k: (round(v, 2) if isinstance(v, (int, float)) else None)
                          for k, v in (parts or {}).items()},
            }
            return
        cur["hits"] += 1
        cur["emitted"] = cur["emitted"] or bool(emitted)
        if score > cur["score"]:
            cur["score"] = round(float(score), 1)
            cur["tier"] = tier
            cur["pct"] = round(float(pct or 0), 2)
            cur["prog"] = round(float(prog or 0), 3)
            cur["ts"] = _hhmmss(ts)
            cur["parts"] = {k: (round(v, 2) if isinstance(v, (int, float)) else None)
                            for k, v in (parts or {}).items()}

    def flush(self):
        """把当日峰值写入 signal_events.jsonl（同日旧行先剔除，保证幂等）。"""
        if not self._day:
            return 0
        date = self._date
        keep = []
        if os.path.exists(EVENTS):
            try:
                with open(EVENTS, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            if json.loads(line).get("date") != date:
                                keep.append(line)
                        except Exception:
                            continue
            except Exception as e:
                print("[evo] 读事件失败:", e)
        rows = sorted(self._day.values(), key=lambda x: -x["score"])
        keep.extend(json.dumps(r, ensure_ascii=False) for r in rows)
        _atomic_write(EVENTS, "\n".join(keep) + "\n")
        n = len(rows)
        self._day = {}
        return n


def _hhmmss(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S")
    except Exception:
        return ""


_TRAKER = None


def tracker():
    global _TRAKER
    if _TRAKER is None:
        _TRAKER = DashTracker()
    return _TRAKER


def note(**kw):
    """给 sprite 用的极简入口：evo.note(code=..., score=..., ...)"""
    try:
        tracker().note(**kw)
    except Exception as e:
        print("[evo] note 失败:", e)


# ---------------------------------------------------------------- 收盘快照
def save_day_snapshot(date, rows):
    """rows: [{code,name,pct,price,high,amount_yi}] → data/evo_day_<date>.json

    只留涨跌幅、最高价、收盘价，体积小（5000 票约 300KB）。
    """
    snap = {}
    for r in rows or []:
        code = r.get("code")
        if not code:
            continue
        snap[code] = {
            "pct": _num(r.get("pct")), "close": _num(r.get("price")),
            "high": _num(r.get("high")), "name": r.get("name") or "",
        }
    path = os.path.join(DATA, "evo_day_%s.json" % date)
    _atomic_write(path, json.dumps(snap, ensure_ascii=False))
    return len(snap)


def _num(v):
    try:
        return round(float(v), 2)
    except Exception:
        return None


def load_events():
    out = []
    if not os.path.exists(EVENTS):
        return out
    try:
        with open(EVENTS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
    except Exception as e:
        print("[evo] 读事件失败:", e)
    return out


def load_day(date):
    return _load_json(os.path.join(DATA, "evo_day_%s.json" % date), {})


def trade_days():
    ds = []
    try:
        for f in os.listdir(DATA):
            if f.startswith("evo_day_") and f.endswith(".json"):
                ds.append(f[8:16])
    except Exception:
        return []
    return sorted(ds)


def next_day(date):
    ds = trade_days()
    for d in ds:
        if d > date:
            return d
    return ""


# ---------------------------------------------------------------- 次日结算
def settle(force=False):
    """给未结算事件回填次日表现。幂等：已带 next 的跳过。"""
    evs = load_events()
    if not evs:
        return {"settled": 0, "pending": 0}
    n_set = n_pending = 0
    for e in evs:
        if e.get("next") and not force:
            n_set += 1
            continue
        nd = next_day(e.get("date", ""))
        if not nd:
            n_pending += 1
            continue
        snap = load_day(nd)
        row = snap.get(e.get("code"))
        if not row or row.get("close") is None:
            n_pending += 1
            continue
        base = e.get("pct") or 0.0
        # 用信号发出时的涨幅做基准，近似「信号后买入」的收益
        try:
            ret = (row["close"] / (1 + base / 100.0)) - 1
            ret = round(ret * 100, 2)
        except Exception:
            ret = None
        e["next"] = {
            "date": nd, "pct": row.get("pct"), "close_ret": ret,
            "high_ret": (round((row["high"] / (1 + base / 100.0) - 1) * 100, 2)
                         if row.get("high") and base is not None else None),
            "zt_again": bool((row.get("pct") or 0) >= 9.7),
        }
        n_set += 1
    _atomic_write(EVENTS, "\n".join(json.dumps(e, ensure_ascii=False) for e in evs) + "\n")
    return {"settled": n_set, "pending": n_pending}


# ---------------------------------------------------------------- 阈值扫描
def _evaluate(evs, day_snap, thr):
    hits = [e for e in evs if e.get("score", 0) >= thr]
    zt_codes = {c for c, r in day_snap.items() if (r.get("pct") or 0) >= 9.7}
    if not zt_codes:
        return None
    hit_codes = {e["code"] for e in hits}
    recall = len(hit_codes & zt_codes) / float(len(zt_codes))
    settled = [e for e in hits if e.get("next")]
    if settled:
        rets = [e["next"]["close_ret"] for e in settled if e["next"].get("close_ret") is not None]
        avg = sum(rets) / len(rets) if rets else 0.0
        win = sum(1 for r in rets if r > 0) / float(len(rets)) if rets else 0.0
        zt_again = sum(1 for e in settled if e["next"].get("zt_again")) / float(len(settled))
    else:
        avg = win = zt_again = 0.0
        rets = []
    total = len(day_snap)
    noise = len(hits) / float(max(total, 1))     # 命中面占全市场比例，近似噪声
    j = (win * max(avg, 0) / 10.0) - LAMBDA_MISS * (1 - recall) - MU_NOISE * noise
    return {
        "thr": thr, "n": len(hits), "recall": round(recall, 3),
        "win": round(win, 3), "avg_ret": round(avg, 2),
        "zt_again": round(zt_again, 3), "noise": round(noise, 4),
        "j": round(j, 4), "settled": len(settled),
    }


def sweep(param="DASH_TIER_HOT"):
    cfg = TUNABLE.get(param)
    if not cfg:
        return {"error": "不可调参数: %s" % param}
    evs = [e for e in load_events() if e.get("date")]
    if not evs:
        return {"param": param, "curve": [], "note": "还没有事件样本",
                "current": getattr(config, param, None), "best": None, "sample": 0, "days": 0}
    by_date = {}
    for e in evs:
        by_date.setdefault(e["date"], []).append(e)
    curve = []
    v = cfg["lo"]
    while v <= cfg["hi"] + 1e-9:
        acc = []
        for d, group in by_date.items():
            snap = load_day(d)
            if not snap:
                continue
            r = _evaluate(group, snap, v)
            if r:
                acc.append(r)
        if acc:
            n = sum(x["n"] for x in acc)
            curve.append({
                "thr": round(v, 2),
                "n": n,
                "recall": round(sum(x["recall"] for x in acc) / len(acc), 3),
                "win": round(sum(x["win"] for x in acc) / len(acc), 3),
                "avg_ret": round(sum(x["avg_ret"] for x in acc) / len(acc), 2),
                "zt_again": round(sum(x["zt_again"] for x in acc) / len(acc), 3),
                "noise": round(sum(x["noise"] for x in acc) / len(acc), 4),
                "j": round(sum(x["j"] for x in acc) / len(acc), 4),
            })
        v += cfg["step"]
    best = max(curve, key=lambda x: x["j"]) if curve else None
    cur = getattr(config, param, None)
    return {"param": param, "current": cur, "curve": curve, "best": best,
            "sample": sum(1 for e in evs if e.get("next")),
            "days": len(by_date)}


# ---------------------------------------------------------------- 漏报解剖
def miss_audit(date=None, limit=40):
    """当日涨停但没有冲刺事件的票 → 系统当天"瞎在哪"。"""
    date = date or _now_date()
    snap = load_day(date)
    if not snap:
        return {"date": date, "missed": [], "note": "当日无快照"}
    evs = [e for e in load_events() if e.get("date") == date]
    have = {e["code"] for e in evs}
    missed = []
    for code, r in snap.items():
        pct = r.get("pct")
        if pct is None or pct < 9.7:
            continue
        if code in have:
            continue
        missed.append({"code": code, "name": r.get("name") or "", "pct": pct})
    missed.sort(key=lambda x: -(x["pct"] or 0))
    return {"date": date, "missed": missed[:limit], "missed_total": len(missed),
            "covered": len(have)}


def factor_compare():
    """命中样本 vs 漏报样本的因子均值差 → 哪个因子长期失真。"""
    evs = [e for e in load_events() if e.get("next")]
    if len(evs) < 10:
        return {"note": "样本不足", "n": len(evs)}
    good = [e for e in evs if (e["next"].get("close_ret") or 0) > 0]
    bad = [e for e in evs if (e["next"].get("close_ret") or 0) <= 0]
    keys = set()
    for e in evs:
        keys |= set((e.get("parts") or {}).keys())
    out = {}
    for k in sorted(keys):
        g = [e["parts"][k] for e in good if isinstance((e.get("parts") or {}).get(k), (int, float))]
        b = [e["parts"][k] for e in bad if isinstance((e.get("parts") or {}).get(k), (int, float))]
        out[k] = {
            "good": round(sum(g) / len(g), 3) if g else None,
            "bad": round(sum(b) / len(b), 3) if b else None,
            "gap": round((sum(g) / len(g)) - (sum(b) / len(b)), 3) if g and b else None,
        }
    return {"n": len(evs), "good": len(good), "bad": len(bad), "factors": out}


# ---------------------------------------------------------------- 报告
def build_report():
    evs = load_events()
    days = sorted({e["date"] for e in evs})
    settled = [e for e in evs if e.get("next")]
    rep = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "events": len(evs), "days": len(days), "settled": len(settled),
        "pending": len(evs) - len(settled),
        "sweeps": {},
        "miss_audit": miss_audit(),
        "factors": factor_compare(),
        "advice": [],
    }
    for p in TUNABLE:
        s = sweep(p)
        rep["sweeps"][p] = s
        cur, best = s.get("current"), s.get("best")
        if not best or s.get("sample", 0) < MIN_SAMPLE:
            rep["advice"].append({
                "param": p, "verdict": "样本不足", "current": cur,
                "reason": "已结算 %d 条，需 ≥%d" % (s.get("sample", 0), MIN_SAMPLE),
            })
            continue
        delta = (best["thr"] - cur) / float(cur) if cur else 0
        if abs(delta) < 0.03:
            verdict = "维持"
        elif abs(delta) > MAX_DELTA_PCT:
            verdict = "建议(超幅,需复核)"
        else:
            verdict = "建议"
        rep["advice"].append({
            "param": p, "verdict": verdict,
            "current": cur, "suggest": best["thr"],
            "delta_pct": round(delta * 100, 1),
            "reason": "J 最优 %.4f（召回 %.0f%% / 胜率 %.0f%% / 均收益 %+.2f%%）"
                      % (best["j"], best["recall"] * 100, best["win"] * 100, best["avg_ret"]),
        })
    _atomic_write(REPORT, json.dumps(rep, ensure_ascii=False, indent=1))
    _sync_params(rep)
    return rep


def _sync_params(rep):
    cur = _load_json(PARAMS, {"version": 1, "params": {}})
    for p, meta in TUNABLE.items():
        row = cur.setdefault("params", {}).setdefault(p, {})
        row.update({"desc": meta["desc"], "kind": meta["kind"],
                    "current": getattr(config, p, None),
                    "lo": meta["lo"], "hi": meta["hi"]})
        adv = [a for a in rep.get("advice", []) if a["param"] == p]
        if adv:
            row["suggest"] = adv[0].get("suggest")
            row["verdict"] = adv[0].get("verdict")
            row["reason"] = adv[0].get("reason")
        row["samples"] = rep.get("settled", 0)
    cur["enabled_auto"] = cur.get("enabled_auto", False)
    cur["updated_at"] = rep.get("updated_at")
    _atomic_write(PARAMS, json.dumps(cur, ensure_ascii=False, indent=1))


def markdown(rep=None):
    rep = rep or build_report()
    L = ["# 进化报告 %s" % rep["updated_at"], ""]
    L.append("事件 %d 条 / 覆盖 %d 个交易日 / 已结算 %d / 待结算 %d"
             % (rep["events"], rep["days"], rep["settled"], rep["pending"]))
    L.append("")
    L.append("## 阈值建议")
    for a in rep["advice"]:
        if a["verdict"] == "样本不足":
            L.append("- **%s**：样本不足（%s）" % (a["param"], a["reason"]))
        else:
            L.append("- **%s**：当前 %s → 建议 %s（%s）：%s"
                     % (a["param"], a.get("current"), a.get("suggest"),
                        a["verdict"], a["reason"]))
    ma = rep["miss_audit"]
    L.append("")
    L.append("## 今日漏报（涨停但没进冲刺）")
    L.append("覆盖 %d 只 / 漏 %d 只" % (ma.get("covered", 0), ma.get("missed_total", 0)))
    if ma.get("missed"):
        L.append("")
        L.append("| 代码 | 名称 | 涨幅 |")
        L.append("|---|---|---|")
        for m in ma["missed"][:20]:
            L.append("| %s | %s | %+.2f%% |" % (m["code"], m["name"], m["pct"]))
    L.append("")
    L.append("## 因子区隔度")
    f = rep.get("factors", {})
    if f.get("factors"):
        L.append("| 因子 | 盈利组均值 | 亏损组均值 | 差 |")
        L.append("|---|---|---|---|")
        for k, v in sorted(f["factors"].items(), key=lambda x: -(x[1].get("gap") or 0)):
            L.append("| %s | %s | %s | %s |" % (k, v.get("good"), v.get("bad"), v.get("gap")))
    else:
        L.append("样本不足（%s 条）" % f.get("n", 0))
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "settle":
        print(settle())
    elif cmd == "flush":
        print({"flushed": tracker().flush()})
    elif cmd == "report":
        r = build_report()
        print(markdown(r))
    elif cmd == "audit":
        print(json.dumps(miss_audit(sys.argv[2] if len(sys.argv) > 2 else None),
                         ensure_ascii=False, indent=1))
    elif cmd == "sweep":
        print(json.dumps(sweep(sys.argv[2] if len(sys.argv) > 2 else "DASH_TIER_HOT"),
                         ensure_ascii=False, indent=1)[:2000])
    else:
        print("用法: evo.py [report|settle|flush|audit <date>|sweep <param>]")
