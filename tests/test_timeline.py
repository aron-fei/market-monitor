#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确认台卡片「当日分时 + 5 日线」用例（2026-12-16）。

盯的是三条最容易搞错的不变量：
    1. 今日那根日 K 不能进 5 日线计算（盘中它是实时价，等于拿现价算基准，循环论证）；
    2. 「站上 5 日线」等价于「现价 > 前 4 日收盘均值」，边界相等也算站上；
    3. 均价按累计额/累计量还原，不能拿分时价均值糊弄。

跑法：.venv/bin/python3 -m pytest tests/test_timeline.py -q
"""
from __future__ import annotations

import pytest

import timeline

SEC = "sz000001"


def _fake_minute(price, prev_close=11.9, name="测试股"):
    qt = [""] * 80
    qt[1] = name
    qt[3] = str(price)
    qt[4] = str(prev_close)
    qt[5] = "12.00"
    qt[33] = "12.50"
    qt[34] = "10.80"
    qt[37] = "12345.0"      # 成交额（万元）
    qt[38] = "6.66"
    qt[49] = "1.23"
    rows = ["0930 12.00 100 120000.00",
            "0931 11.00 200 230000.00"]
    return {"data": {"date": "20261216", "data": rows}, "qt": {SEC: qt}}


def _k(day, close):
    return [day, "", str(close), "", "", "", {}, "", "", ""]


@pytest.fixture()
def patched(monkeypatch):
    monkeypatch.setattr(timeline, "_CACHE", {})

    def setup(price, day_rows, **kw):
        monkeypatch.setattr(timeline, "_minute", lambda sec: _fake_minute(price, **kw))
        monkeypatch.setattr(timeline, "_day_k", lambda sec, n=14: day_rows)
    return setup


# 5 个历史交易日 9/10/11/12/13 + 今日 20（今日必须被剔除）
HIST = [_k("2026-12-09", 9), _k("2026-12-10", 10), _k("2026-12-11", 11),
        _k("2026-12-12", 12), _k("2026-12-13", 13), _k("2026-12-16", 20)]


def test_today_bar_excluded_from_ma5(patched):
    patched(12.0, HIST)
    d = timeline.build("000001.SZ")
    assert d["ma5_line"] == pytest.approx(11.5)   # 前 4 日 10/11/12/13
    assert d["ma5_prev"] == pytest.approx(11.0)   # 昨收时的 MA5（含 12-13 那根）
    assert d["above_ma5"] is True
    assert d["gap_ma5"] == pytest.approx(4.35, abs=0.02)


def test_below_ma5_is_flagged(patched):
    patched(10.5, HIST)
    d = timeline.build("000001.SZ")
    assert d["ma5_line"] == pytest.approx(11.5)
    assert d["above_ma5"] is False
    assert d["gap_ma5"] < 0


def test_equal_to_ma5_counts_as_above(patched):
    patched(11.5, HIST)
    assert timeline.build("000001.SZ")["above_ma5"] is True


def test_avg_uses_cumulative_amount(patched):
    # 累计 200 手 / 230000 元 → 均价 11.5，不是 (12+11)/2
    patched(11.0, HIST)
    d = timeline.build("000001.SZ")
    assert d["avg"] == pytest.approx(11.5)
    assert d["points"][-1] == ["0931", 11.0, 11.5]
    assert d["trend"] == "down"                     # 现价在均价下方
    assert d["vols"] == [100, 100]                   # 每分钟量是增量，不是累计
