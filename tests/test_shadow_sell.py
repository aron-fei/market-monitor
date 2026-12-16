"""影子账本卖出口径（2026-12-16 用户定：策略必须负责卖出，按策略卖价结算）。"""
import json

import pytest

import shadow_book as sb


@pytest.fixture()
def book(tmp_path, monkeypatch):
    bp = tmp_path / "shadow_book.json"
    bp.write_text(json.dumps({"cash_init": 500000, "trades": []}), encoding="utf-8")
    monkeypatch.setattr(sb, "BOOK", bp)
    monkeypatch.setattr(sb, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(sb, "_price_at", lambda code, hhmm="0940": 0.0)
    return bp


def _put(bp, trades):
    bp.write_text(json.dumps({"cash_init": 500000, "trades": trades}, ensure_ascii=False),
                  encoding="utf-8")


def _trade(code="002045", px=11.13, lots=10, day="2026-12-16"):
    return {"open_date": day, "open_ts": "09:31:00", "code": code, "name": "国光电器",
            "px": px, "lots": lots, "shares": lots * 100, "amount": px * lots * 100,
            "status": "open", "pnl": 0.0, "score": 67.0}


def test_plan_sell_gives_strategy_price(book, monkeypatch):
    """高开 → 开盘价全卖；低开 → 目标价（回平）+ 9:40 兜底。"""
    _put(book, [_trade()])
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"prev": 10.12, "open": 10.30}})
    n = sb.plan_sell("2026-12-17")
    assert n == 1
    it = json.loads((book.parent / "shadow_sell_plan_2026-12-17.json").read_text(encoding="utf-8"))["items"][0]
    assert it["action"] == "SELL_ALL" and it["price"] == 10.30 and it["fallback"] == "open"
    assert it["recommend_sell_shares"] == 1000


def test_plan_sell_weak_open_waits_for_rebound(book, monkeypatch):
    """低开 2% → SELL_LATER，目标价取回平价，兜底时点 9:40。"""
    _put(book, [_trade()])
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"prev": 12.00, "open": 11.76}})
    sb.plan_sell("2026-12-17")
    it = json.loads((book.parent / "shadow_sell_plan_2026-12-17.json").read_text(encoding="utf-8"))["items"][0]
    assert it["action"] == "SELL_LATER" and it["price"] == 12.00 and it["fallback"] == "0940"


def test_plan_sell_strong_open_sells_half(book, monkeypatch):
    _put(book, [_trade(lots=10)])
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"prev": 10.12, "open": 10.70}})
    sb.plan_sell("2026-12-17")
    it = json.loads((book.parent / "shadow_sell_plan_2026-12-17.json").read_text(encoding="utf-8"))["items"][0]
    assert it["action"] == "SELL_HALF" and it["recommend_sell_lots"] == 5


def test_settle_uses_strategy_price(book, monkeypatch):
    """核心：结算价必须是策略给的价，不是开盘价。"""
    _put(book, [_trade()])
    (book.parent / "shadow_sell_plan_2026-12-17.json").write_text(json.dumps(
        {"date": "2026-12-17", "items": [{"symbol": "002045", "action": "SELL_ALL",
                                          "price": 10.30, "fallback": "open",
                                          "recommend_sell_shares": 1000}]}), encoding="utf-8")
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"open": 10.85, "high": 10.9,
                                                               "low": 10.2, "last": 10.5}})
    assert sb.settle("2026-12-17") == 1
    t = json.loads(book.read_text(encoding="utf-8"))["trades"][0]
    assert t["status"] == "closed"
    assert t["exit_px"] == 10.30               # 策略价，不是开盘价 10.85
    assert t["exit_rule"] == "strategy_signal:SELL_ALL"
    assert t["pnl"] < 0                        # 10.30 < 成本 11.13


def test_settle_no_plan_keeps_holding(book, monkeypatch):
    """策略今天没给卖价 → 不结算、继续持有（不再自己拍开盘价）。"""
    _put(book, [_trade()])
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"open": 10.85}})
    assert sb.settle("2026-12-17") == 0
    t = json.loads(book.read_text(encoding="utf-8"))["trades"][0]
    assert t["status"] == "open"


