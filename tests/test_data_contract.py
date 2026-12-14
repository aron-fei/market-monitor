# -*- coding: utf-8 -*-
"""数据契约断言（发现问题的那一层，不绑任何客户端）

背景：2026-12-03 起选股宝 flash-api 对所有请求返回 HTTP 200 + 空 body。
报告照常生成、slot exit=0、launchd 记 ok，但温度 0.0% / 上涨 0 家 / 涨停 0 家 /
【四、底部突围】全空。整条链路没有一个环节报警，是人翻报告才发现的。

本文件把「什么叫错」变成可执行断言，分两层：

  ① 报告层（纯文本，离线可跑，毫秒级）
     涨幅不可能 1002%、首封不可能 08:07、数据源降级时不许写「暂无明显…」
  ② 取数层（LIVE=1 才跑，需要真实行情）
     温度区间、涨跌家数量纲、涨停池结构、change_percent 小数口径、首封时间窗口

用法：
    python -m pytest tests/test_data_contract.py -q            # 只跑离线部分
    LIVE=1 python -m pytest tests/test_data_contract.py -q     # 含真实取数
"""
import glob
import os
import re
import sys
import unittest
from datetime import datetime

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(REPO, "reports")

# 涨幅上限：A 股单日最大 ±20%（科创板/创业板 20cm），留 1 个点余量
MAX_ABS_CHG_PCT = 21.0


def find_report_violations(text):
    """对一份报告正文做契约检查，返回违规描述列表（空列表 = 通过）。

    这个函数是纯函数，不依赖网络和文件，所有规则都能用合成文本验证。
    """
    problems = []

    # ① 涨幅量纲：选股宝/下游口径是小数，渲染 ×100；一旦有人按百分数塞进去就是 1002%
    for m in re.finditer(r"涨幅[:：]\s*(-?\d+(?:\.\d+)?)%", text):
        v = float(m.group(1))
        if abs(v) > MAX_ABS_CHG_PCT:
            problems.append(f"涨幅量纲异常: {v}%（A 股单日不可能超过 ±20%，疑似小数/百分数口径混用）")

    # ② 首封时间必须落在当日交易时段
    for m in re.finditer(r"首封[:：]\s*(\d{2}):(\d{2}):(\d{2})", text):
        hh, mm = int(m.group(1)), int(m.group(2))
        hhmm = hh * 100 + mm
        if not (914 <= hhmm <= 1505):
            problems.append(f"首封时间越界: {m.group(0).split(':', 1)[-1].strip()}（应为 09:14–15:05，疑似 epoch/偏移量口径错误）")

    # ③ 静默 0：温度 0 + 上涨 0 家同时出现 = 取数失败，不是"市场就该这样"
    t = re.search(r"市场做多真实温度[:：]\s*(-?\d+(?:\.\d+)?)%", text)
    r = re.search(r"上涨\s*(\d+)\s*家", text)
    if t and r and abs(float(t.group(1))) < 1e-9 and int(r.group(1)) == 0:
        problems.append("静默 0：温度 0.0% 且上涨 0 家（取数失败的典型特征，不能当成正常行情）")

    # ④ 降级了就不许断言"没有票"——两者同时出现说明兜底没生效却仍然写了空话
    if "⚠ 数据源" in text and "今日暂无明显底部放量突围的首板个股" in text:
        problems.append("数据源已降级却仍输出「今日暂无明显底部放量突围」：把取数失败写成了无票")

    # ⑤ 涨停池整段空 + 温度极低，多半是池子没取到
    lu = re.search(r"涨跌停分布[:：]\s*涨停\s*(\d+)\s*家", text)
    if lu and int(lu.group(1)) == 0 and t and abs(float(t.group(1))) < 1e-9:
        problems.append("涨停 0 家且温度 0.0%：涨停池极可能整体未取到")

    return problems


