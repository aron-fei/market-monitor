"""可打 → 待确认买入单（2026-12-12 用户口径）。"""
from datetime import datetime
import pulse

PAYLOAD = {
    "ts": "2026-12-12 09:36:00",
    "items": [
        {"code": "000066", "name": "中国长城", "verdict": "可打", "trigger_price": 16.2,
         "theme": "华为昇腾", "lianban": 1, "first_time_h": "09:35", "score": 86},
        {"code": "300750", "name": "宁德时代", "verdict": "观察", "trigger_price": 260.0,
         "theme": "锂电", "lianban": 1, "first_time_h": "10:02", "score": 62},
        {"code": "688981", "name": "中芯国际", "verdict": "可打", "trigger_price": 88.8,
         "theme": "半导体", "lianban": 2, "first_time_h": "09:41", "score": 80},
    ],
}

def _mk(calls):
    def build(**kw):
        calls.append(kw)
        return {"symbol": kw["code"], "suggest_price": kw["price"]}, ""
    return build

def test_intraday_writes_only_buyable():
    calls = []
    n, codes = pulse.auto_confirm(PAYLOAD, _mk(calls), now=datetime(2026, 12, 14, 9, 36))
    assert (n, codes) == (2, ["000066", "688981"])
    assert calls[0]["price"] == 16.2 and calls[0]["source"] == "盘中指令台"
    assert "1板" in calls[0]["why"] and "分86" in calls[0]["why"]

def test_weekend_and_closed_hours_no_write():
    calls = []
    for t in (datetime(2026, 12, 12, 10, 0),        # 周六
              datetime(2026, 12, 14, 9, 20),        # 集合竞价前
              datetime(2026, 12, 14, 11, 40),       # 午休
              datetime(2026, 12, 14, 15, 20)):      # 收盘后
        assert pulse.auto_confirm(PAYLOAD, _mk(calls), now=t) == (0, [])
    assert calls == []

def test_same_code_once_per_day():
    calls, seen = [], {}
    d = datetime(2026, 12, 14, 10, 0)
    assert pulse.auto_confirm(PAYLOAD, _mk(calls), now=d, seen=seen)[0] == 2
    assert pulse.auto_confirm(PAYLOAD, _mk(calls), now=d, seen=seen)[0] == 0
    assert len(calls) == 2

def test_build_error_does_not_block_others():
    calls = []
    inner = _mk(calls)
    def build(**kw):
        if kw["code"] == "000066":
            return None, "价格无效"
        return inner(**kw)
    n, codes = pulse.auto_confirm(PAYLOAD, build, now=datetime(2026, 12, 14, 9, 40))
    assert (n, codes) == (1, ["688981"])

def test_bad_price_skipped():
    calls = []
    p = {"items": [{"code": "000001", "name": "平安银行", "verdict": "可打",
                    "trigger_price": None, "score": 80}]}
    assert pulse.auto_confirm(p, _mk(calls), now=datetime(2026, 12, 14, 9, 40)) == (0, [])
    assert calls == []

def test_limit_caps_per_tick():
    calls = []
    items = [{"code": f"00000{i}", "name": f"股{i}", "verdict": "可打",
              "trigger_price": 10.0, "lianban": 1, "score": 80} for i in range(10)]
    n, codes = pulse.auto_confirm({"items": items}, _mk(calls),
                                  now=datetime(2026, 12, 14, 9, 40), limit=3)
    assert n == 3 and len(codes) == 3
