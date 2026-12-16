# -*- coding: utf-8 -*-
"""回封次数闸 / 天量换手闸 / 炸板次数口径（2026-12-16 实盘教训）。

当天两次实盘撞出来的结论：
· 中京电子 002579 11:15 首封 → 11:21 炸 → 11:22 秒回封拿到 80.5「可打」
  → 11:27 二次炸板，全天没再回封。回封这一秒的盘口是漂亮的，但它已经是补丁。
· 兆威机电 003021 10:12–11:16 破板 64 分钟，快照仍报"零炸板"，
  于是进不了「等回封」，反被按封单薄判「放弃」。
"""
import json

import pulse
import zt_events


def _row(**kw):
    r = {"code": "002579", "name": "中京电子", "price": 16.25, "zt_price": 16.25,
         "pct": 10.0, "amount_yi": 26.45, "mv_yi": 91.5, "bid1_vol": 50000}
    r.update(kw)
    return r


def _pv(**kw):
    p = {"score": 75.0, "theme_zt": 3, "reason": "智能驾驶 4 家涨停"}
    p.update(kw)
    return p


def test_second_seal_never_marked_buyable():
    """第 2 次及以后的封板：分数够也只能到「观察」。"""
    r = _row()
    res = zt_events.review("002579", {"002579": r}, {"002579": r}, {"002579": _pv()},
                           {}, "reseal", first_thick=0.80, reopen_secs=60, reopen_n=1)
    assert res["score"] >= 70
    assert res["verdict"] == "观察"
    assert res["passed"] is True          # 仍要提示，只是不给买入信号
    assert "第2次封板" in res["adjust"]


def test_first_seal_still_buyable_when_clean():
    """首次封板、换手正常、分数过线 → 该给「可打」，闸门不能误伤。"""
    r = _row(amount_yi=5.0, mv_yi=100.0, bid1_vol=90000)
    res = zt_events.review("002579", {"002579": r}, {"002579": r}, {"002579": _pv()},
                           {}, "first_seal", first_thick=0.0, reopen_secs=0, reopen_n=0)
    assert res["verdict"] == "可打"


def test_heavy_turnover_blocks_buyable():
    """成交额/流通市值 ≥30%（天量换手）→ 即使首次封板也不判可打。"""
    r = _row(amount_yi=32.0, mv_yi=91.5)
    res = zt_events.review("002579", {"002579": r}, {"002579": r}, {"002579": _pv()},
                           {}, "first_seal", first_thick=0.0, reopen_secs=0, reopen_n=0)
    assert res["verdict"] == "观察"
    assert "天量换手" in res["adjust"]


def test_mid_turnover_only_deducts():
    """25%~30% 之间只扣分，不封杀。"""
    r = _row(amount_yi=24.0, mv_yi=91.5)     # ≈26.2%
    res = zt_events.review("002579", {"002579": r}, {"002579": r},
                           {"002579": _pv(score=90.0)}, {},
                           "first_seal", first_thick=0.0, reopen_secs=0, reopen_n=0)
    assert "换手偏高" in res["adjust"]
    assert res["score"] < 90.0


