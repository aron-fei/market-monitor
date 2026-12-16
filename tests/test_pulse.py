# -*- coding: utf-8 -*-
"""pulse 盘中指令引擎单测：决策分支、归因文案、退潮/新催化识别。"""
import pytest

import pulse


def _zt(code="000001", name="测试股", lb=1, ft="093500", fund=1.2, amt=4.0,
        zb=0, ind="软件开发", price=10.0, pct=10.0):
    return {"code": code, "name": name, "lianban": lb, "first_time": ft,
            "fund_yi": fund, "amount_yi": amt, "zb_times": zb,
            "industry": ind, "price": price, "pct": pct}


def _theme(name, codes, kind="concept", count=None, max_lb=1, zdf=3.0,
           up=10, down=2, lead="甲"):
    stocks = [{"code": c, "lianban": max_lb if i == 0 else 1,
               "first_time": "093000" if i == 0 else "100000"} for i, c in enumerate(codes)]
    return {"name": name, "kind": kind, "count": count if count is not None else len(codes),
            "max_lianban": max_lb, "zdf": zdf, "up_count": up, "down_count": down,
            "lead": lead, "stocks": stocks}


def _snap(*rows):
    return {"zt_pool_all": list(rows)}


class TestVerdict:
    def test_first_board_strong_theme_is_buyable(self):
        rows = [_zt(code=f"00000{i}") for i in range(5)]
        g = [_theme("华为昇腾", [r["code"] for r in rows], lead="测试股")]
        out = pulse.build(_snap(*rows), g, heat={"华为昇腾": {"count": 3, "titles": ["昇腾芯片发布"]}},
                          cap=20)
        top = out["items"][0]
        assert top["verdict"] == "可打"
        assert top["size_pct"] == 20
        assert "5 家涨停" in top["reason"]
        assert "昇腾芯片发布" in top["reason"]

    def test_late_seal_not_buyable(self):
        rows = [_zt(ft="142500", fund=0.1, amt=6.0)]
        g = [_theme("某题材", ["000001"], count=3)]
        out = pulse.build(_snap(*rows), g)
        assert out["items"][0]["verdict"] != "可打"

    def test_broken_but_resealed_is_reseal_not_waiting(self):
        """已经封回来的票不能还写「等回封」——2026-12-16 兆威机电回封了界面仍提示等回封。"""
        rows = [_zt(zb=2, fund=2.4)]
        out = pulse.build(_snap(*rows), [_theme("某题材", ["000001"], count=5)])
        it = out["items"][0]
        assert it["verdict"] == "回封"
        assert "已回封" in it["reason"]

    def test_reopen_without_seal_waits_reseal(self):
        """封单为 0（正在炸板中）才是真正的「等回封」。"""
        rows = [_zt(zb=1, fund=0.0)]
        out = pulse.build(_snap(*rows), [_theme("某题材", ["000001"], count=5)])
        it = out["items"][0]
        assert it["verdict"] == "等回封"
        assert "待回封" in it["reason"]

    def test_repeated_break_gives_up(self):
        """炸板 ≥3 次还在板上 = 反复破板，直接放弃（双环传动 13 次那种）。"""
        rows = [_zt(zb=13, fund=0.6)]
        out = pulse.build(_snap(*rows), [_theme("某题材", ["000001"], count=5)])
        it = out["items"][0]
        assert it["verdict"] == "放弃"
        assert "反复破板" in it["reason"]

    def test_high_board_never_buy(self):
        rows = [_zt(lb=6)]
        out = pulse.build(_snap(*rows), [_theme("某题材", ["000001"], count=6, max_lb=6)])
        assert out["items"][0]["verdict"] == "高位不追"
        assert out["items"][0]["size_pct"] is None

    def test_no_theme_falls_back_to_industry(self):
        rows = [_zt(ind="电力")]
        out = pulse.build(_snap(*rows), [], groups_ind=[{"industry": "电力", "count": 4,
                                                        "max_lianban": 1, "lead": "某电力"}])
        assert out["items"][0]["theme"] == "电力"
        assert out["items"][0]["theme_kind"] == "industry"


