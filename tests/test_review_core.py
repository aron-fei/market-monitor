# -*- coding: utf-8 -*-
"""复盘闭环（review_core）单测：六件套口径 / 三池 if-then / 对账判定。

原则：全部用注入的假数据，不打网络 —— 这几条是每天都要跑的账本逻辑，
口径一错就是"账本骗人"，比没有账本更糟。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import review_core as rc  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_writes(tmp_path, monkeypatch):
    """铁律：裸测不在真实 data/ 下落任何东西。

    build_plan / collect / settle 都会写盘，且"下一个交易日"恰好是真实交易日时，
    会把假数据写成真的次日计划 —— 09:2x 用假池子覆盖了 20261211 真计划就是这条踩的。
    """
    monkeypatch.setattr(rc, "PLAN_DIR", str(tmp_path / "plans"))
    monkeypatch.setattr(rc, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(rc, "HIST", str(tmp_path / "hist.jsonl"))
    monkeypatch.setattr(rc, "GENE", str(tmp_path / "gene.json"))
    monkeypatch.setattr(rc, "CACHE_SIG", str(tmp_path / "signal_perf.json"))
    os.makedirs(rc.PLAN_DIR, exist_ok=True)


def _zt(code, name, pct=10.0, price=10.0, lianban=1, seal=1.2e8, fs="093500", zb=0, ind="半导体"):
    return {"code": code, "name": name, "pct": pct, "price": price, "amount": 5e8,
            "float_mv": 5e9, "turnover": 12.0, "industry": ind, "seal_amt": seal,
            "first_seal": fs, "last_seal": fs, "zb_times": zb, "lianban": lianban,
            "zt_stat": "1/1"}


def _zb(code, name, pct=6.0, price=10.0, ztp=11.0, times=1, tv=10.0, amp=9.0, ind="半导体"):
    return {"code": code, "name": name, "pct": pct, "price": price, "amount": 6e8,
            "float_mv": 5e9, "turnover": tv, "industry": ind, "zt_price": ztp,
            "first_seal": "093000", "zb_times": times, "amp": amp}


def _dt(code, name, price=8.0, open_times=2, amp=8.0, ind="半导体"):
    return {"code": code, "name": name, "pct": -10.0, "price": price, "amount": 3e8,
            "float_mv": 4e9, "turnover": 15.0, "industry": ind, "seal_amt": 3e7,
            "open_times": open_times, "lianban": 1, "amp": amp}


def _pv(code, name, pct):
    return {"code": code, "name": name, "pct": pct, "price": 10.0, "amount": 1e8,
            "float_mv": 4e9, "turnover": 8.0, "industry": "半导体", "amp": 6.0,
            "prev_board": 1}


class TestEmotionSnapshot:
    def test_six_metrics(self):
        pools = {
            "zt": [_zt("600001", "甲", lianban=3), _zt("600002", "乙", lianban=2),
                   _zt("600003", "丙", lianban=1)],
            "zb": [_zb("600010", "丁"), _zb("600011", "戊")],
            "dt": [_dt("600020", "己")],
            "prev": [_pv("600001", "甲", 9.9), _pv("600002", "乙", 3.0),
                     _pv("600003", "丙", -4.0)],
        }
        s = rc.emotion_snapshot("20261210", pools=pools, with_turnover=False)
        assert s["zt"] == 3 and s["zb"] == 2 and s["dt"] == 1
        assert s["seal_rate"] == 60.0 and s["zb_rate"] == 40.0
        assert s["max_board"] == 3
        assert s["dist"] == {"1": 1, "2": 1, "3": 1}
        # 昨涨停溢价 = 均值(9.9, 3.0, -4.0)
        assert s["prev_zt_premium"] == 2.97
        # 红盘率 2/3
        assert s["prev_zt_red_rate"] == 66.7
        # 晋板率：>=9.7 只有 1 只
        assert s["prev_zt_zt_rate"] == 33.3

    def test_empty_pools_returns_empty(self):
        assert rc.emotion_snapshot("20261210", pools={"zt": [], "zb": [], "dt": [], "prev": []},
                                   with_turnover=False) == {}

    def test_gap_counts_missing_levels(self):
        pools = {"zt": [_zt("600001", "甲", lianban=5)], "zb": [], "dt": [], "prev": []}
        s = rc.emotion_snapshot("20261210", pools=pools, with_turnover=False)
        # 5 板独苗：2/3/4 层全空 → gap=3
        assert s["gap"] == 3

    def test_stage_fallback_without_mood_engine(self):
        # 直接验兜底口径：跌停 60 家必须是退潮（防守优先）
        assert rc.stage_of({"zt": 40, "dt": 60, "zb_rate": 10, "max_board": 3}) == "退潮"
        assert rc.stage_of({"zt": 12, "dt": 2, "zb_rate": 10, "max_board": 2}) == "冰点"


class TestPlanRules:
    def _plan(self, pools, lhb=None):
        return rc.build_plan("20261210", pools=pools, lhb=lhb or [])

    def test_b_pool_uses_limit_price_and_stop_below_trigger(self):
        pools = {"zt": [_zt("600001", "甲", price=10.0, lianban=1)] * 1 +
                       [_zt("600002", "乙", price=10.0, lianban=1)],
                 "zb": [], "dt": [], "prev": []}
        p = self._plan(pools)
        b = p["pools"]["B"]
        assert b, "零炸板+早封+封单厚的首板必须进 B 池"
        row = b[0]
        assert row["trigger_price"] == 11.0            # 主板 +10%
        assert row["stop_price"] < row["trigger_price"]  # 止损必须在触发价下方
        assert row["size_pct"] <= p["posture"]["position_cap_pct"]

    def test_b_pool_respects_20pct_boards(self):
        pools = {"zt": [_zt("300001", "创", price=10.0, lianban=1),
                        _zt("300002", "创2", price=10.0, lianban=1)],
                 "zb": [], "dt": [], "prev": []}
        p = self._plan(pools)
        assert p["pools"]["B"][0]["trigger_price"] == 12.0   # 创业板 +20%

    def test_a_pool_caps_at_eight(self):
        zb = [_zb("6000%02d" % i, "炸%d" % i) for i in range(20)]
        pools = {"zt": [], "zb": zb, "dt": [], "prev": []}
        p = self._plan(pools)
        assert len(p["pools"]["A"]) <= 8

    def test_weak_first_board_not_in_b(self):
        pools = {"zt": [_zt("600001", "甲", fs="141500", seal=0.1e8, zb=2),
                        _zt("600002", "乙", fs="141500", seal=0.1e8, zb=2)],
                 "zb": [], "dt": [], "prev": []}
        p = self._plan(pools)
        assert p["pools"]["B"] == []

    def test_c_pool_from_lhb_netbuy(self):
        lhb = [{"code": "002354", "name": "天娱数科", "close": 7.14,
                "netbuy": 3.9e8, "pct": 10.0, "turnover": 12.0, "read": "普通席位买入"}]
        p = self._plan({"zt": [], "zb": [], "dt": [], "prev": []}, lhb=lhb)
        c = p["pools"]["C"]
        assert c and c[0]["trigger_price"] == round(7.14 * 0.985, 2)   # 回踩买点，必须低于收盘
        assert c[0]["trigger_price"] < 7.14
        assert "净买" in c[0]["thesis"]

    def test_c_pool_drops_falling_and_hot_turnover(self):
        lhb = [{"code": "600001", "name": "净买却跌", "close": 10.0,
                "netbuy": 3e8, "pct": -2.0, "turnover": 10.0},          # 净买却在跌 → 接盘
               {"code": "600002", "name": "高位换筹", "close": 10.0,
                "netbuy": 3e8, "pct": 9.9, "turnover": 40.0},           # 换手过热
               {"code": "600003", "name": "小单", "close": 10.0,
                "netbuy": 0.5e8, "pct": 9.9, "turnover": 10.0},         # 净买不足
               {"code": "600004", "name": "合格", "close": 10.0,
                "netbuy": 2e8, "pct": 6.0, "turnover": 12.0}]
        c = self._plan({"zt": [], "zb": [], "dt": [], "prev": []}, lhb=lhb)["pools"]["C"]
        assert [r["name"] for r in c] == ["合格"]

    def test_position_cap_by_stage(self):
        # 退潮段（跌停 60 家）→ 总仓上限 0，三池不给仓位
        pools = {"zt": [], "zb": [_zb("600010", "丁")], "dt": [_dt("6000%02d" % i, "跌%d" % i) for i in range(3)],
                 "prev": []}
        p = self._plan(pools)
        cap = p["posture"]["position_cap_pct"]
        assert cap == 0 or all(r["size_pct"] == 0 for r in p["pools"]["A"])


class TestSettle:
    def _planfile(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc, "PLAN_DIR", str(tmp_path))
        monkeypatch.setattr(rc, "LEDGER", str(tmp_path / "ledger.jsonl"))
        plan = {"for_date": "20261211", "source_date": "20261210",
                "posture": {"stage": "分歧"},
                "pools": {"B": [{"code": "600001", "name": "甲", "pool": "B", "tag": "1进2",
                                 "trigger_price": 11.0, "buy_method": "1进2 打板",
                                 "stop_price": 10.2, "size_pct": 15}],
                          "C": [{"code": "600002", "name": "乙", "pool": "C", "tag": "龙虎榜净买",
                                 "trigger_price": 10.2, "buy_method": "低吸",
                                 "stop_price": 9.5, "size_pct": 10}]}}
        (tmp_path / "20261211.json").write_text(json.dumps(plan), encoding="utf-8")
        return plan

    def test_daboard_hit_when_high_reaches_trigger(self, tmp_path, monkeypatch):
        plan = self._planfile(tmp_path, monkeypatch)
        bars = {"600001": {"open": 11.2, "high": 11.5, "low": 10.8, "close": 11.3},
                "600002": {"open": 10.0, "high": 10.4, "low": 10.1, "close": 10.35}}
        monkeypatch.setattr(rc, "_bar", lambda code, d: bars[code])
        rec = rc.settle("20261211", plan=plan)
        b = [r for r in rec["rows"] if r["pool"] == "B"][0]
        assert b["hit"] is True
        assert b["ret_pct"] == round((11.3 - 11.0) / 11.0 * 100, 2)
        assert b["verdict"] in ("平", "盈利")

    def test_daboard_not_triggered_when_high_below(self, tmp_path, monkeypatch):
        plan = self._planfile(tmp_path, monkeypatch)
        bars = {"600001": {"open": 10.6, "high": 10.9, "low": 10.4, "close": 10.8},
                "600002": {"open": 10.0, "high": 10.4, "low": 9.4, "close": 9.6}}
        monkeypatch.setattr(rc, "_bar", lambda code, d: bars[code])
        rec = rc.settle("20261211", plan=plan)
        b = [r for r in rec["rows"] if r["pool"] == "B"][0]
        assert b["hit"] is False and b["verdict"] == "未触发"
        c = [r for r in rec["rows"] if r["pool"] == "C"][0]
        # 低吸类：最低价摸到 10.2 即视为可成交
        assert c["hit"] is True
        assert c["ret_pct"] == round((9.6 - 10.2) / 10.2 * 100, 2)
        assert c["verdict"] == "亏损"

    def test_settle_writes_ledger_and_stats(self, tmp_path, monkeypatch):
        plan = self._planfile(tmp_path, monkeypatch)
        bars = {"600001": {"open": 11.2, "high": 11.5, "low": 10.8, "close": 11.3},
                "600002": {"open": 10.0, "high": 10.4, "low": 10.1, "close": 10.35}}
        monkeypatch.setattr(rc, "_bar", lambda code, d: bars[code])
        rec = rc.settle("20261211", plan=plan)
        assert (tmp_path / "ledger.jsonl").exists()
        assert rec["stats"]["n"] == 2 and rec["stats"]["triggered"] == 2
        assert rec["stats"]["avg_ret"] is not None


class TestHistory:
    def test_upsert_dedupes_same_date(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc, "HIST", str(tmp_path / "h.jsonl"))
        rc._upsert_hist({"date": "20261210", "zt": 1})
        rc._upsert_hist({"date": "20261210", "zt": 99})
        rc._upsert_hist({"date": "20261209", "zt": 5})
        lines = [json.loads(x) for x in open(tmp_path / "h.jsonl", encoding="utf-8")]
        assert len(lines) == 2
        assert lines[-1]["zt"] == 99            # 同日覆盖成最新
        assert [x["date"] for x in lines] == ["20261209", "20261210"]

    def test_series_summary_delta_direction(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc, "HIST", str(tmp_path / "h.jsonl"))
        for i, zt in enumerate([30, 31, 32, 33, 34, 60]):
            rc._upsert_hist({"date": "202612%02d" % (i + 1), "zt": zt, "zb_rate": 20,
                             "max_board": 3, "prev_zt_premium": 1.0, "seal_rate": 70, "dt": 1})
        s = rc.series_summary(10)
        assert s["last"]["zt"] == 60
        assert s["delta"]["zt"] > 0            # 涨停家数在增加

class TestSymbolAndErrType:
    def test_board_prefix(self):
        # 92xxxx 是北交所新代码段，绝不能被 9 开头判成沪市（否则行情永久取不到）
        assert rc._sym("920670").startswith("bj")
        assert rc._sym("830799").startswith("bj")
        assert rc._sym("430047").startswith("bj")
        assert rc._sym("688785").startswith("sh")
        assert rc._sym("601988").startswith("sh")
        assert rc._sym("002631").startswith("sz")
        assert rc._sym("300075").startswith("sz")

    def test_limit_pct_tiers(self):
        assert rc._limit_pct("600001") == 0.10
        assert rc._limit_pct("300001") == 0.20
        assert rc._limit_pct("688001") == 0.20
        assert rc._limit_pct("920670") == 0.30

    def test_err_type_buckets(self):
        base = {"trigger_price": 10.0, "stop_price": 9.0}
        # 差一点：最高 9.9，距触发价 1%
        assert rc._err_type({**base, "hit": False, "high": 9.9, "open": 9.5,
                             "close": 9.7, "verdict": "未触发"}) == "差一点·触发价偏高"
        # 当日走弱：根本没起来还跌 5%
        assert rc._err_type({**base, "hit": False, "high": 9.2, "open": 9.6,
                             "close": 9.1, "verdict": "未触发"}) == "当日走弱·选股失败"
        # 封板失败：摸到 10 块又砸回 9.5
        assert rc._err_type({**base, "hit": True, "high": 10.0, "low": 9.4,
                             "close": 9.5, "ret_pct": -5.0, "verdict": "亏损"}) == "封板失败·炸板回落"
        # 成功
        assert rc._err_type({**base, "hit": True, "high": 11.0, "low": 9.9,
                             "close": 10.5, "ret_pct": 5.0, "verdict": "盈利"}) == "成功"
        # 无行情
        assert rc._err_type({"verdict": "无行情"}) == "数据缺失"


class TestBreadth:
    def test_breadth_keys_roundtrip(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc, "DATA", str(tmp_path))
        b = {"date": "20261211", "up": 2837, "down": 2220, "big_loss": 131,
             "adv_dec": 1.28, "src": "legu"}
        (tmp_path / "breadth_20261211.json").write_text(json.dumps(b), encoding="utf-8")
        got = rc.load_breadth("20261211")
        assert got["big_loss"] == 131 and got["adv_dec"] == 1.28
        assert rc.load_breadth("20260101") == {}

class TestMainline:
    """主线梯队/扩散：口径错一天，第二天就照着错的板块打板。"""

    def _rows(self):
        zt = [_zt("600001", "电A", lianban=3, ind="电力")]
        zt += [_zt(f"60000{i}", f"电{i}", lianban=1, ind="电力") for i in range(2, 5)]
        zt += [_zt("600011", "半A", ind="半导体"), _zt("600012", "半B", ind="半导体")]
        return zt

    def test_only_three_plus_and_gap(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc, "GENE", str(tmp_path / "gene.json"))
        m = rc.mainline_brief("20261211", zt=self._rows(), turnover=3000, save_gene=False)
        assert m["total_zt"] == 6
        assert len(m["items"]) == 1                 # 2 家不算主线
        it = m["items"][0]
        assert it["industry"] == "电力" and it["zt"] == 4
        assert it["max_board"] == 3 and it["gap"] == 1 and not it["ladder_ok"]
        assert it["leader"]["name"] == "电A"
        assert it["amount_yi"] == 20.0              # 4 × 5 亿
        assert it["amt_share_pct"] == 0.67          # 20 / 3000 亿
        assert it["zt_share_pct"] == 66.7

    def test_tag_ferment_vs_cool(self, tmp_path, monkeypatch):
        g = tmp_path / "gene.json"
        g.write_text(json.dumps({"2026-12-10": {"电力": 1, "旅游": 6}}), encoding="utf-8")
        monkeypatch.setattr(rc, "GENE", str(g))
        m = rc.mainline_brief("20261211", zt=self._rows(), turnover=3000, save_gene=False)
        it = m["items"][0]
        assert it["tag"] == "发酵" and it["delta"] == 3 and it["prev_zt"] == 1
        assert m["prev_date"] == "2026-12-10"

    def test_no_basis_when_prev_day_missing(self, tmp_path, monkeypatch):
        g = tmp_path / "gene.json"
        g.write_text(json.dumps({"2026-12-04": {"电力": 6}}), encoding="utf-8")
        monkeypatch.setattr(rc, "GENE", str(g))
        m = rc.mainline_brief("20261211", zt=self._rows(), save_gene=False)
        assert m["prev_date"] is None               # 隔 5 天不算昨天
        assert m["items"][0]["tag"] == "无对比基准"

    def test_gene_upsert_keeps_other_days(self, tmp_path, monkeypatch):
        g = tmp_path / "gene.json"
        g.write_text(json.dumps({"2026-12-10": {"x": 1}}), encoding="utf-8")
        monkeypatch.setattr(rc, "GENE", str(g))
        rc._gene_upsert("20261211", {"电力": 4})
        rc._gene_upsert("20261211", {"电力": 4})     # 幂等
        d = json.loads(g.read_text(encoding="utf-8"))
        assert d["2026-12-11"] == {"电力": 4}
        assert d["2026-12-10"] == {"x": 1}


class TestDirectionPosition:
    """方向层与仓位层：选股对了但方向/仓位错，账本必须能指出来。"""

    def _plan(self, zt=60, cap=30, stage="分歧"):
        return {"posture": {"stage": stage, "position_cap_pct": cap, "mood": {"zt": zt}},
                "pools": {}}

    def test_counter_trend_open(self, monkeypatch):
        monkeypatch.setattr(rc, "series",
                            lambda n=20: [{"date": "20261211", "zt": 30, "stage": "退潮"}])
        d = rc._direction_judge(self._plan(), "20261211")
        assert d["verdict"] == "方向错·逆势开仓" and d["ratio"] == 0.5

    def test_missed_rally(self, monkeypatch):
        monkeypatch.setattr(rc, "series",
                            lambda n=20: [{"date": "20261211", "zt": 80, "stage": "主升"}])
        assert rc._direction_judge(self._plan(zt=30, cap=0),
                                   "20261211")["verdict"] == "方向错·踏空"

    def test_direction_ok(self, monkeypatch):
        monkeypatch.setattr(rc, "series",
                            lambda n=20: [{"date": "20261211", "zt": 55, "stage": "分歧"}])
        assert rc._direction_judge(self._plan(), "20261211")["verdict"] == "方向对"

    def test_heavy_loser(self):
        rows = [{"hit": True, "ret_pct": -5.0, "size_pct": 20},
                {"hit": True, "ret_pct": 5.0, "size_pct": 5}]
        p = rc._position_judge(rows)
        assert p["verdict"] == "仓位错·重仓拖累" and p["diff"] < -0.5

    def test_heavy_winner(self):
        rows = [{"hit": True, "ret_pct": 5.0, "size_pct": 20},
                {"hit": True, "ret_pct": -5.0, "size_pct": 5}]
        assert rc._position_judge(rows)["verdict"] == "仓位对·重仓占优"


class TestSignal:
    """信号体检：统计口径错一天，开关就会被错误地关掉或打开。"""

    def test_agg(self):
        rows = [{"red": True, "open_prem": 2.0, "close_ret": 8.0, "zt_again": True},
                {"red": False, "open_prem": -2.0, "close_ret": -4.0, "zt_again": False}]
        a = rc._sig_agg(rows)
        assert a["n"] == 2 and a["red_rate"] == 50.0
        assert a["open_prem"] == 0.0 and a["close_ret"] == 2.0 and a["zt_rate"] == 50.0

    def test_sealed_events_parse(self, tmp_path, monkeypatch):
        fb = tmp_path / "reports" / "logs" / "fb_samples"
        fb.mkdir(parents=True)
        (fb / "fb_20261211.jsonl").write_text(
            '{"event":"sealed","code":"600001","name":"A","first_time":"093500","lianban":1}\n'
            '{"code":"600002","ts":1}\n', encoding="utf-8")
        monkeypatch.setattr(rc, "REPORTS", str(tmp_path / "reports"))
        ev = rc._sealed_events("20261211")
        assert len(ev) == 1 and ev[0]["code"] == "600001"

    def test_no_samples_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc, "REPORTS", str(tmp_path / "none"))
        assert rc.signal_attribution(5) == {}


class TestDailyReport:
    def _seed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rc, "REPORTS", str(tmp_path / "reports"))
        rows = []
        for d, inds in [("20261209", ["半导体", "电力"]),
                        ("20261210", ["半导体"]),
                        ("20261211", ["半导体", "旅游"])]:
            rows.append({"date": d, "zt": 50, "dt": 5, "zb_rate": 25, "seal_rate": 75,
                         "max_board": 4, "gap": 0, "prev_zt_premium": 2.0,
                         "prev_zt_red_rate": 60, "prev_zt_zt_rate": 20,
                         "up": 2500, "down": 2200, "adv_dec": 1.14, "big_loss": 90,
                         "stage": "分歧",
                         "top_industries": [{"industry": i, "zt": 3} for i in inds]})
        (tmp_path / "hist.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    def test_streak_counts_consecutive_days(self, monkeypatch, tmp_path):
        self._seed(monkeypatch, tmp_path)
        st = {x["industry"]: x["streak"] for x in rc.industry_streak(10)}
        assert st["半导体"] == 3            # 连续三天在榜
        assert "电力" not in st             # 只出现一天且已断榜

    def test_report_has_sections(self, monkeypatch, tmp_path):
        self._seed(monkeypatch, tmp_path)
        path = rc.daily_report("20261211")
        txt = open(path, encoding="utf-8").read()
        for kw in ("复盘日报", "今日定论", "涨跌家数", "大面数", "明日三条动作"):
            assert kw in txt, kw
        assert path.endswith("review_daily_20261211.md")
