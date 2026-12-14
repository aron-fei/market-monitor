# -*- coding: utf-8 -*-
"""排单打板监控 · 单元测试（2026-12-01）

覆盖：①evaluate_pressure 四类抛压规则（炸板/封单衰减/封单过弱/卖一积压）
     ②封板首板的底部层过滤 _zt_filter_by_bottom
     ③BoardWatch 的 add/cancel/snapshot/持久化（不依赖网络）
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import board_watch  # noqa: E402
import bottom_surge  # noqa: E402
import config  # noqa: E402


def _q(price=10.00, b1p=10.00, b1v=50000, s1v=0, mv=306.0):
    """构造封板快照：默认 10 元涨停、封单 5万手=0.5亿、流通市值 306 亿（万科级）。"""
    return {"price": price, "buy1_price": b1p, "buy1_vol_shou": b1v,
            "sell1_price": b1p if b1v else 0.0, "sell1_vol_shou": s1v,
            "mv_yi": mv}


ORDER = {"code": "000002", "name": "万  科Ａ", "zt_price": 10.00}


class TestPressure(unittest.TestCase):
    def test_healthy(self):
        alerts, peak, sc = board_watch.evaluate_pressure(ORDER, _q(b1v=800000), 0.0)
        self.assertEqual(alerts, [])
        self.assertFalse(sc)
        self.assertAlmostEqual(peak, 8.0, places=1)   # 80万手×100股×10元 = 8 亿

    def test_broken(self):
        alerts, _p, sc = board_watch.evaluate_pressure(
            ORDER, _q(price=9.97, b1p=9.99), 8.0)
        self.assertTrue(any(r == "zt_broken" for r, _t, _c in alerts))
        self.assertTrue(sc)
        self.assertTrue(all(c for _r, _t, c in alerts), "炸板必须 critical")

    def test_seal_drop(self):
        # 峰值 8 亿 → 封单降到 2 亿（回落 75%）→ seal_drop
        alerts, _p, sc = board_watch.evaluate_pressure(
            ORDER, _q(b1v=20000), 8.0)
        self.assertTrue(any(r == "seal_drop" for r, _t, _c in alerts))
        self.assertTrue(sc)

    def test_seal_weak(self):
        alerts, _p, sc = board_watch.evaluate_pressure(
            ORDER, _q(b1v=2000), 0.0)   # 2000手=0.02亿 << 市值306亿×0.3%=0.918亿
        self.assertTrue(any(r == "seal_weak" for r, _t, _c in alerts))
        self.assertTrue(sc)

    def test_seal_weak_scaled_by_mv(self):
        """【2026-12-01 用户确认】封单过弱阈值按流通市值百分比：
        万科A 真实场景——封单 0.67 亿：
          · 流通市值 306 亿 → 阈值 0.918 亿 → 报弱封（大票弱封）
          · 流通市值 100 亿 → 阈值 0.3 亿  → 正常（同封单小票不算弱）"""
        vanke_seal = _q(b1v=67000)            # 6.7万手×100股×10元 = 0.67 亿
        alerts_big, _p, sc_big = board_watch.evaluate_pressure(ORDER, vanke_seal, 0.0)
        self.assertTrue(any(r == "seal_weak" for r, _t, _c in alerts_big))
        self.assertTrue(sc_big)
        alerts_small, _p, sc_small = board_watch.evaluate_pressure(
            ORDER, _q(b1v=67000, mv=100.0), 0.0)
        self.assertFalse(any(r == "seal_weak" for r, _t, _c in alerts_small))
        self.assertFalse(sc_small)
        # 微盘票：市值 10 亿 → 市值阈值 0.03 亿 < 绝对下限 0.05 亿 → 用下限兜底
        alerts_micro, _p, _sc = board_watch.evaluate_pressure(
            ORDER, _q(b1v=800, mv=10.0), 0.0)   # 0.008 亿 < 0.05 亿
        self.assertTrue(any(r == "seal_weak" for r, _t, _c in alerts_micro))

    def test_sell_queue(self):
        # 封板但卖一积压 0.3 亿（3万手×100股×10元）≥ 0.2 亿阈值
        alerts, _p, sc = board_watch.evaluate_pressure(
            ORDER, _q(b1v=500000, s1v=30000), 50.0)
        self.assertTrue(any(r == "sell_queue" for r, _t, _c in alerts))
        self.assertTrue(sc)

    def test_no_data_no_false_alarm(self):
        # 买一档残缺（量/价为 0）→ 宁可不报
        alerts, _p, sc = board_watch.evaluate_pressure(
            ORDER, _q(price=10.00, b1p=10.00, b1v=0), 5.0)
        self.assertEqual(alerts, [])
        self.assertFalse(sc)

    def test_drop_below_small_peak_no_dup(self):
        # 峰值本身很小（0.2亿）时，封单 0.05 亿只报 seal_weak，不重复报 seal_drop
        alerts, _p, _sc = board_watch.evaluate_pressure(
            ORDER, _q(b1v=500), 0.2)
        rules = [r for r, _t, _c in alerts]
        self.assertIn("seal_weak", rules)
        self.assertNotIn("seal_drop", rules)


class TestZtFilter(unittest.TestCase):
    def test_pass(self):
        st = {"pos120": 0.30, "dd120": 0.35, "price_over_ma60": 1.05}
        self.assertIsNone(bottom_surge._zt_filter_by_bottom(st))

    def test_pos_too_high(self):
        self.assertIn("位置偏高",
                      bottom_surge._zt_filter_by_bottom({"pos120": 0.9, "dd120": 0.3,
                                                         "price_over_ma60": 1.0}))

    def test_dd_insufficient(self):
        self.assertIn("回撤不足",
                      bottom_surge._zt_filter_by_bottom({"pos120": 0.2, "dd120": 0.10,
                                                         "price_over_ma60": 1.0}))

    def test_ma60_deviation(self):
        self.assertIn("偏离MA60",
                      bottom_surge._zt_filter_by_bottom({"pos120": 0.2, "dd120": 0.3,
                                                         "price_over_ma60": 1.5}))


class TestBoardWatchStore(unittest.TestCase):
    def test_add_cancel_persist(self):
        with mock.patch.object(board_watch, "ORDERS_FILE",
                               os.path.join(tempfile.mkdtemp(), "bo.json")), \
             mock.patch.object(board_watch.BoardWatch, "_emit", lambda *a, **k: None), \
             mock.patch.object(board_watch.BoardWatch, "start", lambda self: None):
            bw = board_watch.BoardWatch()
            o1, created1 = bw.add("000002", "万  科Ａ", 3.15)
            self.assertTrue(created1)
            o2, created2 = bw.add("000002", "万  科Ａ", 3.15)
            self.assertFalse(created2, "同票重复加入必须去重")
            self.assertEqual(o1["id"], o2["id"])
            self.assertEqual(len(bw.snapshot()["orders"]), 1)
            self.assertTrue(bw.cancel(o1["id"]))
            snap = bw.snapshot()
            self.assertEqual(snap["orders"][0]["status"], "cancelled")
            # 重新实例化 → 从文件恢复，cancelled 记录保留
            bw2 = board_watch.BoardWatch()
            self.assertEqual(len(bw2.snapshot()["orders"]), 1)
            self.assertEqual(bw2.snapshot()["orders"][0]["status"], "cancelled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
