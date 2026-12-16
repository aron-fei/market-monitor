# -*- coding: utf-8 -*-
"""情报哨兵单测：分级 / 方向 / 题材 / 候选筛选 / 加速判据 / 待确认单落盘。"""
import json
import types
from datetime import datetime

import pytest

import intel_sentinel as I
import theme_index


# ---------------- 分级 ----------------
class TestClassify:
    def test_state_council_is_l3(self):
        lv, geo = I.classify("国务院印发《全国统一大市场建设指引》")
        assert lv == 3 and geo == "policy"

    def test_us_sanction_is_l2_plus(self):
        lv, geo = I.classify("美国商务部将多家中国芯片企业列入实体清单")
        assert lv >= 2 and geo == "us"

    def test_plain_news_is_l1(self):
        assert I.classify("某公司发布三季度分红方案")[0] == 1

    def test_disaster_downgraded(self):
        assert I.classify("某地发生地震致多人伤亡")[0] == 1
        assert I.is_droppable("某地发生地震致多人伤亡")


# ---------------- 方向 ----------------
class TestDirection:
    def test_policy_support_is_good(self):
        assert I.direction_of("工信部印发算力基础设施行动方案，支持数据中心扩容",
                              ["算力概念"], "policy") == "good"

    def test_interview_is_neg(self):
        assert I.direction_of("商务部约谈通用汽车等美国车企有关问题", ["汽车"], "other") == "neg"

    def test_sanction_on_chip_is_good_for_domestic(self):
        d = I.direction_of("美国商务部将中国多家半导体企业列入实体清单", ["半导体"], "us")
        assert d == "good"

    def test_sanction_on_non_domestic_theme_not_good(self):
        d = I.direction_of("美国商务部对某国钢铁加征关税", ["钢铁"], "us")
        assert d != "good"

    def test_neutral(self):
        assert I.direction_of("某公司发布月度经营数据", ["白酒"], "other") == "neutral"


# ---------------- 时间归一 ----------------
class TestTime:
    def test_full_datetime(self):
        assert I._norm_time("2026-12-12 18:26:11") == "12-12 18:26"

    def test_short_md(self):
        assert I._norm_time("12-12 18:26") == "12-12 18:26"

    def test_time_only(self):
        out = I._norm_time("18:26:11")
        assert out.endswith("18:26") and out.startswith(datetime.now().strftime("%m-%d"))

    def test_garbage_passthrough(self):
        assert I._norm_time("") == ""


# ---------------- 题材抽取 ----------------
class TestExtractThemes:
    def test_chinese_keyword_hits(self):
        th = I.extract_themes("800G 光模块需求超预期，CPO 渗透率提升")
        assert any("光模块" in t for t in th), th

    def test_short_ascii_not_enough_alone(self):
        """'汇聚IP、芯片设计' 不得把 RISC-V 新闻挂到短剧互动游戏。"""
        th = I.extract_themes("2026RISC-V产业发展大会在上海举办，汇聚IP、芯片设计、EDA等企业")
        assert "短剧互动游戏" not in th, th

    def test_empty(self):
        assert I.extract_themes("") == []

    def test_concept_only_no_industry(self):
        """行业名不单独产题材（汽车/钢铁这类由 index 的 concept_only 过滤）。"""
        ti = theme_index.ThemeIndex()
        ti._by_name = {"汽车": ["000001"], "汽车零部件": ["000002"]}
        ti._kinds = {"汽车": "行业", "汽车零部件": "概念"}
        ti._meta = {"汽车": 100, "汽车零部件": 50}
        assert ti.match_names("汽车零部件订单大增", concept_only=True) == ["汽车零部件"]
        assert "汽车" in ti.match_names("汽车零部件订单大增")


