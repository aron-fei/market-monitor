"""确认台：整单全跳过 / 旧 DOM 点买入（2026-12-16 用户报的两个现象）。

现象一：把最后一张单点「不买」后，弹窗不关、卡在最后一行；再点「买入」还报错。
现象二：待确认单文件偶发变成 items: []（12-15 13:16、12-16 10:10）。
根因都在：skip 把 items 删空后，前端只在写库成功时才关窗，后端还把空单留在 pending。
"""
import json
from datetime import datetime

import pytest

import app as app_module


@pytest.fixture()
def pending(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "REPORTS_DIR", tmp_path)
    day = datetime.now().strftime("%Y-%m-%d")
    f = tmp_path / f"pending_buy_confirm_盘中_{day}.json"
    f.write_text(json.dumps({
        "date": day, "session": "13:40", "deadline": "15:00", "status": "pending",
        "items": [{"name": "国光电器", "symbol": "002045", "suggest_price": 11.13,
                   "suggest_lots": 1, "suggest_shares": 100, "note": ""}],
    }, ensure_ascii=False), encoding="utf-8")
    return f


def test_skip_last_item_closes_file(pending):
    """最后一张单被跳过 → 文件收口成 .confirmed.json，不再留一个空的 pending。"""
    with app_module.app.test_client() as c:
        r = c.post("/api/confirm/buy", json={"file": pending.name, "symbol": "002045",
                                             "action": "skip"})
    d = r.get_json()
    assert d["ok"] and d["remaining"] == 0 and d["items"] == []
    assert d["all_done"] is True and d["status"] == "skipped"
    assert not pending.exists()
    done = pending.parent / (pending.name[:-5] + ".confirmed.json")
    assert done.exists()
    body = json.loads(done.read_text(encoding="utf-8"))
    assert body["status"] == "skipped" and body["all_skipped_at"]


def test_buy_on_already_skipped_item_is_stale(pending):
    """旧 DOM 上点「买入」：返回 kind=stale，前端据此刷新而不是弹报错。"""
    with app_module.app.test_client() as c:
        c.post("/api/confirm/buy", json={"file": pending.name, "symbol": "002045",
                                        "action": "skip"})
        f2 = pending
        # 模拟文件还在（例如用户点的是更早那份单）
        f2.write_text(json.dumps({"date": "2026-12-16", "session": "13:40",
                                  "status": "pending", "items": []}, ensure_ascii=False),
                      encoding="utf-8")
        r = c.post("/api/confirm/buy", json={"file": f2.name, "symbol": "002045",
                                             "action": "buy"})
    d = r.get_json()
    assert d["ok"] is False and d["kind"] == "stale"


def test_skip_one_of_two_keeps_file_pending(tmp_path, monkeypatch):
    """跳过一半：文件仍在、items 剩 1，不能提前收口。"""
    monkeypatch.setattr(app_module, "REPORTS_DIR", tmp_path)
    day = datetime.now().strftime("%Y-%m-%d")
    f = tmp_path / f"pending_buy_confirm_盘中_{day}.json"
    f.write_text(json.dumps({
        "date": day, "session": "13:40", "status": "pending",
        "items": [{"name": "国光电器", "symbol": "002045", "suggest_price": 11.13,
                   "suggest_lots": 1, "suggest_shares": 100},
                  {"name": "广宇集团", "symbol": "002133", "suggest_price": 2.77,
                   "suggest_lots": 1, "suggest_shares": 100}],
    }, ensure_ascii=False), encoding="utf-8")
    with app_module.app.test_client() as c:
        r = c.post("/api/confirm/buy", json={"file": f.name, "symbol": "002133",
                                             "action": "skip"})
    d = r.get_json()
    assert d["ok"] and d["remaining"] == 1 and d["all_done"] is False
    assert f.exists()
    assert json.loads(f.read_text(encoding="utf-8"))["items"][0]["symbol"] == "002045"
