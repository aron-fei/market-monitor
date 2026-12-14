# -*- coding: utf-8 -*-
"""首板雷达 v2 回归测试（2026-11-05）

用户反馈原话：「现在这个框给我推过四次数据都是涨了三四个点我买了就下跌了」。
本测试把这条痛点固化为不可回退的断言：
  * +3~4% 早段异动绝不推送（v1 的误报根因）
  * 只有「当天第一次涨停 + 板进度≥0.85 + 封板意愿极强 + 连续确认」才推
  * 今日已封板 / 昨日涨停(连板接力) / ST / 巨量出货 一律排除
  * 单帧假突破不推；板进度归一化自动适配不同涨停制度

运行：/opt/homebrew/anaconda3/bin/python3 -m unittest discover -s tests -v
"""
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import sprite


def make_row(pct, code="300001", name="测试航天", vr=1.5):
    """构造一帧全A快照。主板 10% 涨停：prev=10.00 / zt=11.00。"""
    prev = 10.0
    price = round(prev * (1 + pct / 100.0), 4)
    return {
        "code": code, "name": name, "pct": float(pct), "price": price,
        "prev_close": prev, "open": 9.85, "zt_price": 11.0, "limit_down": 9.0,
        "high": price, "low": 9.80, "avg_price": round(price - 0.08, 4),
        "amount_yi": 3.5, "vol_ratio": vr, "turnover": 5.0, "mv_yi": 80.0,
        "speed_1m": None,
        # 真实五档：卖一被吃光、买一堆量、委差大幅为正、外盘占优
        "bid1": price, "bid1_vol": 300000.0,
        "ask1": 0.0, "ask1_vol": 0.0,
        "bid5_vol": 500000.0, "ask5_vol": 100000.0,
        "weicha": 500000.0, "outer": 150000.0, "inner": 50000.0,
    }


def feed_ramp(eng, base, pcts):
    """按 20s 一帧喂一串涨幅，返回事件列表。"""
    for i, p in enumerate(pcts):
        eng.feed_full([make_row(p)], ts=base + i * 20, in_trading=True)
    return [e for e in eng.events if e["kind"] == "first_board"]


class TestBoardProgress(unittest.TestCase):
    def test_progress_normalized(self):
        f = sprite.SpriteEngine._board_progress
        self.assertAlmostEqual(f(make_row(3.0)), 0.30, places=2)
        self.assertAlmostEqual(f(make_row(4.0)), 0.40, places=2)
        self.assertAlmostEqual(f(make_row(9.0)), 0.90, places=2)
        r = make_row(17.0)
        r["zt_price"] = 12.0          # 创业板 20% 涨停
        self.assertAlmostEqual(f(r), 0.85, places=2)
        self.assertIsNone(f({"price": 10, "prev_close": 10, "zt_price": 0}))


