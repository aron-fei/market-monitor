# -*- coding: utf-8 -*-
"""板块脉冲 + 首板封板白名单播报 · 回放测试（2026-12-01）

用 2026-12-01 真实封板时间序列回放 sprite 引擎，验证：
  1. 房地产服务：新大正 10:57:57 → 华远控股 11:04:12，窗口内 2 家封板 → 触发「板块脉冲」
  2. 万科A 11:04:54 首板封板 → limit_up 事件带 lianban=1/industry（前端白名单播报依据）
  3. 小金属：中国稀土 13:54:33 → 北方稀土 14:08:04 → 触发板块脉冲；盛和资源 +400s → 升级播报 3 家
  4. 非 First-board（连板）封板只产生事件，不满足 sector_wave 触发条件时不误报
  5. 同一涨停池重复喂 → 零新事件（防重）
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import sprite  # noqa: E402


def _zt(code, name, industry, lianban=1, ts_label="110000", amount=10.0, pct=10.0):
    return {
        "code": code, "name": name, "pct": pct, "lianban": lianban,
        "stat": f"{lianban}/1", "first_time": ts_label, "break_count": 0,
        "amount_yi": amount, "industry": industry, "fund_yi": 1.0,
        "mv_yi": 100.0, "turnover": 5.0,
    }


class TestSectorWave(unittest.TestCase):
    def _engine(self):
        eng = sprite.SpriteEngine()
        eng._stats["day"] = time.strftime("%Y-%m-%d")  # 跳过 rollover 清理
        return eng

    def _feed(self, eng, zt, ts, zb=()):
        eng.feed_pools(zt, list(zb), ts=ts, in_trading=True)

    def _kinds(self, eng, kind):
        return [e for e in eng.events if e["kind"] == kind]

    def test_vanke_rare_earth_replay(self):
        eng = self._engine()
        # 模拟时钟与真实首封时间一致：t0 = 今日 11:03:00（引擎按真实 first_time 回溯窗口）
        from datetime import datetime as _dt
        now = _dt.now()
        t0 = _dt(now.year, now.month, now.day, 11, 3, 0).timestamp()
        # 预热帧：早盘已有存量涨停（新大正 10:57:57 已在池中）→ 只建基线不刷事件，
        # 但其真实首封时间必须进板块脉冲台账
        base = [_zt("002968", "新大正", "房地产服务", ts_label="105757")]
        self._feed(eng, base, t0)
        self.assertEqual(len(eng.events), 0, "首帧预热不应产生任何事件")
        self.assertEqual(len(eng._sector_seals.get("房地产服务") or {}), 1,
                         "预热帧应把存量涨停按真实首封时间回填台账")

        # 11:04:12 华远控股封板 → 房地产服务 7 分钟内第 2 家 → 板块脉冲
        self._feed(eng, base + [_zt("600743", "华远控股", "房地产服务",
                                    ts_label="110412")], t0 + 72)
        waves = self._kinds(eng, "sector_wave")
        self.assertEqual(len(waves), 1, "第 2 家封板应触发 1 次板块脉冲")
        self.assertEqual(waves[0]["name"], "房地产服务")
        self.assertEqual(waves[0]["count"], 2)
        self.assertIn("voice", waves[0], "板块脉冲必须带语音文案")

        # 11:04:54 万科A 首板封板（房地产开发，仅 1 家）→ 只有 limit_up，不误报脉冲
        self._feed(eng, base + [
            _zt("600743", "华远控股", "房地产服务", ts_label="110412"),
            _zt("000002", "万  科Ａ", "房地产开发", ts_label="110454", amount=10.8),
        ], t0 + 114)
        lus = [e for e in self._kinds(eng, "limit_up") if e["code"] == "000002"]
        self.assertEqual(len(lus), 1, "万科A 封板应产生 1 条 limit_up")
        self.assertEqual(lus[0]["lianban"], 1, "万科A 是首板，lianban 必须为 1（前端白名单依据）")
        self.assertEqual(lus[0]["industry"], "房地产开发")
        self.assertEqual(len(self._kinds(eng, "sector_wave")), 1,
                         "房地产开发仅 1 家，不得触发板块脉冲")

        # 13:54:33 中国稀土（小金属第 1 家）→ 不触发
        rare1 = [_zt("000831", "中国稀土", "小金属", ts_label="135433", amount=20.0)]
        self._feed(eng, base + [
            _zt("600743", "华远控股", "房地产服务", ts_label="110412"),
            _zt("000002", "万  科Ａ", "房地产开发", ts_label="110454"),
        ] + rare1, t0 + 10293)
        self.assertEqual(len(self._kinds(eng, "sector_wave")), 1)

        # 14:08:04 北方稀土（小金属第 2 家）→ 触发脉冲，语音点名两家
        self._feed(eng, base + [
            _zt("600743", "华远控股", "房地产服务", ts_label="110412"),
            _zt("000002", "万  科Ａ", "房地产开发", ts_label="110454"),
        ] + rare1 + [
            _zt("600111", "北方稀土", "小金属", ts_label="140804", amount=38.0),
        ], t0 + 11104)
        waves = self._kinds(eng, "sector_wave")
        self.assertEqual(len(waves), 2, "小金属第 2 家封板应触发板块脉冲")
        self.assertEqual(waves[-1]["name"], "小金属")
        self.assertIn("中国稀土", waves[-1]["voice"])
        self.assertIn("北方稀土", waves[-1]["voice"])

        # 14:15:00 盛和资源 → 小金属第 3 家，冷却(300s)已过 → 升级播报 3 家
        self._feed(eng, base + [
            _zt("600743", "华远控股", "房地产服务", ts_label="110412"),
            _zt("000002", "万  科Ａ", "房地产开发", ts_label="110454"),
        ] + rare1 + [
            _zt("600111", "北方稀土", "小金属", ts_label="140804"),
            _zt("600392", "盛和资源", "小金属", ts_label="141500", amount=14.0),
        ], t0 + 11520)
        waves = self._kinds(eng, "sector_wave")
        self.assertEqual(len(waves), 3, "第 3 家且过冷却应升级播报")
        self.assertEqual(waves[-1]["count"], 3)
        self.assertIn("盛和资源", waves[-1]["voice"])

    def test_lianban_no_wave_and_no_reemit(self):
        eng = self._engine()
        t0 = time.time()
        base = [_zt("300001", "存量连板", "机器人", lianban=3, ts_label="093000")]
        self._feed(eng, base, t0)
        # 同一池重复喂 → 零新事件
        self._feed(eng, base, t0 + 20)
        self.assertEqual(len(eng.events), 0, "重复喂同一涨停池不得刷事件")
        # 单行业单家连板新增 → 只有 limit_up（lianban=4），无脉冲
        self._feed(eng, base + [_zt("300002", "新高位板", "机器人", lianban=4,
                                    ts_label="103000")], t0 + 30)
        kinds = [(e["kind"], e.get("lianban")) for e in eng.events]
        self.assertIn(("limit_up", 4), kinds)
        self.assertEqual(len(self._kinds(eng, "sector_wave")), 0,
                         "窗口内仅 1 家封板不得触发脉冲")


if __name__ == "__main__":
    unittest.main(verbosity=2)
