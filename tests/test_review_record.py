# -*- coding: utf-8 -*-
"""时段建议落盘必须保留「昨板」高度（lianban）。

回归用例：2026-12-01 用户实测「早盘·强者恒强」全显示 1板，而实际 3-4 连板。
根因是 review.record() 的字段白名单漏了 lianban，回读时 default 成 1。
"""
import json

import review


def test_record_keeps_lianban(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "SUG_DIR", tmp_path)
    review.record("strong", [{
        "code": "000158", "name": "常山北明", "price": 18.48, "pct": 10.0,
        "lianban": 3, "score": 76.2, "action": "排队打板", "why": "已涨停封板",
        "gap": 2.1, "industry": "软件开发", "vol_ratio": 1.8,
    }])

    f = tmp_path / f"{__import__('datetime').date.today().isoformat()}.json"
    item = json.loads(f.read_text(encoding="utf-8"))["strong"][0]

    assert item["lianban"] == 3, "落盘丢了连板高度 → 回读会退化成 1板"
    assert item["gap"] == 2.1
    assert item["industry"] == "软件开发"


def test_record_missing_lianban_stays_none(tmp_path, monkeypatch):
    """源数据本身没有 lianban 时留空，不伪造 1。"""
    monkeypatch.setattr(review, "SUG_DIR", tmp_path)
    review.record("strong", [{"code": "000889", "name": "中嘉博创", "price": 5.2}])

    f = tmp_path / f"{__import__('datetime').date.today().isoformat()}.json"
    item = json.loads(f.read_text(encoding="utf-8"))["strong"][0]

    assert item["lianban"] is None
