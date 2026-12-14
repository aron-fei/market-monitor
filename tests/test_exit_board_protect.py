# -*- coding: utf-8 -*-
"""打板仓保护（decide_exit）回归。

来源：2026-12-09 用户实证 —— 中国长城 12-05 打板买入，12-08 低开，工作台按
`mkt_temp < 45 → SELL_ALL` 一刀切提示清仓，他清仓后 12-09 该票涨停。
打板模式的持仓不能在大盘温度低时无条件砍掉，只有破位（跌破 -5%）才硬止损。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "market-advisor" / "scripts"))

import market_scheduler as ms


class TestBoardPosProtect:
    def test_weak_market_low_open_board_pos_holds(self):
        """弱市（温度 30）低开 -3% 的打板仓：不能清，持有观察。"""
        action, advice = ms.decide_exit(-3.0, 30, None, board_pos=True)
        assert action == "HOLD"
        assert "打板仓" in advice
        assert "-5%" in advice          # 必须写明失效条件

    def test_weak_market_low_open_normal_pos_still_exits(self):
        """同条件但非打板仓：维持原口径，果断清仓（保护只管打板仓）。"""
        action, _ = ms.decide_exit(-3.0, 30, None, board_pos=False)
        assert action == "SELL_ALL"

    def test_board_pos_stop_loss_still_cuts(self):
        """跌破 -5% 硬止损优先于保护，打板仓也照砍。"""
        action, advice = ms.decide_exit(-6.0, 30, None, board_pos=True)
        assert action == "SELL_ALL"
        assert "止损" in advice

    def test_board_pos_flat_weak_market_holds(self):
        """弱市平盘（+1%）：打板仓观察，不按「承接平庸全清」。"""
        action, advice = ms.decide_exit(1.0, 30, None, board_pos=True)
        assert action == "HOLD"
        assert "打板仓" in advice

    def test_board_pos_surging_not_cut_early(self):
        """冲板中（+7.5%）遇冷市场：不在最后一脚前兑现。"""
        action, advice = ms.decide_exit(7.5, 30, None, board_pos=True)
        assert action == "HOLD"
        assert "全清" not in advice          # 不能要求兑现，只提示看能否封住

    def test_sealed_board_locked(self):
        """已封板（≥9.5%）锁仓晋级，两仓一致。"""
        for bp in (True, False):
            action, _ = ms.decide_exit(9.8, 30, None, board_pos=bp)
            assert action == "HOLD"

    def test_normal_pos_high_surge_still_clears(self):
        """非打板仓 +5% 遇冷市场：仍按冲高全清。"""
        action, _ = ms.decide_exit(5.0, 30, None, board_pos=False)
        assert action == "SELL_ALL"


class TestPrevZtLoader:
    def test_loader_fail_open(self, tmp_path, monkeypatch):
        """数据文件缺失时必须 fail-open 返回空集，而不是抛异常打断持仓处理。"""
        monkeypatch.setattr(ms, "_REPO_DIR", str(tmp_path))
        ms._PREV_ZT_CACHE.update({"day": "", "codes": set()})
        codes = ms.prev_zt_codes_today()
        assert codes == set()

    def test_loader_reads_six_digit_codes(self, tmp_path, monkeypatch):
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "prev_zt.json").write_text(
            '{"codes": ["000066", "600000.SH"]}', encoding="utf-8")
        monkeypatch.setattr(ms, "_REPO_DIR", str(tmp_path))
        ms._PREV_ZT_CACHE.update({"day": "", "codes": set()})
        codes = ms.prev_zt_codes_today()
        assert "000066" in codes and "600000" in codes


class TestPositionWatchBoardPos:
    """持仓实时层（position_watch.decide_watch）同样要区分打板仓。"""

    def _eng(self):
        import position_watch as pw
        return pw.PositionWatch() if hasattr(pw, "PositionWatch") else None

    def test_low_open_below_avg_board_pos_holds(self):
        import position_watch as pw
        eng = object.__new__(pw.PositionWatch)
        action, reason = eng.decide_watch({
            "pct": -3.2, "price": 12.6, "avg": 12.95, "day_pos": 0.08,
            "flow": -0.05, "mkt_temp": 40, "board_pos": True,
        })
        assert action in ("HOLD_TIGHT", "HOLD")
        assert "打板仓" in reason

    def test_low_open_below_avg_normal_pos_cuts(self):
        import position_watch as pw
        eng = object.__new__(pw.PositionWatch)
        action, reason = eng.decide_watch({
            "pct": -3.2, "price": 12.6, "avg": 12.95, "day_pos": 0.08,
            "flow": -0.05, "mkt_temp": 40, "board_pos": False,
        })
        assert action in ("SELL_ALL", "SELL_HALF")

    def test_board_pos_stop_loss_still_cuts(self):
        import position_watch as pw
        eng = object.__new__(pw.PositionWatch)
        action, _ = eng.decide_watch({
            "pct": -6.0, "price": 12.0, "avg": 12.95, "day_pos": 0.05,
            "flow": -0.05, "mkt_temp": 40, "board_pos": True,
        })
        assert action == "SELL_ALL"