class TestRole:
    def test_leader_detected_by_board_and_time(self):
        rows = [_zt(code="000001", ft="093100", lb=2), _zt(code="000002", ft="100000", lb=2)]
        g = [_theme("题材A", ["000001", "000002"], count=5, max_lb=2)]
        out = pulse.build(_snap(*rows), g)
        by = {x["code"]: x for x in out["items"]}
        assert by["000001"]["role"] == "龙头"
        assert by["000002"]["role"] == "同板"

    def test_follower(self):
        rows = [_zt(code="000001", lb=3), _zt(code="000002", lb=1)]
        g = [_theme("题材A", ["000001", "000002"], count=4, max_lb=3)]
        out = pulse.build(_snap(*rows), g)
        by = {x["code"]: x for x in out["items"]}
        assert by["000002"]["role"] == "跟风"


class TestSignals:
    def test_fade_detected_when_board_red_but_sector_down(self):
        rows = [_zt()]
        g = [_theme("包装印刷", ["000001"], count=4, zdf=-1.8, up=5, down=9)]
        out = pulse.build(_snap(*rows), g)
        assert out["fade"] and out["fade"][0]["theme"] == "包装印刷"
        assert "内部在分化" in out["fade"][0]["note"]

    def test_hot_detected_when_news_without_zt(self):
        rows = [_zt()]
        out = pulse.build(_snap(*rows), [],
                          heat={"固态电池": {"count": 3, "titles": ["固态电池量产"]}})
        assert out["hot"] and out["hot"][0]["theme"] == "固态电池"
        assert "下一个发酵点" in out["hot"][0]["note"]

    def test_no_hot_when_theme_already_has_zt(self):
        rows = [_zt()]
        g = [_theme("固态电池", ["000001"], count=4)]
        out = pulse.build(_snap(*rows), g,
                          heat={"固态电池": {"count": 3, "titles": ["x"]}})
        assert not out["hot"]


class TestPrices:
    """涨停池的 price 就是当日涨停价（东财「最新价」），不能再乘一次涨幅。

    2026-12-16 之前这一行算的是 收盘价*(1+涨跌幅)，涨停池行没有 price 字段，
    于是 34 只票的打板价/止损/仓位全是 None，界面三项空白，我只好手写报价，
    结果把国光电器的跌停价 9.11 当涨停价报给了用户。
    """

    def test_trigger_uses_board_price_directly(self):
        out = pulse.build(_snap(_zt(price=11.13)), [])
        it = out["items"][0]
        assert it["trigger_price"] == 11.13
        assert it["stop_price"] == 10.35          # 涨停价 x (1-7%)

    def test_no_price_no_trigger(self):
        out = pulse.build(_snap(_zt(price=None)), [])
        assert out["items"][0]["trigger_price"] is None

    def test_seat_attribution_in_reason(self):
        out = pulse.build(_snap(_zt()), [],
                          lhb={"000001": {"net_yi": 2.83, "read": "章盟主买入"}})
        assert "昨龙虎榜净买 2.83亿" in out["items"][0]["reason"]
        assert "章盟主" in out["items"][0]["reason"]


def _env(state="发酵", zdf=2.0, up=10, down=3, today=6, prev=4):
    return {"theme": "题材A", "state": state, "zt_today": today, "zt_prev": prev,
            "ratio": round(today / prev, 2) if prev else None,
            "zdf": zdf, "down_gt_up": bool(up is not None and down is not None and down > up),
            "note": f"题材A 今日 {today} 家 / 昨 {prev} 家"}