class TestReportContract(unittest.TestCase):
    """报告层：用合成文本验证检查器本身（离线、确定性）"""

    def test_flags_1002_percent(self):
        bad = "    - [龙头] 上海贝岭 (600171.SS) | 1连板 | 首封: 09:37:52 | 涨幅: 1002.03%"
        self.assertTrue(find_report_violations(bad))

    def test_flags_bad_first_seal_time(self):
        bad = "    - [龙头] 大唐电信 (600198.SS) | 3连板 | 首封: 08:07:52 | 涨幅: 10.03%"
        self.assertTrue(find_report_violations(bad))

    def test_flags_silent_zero(self):
        bad = "  • 市场做多真实温度: 0.0%\n  • 真实赚钱效应: 上涨 0 家 | 下跌 0 家"
        self.assertTrue(find_report_violations(bad))

    def test_flags_degraded_but_claims_no_stock(self):
        bad = "  • ⚠ 数据源: 选股宝 flash-api 返回空 body\n  • 今日暂无明显底部放量突围的首板个股。"
        self.assertTrue(find_report_violations(bad))

    def test_clean_report_passes(self):
        ok = (
            "  • 市场做多真实温度: 58.4%\n"
            "  • 真实赚钱效应: 上涨 2926 家 | 下跌 2085 家\n"
            "  • 涨跌停分布: 涨停 32 家 | 跌停 2 家\n"
            "    - [龙头] 上海贝岭 (600171.SS) | 1连板 | 首封: 09:37:52 | 涨幅: 10.02%\n"
            "  • 今日暂无明显底部放量突围的首板个股。\n"
        )
        self.assertEqual(find_report_violations(ok), [])

    def test_known_bad_report_20261203_is_caught(self):
        """回归：12-03 那批坏报告必须被检查器抓到，否则说明断言是摆设。"""
        cands = sorted(glob.glob(os.path.join(REPORTS, "pro_report_20261203_*.txt")))
        if not cands:
            self.skipTest("本机没有 12-03 的报告样本")
        text = open(cands[0], encoding="utf-8", errors="ignore").read()
        self.assertTrue(find_report_violations(text), f"{os.path.basename(cands[0])} 应被判为违规却没抓到")


@unittest.skipUnless(os.environ.get("LIVE"), "取数层需要真实行情：LIVE=1 才跑")
class TestLiveSnapshot(unittest.TestCase):
    """取数层：直接对 fetch_xuangutong_data() 的输出做契约检查"""

    @classmethod
    def setUpClass(cls):
        if datetime.now().weekday() >= 5:
            raise unittest.SkipTest("周末无行情")
        sys.path.insert(0, os.path.join(REPO, "market-advisor", "scripts"))
        import market_scheduler as ms
        cls.xgb = ms.fetch_xuangutong_data()

    def test_temperature_in_range(self):
        t = self.xgb["temperature"]
        self.assertGreaterEqual(t, 0.0)
        self.assertLessEqual(t, 100.0)

    def test_breadth_missing_must_be_declared(self):
        """涨跌家数可以缺（东财会限流），但不许"静默缺"：缺了必须打 _breadth_missing 标记，
        报告写 n/a，闸门不拿 0 判弱市。12-03 的病根就是"缺了还照常写 0.0%"。
        """
        x = self.xgb
        if x["rise_count"] + x["fall_count"] == 0:
            self.assertTrue(x.get("_breadth_missing"),
                            "涨跌家数为 0 却没有声明 _breadth_missing：又会把不可用写成冰点")

    def test_no_silent_zero(self):
        x = self.xgb
        self.assertFalse(x["limit_up"] == 0 and x["rise_count"] == 0 and x["temperature"] == 0,
                         "温度/上涨/涨停同时为 0：典型的静默取数失败")

    def test_limit_up_pool_not_empty(self):
        self.assertGreater(len(self.xgb["limit_up_pool"]), 0, "涨停池为空：首板/底部突围必定跟着空")

    def test_pool_field_contract(self):
        for s in self.xgb["limit_up_pool"]:
            self.assertTrue(str(s.get("symbol", "")).endswith((".SS", ".SZ", ".BJ")), f"代码后缀异常: {s.get('symbol')}")
            self.assertGreaterEqual(s.get("limit_up_days", 0), 1, f"{s.get('symbol')} 连板数 <1")
            chg = s.get("change_percent", 0)
            self.assertLessEqual(abs(chg), 0.21, f"{s.get('symbol')} 涨幅 {chg} 超出小数口径")
            self.assertLessEqual(s.get("turnover_ratio", 0), 1.0, f"{s.get('symbol')} 换手率不是小数口径")
            self.assertGreater(s.get("non_restricted_capital", 0), 0, f"{s.get('symbol')} 流通市值为 0")
            ts = s.get("first_limit_up")
            if ts:
                hm = datetime.fromtimestamp(ts).hour * 100 + datetime.fromtimestamp(ts).minute
                self.assertTrue(914 <= hm <= 1505, f"{s.get('symbol')} 首封时间 {hm} 不在交易时段")

    def test_degraded_flag_has_reason(self):
        if self.xgb.get("_degraded"):
            self.assertTrue(str(self.xgb.get("_degraded_reason", "")).strip(),
                            "打了降级标记却没有给原因")


if __name__ == "__main__":
    unittest.main()