# ---------------- 候选筛选 ----------------
class TestPickCandidates:
    def _ti(self, mapping):
        ti = theme_index.ThemeIndex()
        ti._by_name = {k: [c for c, _ in v] for k, v in mapping.items()}
        ti._stocks = {c: n for v in mapping.values() for c, n in v}
        ti._meta = {k: len(v) for k, v in mapping.items()}
        return ti

    def _row(self, code, name="测试", price=10.0, pct=2.0, amt=3.0, mv=100, vr=1.5):
        return {"code": code, "name": name, "price": price, "pct": pct,
                "amount_yi": amt, "mv_yi": mv, "vol_ratio": vr}

    def test_filters_st_limitup_and_illiquid(self):
        ti = self._ti({"算力概念": [("000001", "甲"), ("000002", "乙"),
                                  ("000003", "ST丙"), ("000004", "丁")]})
        rows = {
            "000001": self._row("000001", "甲", pct=3.0),
            "000002": self._row("000002", "乙", pct=9.9),        # 已涨停
            "000003": self._row("000003", "ST丙"),                # ST
            "000004": self._row("000004", "丁", amt=0.1),        # 成交额太小
        }
        out = I.pick_candidates("算力概念", rows, ti, limit=5)
        assert [c for c, *_ in out] == ["000001"]

    def test_ranks_by_activity(self):
        ti = self._ti({"算力概念": [("000001", "甲"), ("000002", "乙")]})
        rows = {"000001": self._row("000001", "甲", pct=1.0, amt=1.0, vr=1.0),
                "000002": self._row("000002", "乙", pct=6.0, amt=12.0, vr=4.0)}
        out = I.pick_candidates("算力概念", rows, ti, limit=5)
        assert out[0][0] == "000002"

    def test_limit_respected(self):
        ti = self._ti({"算力概念": [(f"00000{i}", f"股{i}") for i in range(9)]})
        rows = {f"00000{i}": self._row(f"00000{i}") for i in range(9)}
        assert len(I.pick_candidates("算力概念", rows, ti, limit=3)) == 3

    def test_unknown_theme_empty(self):
        assert I.pick_candidates("不存在题材", {}, self._ti({})) == []


# ---------------- 加速判据 ----------------
class TestAccel:
    def test_strong_chg5(self):
        assert I.accel_signal(pct=5.0, chg5=3.2, vol_ratio=0.8, speed_1m=0.4)[0]

    def test_chg5_needs_volume(self):
        assert not I.accel_signal(pct=5.0, chg5=2.0, vol_ratio=1.0, speed_1m=0.4)[0]
        assert not I.accel_signal(pct=5.0, chg5=2.0, vol_ratio=2.5, speed_1m=0.4)[0]  # 量比门槛 2.0→3.0
        assert I.accel_signal(pct=5.0, chg5=2.6, vol_ratio=3.2, speed_1m=0.4)[0]

    def test_near_limit_up(self):
        assert I.accel_signal(pct=8.2, chg5=0.5, vol_ratio=2.2, speed_1m=0.5)[0]

    def test_already_limit_up_never(self):
        assert not I.accel_signal(pct=9.95, chg5=5.0, vol_ratio=9.0, speed_1m=1.0)[0]

    def test_quiet_stock_never(self):
        assert not I.accel_signal(pct=1.0, chg5=0.3, vol_ratio=1.0, speed_1m=0.05)[0]

    def test_needs_relative_strength(self):
        """普涨日全市场都在涨：跑不赢上证就不算加速（四川长虹 09:30 那类噪声）。"""
        # 大盘 +2.0%，个股 +5.0%、5 分钟 +3.2% → 只强于大盘 3 个点，仍需 >=1 点门槛
        assert I.accel_signal(pct=5.0, chg5=3.2, vol_ratio=0.8, speed_1m=0.4, mkt_pct=2.0)[0]
        # 大盘 +4.5%，个股 +5.0% → 只强 0.5 点，不出
        assert not I.accel_signal(pct=5.0, chg5=3.2, vol_ratio=0.8, speed_1m=0.4, mkt_pct=4.5)[0]

    def test_below_open_price_never(self):
        """跌破竞价开盘价就是诱多（五洲新春 10:05 那种），再强的 5 分钟涨幅也不出。"""
        assert not I.accel_signal(pct=7.4, chg5=3.5, vol_ratio=6.6, speed_1m=0.4,
                                  price=59.53, open_px=60.01)[0]
        # 站在开盘价上方才算真强
        assert I.accel_signal(pct=7.4, chg5=3.5, vol_ratio=6.6, speed_1m=0.4,
                              price=60.30, open_px=60.01)[0]

    def test_gates_are_conservative(self):
        assert I.ACCEL_WARMUP_MIN >= 3
        assert I.CONFIRM_MAX_PER_TICK <= 5
        assert I.CONFIRM_MAX_PER_DAY <= 10


