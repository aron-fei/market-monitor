# -*- coding: utf-8 -*-
"""今日新高 + 消息→受益链条（2026-12-16 补齐别人复盘的两块）。

锁住三件事：
  1. 新高口径必须包含「盘中冲高但收盘翻绿」的票（别人复盘里就有这种），
     且必须真比前高更高，没有缓存就跳过，不用估算值。
  2. 消息归类不能靠宽词蒙：'组件/电池/医药/芯片/AI' 这类词只在标题出现时才算，
     否则「华菱线缆收购FPC」会被算成光伏催化。
  3. 盘中窗口与盘后窗口必须分开：盘中看「消息有没有被买单」，盘后看「今晚落在哪条线」。
"""
import json
from datetime import datetime

import pytest

import highs
import news_chain


# ---------------------------------------------------------------- 新高
def _write_cache(dirpath, code6, rows):
    p = dirpath / ("sh" + code6 + ".json")
    p.write_text(json.dumps({"ts": 0, "rows": rows}), encoding="utf-8")
    return p


def test_new_high_hit_and_hist(monkeypatch, tmp_path):
    monkeypatch.setattr(highs, "CACHE_DIR", tmp_path)
    _write_cache(tmp_path, "600001", [
        {"date": "2026-12-10", "high": 10.0}, {"date": "2026-12-11", "high": 12.0},
        {"date": "2026-12-12", "high": 11.0},
    ])
    rows = [{"code": "600001", "name": "测试股", "pct": 1.0, "high": 12.5,
             "prev_close": 11.0, "price": 11.2, "turnover": 5.0, "amount_yi": 9.0}]
    out = highs.scan(rows, "2026-12-16", min_pct=2.0)
    assert len(out) == 1
    x = out[0]
    assert x["prev_high"] == 12.0 and x["prev_high_date"] == "2026-12-11"
    assert x["hist_new"] is True           # 12.5 > 缓存全部最高 12.0
    assert x["pct"] == 1.0                 # 盘中冲高、收盘只涨 1% 也算


def test_no_new_high_when_below(monkeypatch, tmp_path):
    monkeypatch.setattr(highs, "CACHE_DIR", tmp_path)
    _write_cache(tmp_path, "600002", [{"date": "2026-12-11", "high": 20.0}])
    rows = [{"code": "600002", "name": "测试2", "pct": 9.0, "high": 19.9,
             "prev_close": 18.0, "amount_yi": 9.0}]
    assert highs.scan(rows, "2026-12-16") == []


def test_missing_cache_is_skipped_not_guessed(monkeypatch, tmp_path):
    monkeypatch.setattr(highs, "CACHE_DIR", tmp_path)
    rows = [{"code": "600003", "name": "新股", "pct": 20.0, "high": 30.0,
             "prev_close": 25.0, "amount_yi": 9.0}]
    assert highs.scan(rows, "2026-12-16") == []
    assert "无个股创" in highs.summary_line([])


# ---------------------------------------------------------------- 消息链条
def _items(intraday=True):
    day = "2026-12-16"
    return [
        {"title": "某公司人形机器人灵巧手实现量产", "summary": "",
         "time": "%s 10:20:00" % day, "url": "", "src": "em"},
        # 弱词陷阱：'组件' 只在摘要里 → 不能算光伏
        {"title": "华菱线缆：拟收购FPC公司控股权", "summary": "标的公司主营柔性组件",
         "time": "%s 11:00:00" % day, "url": "", "src": "em"},
        {"title": "美股光通信板块走强 光模块需求上修", "summary": "",
         "time": "%s 22:10:00" % day, "url": "", "src": "cls"},
        # 无时间 → 不进任何窗口
        {"title": "旧闻：机器人大会召开", "summary": "", "time": "",
         "url": "", "src": "ths"},
    ]


def test_build_splits_intraday_and_after(monkeypatch, tmp_path):
    monkeypatch.setattr(news_chain, "ARCHIVE", tmp_path)
    monkeypatch.setattr(news_chain, "_fetch_sources", lambda: _items(True))
    monkeypatch.setattr(news_chain, "_chain_members", lambda th, limit=6: [])
    res = news_chain.build("2026-12-16", [
        {"code": "002472", "name": "双环传动", "reason_ths": "人形机器人+减速器"}])
    assert res["meta"]["intraday_items"] == 2      # 10:20 / 11:00
    assert res["meta"]["after_items"] == 1         # 22:10
    th_intraday = {x["theme"]: x for x in res["intraday"]}
    assert "人形机器人" in th_intraday
    assert th_intraday["人形机器人"]["zt_n"] == 1   # 双环传动命中今天该主线
    assert th_intraday["人形机器人"]["traded"] is True
    assert "光伏新技术" not in th_intraday          # 弱词没在标题 → 不算
    assert res["after"][0]["theme"] == "光模块·CPO"
    assert res["after"][0]["traded"] is False       # 今天该主线没涨停


def test_archive_dedup_and_day_filter(monkeypatch, tmp_path):
    monkeypatch.setattr(news_chain, "ARCHIVE", tmp_path)
    items = [
        {"title": "A", "time": "2026-12-16 10:00:00"},
        {"title": "A", "time": "2026-12-16 10:00:00"},     # 重复
        {"title": "B", "time": "2026-12-15 10:00:00"},     # 非当日
    ]
    merged = news_chain.archive(items, "2026-12-16")
    assert [x["title"] for x in merged] == ["A"]
    again = news_chain.archive([{"title": "C", "time": "2026-12-16 14:00:00"}], "2026-12-16")
    assert {x["title"] for x in again} == {"A", "C"}       # 累积，不清空


def test_ascii_keyword_needs_word_boundary():
    # 'AI' 不能命中 'DAILY' / 'AIR'
    assert "人工智能" not in news_chain.match_themes("DAILY AIR report", title="DAILY AIR")
    assert "人工智能" in news_chain.match_themes("AI 大模型发布", title="AI 大模型发布")