def test_zb_counts_from_event_stream(tmp_path):
    """事件流里的 reopen 逐次累计，快照写成 0 也不影响。"""
    day = "2026-12-16"
    ev = {"day": day, "events": [
        {"code": "003021", "ts": "09:16:52", "kind": "first_seal"},
        {"code": "003021", "ts": "09:20:33", "kind": "reopen"},   # 竞价撤单，不算炸板
        {"code": "003021", "ts": "09:32:04", "kind": "reseal"},
        {"code": "003021", "ts": "10:12:39", "kind": "reopen"},   # 真破板
        {"code": "003021", "ts": "11:16:55", "kind": "reseal"},
        {"code": "003021", "ts": "13:05:00", "kind": "reopen"},
        {"code": "002579", "ts": "11:21:36", "kind": "reopen"},
    ]}
    (tmp_path / f"zt_events_{day}.json").write_text(
        json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    got = pulse.load_zb_from_events(day=day, data_dir=str(tmp_path))
    assert got == {"003021": 2, "002579": 1}


def test_single_tick_blip_is_not_a_break(tmp_path):
    """价格某一跳落到涨停价下方 1 分、30 秒就回来 —— 不算炸板。

    今天 43 段破板里有 15 段只有 30~31 秒。全算进来，可打通道会被噪声堵死。
    """
    day = "2026-12-16"
    ev = {"day": day, "events": [
        {"code": "002465", "ts": "09:40:00", "kind": "first_seal"},
        {"code": "002465", "ts": "10:20:00", "kind": "reopen"},
        {"code": "002465", "ts": "10:20:30", "kind": "reseal"},    # 30 秒，剔掉
        {"code": "003021", "ts": "10:12:39", "kind": "reopen"},
        {"code": "003021", "ts": "11:16:55", "kind": "reseal"},    # 3856 秒，算
    ]}
    (tmp_path / f"zt_events_{day}.json").write_text(
        json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    got = pulse.load_zb_from_events(day=day, data_dir=str(tmp_path))
    assert "002465" not in got
    assert got["003021"] == 1


def test_auction_reopen_noise_is_ignored(tmp_path):
    """竞价里挂涨停又撤单会被记成 reopen，不能算炸板。

    2026-12-16 当天 124 条 reopen 里 63 条是这种噪声。若照收，
    29 只涨停股有 16 只被打成「等回封」，「可打」通道直接归零。
    """
    day = "2026-12-16"
    ev = {"day": day, "events": [
        {"code": "600877", "ts": "09:16:52", "kind": "first_seal"},
        {"code": "600877", "ts": "09:25:15", "kind": "reopen"},
        {"code": "600877", "ts": "09:51:25", "kind": "reseal"},
    ]}
    (tmp_path / f"zt_events_{day}.json").write_text(
        json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    assert pulse.load_zb_from_events(day=day, data_dir=str(tmp_path)) == {}


def test_zb_override_makes_sealed_stock_marked_reseal():
    """快照说零炸板、事件流说炸过 → 现在已封回来，必须判「回封」而不是「放弃」或「等回封」。"""
    rows = [{"code": "003021", "name": "兆威机电", "lianban": 1, "zb_times": 0,
             "price": 109.87, "first_time": "093100", "industry": "汽车零部件",
             "fund_yi": 0.5, "amount_yi": 19.87}]
    snap = {"zt_pool_all": rows}

    orig = pulse.load_zb_from_events
    pulse.load_zb_from_events = lambda day=None, data_dir=None: {"003021": 1}
    try:
        out = pulse.build(snap, [])
    finally:
        pulse.load_zb_from_events = orig

    item = out["items"][0]
    assert item["zb_times"] == 1
    assert item["verdict"] == "回封"
    assert "炸1次" in item["reason"] and "已回封" in item["reason"]


def test_counts_use_full_set_not_truncated_page():
    """档位计数必须按全集算：被 top 截断掉的那几只也要计入。"""
    rows = []
    for i in range(14):
        code = f"60{i:04d}"
        row = {"code": code, "name": f"票{i}", "lianban": 1, "zb_times": 0,
               "price": 10.0, "first_time": "093000", "industry": "未分类",
               "fund_yi": 2.0, "amount_yi": 10.0}
        if i in (12, 13):          # 排在最后的这两只才是「回封」
            row["zb_times"] = 1
            row["fund_yi"] = 0.01  # 封单薄 → 分数低 → 必然被截断掉
        rows.append(row)

    out = pulse.build({"zt_pool_all": rows}, [], top=12)
    assert len(out["items"]) == 12
    assert out["items_total"] == 14
    assert out["counts"]["回封"] == 2
    assert sum(out["counts"].values()) == 14


# ---------------- 分时反查（E 项，2026-12-16） ----------------
class _FakeMD:
    def __init__(self, rows):
        self._rows = rows

    def snapshot(self):
        return {"zt_pool_all": self._rows}


class _FakeTL:
    """假分时模块：points 是 (时间, 价, 均价) 三元组。"""

    def __init__(self, prev, points):
        self._prev = prev
        self._points = points

    def build(self, code):
        return {"prev_close": self._prev, "points": self._points}


def test_reconcile_fills_missed_break(tmp_path):
    """事件流一次 reopen 都没有、但分时在 10:12–10:16 一直低于涨停价 → 必须补记。"""
    import zt_events
    rows = [{"code": "003021", "name": "兆威机电"}]
    pts = [["1000", 10.99, 10.5], ["1011", 10.99, 10.6], ["1012", 10.60, 10.6],
           ["1013", 10.55, 10.6], ["1016", 10.71, 10.6], ["1017", 10.99, 10.7]]
    n = zt_events.reconcile(_FakeMD(rows), day="2026-12-16", data_dir=str(tmp_path),
                            timeline_mod=_FakeTL(10.0, pts))
    assert n == 1
    ev = json.loads((tmp_path / "zt_events_2026-12-16.json").read_text(encoding="utf-8"))
    kinds = [e["kind"] for e in ev["events"]]
    assert kinds.count("reopen") == 1 and kinds.count("reseal") == 1
    assert ev["events"][0]["src"] == "reconcile"


def test_reconcile_ignores_single_minute_dip(tmp_path):
    """只掉一分钟（整点抖动/单跳）不算破板。"""
    import zt_events
    rows = [{"code": "002045", "name": "国光电器"}]
    pts = [["1000", 11.13, 11.0], ["1011", 11.10, 11.0], ["1012", 11.13, 11.0]]
    n = zt_events.reconcile(_FakeMD(rows), day="2026-12-16", data_dir=str(tmp_path),
                            timeline_mod=_FakeTL(10.12, pts))
    assert n == 0
    assert not (tmp_path / "zt_events_2026-12-16.json").exists()


def test_reconcile_skips_codes_already_having_break(tmp_path):
    """事件流已经记过 reopen 的票不再重复补，避免双计数。"""
    import zt_events
    rows = [{"code": "003021", "name": "兆威机电"}]
    (tmp_path / "zt_events_2026-12-16.json").write_text(json.dumps(
        {"day": "2026-12-16", "events": [{"code": "003021", "kind": "reopen",
                                          "ts": "10:12:00"}]}, ensure_ascii=False),
        encoding="utf-8")
    pts = [["1012", 10.5, 10.6], ["1013", 10.4, 10.6], ["1016", 10.99, 10.7]]
    n = zt_events.reconcile(_FakeMD(rows), day="2026-12-16", data_dir=str(tmp_path),
                            timeline_mod=_FakeTL(10.0, pts))
    assert n == 0