# ---------------- 待确认单落盘 ----------------
class TestConfirmOrder:
    @pytest.fixture(autouse=True)
    def tmp_reports(self, tmp_path, monkeypatch):
        monkeypatch.setattr(I, "REPORTS_DIR", tmp_path)
        monkeypatch.setattr(I, "STATE_FILE", tmp_path / "intel_state.json")
        # 这两个用例考的是「额度/幂等」，题材地位闸与复盘闸门另有专门用例（TestGates）
        monkeypatch.setattr(I, "theme_rank_gate",
                            lambda *a, **k: (True, "测试放行", 3, 1))
        monkeypatch.setattr(I, "load_gate", lambda *a, **k: {})
        self.dir = tmp_path

    def test_creates_file_with_confirm_schema(self):
        item, err = I.build_confirm_items("000066", "中国长城", 10.0, "华为昇腾",
                                          "5分钟+2.0%·量比3.1", lots=3)
        assert err == "" and item["suggest_lots"] == 3
        files = list(self.dir.glob("pending_buy_confirm_*.json"))
        assert len(files) == 1
        d = json.loads(files[0].read_text(encoding="utf-8"))
        assert d["status"] == "pending" and d["deadline"] == "15:00"
        it = d["items"][0]
        for k in ("name", "symbol", "session", "suggest_price", "suggest_lots",
                  "suggest_shares", "actual_lots", "actual_shares", "is_limit_up", "note"):
            assert k in it, k
        assert it["actual_lots"] == 0 and it["suggest_shares"] == 300

    def test_appends_to_existing_pending(self, monkeypatch):
        I.build_confirm_items("000066", "中国长城", 10.0, lots=1)
        I.build_confirm_items("000002", "万科Ａ", 8.0, lots=1)
        files = list(self.dir.glob("pending_buy_confirm_*.json"))
        assert len(files) == 1, "应追加到同一份单，不能新开文件遮住旧单"
        d = json.loads(files[0].read_text(encoding="utf-8"))
        assert [i["symbol"] for i in d["items"]] == ["000066", "000002"]

    def test_idempotent_same_symbol(self):
        I.build_confirm_items("000066", "中国长城", 10.0, lots=1)
        I.build_confirm_items("000066", "中国长城", 10.2, lots=2)
        files = list(self.dir.glob("pending_buy_confirm_*.json"))
        d = json.loads(files[0].read_text(encoding="utf-8"))
        assert len(d["items"]) == 1

    def test_invalid_price_returns_error(self):
        item, err = I.build_confirm_items("000066", "中国长城", 0)
        assert item is None and err

    def test_lots_capped(self):
        item, _ = I.build_confirm_items("000066", "中国长城", 10.0, lots=999)
        assert item["suggest_lots"] == I.CONFIRM_MAX_LOTS

    def test_lots_from_cash(self):
        item, _ = I.build_confirm_items("000066", "中国长城", 10.0, cash=100000)
        # 100000*0.2 / (10*100) = 20 手
        assert item["suggest_lots"] == 20


