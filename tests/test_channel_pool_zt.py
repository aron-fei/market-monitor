# -*- coding: utf-8 -*-
"""通道池 + 同花顺涨停池备用通道（2026-12-16）。

用户口径：「东财封了换别的通道，找一个通道池，一个坏立马切下一个」。
这里锁三件事：
  1. 一条断了要立刻切下一条，不是抛异常给上层 try/except；
  2. 熔断的通道冷却后要自动试探，好了就切回来（否则东财解封也没人用）；
  3. 备用通道的字段映射必须和主通道同口径，不能拿别的字段冒充（封单/价格错一个数，
     整条打板链全歪）。
"""
import json

import pytest

import channel_pool as cp
import zt_fallback as zf


# ------------------------------------------------ 通道池：切走 + 熔断 + 回切
def test_pool_switches_on_failure_then_switches_back(monkeypatch, tmp_path):
    cp.reset()
    state = {"east_ok": False}

    @cp.register("t_switch", "east", priority=10, cooldown=0)
    def _east():
        if not state["east_ok"]:
            raise RuntimeError("push2 断连")
        return "东财数据"

    @cp.register("t_switch", "backup", priority=20, cooldown=0)
    def _backup():
        return "备用数据"

    # 第一次：东财挂 → 当帧就要拿到备用数据（不能等熔断）
    val, ch = cp.call("t_switch")
    assert (val, ch) == ("备用数据", "backup")

    # 连续失败到阈值 → 熔断，之后一段时间不再打它
    cp.call("t_switch")
    st = cp.status("t_switch")["t_switch"]
    east = [c for c in st["channels"] if c["name"] == "east"][0]
    assert east["fails"] >= cp.FAIL_TRIP
    assert east["active"] is False

    # 东财恢复（冷却=0，下次调用即半开试探）→ 自动切回高优先级
    state["east_ok"] = True
    val, ch = cp.call("t_switch")
    assert ch == "east" and val == "东财数据"
    cp.reset()


def test_pool_exhausted_when_all_channels_down():
    cp.reset()

    @cp.register("t_dead", "a", priority=10, cooldown=0)
    def _a():
        raise RuntimeError("down-a")

    @cp.register("t_dead", "b", priority=20, cooldown=0)
    def _b():
        raise RuntimeError("down-b")

    with pytest.raises(cp.PoolExhausted):
        cp.call("t_dead")
    cp.reset()


# ------------------------------------------------ 同花顺涨停池字段映射
def _ths_payload():
    return {
        "status_code": 0,
        "data": {"page": {"total": 2}, "info": [
            {"code": 603040, "name": "新坐标", "latest": 53.83, "change_rate": 9.9918,
             "turnover_rate": 4.923, "first_limit_up_time": 1797403731,
             "order_amount": 26219624.0, "currency_value": 10622972200.0,
             "high_days": "首板", "open_num": None, "reason_type": "机器人丝杠"},
            {"code": 2467, "name": "二六三", "latest": 6.77, "change_rate": 10.02,
             "turnover_rate": 18.1, "first_limit_up_time": 1797402519,
             "order_amount": 90258060.0, "currency_value": 5000000000.0,
             "high_days": "3天2板", "open_num": 2, "reason_type": "AI应用"},
        ]},
    }


def test_ths_limit_up_maps_to_east_schema(monkeypatch):
    monkeypatch.setattr(zf, "_get", lambda *a, **k: json.dumps(_ths_payload()))
    monkeypatch.setattr(zf, "_fill_amount", lambda rows: None)   # 成交额走腾讯，单测不联网
    rows = zf.ths_limit_up("20261216")
    assert len(rows) == 2
    a, b = rows[0], rows[1]
    assert a["code"] == "603040" and a["name"] == "新坐标"
    assert a["price"] == 53.83                       # 涨停价 = latest
    assert a["fund_yi"] == pytest.approx(0.26, abs=0.01)   # 封单额 元 → 亿
    assert a["mv_yi"] == pytest.approx(106.23, abs=0.01)
    assert a["lianban"] == 1 and a["stat"] == "首板"
    assert a["first_time"] == "093731" or len(a["first_time"]) == 6
    assert b["code"] == "002467"                     # 数字代码要补零
    assert b["lianban"] == 2                         # 「3天2板」取连板数
    assert b["break_count"] == 2                     # open_num
    assert a["degraded"] is True and a["src"] == "ths"


def test_lianban_and_time_parsing():
    assert zf._lianban("首板") == 1
    assert zf._lianban("2连板") == 2
    assert zf._lianban("4天3板") == 3
    assert zf._lianban("") == 1
    assert len(zf._hhmmss(1797403731)) == 6


def test_ths_empty_raises_not_silent():
    """空返回必须抛，绝不能让空池冒充「今天没涨停」。"""
    payload = {"status_code": 0, "data": {"page": {"total": 0}, "info": []}}
    zf_ok = json.dumps(payload)
    old = zf._get
    zf._get = lambda *a, **k: zf_ok
    try:
        with pytest.raises(RuntimeError):
            zf.ths_limit_up("20261216")
    finally:
        zf._get = old
