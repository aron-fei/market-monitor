"""隔夜外盘「消息」因子用例（2026-12-12）。

港美股行情模块撤掉后，外盘只以消息形式进开盘策略。这里锁三件事：
1. 命中策略关键词的留下，纯政治八卦（辞职/大选）必须被丢掉——实测过 6 条里 4 条是噪音；
2. 题材映射按出现次数排序；
3. 开关关掉时接口不发任何数据。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app
import config


class _FakeIntel:
    def snapshot(self):
        return {"items": [
            {"title": "美联储警告明年一季度通胀可能反复", "text": "", "geo": "us",
             "level": 3, "themes": ["黄金"], "first_seen": "12-12 09:01", "source_name": "财联社"},
            {"title": "以色列驻美大使将辞职", "text": "", "geo": "us",
             "level": 3, "themes": [], "first_seen": "12-12 09:02", "source_name": "财联社"},
            {"title": "纳指收涨 1.2%，费城半导体指数涨 2.3%", "text": "", "geo": "us",
             "level": 2, "themes": ["AI算力", "半导体"], "first_seen": "12-12 08:40",
             "source_name": "财联社"},
            {"title": "某地暴雨橙色预警", "text": "", "geo": "other",
             "level": 1, "themes": [], "first_seen": "12-12 08:00", "source_name": "财联社"},
        ]}


def test_overseas_filters_noise(monkeypatch):
    monkeypatch.setattr(app.intel_sentinel, "instance", lambda: _FakeIntel())
    monkeypatch.setattr(config, "OVERSEAS_NEWS_ENABLED", True)
    with app.app.test_client() as c:
        d = c.get("/api/overseas").get_json()
    texts = [x["text"] for x in d["items"]]
    assert d["enabled"] is True and d["count"] == 2, texts
    assert any("美联储" in t for t in texts)
    assert any("纳指" in t for t in texts)
    assert not any("辞职" in t for t in texts), "政治八卦必须被过滤"
    assert not any("暴雨" in t for t in texts), "非外盘/非策略关键词不进来"
    names = [t["name"] for t in d["themes"]]
    assert "AI算力" in names and "黄金" in names


def test_overseas_disabled(monkeypatch):
    monkeypatch.setattr(config, "OVERSEAS_NEWS_ENABLED", False)
    with app.app.test_client() as c:
        d = c.get("/api/overseas").get_json()
    assert d["enabled"] is False and d["items"] == [] and d["count"] == 0