class TestFirstBoardV2(unittest.TestCase):
    def setUp(self):
        self.eng = sprite.SpriteEngine()
        self.eng._gate = {"allow": True, "reason": "test", "temp": 60, "stage": "发酵"}
        # 固定「今日」，避免 _rollover 在测试中途清空状态
        self.eng._stats["day"] = datetime.now().strftime("%Y-%m-%d")
        self.base = time.time() - 1000

    def test_early_34pct_never_emits(self):
        """核心回归：+3~4% 早段异动一次都不许推。"""
        evs = feed_ramp(self.eng, self.base, [3.0, 3.4, 3.7, 4.0, 3.8, 4.2, 3.9, 4.1])
        self.assertEqual(len(evs), 0, "+3~4% 早段不应产生任何首板事件")
        self.assertEqual(self.eng._fb_stats["emitted"], 0)

    def test_near_limit_strong_intent_emits_after_confirm(self):
        """临板 + 强意愿 + 连续 2 帧 → 推，且事件带真实盘口因子。"""
        # 倒数第二帧 8.4% (板进度 0.84) 仍在临板线之下，确保只有 1 帧进入判定
        ramp = [4.0, 4.6, 5.2, 5.9, 6.6, 7.3, 8.0, 8.4, 9.0]
        feed_ramp(self.eng, self.base, ramp)       # 第 1 帧临板：streak=1
        self.assertEqual(len([e for e in self.eng.events
                              if e["kind"] == "first_board"]), 0, "单帧不应推")
        feed_ramp(self.eng, self.base + len(ramp) * 20, [9.1])  # 第 2 帧临板：streak=2
        evs = [e for e in self.eng.events if e["kind"] == "first_board"]
        self.assertEqual(len(evs), 1, "连续确认后应推 1 次")
        e = evs[0]
        self.assertGreaterEqual(e["intent"], config.FB_INTENT_MIN)
        self.assertGreaterEqual(e["quality"], config.FB_QUALITY_MIN)
        self.assertGreaterEqual(e["board_progress"], config.FB_NEAR_PROGRESS)
        self.assertIn("卖压清空", e["highlights"])
        self.assertTrue(e["voice"].startswith("首板临门"))
        self.assertLess(e["dist_pct"], 1.5)

    def test_already_sealed_today_excluded(self):
        self.eng._zt_ever.add("300001")            # 今日曾封板
        evs = feed_ramp(self.eng, self.base,
                        [4.0, 4.6, 5.2, 5.9, 6.6, 7.3, 8.1, 8.6, 9.0, 9.1])
        self.assertEqual(len(evs), 0, "当天已封过板不算第一次涨停")
        self.assertGreater(self.eng._fb_stats["filtered"].get("今日已封过板", 0), 0)

    def test_prev_day_limit_up_excluded(self):
        self.eng._prev_zt = {"300001"}             # 昨日涨停 = 连板接力
        self.eng._prev_zt_day = datetime.now().strftime("%Y-%m-%d")
        evs = feed_ramp(self.eng, self.base,
                        [4.0, 4.6, 5.2, 5.9, 6.6, 7.3, 8.1, 8.6, 9.0, 9.1])
        self.assertEqual(len(evs), 0, "昨日涨停属于连板接力，不是首板")

    def test_st_and_giant_volume_excluded(self):
        evs = feed_ramp(self.eng, self.base, [4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 9.1])
        self.assertEqual(len(evs), 1)              # 基准先确认能推
        eng2 = sprite.SpriteEngine()
        eng2._gate = {"allow": True, "reason": "test", "temp": 60, "stage": "发酵"}
        eng2._stats["day"] = datetime.now().strftime("%Y-%m-%d")
        rows = [make_row(p) for p in [4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 9.1]]
        for i, r in enumerate(rows):
            r["name"] = "*ST测试"
            eng2.feed_full([r], ts=self.base + i * 20, in_trading=True)
        self.assertEqual(len([e for e in eng2.events if e["kind"] == "first_board"]), 0,
                         "ST 不应推送")

    def test_weak_intent_not_emitted(self):
        """板进度够了但盘口是卖压重 / 委差为负 → 封板意愿不足，不推。"""
        rows = [make_row(p) for p in [4.0, 4.8, 5.6, 6.4, 7.2, 8.0, 8.7, 9.0, 9.1]]
        for r in rows:
            r["ask1_vol"] = 400000.0
            r["bid1_vol"] = 100.0
            r["bid5_vol"] = 1000.0
            r["ask5_vol"] = 600000.0
            r["weicha"] = -500000.0
            r["outer"] = 10000.0
            r["inner"] = 190000.0
            r["avg_price"] = r["price"] + 0.5
        for i, r in enumerate(rows):
            self.eng.feed_full([r], ts=self.base + i * 20, in_trading=True)
        self.assertEqual(len([e for e in self.eng.events
                              if e["kind"] == "first_board"]), 0, "意愿不足不应推")

    def test_gate_blocks(self):
        self.eng._gate = {"allow": False, "reason": "情绪退潮", "temp": 30, "stage": "退潮"}
        evs = feed_ramp(self.eng, self.base,
                        [4.0, 4.6, 5.2, 5.9, 6.6, 7.3, 8.1, 8.6, 9.0, 9.1])
        self.assertEqual(len(evs), 0, "大盘/情绪闸门仍应生效")


