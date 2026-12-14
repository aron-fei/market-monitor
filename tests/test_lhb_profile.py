# -*- coding: utf-8 -*-
"""龙虎榜体检单测：分档/去重/榜单筛选。全部注入假数据，不打网络。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lhb_profile as lp  # noqa: E402


def _row(net_yi, d1=2.0, code="600001", read="普通席位买入", date="2026-12-11"):
    return {"date": date, "code": code, "name": "测试", "net_yi": net_yi, "d1": d1,
            "read": read, "tier": lp.tier(net_yi), "inst": "机构买入" in read}


class TestTier:
    def test_buckets(self):
        assert lp.tier(3.0) == "净买>1.5亿"
        assert lp.tier(1.0) == "净买0.5-1.5亿"
        assert lp.tier(0.2) == "净买<0.5亿"
        assert lp.tier(-0.5) == "小幅净卖"
        assert lp.tier(-2.0) == "净卖>1亿"

    def test_boundary_goes_up(self):
        assert lp.tier(1.5) == "净买>1.5亿"      # 阈值含等号：1.5 亿就该跟
        assert lp.tier(0.0) == "净买<0.5亿"


class TestStats:
    def test_bucket_win_rate(self):
        rows = [_row(2.0, 5.0), _row(2.0, -1.0), _row(0.2, 0.5), _row(-0.5, -2.0)]
        st = lp.stats(rows)
        assert st["n"] == 4
        big = next(b for b in st["buckets"] if b["name"] == "净买>1.5亿")
        assert big["n"] == 2 and big["avg"] == 2.0 and big["win"] == 50.0

    def test_ignores_rows_without_next_day(self):
        rows = [_row(2.0, 5.0), {**_row(2.0), "d1": None}]
        assert lp.stats(rows)["n"] == 1

    def test_inst_split(self):
        rows = [_row(2.0, 0.1, read="2家机构买入，成功率40%"), _row(2.0, 3.0)]
        st = lp.stats(rows)
        assert st["inst"]["n"] == 1 and st["inst"]["avg"] == 0.1
        assert st["non_inst"]["n"] == 1 and st["non_inst"]["avg"] == 3.0


class TestBrief:
    def test_dedupe_same_stock(self):
        rows = [_row(2.0, code="600001"), _row(2.6, code="600001"), _row(1.8, code="600002")]
        b = lp.brief("20261211", rows=rows)
        assert len(b["follow"]) == 2            # 同一只票只留净买最大那条
        assert b["follow"][0]["code"] == "600001" and b["follow"][0]["net_yi"] == 2.6

    def test_big_buy_and_big_sell(self):
        rows = [_row(2.0, code="600001"), _row(-1.5, code="600003"), _row(-0.3, code="600004")]
        b = lp.brief("20261211", rows=rows)
        assert [x["code"] for x in b["follow"]] == ["600001"]
        assert [x["code"] for x in b["avoid"]] == ["600003"]
        assert b["weak_sell"] == 1

    def test_other_day_excluded(self):
        rows = [_row(2.0, date="2026-12-10"), _row(2.0, date="2026-12-11", code="600009")]
        b = lp.brief("20261211", rows=rows)
        assert len(b["follow"]) == 1 and b["follow"][0]["code"] == "600009"