def test_settle_half_keeps_rest_open(book, monkeypatch):
    """SELL_HALF：按策略价结一半，剩一半继续 open，记一条 legs。"""
    _put(book, [_trade(lots=10)])
    (book.parent / "shadow_sell_plan_2026-12-17.json").write_text(json.dumps(
        {"date": "2026-12-17", "items": [{"symbol": "002045", "action": "SELL_HALF",
                                          "price": 12.00, "fallback": "open",
                                          "recommend_sell_lots": 5,
                                          "recommend_sell_shares": 500}]}), encoding="utf-8")
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"open": 12.00, "high": 12.3,
                                                               "last": 12.1}})
    assert sb.settle("2026-12-17") == 1
    t = json.loads(book.read_text(encoding="utf-8"))["trades"][0]
    assert t["status"] == "open" and t["lots"] == 5 and t["shares"] == 500
    assert t["legs"][0]["exit_px"] == 12.00 and t["pnl"] > 0
    assert t["half_done"] is True


def test_settle_later_falls_back_to_0940(book, monkeypatch):
    """SELL_LATER 目标价没摸到 → 按 9:40 时点价成交，并写明兜底口径。"""
    _put(book, [_trade()])
    (book.parent / "shadow_sell_plan_2026-12-17.json").write_text(json.dumps(
        {"date": "2026-12-17", "items": [{"symbol": "002045", "action": "SELL_LATER",
                                          "price": 12.00, "fallback": "0940",
                                          "recommend_sell_shares": 1000}]}), encoding="utf-8")
    monkeypatch.setattr(sb, "_price_at", lambda code, hhmm="0940": 11.40)
    monkeypatch.setattr(sb, "quote", lambda codes: {"002045": {"open": 11.76, "high": 11.90,
                                                               "last": 11.2}})
    assert sb.settle("2026-12-17") == 1
    t = json.loads(book.read_text(encoding="utf-8"))["trades"][0]
    assert t["exit_px"] == 11.40 and t["exit_how"] == "fallback_0940"
    assert t["signal_px"] == 12.00              # 策略给的目标价留痕


# ---------------- 幽灵单隔离（2026-12-16 复盘自查） ----------------
def test_valid_row_rejects_off_hours():
    """22:35 / 07:49 出的单不是真实交易时段的价，不能进统计。"""
    assert sb._valid_row({"ts": "22:35:52", "px": 10.0})[0] is False
    assert sb._valid_row({"ts": "07:49:55", "px": 8.0})[0] is False
    assert sb._valid_row({"ts": "09:36:16", "px": 11.13})[0] is True
    assert sb._valid_row({"ts": "14:50:00", "px": 2.77})[0] is True
    assert sb._valid_row({"ts": "09:36:16", "px": 0})[0] is False


def test_quarantine_marks_invalid_and_keeps_trace(book):
    _put(book, [_trade()])
    trades = json.loads(book.read_text(encoding="utf-8"))["trades"]
    trades[0]["open_ts"] = "22:35:52"          # 幽灵单
    _put(book, trades)
    assert sb.quarantine() == 1
    t = json.loads(book.read_text(encoding="utf-8"))["trades"][0]
    assert t["status"] == "invalid" and "非交易时段" in t["invalid_reason"]
    assert t["code"] == "002045"               # 不删除，留痕


def test_scorecard_excludes_invalid(book, monkeypatch):
    """打分卡只统计有效样本，并写明隔离了几笔。"""
    good = _trade()
    bad = dict(_trade(code="000002", px=8.0, lots=1), open_ts="07:49:55",
               status="closed", pnl=-509.15, pnl_pct=-63.64, exit_px=2.96)
    _put(book, [dict(good, status="closed", pnl=100.0, pnl_pct=0.9, exit_px=11.23), bad])
    sb.quarantine()
    out = sb.scorecard(write=False)
    assert "样本 1 笔" in out and "已隔离 1 笔" in out
    assert "-63.64%" not in out


def test_intel_session_gate():
    import intel_sentinel as I
    from datetime import datetime as DT
    assert I.in_session(DT(2026, 12, 16, 9, 25)) is True
    assert I.in_session(DT(2026, 12, 16, 14, 50)) is True
    assert I.in_session(DT(2026, 12, 15, 22, 35)) is False
    assert I.in_session(DT(2026, 12, 16, 7, 49)) is False