class TestWallDecay(unittest.TestCase):
    """2026-12-09：意愿分重构用例。

    背景：旧口径把 66 分权重压在「委差为正 / 卖一薄」上，而临近涨停时涨停价必然
    挂厚卖墙（委差天然为负、卖一天然厚），所以「意愿≥68」结构上不可达 ——
    实测 868 帧 0 推、意愿不足丢弃 310 次。新口径把最高权重给「卖一墙被吃速度」。
    """

    def setUp(self):
        self.eng = sprite.SpriteEngine()
        self.eng._gate = {"allow": True, "reason": "test", "temp": 60, "stage": "发酵"}
        self.eng._stats["day"] = datetime.now().strftime("%Y-%m-%d")
        self.base = time.time() - 2000

    def _feed(self, pcts, ask_seq, weicha, bid1, outer, inner, avg_gap):
        for i, (p, a) in enumerate(zip(pcts, ask_seq)):
            r = make_row(p)
            r["ask1_vol"] = float(a)
            r["bid1_vol"] = float(bid1)
            r["bid5_vol"] = 400000.0
            r["ask5_vol"] = 600000.0
            r["weicha"] = float(weicha)
            r["outer"] = float(outer)
            r["inner"] = float(inner)
            r["avg_price"] = round(r["price"] - avg_gap, 4)
            self.eng.feed_full([r], ts=self.base + i * 20, in_trading=True)
        return [e for e in self.eng.events if e["kind"] == "first_board"]

    def test_wall_being_eaten_emits_despite_negative_weicha(self):
        """卖一墙被吃掉但委差仍为负 → 应推（旧口径下必被「意愿不足」挡掉）。"""
        pcts = [4.0, 4.5, 5.0, 5.5, 6.0, 6.5, 7.0, 7.5, 8.0, 8.7, 9.0, 9.1]
        asks = [900000, 630000, 441000, 309000, 216000, 151000, 106000,
                74000, 52000, 36000, 26000, 18000]
        evs = self._feed(pcts, asks, weicha=-20000, bid1=60000,
                         outer=150000, inner=100000, avg_gap=0.08)
        self.assertEqual(len(evs), 1, "卖墙被吃 + 连续确认应推 1 次")
        e = evs[0]
        self.assertGreaterEqual(e["intent"], config.FB_INTENT_MIN)
        self.assertGreaterEqual(e["intent_parts"].get("wall_decay", 0), 0.6,
                                "卖墙衰减因子必须计入且给足分")
        self.assertIn("卖墙", "、".join(e["highlights"]))

    def test_thick_wall_stays_blocks(self):
        """卖一墙不动（一直是厚墙）+ 委差为负 → 仍不推（不能为出票而放水）。"""
        pcts = [4.0, 4.8, 5.6, 6.4, 7.2, 8.0, 8.7, 9.0, 9.1]
        asks = [600000] * len(pcts)
        evs = self._feed(pcts, asks, weicha=-300000, bid1=1000,
                         outer=10000, inner=190000, avg_gap=-0.5)
        self.assertEqual(len(evs), 0, "墙没动就不是最后一脚，不应推")

    def test_wall_decay_math(self):
        f = sprite.SpriteEngine._fb_wall_decay
        hist = [(0, 1000000.0, 10.0), (30, 800000.0, 10.2), (60, 400000.0, 10.5)]
        self.assertAlmostEqual(f(hist, 60, 10.5), 1.0, places=2)   # 60s 吃掉 60% → 满分
        hist2 = [(0, 1000000.0, 10.0), (60, 700000.0, 10.5)]
        self.assertAlmostEqual(f(hist2, 60, 10.5), 0.6, places=2)  # 吃掉 30% / 基准 50%
        hist3 = [(0, 1000000.0, 10.0), (60, 700000.0, 9.8)]
        self.assertEqual(f(hist3, 60, 9.8), 0.0, "价格回撤说明是撤单，不是被吃")
        self.assertIsNone(f([(0, 1000000.0, 10.0)], 20, 10.1), "窗口不足应返回 None")