class TestBoardEnv:
    def test_ferment(self):
        rows = [{"code": "000001"}]
        g = [_theme("题材A", ["000001"], count=6)]
        env = pulse.board_env("000001", g, prev_map={"题材A": 4})
        assert env["state"] == "发酵" and env["ratio"] == 1.5

    def test_cool(self):
        g = [_theme("题材A", ["000001"], count=3)]
        env = pulse.board_env("000001", g, prev_map={"题材A": 6})
        assert env["state"] == "降温"

    def test_no_base(self):
        g = [_theme("题材A", ["000001"], count=3)]
        env = pulse.board_env("000001", g, prev_map={})
        assert env["state"] == "未知" and "无昨日基准" in env["note"]

    def test_not_in_theme(self):
        env = pulse.board_env("999999", [_theme("题材A", ["000001"], count=3)])
        assert env["theme"] is None and env["state"] == "未知"


class TestAdjudicate:
    def test_sell_all_downgraded_when_board_ferment(self):
        """中国长城教训：低开 -4% 但板块还在发酵，不砍在坑里。"""
        a, why = pulse.adjudicate("SELL_ALL", -4.0, _env("发酵"))
        assert a == "HOLD_TIGHT" and "低开常态" in why

    def test_sell_all_kept_on_hard_stop(self):
        a, why = pulse.adjudicate("SELL_ALL", -7.5, _env("发酵"))
        assert a == "SELL_ALL" and "硬止损" in why

    def test_sell_all_kept_when_board_cooling(self):
        a, why = pulse.adjudicate("SELL_ALL", -3.0, _env("降温"))
        assert a == "SELL_ALL" and why is None

    def test_sell_all_kept_when_board_down_more_than_up(self):
        a, _ = pulse.adjudicate("SELL_ALL", -3.0, _env("持平", up=3, down=9))
        assert a == "SELL_ALL"

    def test_hold_upgraded_when_board_fading(self):
        a, why = pulse.adjudicate("HOLD", -2.0, _env("退潮"))
        assert a == "SELL_HALF" and "板块转弱" in why

    def test_hold_kept_when_board_strong(self):
        a, why = pulse.adjudicate("HOLD", 3.0, _env("发酵"))
        assert a == "HOLD" and why is None

    def test_half_downgraded_when_board_strong(self):
        a, _ = pulse.adjudicate("SELL_HALF", -1.0, _env("发酵"))
        assert a == "HOLD_TIGHT"

    def test_unknown_board_respects_original(self):
        a, why = pulse.adjudicate("SELL_ALL", -3.0, _env("未知"))
        assert a == "SELL_ALL" and why is None


class TestBuildPositions:
    def test_override_recorded_and_sorted(self):
        rows = [{"code": "000001", "name": "甲", "pct": -4.0, "action": "SELL_ALL",
                 "reason": "跌破均价", "pnl_pct": -3.0},
                {"code": "000002", "name": "乙", "pct": -2.0, "action": "HOLD",
                 "reason": "正常持有", "pnl_pct": 1.0}]
        g = [_theme("题材A", ["000001"], count=6),
             _theme("题材B", ["000002"], count=1, zdf=-2.0, up=2, down=8)]
        out = pulse.build_positions(rows, g, prev_map={"题材A": 4, "题材B": 5})
        by = {x["code"]: x for x in out}
        assert by["000001"]["final_action"] == "HOLD_TIGHT"
        assert by["000001"]["overridden"] is True
        assert by["000002"]["final_action"] == "SELL_HALF"
        assert out[0]["final_action"] == "SELL_HALF"   # 卖出动作排前面


