# -*- coding: utf-8 -*-
"""资金流降级层（东财 push2 被封 → 新浪 / 同花顺）用例。

2026-12-16 复盘发现三、四节整段「数据缺失」，根因是 push2 /api 对本机出口 IP 封禁。
这里只测降级逻辑本身，不打网络。
"""
import fund_flow_src as ff
import market_review as mr


def test_yi_units():
    assert ff._yi("4.35亿") == 4.35
    assert ff._yi("-2126.20万") == -0.2126
    assert ff._yi("7127.38万") == 0.7127
    assert ff._yi("-") == 0.0
    assert ff._yi(None) == 0.0


def test_pct_strip():
    assert ff._pct("20.51%") == 20.51
    assert ff._num("-2.5%") == -2.5


def test_sector_falls_back_to_sina(monkeypatch):
    def boom():
        raise RuntimeError("push2 banned")

    monkeypatch.setattr(mr, "_sector_from_east", boom)
    monkeypatch.setattr(ff, "sector_flow_sina", lambda kind, num=100: [
        {"name": "电子器件", "pct": 0.81, "main_yi": 57.45, "lead": "华控赛格"},
        {"name": "机械行业", "pct": 1.36, "main_yi": 39.76, "lead": "*ST动力"},
        {"name": "纺织行业", "pct": -3.07, "main_yi": -43.07, "lead": "X"},
    ])
    out = mr.fetch_sector_flow()
    assert "_error" not in out
    assert out["in"][0]["name"] == "电子器件"
    assert out["out"][0]["name"] == "纺织行业"
    assert "新浪" in out["source"]


def test_stock_falls_back_to_ths(monkeypatch):
    def boom():
        raise RuntimeError("push2 banned")

    monkeypatch.setattr(mr, "_stock_from_east", boom)
    rows = [{"code": "300308", "name": "中际旭创", "close": 445.0, "pct": 6.41,
             "turnover": 5.0, "main_yi": 20.8, "main_pct": 10.1},
            {"code": "300508", "name": "维宏股份", "close": 54.96, "pct": 20.0,
             "turnover": 24.6, "main_yi": -2.0, "main_pct": -18.7}]
    monkeypatch.setattr(ff, "stock_flow_ths", lambda ak: rows)
    out = mr.fetch_stock_flow()
    assert "_error" not in out
    assert out["in_top"][0]["name"] == "中际旭创"
    # 可低吸清单必须排除涨停（pct>7）
    assert all(r["pct"] <= 7.0 for r in out["absorbable"])
    assert "同花顺" in out["source"]


def test_both_sources_down_degrades_softly(monkeypatch):
    def boom():
        raise RuntimeError("push2 banned")

    monkeypatch.setattr(mr, "_stock_from_east", boom)
    monkeypatch.setattr(ff, "stock_flow_ths", lambda ak: (_ for _ in ()).throw(RuntimeError("ths down")))
    out = mr.fetch_stock_flow()
    assert "_error" in out          # 降级但不能编数、不能崩
