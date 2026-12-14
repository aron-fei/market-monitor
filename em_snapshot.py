"""东财全市场实时快照 —— 工作台与调度器共用的唯一行情口径（2026-12-08 起）。

背景
----
原来三套口径并存且互不一致：
  · 工作台「板块涨幅」用同花顺 `stock_board_industry_summary_ths()`，**盘中 pct 不刷新**，
    涨速列永远是 `--`；
  · 调度器报告用选股宝板块异动（2026-12-03 起接口返空 body，永久断源）；
  · 「个股异动」用另一条 20s 全 A 快照。
用户 2026-12-08 明确：盯盘只要一份实时口径，且必须带「主力资金」维度。

数据源
------
东财 `push2.eastmoney.com/api/qt/ulist.np/get`，300 只/批，全 A 5224 只约 4 秒。
`clist` 榜单接口在本机被远端断连（见 app.py 同名备注），所以用 ulist 批量拉，再本地聚合。
字段：f2 现价 / f3 涨幅 / f6 成交额 / f8 换手 / f10 量比 / f12 代码 / f14 名称 /
      f22 分钟涨速 / f62 主力净流入 / f100 所属行业 / f184 主力净占比

对外接口
--------
scan_market_snapshot()  全市场快照（45 秒缓存）
sector_board()          行业榜：成交额加权涨幅/涨速 + 主力净流入 + 涨停家数 + 上涨家数
tail_alpha_picks()      尾盘抢筹 → 次日涨停预期（板块资金强度 × 个股尾盘承接）
"""
import json
import os
import re
import time

import requests

_HERE = os.path.dirname(os.path.abspath(__file__))
_A_CODES = os.path.join(_HERE, "data", "a_codes.json")

_SNAP_CACHE = {"ts": 0.0, "rows": None}
_SNAP_TTL = 45.0
# 【2026-12-10 移植】熔断：整段网络不可用时（如公司网络封东财），
# 连续失败后 5 分钟内直接走回落，不再每帧重试 19 批 × 4 host × 8s。
_FAIL = {"until": 0.0, "hits": 0}
_FAIL_COOLDOWN = 300.0
_FAIL_TRIP = 2
_BATCH = 300
_HEADERS = {"User-Agent": "Mozilla/5.0"}
# 2026-12-08：单 host 会被远端限流/断连（实测 push2 全量扫描后整段 000），
# 轮换多个 host + 失败回落磁盘快照，避免「板块/实时报告/尾盘抢筹」整片空白。
_HOSTS = ("push2.eastmoney.com", "82.push2.eastmoney.com", "7.push2.eastmoney.com",
          "push2delay.eastmoney.com")
_DISK_CACHE = os.path.join(_HERE, "data", ".em_snapshot_last.json")
_SNAP_META = {"source": "none", "asof": 0.0, "stale": False}

TAIL_ALPHA_SOURCE = "尾盘抢筹"
TAIL_ALPHA_BONUS = 25.0     # 尾盘抢筹源在操作池里的排序补偿
_TAIL_BAN_PLATES = {"银行Ⅱ", "保险Ⅱ", "证券Ⅱ", "多元金融"}   # 尾盘博涨停不碰大金融


def _em_secid(code6):
    """6 位代码 → 东财 secid（沪/科创/北交所 1.xxxxxx，深市 0.xxxxxx）。"""
    c = str(code6).strip().zfill(6)
    return ("1." if c.startswith(("6", "9")) else "0.") + c


def _load_a_codes():
    """全 A 代码表（data/a_codes.json）；缺失返回 []，由调用方回落空结果。"""
    try:
        with open(_A_CODES, "r", encoding="utf-8") as f:
            codes = (json.load(f) or {}).get("codes") or []
        return [str(c) for c in codes if re.match(r"^\d{6}$", str(c))]
    except Exception as e:
        print(f"[WARN] 静默异常已显式化 @_load_a_codes: {type(e).__name__}: {e}")
        return []


