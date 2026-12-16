# -*- coding: utf-8 -*-
"""盯盘清单买点不得模板化（2026-12-16 复盘自查发现）。"""
import market_review as mr


def _mk(hard=False, prem=0.44, pct=2.0, turnover=8.0):
    lhb = {"netbuy_top": [{"code": "000001", "name": "测试股", "netbuy": 8e7,
                           "turnover": turnover, "read": "机构买入", "pct": pct}]}
    zt = {"prev_zt_avg_pct": prem, "ladders": {}, "max_board": 0}
    focus = {"asof": "2026-12-17", "stage": "退潮", "hard_block": hard,
             "cap": 10, "max_picks": 0, "focus": []}
    plan = mr.build_battle_plan("2026-12-16", "2026-12-17", {}, lhb, {}, {}, zt, [], focus)
    return plan["picks"][0]["plan"]


def test_hard_block_no_buy():
    assert "只观察不开仓" in _mk(hard=True, pct=3.0)


def test_crash_no_catch_knife():
    assert "不接飞刀" in _mk(hard=False, pct=-9.88, prem=5.0)


def test_weak_premium_no_low_buy():
    assert "只看不买" in _mk(hard=False, pct=2.0, prem=0.44)


def test_normal_market_keeps_plan():
    assert "可轻仓低吸" in _mk(hard=False, pct=2.0, prem=3.0)