class TestBoardScan:
    def test_new_start_when_prev_zero_or_missing(self):
        g = [_theme("电力", ["000001", "000002", "000003"], count=4, max_lb=1)]
        rows = pulse.board_scan(g, prev_map={"电力": 0}, prev_date="2026-12-10")
        assert rows[0]["state"] == "新启动"

    def test_accelerate(self):
        g = [_theme("光模块", ["000001"], count=8, max_lb=2)]
        rows = pulse.board_scan(g, prev_map={"光模块": 4}, prev_date="2026-12-10")
        assert rows[0]["state"] == "加速"

    def test_cool(self):
        g = [_theme("旅游", ["000001"], count=3, max_lb=3)]
        rows = pulse.board_scan(g, prev_map={"旅游": 6}, prev_date="2026-12-10")
        assert rows[0]["state"] == "降温"

    def test_fill_candidates_only_when_leader_high(self):
        stocks = [{"code": "000001", "name": "龙一", "lianban": 4},
                  {"code": "000002", "name": "补涨甲", "lianban": 1},
                  {"code": "000003", "name": "补涨乙", "lianban": 1}]
        g = [{"name": "题材X", "kind": "concept", "count": 5, "max_lianban": 4,
              "zdf": 3.0, "up_count": 10, "down_count": 2, "lead": "龙一", "stocks": stocks}]
        rows = pulse.board_scan(g, prev_map={"题材X": 5}, prev_date="2026-12-10")
        assert rows[0]["lead"] == "龙一"
        assert rows[0]["fill"] == ["补涨甲", "补涨乙"]
        assert "补涨候选" in rows[0]["note"]

    def test_no_fill_when_flat_board(self):
        stocks = [{"code": "000001", "name": "甲", "lianban": 1},
                  {"code": "000002", "name": "乙", "lianban": 1}]
        g = [{"name": "题材Y", "kind": "concept", "count": 2, "max_lianban": 1,
              "zdf": 1.0, "up_count": 5, "down_count": 3, "lead": "甲", "stocks": stocks}]
        rows = pulse.board_scan(g, prev_map={"题材Y": 2}, prev_date="2026-12-10")
        assert rows[0]["fill"] == []


    def test_no_baseline_marked(self):
        g = [_theme("电力", ["000001", "000002", "000003"], count=4)]
        rows = pulse.board_scan(g, prev_map={}, prev_date=None)
        assert rows[0]["state"] == "基准缺失"


class TestThickness:
    """封单"厚不厚"必须单列一维：2026-12-16 广宇 49.4 被判放弃、电科 78 可打，排序反了。"""

    def test_thick_small_cap_beats_thin_big_cap(self):
        rows = [
            {"code": "002133", "name": "广宇集团", "lianban": 2, "zb_times": 0,
             "price": 2.77, "first_time": "093000", "industry": "房地产开发",
             "fund_yi": 2.47, "amount_yi": 1.23, "mv_yi": 21.0},
            {"code": "600877", "name": "电科芯片", "lianban": 2, "zb_times": 0,
             "price": 12.45, "first_time": "095114", "industry": "半导体",
             "fund_yi": 0.95, "amount_yi": 8.23, "mv_yi": 147.0},
        ]
        out = pulse.build({"zt_pool_all": rows}, [])
        by = {x["code"]: x for x in out["items"]}
        assert by["002133"]["score"] > by["600877"]["score"]
        assert by["600877"]["verdict"] != "可打"          # 封单 0.64% → 薄封
        assert "封单偏薄" in by["600877"]["reason"]

    def test_first_seal_thin_flow_blocked(self):
        """首封封单占流通 <1% 不给可打（F 项）。"""
        row = {"code": "600000", "name": "薄封票", "lianban": 1, "zb_times": 0,
               "price": 11.0, "first_time": "093000", "industry": "半导体",
               "fund_yi": 0.5, "amount_yi": 0.6, "mv_yi": 120.0}
        out = pulse.build({"zt_pool_all": [row]},
                          [{"name": "测试题材", "kind": "concept", "count": 6,
                            "max_lianban": 1, "lead": "薄封票", "zdf": 3.0,
                            "up_count": 9, "down_count": 1,
                            "stocks": [{"code": "600000", "lianban": 1,
                                        "first_time": "093000"}]}])
        it = out["items"][0]
        assert it["verdict"] in ("观察", "放弃")
        assert "封单偏薄" in it["reason"]