def snapshot_meta():
    """最近一次快照的来源与时点：{'source': em|disk|none, 'asof': ts, 'stale': bool}。
    工作台用它提示「数据滞后」，避免把磁盘旧快照当成实时。"""
    return dict(_SNAP_META)


def _save_disk(rows, ts):
    try:
        os.makedirs(os.path.dirname(_DISK_CACHE), exist_ok=True)
        with open(_DISK_CACHE, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "rows": rows}, f, ensure_ascii=False)
    except Exception as e:
        print(f"[WARN] 快照落盘失败: {type(e).__name__}: {e}")


def _load_disk():
    try:
        with open(_DISK_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
        rows = d.get("rows") or []
        return rows, float(d.get("ts") or 0.0)
    except Exception:
        return [], 0.0


def scan_market_snapshot(force=False):
    """全市场实时快照（45 秒缓存）。取数失败返回 []，绝不抛异常。

    2026-12-08：多 host 轮换 + 失败回落磁盘快照（标记 stale），不再整片返回空。"""
    now = time.time()
    if not force and _SNAP_CACHE["rows"] is not None and now - _SNAP_CACHE["ts"] < _SNAP_TTL:
        return _SNAP_CACHE["rows"]
    if now < _FAIL["until"] and not force:
        disk_rows, disk_ts = _load_disk()
        if disk_rows and now - disk_ts < 6 * 3600:
            _SNAP_META.update({"source": "disk", "asof": disk_ts, "stale": True})
            return disk_rows
        _SNAP_META.update({"source": "none", "asof": 0.0, "stale": True})
        return []
    codes = _load_a_codes()
    if not codes:
        return []
    raw = []
    # 预检（2026-12-10）：公司网络整段封 push2，若不预检就要 19 批 × 4 host × 8s 才认输，
    # 期间板块/报告/工作台全被拖住。先打一批（3s 超时单 host），失败立刻计数并放弃本帧。
    _probe_q = ("/api/qt/ulist.np/get?fltt=2"
                "&fields=f2,f3,f6,f8,f10,f12,f14,f22,f62,f100,f184&secids="
                + ",".join(_em_secid(c) for c in codes[:_BATCH]))
    _probe_ok = False
    for _h in _HOSTS[:2]:      # 两个 host、5s 超时：单 host 抖动不该直接判死
        try:
            _r = requests.get("https://" + _h + _probe_q, headers=_HEADERS, timeout=5)
            _probe_diff = (_r.json().get("data") or {}).get("diff") or []
            if _probe_diff:
                raw.extend(_probe_diff)
                _probe_ok = True
                break
        except Exception:
            _probe_diff = []
    if not _probe_ok:
        _FAIL["hits"] += 1
        if _FAIL["hits"] >= _FAIL_TRIP:
            _FAIL["until"] = now + _FAIL_COOLDOWN
            print("[WARN] 东财快照不可达（预检失败），%.0f 秒内不再重试（走 THS/磁盘回落）" % _FAIL_COOLDOWN)
        else:
            print("[WARN] 东财快照预检失败，本帧跳过（第 %d 次）" % _FAIL["hits"])
        disk_rows, disk_ts = _load_disk()
        if disk_rows and now - disk_ts < 6 * 3600:
            _SNAP_META.update({"source": "disk", "asof": disk_ts, "stale": True})
            return disk_rows
        _SNAP_META.update({"source": "none", "asof": 0.0, "stale": True})
        return []
    for i in range(_BATCH, len(codes), _BATCH):
        secids = ",".join(_em_secid(c) for c in codes[i:i + _BATCH])
        query = ("/api/qt/ulist.np/get?fltt=2"
                 "&fields=f2,f3,f6,f8,f10,f12,f14,f22,f62,f100,f184&secids=" + secids)
        got = False
        for attempt in range(len(_HOSTS)):
            host = _HOSTS[(i // _BATCH + attempt) % len(_HOSTS)]
            try:
                r = requests.get("https://" + host + query, headers=_HEADERS, timeout=8)
                diff = (r.json().get("data") or {}).get("diff") or []
                if diff:
                    raw.extend(diff)
                    got = True
                    break
            except Exception as e:
                if attempt == len(_HOSTS) - 1:
                    print(f"[WARN] 静默异常已显式化 @scan_market(批次{i // _BATCH}): "
                          f"{type(e).__name__}: {e}")
        if not got:
            continue

    def _num(v, d=0.0):
        return float(v) if isinstance(v, (int, float)) else d

    rows = []
    for x in raw:
        name = str(x.get("f14") or "").strip()
        sym = str(x.get("f12") or "").strip()
        pct = x.get("f3")
        if not name or len(sym) != 6 or not isinstance(pct, (int, float)):
            continue
        rows.append({
            "symbol": sym, "name": name, "industry": str(x.get("f100") or "").strip(),
            "price": _num(x.get("f2")), "pct": float(pct), "speed": _num(x.get("f22")),
            "amt": _num(x.get("f6")), "turnover": _num(x.get("f8")), "volratio": _num(x.get("f10")),
            "netin": _num(x.get("f62")), "netin_pct": _num(x.get("f184")),
        })
    if not raw:
        _FAIL["hits"] += 1
        if _FAIL["hits"] >= _FAIL_TRIP:
            _FAIL["until"] = now + _FAIL_COOLDOWN
            print("[WARN] 东财快照连续不可用，%.0f 秒内不再重试（走 THS/磁盘回落）" % _FAIL_COOLDOWN)
    else:
        _FAIL["hits"] = 0
    if rows:
        _SNAP_CACHE.update({"ts": now, "rows": rows})
        _SNAP_META.update({"source": "em", "asof": now, "stale": False})
        _save_disk(rows, now)
        return rows
    # 东财整段不可用：回落磁盘快照（最多 6 小时），并标记 stale 供 UI 提示
    disk_rows, disk_ts = _load_disk()
    if disk_rows and now - disk_ts < 6 * 3600:
        _SNAP_CACHE.update({"ts": now, "rows": disk_rows})
        _SNAP_META.update({"source": "disk", "asof": disk_ts, "stale": True})
        print(f"[WARN] 东财快照不可用，回落磁盘快照（滞后 {int((now - disk_ts) / 60)} 分钟）")
        return disk_rows
    _SNAP_META.update({"source": "none", "asof": 0.0, "stale": True})
    return []


def sector_board(snapshot=None, exclude=None):
    """实时行业榜：成交额加权涨幅/涨速 + 主力净流入合计 + 涨停家数 + 上涨家数 + 板块先锋。

    排序分 = 净流入(亿)×0.5 + 涨幅×5 + 涨停×2，即「钱 + 强度 + 赚钱效应」合看。
    """
    snap = snapshot if snapshot is not None else scan_market_snapshot()
    acc = {}
    for x in snap:
        p = x.get("industry")
        if not p or (exclude and p in exclude):
            continue
        d = acc.setdefault(p, {"plate": p, "n": 0, "amt": 0.0, "netin": 0.0,
                               "wsum": 0.0, "spd": 0.0, "zt": 0, "up": 0, "members": []})
        amt = x["amt"]
        d["n"] += 1
        d["amt"] += amt
        d["netin"] += x["netin"]
        d["wsum"] += x["pct"] * amt
        d["spd"] += x["speed"] * amt
        if x["pct"] >= 9.8:
            d["zt"] += 1
        if x["pct"] > 0:
            d["up"] += 1
        d["members"].append(x)
    out = []
    for d in acc.values():
        if d["amt"] <= 0 or d["n"] < 3:
            continue
        pct = d["wsum"] / d["amt"]
        netin = d["netin"]
        by_pct = sorted(d["members"], key=lambda m: -m["pct"])[:2]
        by_speed = sorted(d["members"], key=lambda m: -m["speed"])[:2]
        out.append({
            "plate": d["plate"], "pct": round(pct, 2), "speed": round(d["spd"] / d["amt"], 2),
            "netin": netin, "zt": d["zt"], "up": d["up"], "down": d["n"] - d["up"], "n": d["n"],
            "amount": round(d["amt"] / 1e8, 1),
            "score": round(netin / 1e8 * 0.5 + pct * 5 + d["zt"] * 2, 1),
            "leaders": [{"name": m["name"], "speed": m["speed"], "pct": m["pct"]} for m in by_speed],
            "top_pct": [{"name": m["name"], "pct": m["pct"], "speed": m["speed"]} for m in by_pct],
        })
    out.sort(key=lambda b: -(b["netin"] / 1e8 * 0.5 + b["pct"] * 5 + b["zt"] * 2))
    return out


def _tail_ok(x):
    """尾盘抢筹个股通用门槛：已启动、还买得进、有真钱、够活跃、非 ST/新股。"""
    nm = x.get("name") or ""
    if nm.startswith(("N", "C")) or "ST" in nm.upper() or "退" in nm:
        return False
    if not (2.5 <= x["pct"] <= 9.5):          # 封板的次日买不到，太温的没有涨停预期
        return False
    if x["netin"] < 0.3e8 or x["netin_pct"] < 2.0:
        return False
    if x["amt"] < 8e8 or not (3.0 <= x["turnover"] <= 40.0):
        return False
    if x["speed"] < 0 or x["price"] < 3:
        return False
    return True


def tail_alpha_picks(snapshot=None, top_sectors=5, per_sector=2, max_total=6):
    """尾盘抢筹 → 次日涨停预期。先选最强板块，再在板块内选「已启动、未封板、真金白银流入」的票；
    另设「全局资金龙头」通道（净流入 ≥5 亿且尾盘仍在拉），防龙头被判死在板块排名外。
    """
    snap = snapshot if snapshot is not None else scan_market_snapshot()
    if not snap:
        return []
    boards = [b for b in sector_board(snap) if b["plate"] not in _TAIL_BAN_PLATES]
    picked, out = set(), []
    board_of = {b["plate"]: b for b in boards}
    stars = sorted([x for x in snap if _tail_ok(x) and x["netin"] >= 5e8 and x["speed"] >= 0.3],
                   key=lambda x: -x["netin"])[:2]
    for x in stars:
        b = board_of.get(x["industry"]) or {"plate": x["industry"], "pct": 0.0, "netin": 0.0, "zt": 0}
        picked.add(x["symbol"])
        out.append(dict(x, score=round(min(100.0, 55 + x["netin"] / 1e8), 1), plate=b))
    for b in boards:
        if len(out) >= max_total:
            break
        cand = []
        for x in snap:
            if x["industry"] != b["plate"] or not _tail_ok(x):
                continue
            s = (35 * min(1.0, x["netin_pct"] / 12.0)
                 + 25 * min(1.0, x["netin"] / 6e8)
                 + 20 * min(1.0, x["speed"] / 1.5)
                 + 10 * min(1.0, x["amt"] / 40e8)
                 + 10 * min(1.0, b["pct"] / 6.0))
            cand.append((s, x))
        cand.sort(key=lambda t: -t[0])
        for s, x in cand[:per_sector]:
            if x["symbol"] in picked:
                continue
            picked.add(x["symbol"])
            out.append(dict(x, score=round(s, 1), plate=b))
    return out[:max_total]


def tail_thesis(x):
    """尾盘抢筹票的「为什么是它」一句话（报告与工作台共用同一句口径）。"""
    b = x["plate"]
    return (f"{b['plate']}今日{b['pct']:+.2f}%（板块主力净流入{b['netin']/1e8:+.1f}亿，"
            f"涨停{b['zt']}家）；个股主力净流入{x['netin']/1e8:+.2f}亿（占比{x['netin_pct']:.1f}%）、"
            f"尾盘涨速{x['speed']:+.2f}%、换手{x['turnover']:.1f}% → 尾盘承接充分，博次日涨停")
