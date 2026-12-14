"""盯盘页「大盘 · 板块资金」用例（2026-12-12）。

不依赖外网：把两个取数函数替换成假数据，只验组装逻辑与容错——
指数取不到时不许整块 500，板块取不到时另一侧仍要出。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app


def _fake_index():
    return [{"code": "sh000001", "name": "上证指数", "price": 3600.0, "pct": 0.8,
             "amount_yi": 8000, "open_gap": -0.2, "pos": 0.8, "tag": "低开走强"}]


import pytest


@pytest.fixture(autouse=True)
def _clear_pan_cache():
    """指数/板块块缓存是模块级的，用例之间必须清，否则假数据会被上一例的真实缓存挡住。"""
    app._PAN_IDX_CACHE.update({"at": 0.0, "rows": None})
    app._PAN_SEC_CACHE.clear()
    yield
    app._PAN_IDX_CACHE.update({"at": 0.0, "rows": None})
    app._PAN_SEC_CACHE.clear()


def _fake_rank(kind, n_top=6, n_bot=5):
    return {"top": [{"name": "电力", "pct": 1.5, "net_yi": 12.3, "lead": "华电"}],
            "bottom": [{"name": "半导体", "pct": -2.1, "net_yi": -9.9, "lead": "某股"}],
            "total": 2}


def test_pan_build_shape(monkeypatch):
    monkeypatch.setattr(app, "_pan_index_rows", _fake_index)
    monkeypatch.setattr(app, "_pan_sector_rank", _fake_rank)
    d = app._pan_build()
    assert d["index"][0]["tag"] == "低开走强"
    assert d["sector"]["hy"]["total"] == 2
    assert d["sector"]["gn"]["bottom"][0]["name"] == "半导体"
    assert "ts" in d


def test_pan_build_index_fail_keeps_sector(monkeypatch):
    def boom():
        raise RuntimeError("sina down")
    monkeypatch.setattr(app, "_pan_index_rows", boom)
    monkeypatch.setattr(app, "_pan_sector_rank", _fake_rank)
    d = app._pan_build()
    assert d["index"] == [] and "sina down" in d["index_err"]
    assert d["sector"]["hy"]["top"][0]["name"] == "电力"


def test_pan_build_sector_fail_isolated(monkeypatch):
    def boom(kind, n_top=6, n_bot=5):
        raise RuntimeError("ths down")
    monkeypatch.setattr(app, "_pan_index_rows", _fake_index)
    monkeypatch.setattr(app, "_pan_sector_rank", boom)
    d = app._pan_build()
    assert d["index"], "指数不受板块失败影响"
    for k in ("hy", "gn"):
        assert d["sector"][k]["top"] == [] and "ths down" in d["sector"][k]["err"]


def test_pan_hist_dedupe_per_minute(tmp_path, monkeypatch):
    """同分钟多次采样只留一个点：前端轮询 + worker 撞在同一分钟不能画出锯齿。"""
    monkeypatch.setattr(app, "datetime", __import__("datetime").datetime)
    app._PAN_HIST.clear()
    app._PAN_HIST_DAY["d"] = ""
    rows = [{"code": "sh000001", "price": 3600.0}]
    app._pan_hist_push(rows)
    rows[0]["price"] = 3601.5
    app._pan_hist_push(rows)          # 同一分钟：覆盖，不追加
    assert len(app._PAN_HIST["sh000001"]) == 1
    assert app._PAN_HIST["sh000001"][0][1] == 3601.5
    app._PAN_HIST.clear()
    app._PAN_HIST_DAY["d"] = ""
