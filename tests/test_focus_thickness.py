"""复盘焦点池必须吃封单厚度（2026-12-16 复盘自查 ④）。

今天的事实：焦点池把电科芯片（封单占流通 0.07%）、兆威机电（0.87%）列成"换手接力"，
却漏了封单占流通 11.3% 的广宇集团 —— 因为旧排序键是成交额，不是封单厚度。
"""


class _MD:
    def __init__(self, zt, zb=None):
        self.zt_pool = zt
        self.zb_pool = zb or []


def _p(code, name, lb, fund, mv, amount, turnover, first="093000"):
    return {"code": code, "name": name, "lianban": lb, "fund_yi": fund, "mv_yi": mv,
            "amount_yi": amount, "turnover": turnover, "pct": 10.0,
            "first_time": first, "break_count": 0}


def test_relay_pool_sorted_by_seal_thickness():
    import review_deep
    zt = [
        _p("003021", "兆威机电", 2, 2.0, 229.0, 20.12, 8.97, "093100"),   # 占流通 0.87% 薄封
        _p("600877", "电科芯片", 2, 0.11, 147.0, 8.29, 5.83, "095100"),   # 0.07% 极薄
        _p("002133", "广宇集团", 2, 2.41, 21.0, 1.24, 5.79),              # 11.48% 最厚
    ]
    pool = review_deep.wind_vane(_MD(zt))
    relay = [x for x in pool if x["kind"] == "relay"]
    assert [x["code"] for x in relay] == ["002133"]       # 只有广宇够厚，且排第一
    assert relay[0]["seal_flow_pct"] > 10
    assert "封单" in relay[0]["why"]


def test_focus_items_carry_thickness():
    import review_deep
    zt = [_p("002045", "国光电器", 1, 2.35, 63.0, 3.07, 4.86)]
    pool = review_deep.wind_vane(_MD(zt))
    assert pool and all("seal_flow_pct" in x for x in pool if x["src"] == "zt")
    gg = [x for x in pool if x["code"] == "002045"][0]
    assert abs(gg["seal_flow_pct"] - 3.73) < 0.05


def test_current_copy_resync_on_content_change(tmp_path, monkeypatch):
    """asof 相同但内容变了也要重写 current 副本，否则下游读旧焦点池。"""
    import json
    import review_gate
    monkeypatch.setattr(review_gate, "REPORTS", tmp_path)
    review_gate._sync_current_copy({"asof": "2026-12-17", "focus": [{"name": "A"}]},
                                   log=lambda *a: None)
    review_gate._sync_current_copy({"asof": "2026-12-17", "focus": [{"name": "B"}]},
                                   log=lambda *a: None)
    cur = json.load(open(tmp_path / "trade_gate_current.json", encoding="utf-8"))
    assert cur["focus"][0]["name"] == "B"
