"""进化环 (evo.py) 用例：留痕幂等 / 次日结算 / 阈值扫描 / 漏报解剖 / 不改参数。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import evo


def _setup(tmp_path):
    evo.DATA = str(tmp_path)
    evo.EVENTS = str(tmp_path / "signal_events.jsonl")
    evo.REPORT = str(tmp_path / "evo_report.json")
    evo.PARAMS = str(tmp_path / "evo_params.json")
    return tmp_path


def _day(tmp_path, date, rows):
    return evo.save_day_snapshot(date, [
        {"code": c, "name": n, "pct": p, "price": pr, "high": pr * 1.01}
        for c, n, p, pr in rows])


def _tracker(date="20260105"):
    t = evo.DashTracker()
    t._date = date
    return t


def test_tracker_keeps_peak_and_flush_idempotent(tmp_path):
    _setup(tmp_path)
    t = _tracker()
    t.note("600000", "浦发银行", 50.0, "启动", {"pos": 0.5}, 3.0, 0.3, 1767000000)
    t.note("600000", "浦发银行", 78.0, "临界", {"pos": 0.9}, 7.2, 0.72, 1767000060, emitted=True)
    t.note("600000", "浦发银行", 60.0, "加速", {"pos": 0.6}, 5.0, 0.5, 1767000120)
    assert t.flush() == 1
    rows = evo.load_events()
    assert len(rows) == 1
    assert rows[0]["score"] == 78.0
    assert rows[0]["tier"] == "临界"
    assert rows[0]["emitted"] is True
    assert rows[0]["hits"] == 3
    # 再 flush 一次不应重复
    t2 = _tracker()
    t2.note("600000", "浦发银行", 70.0, "加速", {"pos": 0.7}, 6.0, 0.6, 1767000180)
    t2.flush()
    assert len(evo.load_events()) == 1


def test_settle_fills_next_day_return(tmp_path):
    _setup(tmp_path)
    _day(tmp_path, "20260105", [("600000", "浦发", 7.0, 10.70)])
    _day(tmp_path, "20260106", [("600000", "浦发", 3.0, 11.10)])
    t = _tracker("20260105")
    t.note("600000", "浦发", 76.0, "临界", {"pos": 0.9}, 7.0, 0.70, 1767000000)
    t.flush()
    st = evo.settle()
    assert st["settled"] == 1
    e = evo.load_events()[0]
    assert e["next"]["date"] == "20260106"
    assert e["next"]["close_ret"] > 0
    # 幂等：再跑不重复结算
    assert evo.settle()["settled"] == 1


def test_sweep_curve_monotonic(tmp_path):
    _setup(tmp_path)
    rows = [("600000", "A", 9.9, 11.0), ("600001", "B", 5.0, 10.5),
            ("600002", "C", 2.0, 10.2)]
    _day(tmp_path, "20260105", rows)
    _day(tmp_path, "20260106", [("600000", "A", 10.0, 12.1),
                                ("600001", "B", 1.0, 10.6),
                                ("600002", "C", -2.0, 10.0)])
    t = _tracker("20260105")
    t.note("600000", "A", 82.0, "临界", {"pos": 0.95}, 9.9, 0.99, 1767000000)
    t.note("600001", "B", 55.0, "加速", {"pos": 0.6}, 5.0, 0.5, 1767000060)
    t.flush()
    evo.settle()
    s = evo.sweep("DASH_TIER_HOT")
    assert s["param"] == "DASH_TIER_HOT"
    assert s["curve"], "应有扫描曲线"
    ns = [c["n"] for c in s["curve"]]
    assert ns == sorted(ns, reverse=True), "阈值越高命中数应越少"
    low, high = s["curve"][0], s["curve"][-1]
    assert low["recall"] >= high["recall"], "阈值低召回高"


def test_miss_audit_finds_limit_up_without_event(tmp_path):
    _setup(tmp_path)
    _day(tmp_path, "20260105", [("600000", "有信号", 9.9, 11.0),
                                ("600003", "漏掉的", 10.0, 11.0)])
    t = _tracker("20260105")
    t.note("600000", "有信号", 80.0, "临界", {"pos": 0.9}, 9.9, 0.99, 1767000000)
    t.flush()
    ma = evo.miss_audit("20260105")
    assert ma["covered"] == 1
    assert ma["missed_total"] == 1
    assert ma["missed"][0]["code"] == "600003"


def test_report_marks_insufficient_sample(tmp_path):
    _setup(tmp_path)
    _day(tmp_path, "20260105", [("600000", "A", 9.9, 11.0)])
    t = _tracker("20260105")
    t.note("600000", "A", 80.0, "临界", {"pos": 0.9}, 9.9, 0.99, 1767000000)
    t.flush()
    rep = evo.build_report()
    assert rep["events"] == 1
    assert all(a["verdict"] == "样本不足" for a in rep["advice"])
    assert os.path.exists(evo.REPORT)
    assert "样本不足" in evo.markdown(rep)


def test_never_writes_config_values(tmp_path):
    _setup(tmp_path)
    before = config.DASH_TIER_HOT
    _day(tmp_path, "20260105", [("600000", "A", 9.9, 11.0)])
    t = _tracker("20260105")
    t.note("600000", "A", 80.0, "临界", {"pos": 0.9}, 9.9, 0.99, 1767000000)
    t.flush()
    evo.build_report()
    assert config.DASH_TIER_HOT == before