# ---------------- tick 端到端（假 md） ----------------
class _FakeMD:
    def __init__(self, rows, hist, status="trading"):
        import threading
        self.lock = threading.RLock()
        self.full_rows = rows
        self._price_hist = hist
        self._status = status

    def snapshot(self):
        return {"market_status": self._status}


class TestTick:
    @pytest.fixture(autouse=True)
    def tmp_reports(self, tmp_path, monkeypatch):
        monkeypatch.setattr(I, "REPORTS_DIR", tmp_path)
        monkeypatch.setattr(I, "STATE_FILE", tmp_path / "intel_state.json")
        # 这两个用例考的是「额度/幂等」，题材地位闸与复盘闸门另有专门用例（TestGates）
        monkeypatch.setattr(I, "theme_rank_gate",
                            lambda *a, **k: (True, "测试放行", 3, 1))
        monkeypatch.setattr(I, "load_gate", lambda *a, **k: {})
        self.dir = tmp_path

    def _sentinel(self, watch):
        s = I.IntelSentinel.__new__(I.IntelSentinel)
        import threading
        s._lock = threading.RLock()
        s._watch = watch
        s._signals, s._fired = [], {}
        s._items, s._clues, s._src_state = [], [], {}
        s._seen = set()
        return s

    def test_accelerating_watch_fires_and_writes_order(self):
        s = self._sentinel([{"code": "000066", "name": "中国长城", "theme": "华为昇腾",
                             "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")}])
        # 2026-12-14 门槛收紧后：5 分钟 +2.7%、量比 3.5 才够（原 1.5%/2.0 会放噪声进来）
        rows = [{"code": "000066", "name": "中国长城", "price": 10.0, "pct": 6.0,
                 "vol_ratio": 3.5, "speed_1m": 0.5, "amount_yi": 5.0, "mv_yi": 100}]
        hist = [(1000.0, {"000066": 3.3}), (1300.0, {"000066": 6.0})]
        s.tick(_FakeMD(rows, hist))
        assert len(s._signals) == 1
        sig = s._signals[0]
        assert sig["code"] == "000066" and "确认单" in sig["voice"]
        assert list(self.dir.glob("pending_buy_confirm_*.json")), "应生成待确认买入单"

    def test_no_repeat_same_day(self):
        s = self._sentinel([{"code": "000066", "name": "中国长城", "theme": "华为昇腾",
                             "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")}])
        # 2026-12-14 门槛收紧后：5 分钟 +2.7%、量比 3.5 才够（原 1.5%/2.0 会放噪声进来）
        rows = [{"code": "000066", "name": "中国长城", "price": 10.0, "pct": 6.0,
                 "vol_ratio": 3.5, "speed_1m": 0.5, "amount_yi": 5.0, "mv_yi": 100}]
        hist = [(1000.0, {"000066": 3.3}), (1300.0, {"000066": 6.0})]
        md = _FakeMD(rows, hist)
        s.tick(md)
        s.tick(md)
        assert len(s._signals) == 1

    def test_not_trading_no_signal(self):
        s = self._sentinel([{"code": "000066", "name": "中国长城", "theme": "华为昇腾",
                             "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")}])
        rows = [{"code": "000066", "name": "中国长城", "price": 10.0, "pct": 6.0,
                 "vol_ratio": 3.0, "speed_1m": 0.5, "amount_yi": 5.0, "mv_yi": 100}]
        s.tick(_FakeMD(rows, [], status="closed"))
        assert s._signals == []


