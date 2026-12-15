#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""竞价关注池「预期门槛 → 弹提示」用例（2026-12-15）。

盯的是三条不变量：
    1. 竞价涨幅达到 expect_pct 就 beat=True，差 0.01% 也不行；
    2. 一天一票只弹一次（同一票第二轮不再重复追加）；
    3. 非交易时段（idle）不判 beat、不弹 —— 盘后的"竞价涨幅"是收盘涨幅，不是竞价。

跑法：.venv/bin/python3 -m pytest tests/test_auction_expect.py -q
"""
from __future__ import annotations

import json

import pytest

import auction_watch as aw


@pytest.fixture()
def box(tmp_path, monkeypatch):
    """把 live / alerts 全部重定向到临时目录，绝不碰真数据。"""
    live = tmp_path / "auction_live.json"
    monkeypatch.setattr(aw, "LIVE_FILE", live)
    monkeypatch.setattr(aw, "_alert_path", lambda day: tmp_path / ("auction_alerted_%s.json" % day))
    return tmp_path


def _rows(monkeypatch, quotes, phase="auction"):
    def fake_quote(code):
        pct, price, prev, limit = quotes[code]
        return {"name": code, "price": price, "limit": limit, "prev": prev, "pct": pct,
                "vol": 0, "amt": 0}
    monkeypatch.setattr(aw, "quote", fake_quote)
    return aw.snapshot(aw.load_watch(), phase)


def _by(rows, code):
    return next(r for r in rows if str(r["code"]) == code)


def test_beat_when_pct_reaches_expect(monkeypatch, box):
    # 002467 门槛 +3.0%，给 +3.05% 必须算达成
    rows = _rows(monkeypatch, {"002467": (3.05, 6.34, 6.15, 6.77)})
    r = _by(rows, "002467")
    assert r["expect_pct"] == 3.0
    assert r["beat"] is True
    assert r["tag"] == "抱团主线"


def test_miss_when_pct_below_expect(monkeypatch, box):
    # +1.5% 不到 +3% 门槛
    rows = _rows(monkeypatch, {"002467": (1.5, 6.24, 6.15, 6.77)})
    assert _by(rows, "002467")["beat"] is False


def test_weak_core_turning_strong(monkeypatch, box):
    # 九阳预期继续弱，但今天高开 +3.2% 属于"转强"，要弹
    rows = _rows(monkeypatch, {"002242": (3.2, 35.69, 34.58, 38.04)})
    assert _by(rows, "002242")["beat"] is True


def test_idle_never_beats_nor_alerts(monkeypatch, box):
    rows = _rows(monkeypatch, {"002467": (3.05, 6.34, 6.15, 6.77)})
    alerts = aw.collect_alerts(rows, "idle")
    assert alerts == []
    # 9:30-9:35 开盘验证窗口的价格不是竞价价，同样不弹
    assert aw.collect_alerts(rows, "open") == []


def test_alert_once_per_code_per_day(monkeypatch, box):
    rows = _rows(monkeypatch, {"002467": (3.5, 6.37, 6.15, 6.77)})
    first = aw.collect_alerts(rows, "auction")
    assert [a["code"] for a in first] == ["002467"]

    second = aw.collect_alerts(rows, "auction")  # 下一轮同一只票还在门槛上
    assert len(second) == 1, "同一票当天只能弹一次"

    p = aw._alert_path(aw.datetime.now().strftime("%Y-%m-%d"))
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert len(saved["alerts"]) == 1


def test_alerts_survive_idle_overwrite(monkeypatch, box):
    rows = _rows(monkeypatch, {"002268": (1.2, 23.58, 23.30, 25.63)})
    aw.collect_alerts(rows, "auction")
    # 9:36 之后收工再写一次（idle），当天弹过的记录不能丢
    kept = aw.collect_alerts(rows, "idle")
    assert [a["code"] for a in kept] == ["002268"]


def test_top_list_stock_gets_expect_merged(box):
    # 600877 同时在 TOP10 与关注池：保留 TOP10 数据，但要带上预期门槛
    w = {str(s["code"]): s for s in aw.load_watch()}
    assert w["600877"]["src"] == "top"
    assert w["600877"]["expect_pct"] == 4.0


# ---- 2026-12-16 追加：向下破位门槛 expect_down ----


def test_break_down_fires_below_line(monkeypatch, box):
    # 燕东微破位线 -5.0%，给 -5.2% 算破位，同时向上门槛必须仍判"未达"
    rows = _rows(monkeypatch, {"688172": (-5.2, 49.82, 52.55, 63.06)})
    r = _by(rows, "688172")
    assert r["expect_down"] == -5.0
    assert r["break_down"] is True
    assert r["beat"] is False


def test_break_down_not_fired_above_line(monkeypatch, box):
    rows = _rows(monkeypatch, {"688172": (-1.0, 52.02, 52.55, 63.06)})
    r = _by(rows, "688172")
    assert r["break_down"] is False
    assert r["beat"] is False


def test_two_directions_alert_separately(monkeypatch, box):
    # 竞价里价格会来回摆：先破位再拉过门槛，两个方向都要留痕，不能互相吞掉
    down = _rows(monkeypatch, {"688313": (-4.3, 86.69, 90.58, 108.70)})
    first = aw.collect_alerts(down, "auction")
    assert [(a["code"], a["dir"]) for a in first] == [("688313", "down")]

    up = _rows(monkeypatch, {"688313": (4.2, 94.38, 90.58, 108.70)})
    second = aw.collect_alerts(up, "auction")
    assert sorted((a["code"], a["dir"]) for a in second) == [("688313", "down"), ("688313", "up")]


def test_same_direction_not_repeated(monkeypatch, box):
    rows = _rows(monkeypatch, {"688825": (-2.4, 39.11, 40.07, 48.08)})
    assert len(aw.collect_alerts(rows, "auction")) == 1
    assert len(aw.collect_alerts(rows, "auction")) == 1


def test_idle_never_breaks_down(monkeypatch, box):
    rows = _rows(monkeypatch, {"688825": (-2.4, 39.11, 40.07, 48.08)}, phase="idle")
    assert _by(rows, "688825")["break_down"] is None
    assert aw.collect_alerts(rows, "idle") == []


def test_kcb_new_five_in_pool(box):
    # 2026-12-16 补进来的科创50 新调入五只：都在池里，且两头门槛都写死了
    w = {str(s["code"]): s for s in aw.load_watch()}
    for code in ("688825", "688172", "688200", "688313", "688783"):
        assert code in w, code
        assert w[code]["src"] == "extra"
        assert w[code]["expect_pct"] > 0, code
        assert w[code]["expect_down"] < 0, code
        assert w[code]["prev_amt"] > 0, code