class TestDashRadar(unittest.TestCase):
    """⚡ 冲刺雷达（2026-12-09）：中国长城 000066 那天 13:25 -2.3% → 13:38 封板，
    中间两次 1 分钟 3~4% 的抢筹，全程没有提醒。

    用户要求：整个工作台是为打板服务的，不一定非要涨过 8%，只要很强势就必须被看到。
    所以改成常驻面板：板进度 ≥35% 就进池，综合分分三档（启动/加速/临界），
    临界才发事件 + 语音 + 挂单建议。
    """

    def setUp(self):
        self.eng = sprite.SpriteEngine()
        self.eng._gate = {"allow": True, "reason": "test", "temp": 60, "stage": "发酵"}
        self.eng._stats["day"] = datetime.now().strftime("%Y-%m-%d")
        self.base = time.time() - 2000

    def _feed(self, pcts, asks, weicha, amounts=None):
        for i, (p, a) in enumerate(zip(pcts, asks)):
            r = make_row(p)
            r["ask1_vol"] = float(a)
            r["weicha"] = float(weicha)
            if amounts:
                r["amount_yi"] = float(amounts[i])
            self.eng.feed_full([r], ts=self.base + i * 20, in_trading=True)
        return [e for e in self.eng.events if e["kind"] == "sprint"]

    def test_pooled_from_35pct_without_event(self):
        """+4% 的票也进冲刺池（面板常驻），但不够强不发事件。"""
        pcts = [3.0, 3.4, 3.8, 4.0, 4.2, 4.3]
        asks = [900000, 850000, 800000, 760000, 720000, 700000]
        evs = self._feed(pcts, asks, weicha=10000)
        self.assertEqual(len(evs), 0, "只是温和上行，不该发冲刺事件")
        pool = self.eng._boards.get("dash") or []
        self.assertTrue(any(x["code"] == "300001" for x in pool),
                        "板进度过 35% 的强势票必须进冲刺雷达池")
        self.assertIn("score", pool[0])

    def test_hot_sprint_emits_with_order_plan(self):
        """加速 + 量能脉冲 + 卖墙被吃 → 临界档：发事件并给挂单建议。"""
        pcts = [4.0, 4.4, 4.8, 5.2, 5.8, 6.4, 7.1]
        asks = [900000, 850000, 800000, 700000, 500000, 350000, 200000]
        amounts = [1.0, 1.1, 1.2, 1.6, 2.4, 3.6, 5.2]   # 量能逐帧放大
        evs = self._feed(pcts, asks, weicha=-20000, amounts=amounts)
        self.assertEqual(len(evs), 1, "临界档应发 1 次冲刺预警")
        e = evs[0]
        self.assertIn("挂", e["text"], "冲刺预警必须带挂单建议")
        self.assertGreaterEqual(e["score"], config.DASH_TIER_HOT)
        self.assertLess(e["board_progress"], config.FB_NEAR_PROGRESS,
                        "冲刺雷达要比临板更早报警")
        self.assertTrue(e["voice"].startswith("注意"))
        self.assertEqual(e["level"], 2)   # 非关注股：只进事件流，前端不出声

    def test_thick_wall_not_hot(self):
        """卖墙不动、量能没放大 → 分数上不去，不发事件（但仍在池里可看）。"""
        pcts = [4.0, 4.4, 4.8, 5.2, 5.8, 6.4, 7.1]
        asks = [600000] * len(pcts)
        evs = self._feed(pcts, asks, weicha=-300000)
        self.assertEqual(len(evs), 0, "卖墙不动不是抢筹，不该提示挂单")
        pool = self.eng._boards.get("dash") or []
        for x in pool:
            self.assertLess(x["score"], config.DASH_TIER_HOT)

    def test_sector_theme_raises_score(self):
        """题材归属计分（2026-12-09）：同一走势，命中趋势题材的票分数必须更高。"""
        pcts = [3.0, 3.4, 3.8, 4.0, 4.2, 4.3]
        asks = [900000, 850000, 800000, 760000, 720000, 700000]
        self.eng._trends = ["算力"]
        self.eng._fb_theme_tag = lambda code: "算力"
        self._feed(pcts, asks, weicha=10000)
        hot = (self.eng._boards.get("dash") or [{}])[0]
        self.assertEqual(hot.get("theme"), "算力")

        cold_eng = sprite.SpriteEngine()
        cold_eng._gate = self.eng._gate
        cold_eng._stats["day"] = self.eng._stats["day"]
        cold_eng._fb_theme_tag = lambda code: ""
        for i, (p, a) in enumerate(zip(pcts, asks)):
            r = make_row(p)
            r["ask1_vol"] = float(a)
            r["weicha"] = 10000.0
            cold_eng.feed_full([r], ts=self.base + i * 20, in_trading=True)
        cold = (cold_eng._boards.get("dash") or [{}])[0]
        self.assertGreater(hot["score"], cold["score"],
                           "题材里的票必须比孤票分高（打板不做孤票）")

    def test_sealed_row_kept_all_day(self):
        """【2026-12-09】封板后 5 分钟仍要在面板留痕：否则「播报过的票」找不到。"""
        pcts = [4.0, 4.4, 4.8, 5.2, 5.8, 6.4, 7.1]
        asks = [900000, 850000, 800000, 700000, 500000, 350000, 200000]
        amounts = [1.0, 1.1, 1.2, 1.6, 2.4, 3.6, 5.2]
        self._feed(pcts, asks, weicha=-20000, amounts=amounts)
        self.eng._dash["300001"].update({
            "status": "sealed", "sealed": True, "seal_hm": "13:38:00",
            "seal_time": "133800", "last_ts": self.eng._dash["300001"]["last_ts"]})
        self.eng._zt_ever.add("300001")
        # 5 分钟后另一只票过一帧（触发面板重建）
        r = make_row(1.0, code="300002", name="测试另一只")
        r["amount_yi"] = 0.0
        self.eng.feed_full([r], ts=self.base + 1000, in_trading=True)
        codes = [x["code"] for x in (self.eng._boards.get("dash") or [])]
        self.assertIn("300001", codes, "已封板的票必须整日留在面板留痕")
        row = [x for x in self.eng._boards["dash"] if x["code"] == "300001"][0]
        self.assertEqual(row.get("seal_hm"), "13:38:00")
        self.assertEqual(row.get("status"), "sealed")

    def test_emit_time_recorded(self):
        """临界档播报后要留下播报时间，面板才能显示「几点报的」。"""
        pcts = [4.0, 4.4, 4.8, 5.2, 5.8, 6.4, 7.1]
        asks = [900000, 850000, 800000, 700000, 500000, 350000, 200000]
        amounts = [1.0, 1.1, 1.2, 1.6, 2.4, 3.6, 5.2]
        evs = self._feed(pcts, asks, weicha=-20000, amounts=amounts)
        self.assertEqual(len(evs), 1)
        d = self.eng._dash["300001"]
        self.assertTrue(d.get("emit_hm"), "必须记录播报时间")
        self.assertRegex(d["emit_hm"], r"^\d{2}:\d{2}:\d{2}$")

    def test_sealed_today_not_sprinted(self):
        self.eng._zt_ever.add("300001")
        pcts = [4.0, 4.4, 4.8, 5.2, 5.8, 6.4, 7.1]
        asks = [900000, 850000, 800000, 700000, 500000, 350000, 200000]
        amounts = [1.0, 1.1, 1.2, 1.6, 2.4, 3.6, 5.2]
        evs = self._feed(pcts, asks, weicha=-20000, amounts=amounts)
        self.assertEqual(len(evs), 0, "今天已经封过板的票不再冲刺提示")


if __name__ == "__main__":
    unittest.main(verbosity=2)