# ---------------- 题材索引纯函数 ----------------
class TestThemeIndex:
    def test_noise_filtered_and_bidirectional(self):
        rows = [
            {"SECURITY_CODE": "000066", "SECURITY_NAME_ABBR": "中国长城",
             "BOARD_NAME": "华为鲲鹏", "BOARD_TYPE": "概念"},
            {"SECURITY_CODE": "000066", "SECURITY_NAME_ABBR": "中国长城",
             "BOARD_NAME": "融资融券", "BOARD_TYPE": ""},
        ]
        idx = theme_index.build_from_rows(rows)
        assert idx["by_code"]["000066"] == ["华为鲲鹏"]
        assert "融资融券" not in idx["by_name"]
        assert idx["kinds"]["华为鲲鹏"] == "概念"

    def test_industry_kept_separately(self):
        rows = [{"SECURITY_CODE": "600019", "SECURITY_NAME_ABBR": "宝钢股份",
                 "BOARD_NAME": "钢铁", "BOARD_TYPE": "行业"}]
        idx = theme_index.build_from_rows(rows)
        assert idx["kinds"]["钢铁"] == "行业"
        assert idx["by_name"]["钢铁"] == ["600019"]


# ---------------- 竞价一字/封板 → 排队单 + 替代观察 ----------------
class _FakeTI:
    """最小题材索引替身：一字票 603667 属于「机器人」，替代票 600001 同题材。"""
    def themes_for(self, code):
        return ["机器人"] if str(code) in ("603667", "600001") else []

    def codes_for(self, name, limit=0):
        return [("603667", "五洲新春"), ("600001", "次强甲")] if name == "机器人" else []

    def name_of(self, code):
        return {"603667": "五洲新春", "600001": "次强甲"}.get(str(code), "")

    def kind_of(self, name):
        return "概念"

    def meta(self, name):
        return 30


class _SealMD:
    def __init__(self, rows):
        import threading
        self.lock = threading.Lock()
        self.full_rows = rows


def _srow(code, name, px, pct, zt, open_px, amt=8.0, vr=3.0, mv=50.0, bid1_vol=50000):
    return {"code": code, "name": name, "price": px, "pct": pct, "zt_price": zt,
            "open": open_px, "amount_yi": amt, "vol_ratio": vr, "mv_yi": mv,
            "bid1_vol": bid1_vol, "turnover": 3.0, "speed_1m": 0.0}


class TestSealedTick:
    def test_one_word_queues_order_and_spawns_substitute(self, tmp_path, monkeypatch):
        import intel_sentinel as isd
        monkeypatch.setattr(isd, "REPORTS_DIR", tmp_path)
        monkeypatch.setattr(isd, "DATA_DIR", tmp_path)
        monkeypatch.setattr(isd, "STATE_FILE", tmp_path / "state.json")
        monkeypatch.setattr(isd.theme_index, "instance", lambda: _FakeTI())
        sent = []

        def _fake_build(**kw):
            sent.append(kw)
            return {"items": [{"symbol": kw["code"]}]}, None

        monkeypatch.setattr(isd, "build_confirm_items", _fake_build)
        rows = [
            _srow("603667", "五洲新春", 61.04, 10.0, 61.04, 61.04),     # 竞价一字
            _srow("600001", "次强甲", 20.0, 5.0, 22.0, 19.8),           # 同题材未封 → 替代
        ]
        s = isd.IntelSentinel()
        s.sealed_tick(_SealMD(rows), force=True)

        assert len(sent) == 1
        assert sent[0]["limit_up"] is True
        assert sent[0].get("session", "盘中") == "盘中"   # 同一份确认单，靠 is_limit_up 区分
        assert sent[0]["price"] == 61.04        # 挂涨停价排队，不是现价
        subs = [w for w in s._watch if w.get("state") == "sub"]
        assert [w["code"] for w in subs] == ["600001"]
        assert s._signals and s._signals[0]["kind"] == "seal"
        assert "打不进买次强甲" in s._signals[0]["voice"]
        assert list(tmp_path.glob("sealed_*.json")), "封板账本应落盘，供事后复盘"

    def test_half_seal_ignored(self, tmp_path, monkeypatch):
        """8% 高开冲板再炸的（五洲新春 09:44 状态）不该被当成封板出排队单。"""
        import intel_sentinel as isd
        monkeypatch.setattr(isd, "REPORTS_DIR", tmp_path)
        monkeypatch.setattr(isd, "DATA_DIR", tmp_path)
        monkeypatch.setattr(isd, "STATE_FILE", tmp_path / "state.json")
        monkeypatch.setattr(isd.theme_index, "instance", lambda: _FakeTI())
        sent = []
        monkeypatch.setattr(isd, "build_confirm_items",
                            lambda **kw: (sent.append(kw), ({}, None))[1])
        rows = [_srow("603667", "五洲新春", 59.53, 8.15, 61.04, 60.01)]   # 现价 < 涨停价
        s = isd.IntelSentinel()
        s.sealed_tick(_SealMD(rows), force=True)
        assert sent == []


# ---------------- 2026-12-16 新增三闸 ----------------
class TestGates:
    """追高保护 / 题材地位闸 / 复盘闸门——今天这三处失真都被实盘抓到过。"""

    def test_chase_guard_blocks_spike_then_fade(self):
        """5 分钟 +5%、从当日最高回落 2.9% → 不出单（双杰电气/长盈精密那种出单即顶）。"""
        ok, why = I.chase_guard(5.0, 100.0, 103.0)
        assert not ok and "追高回落" in why

    def test_chase_guard_allows_steady_rise(self):
        ok, _ = I.chase_guard(3.0, 103.0, 103.0)     # 涨幅没到 4%
        assert ok
        ok, _ = I.chase_guard(5.0, 102.9, 103.0)     # 涨幅够但没回落
        assert ok

    def test_theme_rank_gate_pass_and_block(self):
        class _TI:
            def themes_for(self, code):
                return ["人形机器人"] if code in ("A", "B", "C", "D") else []

            def kind_of(self, t):
                return "概念"

            def codes_for(self, t):
                return [("A", "甲"), ("B", "乙"), ("C", "丙"), ("D", "丁"),
                        ("E", "戊"), ("F", "己")]

        rows = {"A": {"pct": 10.0}, "B": {"pct": 9.9}, "C": {"pct": 9.6},
                "D": {"pct": 5.0}, "E": {"pct": 3.0}, "F": {"pct": 1.0}}
        # 3 家涨停（A/B/C），B 在题材内第 2 → 放行
        ok, why, n, rank = I.theme_rank_gate("B", rows, _TI())
        assert ok and n == 3 and rank == 2 and "第 2" in why
        # D 同样在这 3 家共振题材里，但涨幅第 4 → 拦下（跟风不追）
        ok2, why2, n2, rank2 = I.theme_rank_gate("D", rows, _TI())
        assert not ok2 and n2 == 3 and rank2 == 4 and "第 4" in why2

    def test_theme_rank_gate_blocks_thin_theme(self):
        class _TI:
            def themes_for(self, code):
                return ["孤票题材"]

            def kind_of(self, t):
                return "概念"

            def codes_for(self, t):
                return [("A", "甲"), ("B", "乙")]

        rows = {"A": {"pct": 10.0}, "B": {"pct": 4.0}}
        ok, why, n, _ = I.theme_rank_gate("B", rows, _TI())
        assert not ok and n == 0 and "题材不强" in why

    def test_load_gate_missing_file_is_open(self, tmp_path):
        assert I.load_gate(tmp_path / "nope.json") == {}

    def test_load_gate_reads_hard_block(self, tmp_path):
        import json as _json
        p = tmp_path / "gate.json"
        p.write_text(_json.dumps({"stage": "退潮", "hard_block": True, "mode": "enforce",
                                  "max_board_days": 2, "position_cap_pct": 10,
                                  "source_review_date": "2026-12-15",
                                  "generated_at": "2026-12-15 15:31:32",
                                  "stage_signals": {"zt": 40, "dt": 31}}),
                     encoding="utf-8")
        g = I.load_gate(p)
        assert g["hard_block"] and g["stage"] == "退潮" and g["max_board_days"] == 2
