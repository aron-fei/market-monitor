# -*- coding: utf-8 -*-
"""排单打板监控（board_watch，2026-12-01 用户需求）

场景：底部放量雷达扫出「底部突围·首板封板」→ 用户在工作台双击/右键加入排单
（**自己在券商挂涨停排单**，本系统 DRY_RUN 不碰真实委托）→ watcher 每
BOARD_WATCH_INTERVAL 秒拉一次腾讯单票快照，盯三类抛压信号：

  💥 zt_broken   炸板：现价跌破涨停价          → 立即撤单（最高优先级）
  📉 seal_drop   封单较峰值回落 ≥50%           → 抛压过大，建议撤单
  🪶 seal_weak   封单绝对金额 < 0.3 亿          → 封单太弱，建议撤单
  🧊 sell_queue  封板但卖一队列积压 ≥0.2 亿      → 委卖压出现，注意

提醒通道：写进短线精灵事件流（kind=board_alert，level=1）→ 工作台语音播报 +
未读徽标；同一订单同一规则 BOARD_ALERT_COOLDOWN 秒内不重复。
收盘（现价时间戳过 15:00 或涨跌停价失效）自动置 status="closed"。

本模块不修改回测库、不真实下单 —— 撤单/排单动作永远由用户在券商侧执行。
"""
import json
import os
import threading
import time
from datetime import datetime

import config

try:
    import bottom_surge as _bs       # 复用其 session / symbol 工具
except Exception:                    # pragma: no cover
    _bs = None

try:
    import sprite
except Exception:                    # pragma: no cover
    sprite = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ORDERS_FILE = os.path.join(BASE_DIR, "data", config.BOARD_ORDERS_FILE)


# ---------------------------------------------------------------------------
# 纯函数：压力评估（独立出来便于单测）
# ---------------------------------------------------------------------------
def evaluate_pressure(order, quote, peak_seal_yi,
                      drop_pct=None, min_yi=None, sellq_yi=None, weak_pct=None):
    """给定订单 + 实时快照 → (alerts, new_peak, suggest_cancel)。

    quote: {"price","buy1_price","buy1_vol_shou","sell1_vol_shou","mv_yi"} 或 None。
    封单过弱阈值按流通市值百分比化（2026-12-01 用户确认）：
        effective_min = max(min_yi, mv_yi × weak_pct)
    alerts: [(rule, text, critical)]；suggest_cancel 只要有一条压力信号即为 True。
    """
    drop_pct = config.BOARD_SEAL_DROP_PCT if drop_pct is None else drop_pct
    min_yi = config.BOARD_SEAL_MIN_YI if min_yi is None else min_yi
    sellq_yi = config.BOARD_SELLQUEUE_YI if sellq_yi is None else sellq_yi
    weak_pct = config.BOARD_SEAL_WEAK_PCT if weak_pct is None else weak_pct
    zt = float(order.get("zt_price") or 0)
    if not quote or zt <= 0:
        return [], peak_seal_yi, False
    price = quote.get("price") or 0.0
    name = order.get("name") or order.get("code") or ""
    mv_yi = quote.get("mv_yi") or 0.0
    # 封单过弱有效阈值：市值百分比为主，绝对下限兜底（微盘票）
    eff_min = max(min_yi, mv_yi * weak_pct) if mv_yi > 0 else min_yi
    alerts = []
    new_peak = peak_seal_yi

    # 💥 炸板：现价跌破涨停价（买一价也不再是涨停价时同样按炸板处理）
    b1p = quote.get("buy1_price") or 0.0
    if price < zt - 1e-6 or (b1p > 0 and b1p < zt - 1e-6):
        return ([("zt_broken",
                  f"💥 {name} 已炸板！现价 {price:.2f} 跌破涨停价 {zt:.2f}，立即撤单",
                  True)], new_peak, True)

    # 封板态：封单 = 买一档挂量（买一价=涨停价）
    b1v = quote.get("buy1_vol_shou") or 0
    b1p = quote.get("buy1_price") or 0.0
    if b1v <= 0 or b1p <= 0:
        return [], new_peak, False       # 买一档无数据（快照残缺），宁可不报不误报
    seal_yi = (b1v * 100 * b1p / 1e8) if (b1p >= zt - 1e-6 and b1v > 0) else 0.0
    new_peak = max(peak_seal_yi, seal_yi)
    sq = (quote.get("sell1_vol_shou") or 0) * 100 * price / 1e8

    if seal_yi > 0 and new_peak >= eff_min * 2 \
            and seal_yi < new_peak * (1 - drop_pct / 100.0):
        alerts.append(("seal_drop",
                       f"📉 {name} 封单 {seal_yi:.2f} 亿，较峰值 {new_peak:.2f} 亿回落 "
                       f"{(1 - seal_yi / new_peak) * 100:.0f}%，抛压过大，建议撤单", False))
    if seal_yi < eff_min:
        pct_txt = f"（<流通市值{mv_yi:.0f}亿×{weak_pct:.1%}={eff_min:.2f}亿）" \
            if mv_yi > 0 else f"（<{min_yi} 亿）"
        alerts.append(("seal_weak",
                       f"🪶 {name} 封单仅 {seal_yi:.2f} 亿{pct_txt}，抛压大，建议撤单", False))
    if sq >= sellq_yi:
        alerts.append(("sell_queue",
                       f"🧊 {name} 封板但卖一积压 {sq:.2f} 亿委卖，抛压抬头，注意", False))
    return alerts, new_peak, bool(alerts)


# ---------------------------------------------------------------------------
# Watcher 单例
# ---------------------------------------------------------------------------
class BoardWatch:
    def __init__(self):
        self._lock = threading.RLock()
        self._orders = []
        self._thread = None
        self._last_alert = {}        # (order_id, rule) -> ts
        self._stop = False
        self._load()

    # ---------------- 持久化 ----------------
    def _load(self):
        try:
            with open(ORDERS_FILE, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                # 重启后恢复：watching → 继续盯；其他状态原样保留（仅留当日记录）
                today = datetime.now().strftime("%Y-%m-%d")
                self._orders = [o for o in d
                                if str(o.get("added_date")) == today]
                for o in self._orders:
                    if o.get("status") == "watching":
                        o["status"] = "watching"
        except FileNotFoundError:
            self._orders = []
        except Exception as e:
            print(f"[board_watch] 恢复失败(忽略): {e}")
            self._orders = []

    def _save(self):
        try:
            os.makedirs(os.path.dirname(ORDERS_FILE), exist_ok=True)
            tmp = ORDERS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._orders, f, ensure_ascii=False, indent=1)
            os.replace(tmp, ORDERS_FILE)
        except Exception as e:
            print(f"[board_watch] 保存失败: {e}")

    # ---------------- 对外 API ----------------
    def add(self, code, name, zt_price, source="底部突围首板"):
        code = str(code).strip()
        with self._lock:
            for o in self._orders:
                if o["code"] == code and o["status"] == "watching":
                    return o, False        # 已在盯
            order = {
                "id": "%s-%s" % (code, int(time.time())),
                "code": code, "name": name, "zt_price": round(float(zt_price), 3),
                "source": source, "status": "watching",
                "added_ts": time.time(),
                "added_date": datetime.now().strftime("%Y-%m-%d"),
                "added_at": datetime.now().strftime("%H:%M:%S"),
                "peak_seal_yi": 0.0, "seal_yi": None, "price": None,
                "sellq_yi": None, "suggest_cancel": False,
                "alerts": [],
            }
            self._orders.insert(0, order)
            self._save()
        self._emit(order, "📋 已加入排单：%s，涨停价 %.2f 元，开始盯封单抛压"
                   % (name or code, order["zt_price"]), rule="added", critical=False)
        self.start()
        return order, True

    def cancel(self, order_id):
        with self._lock:
            for o in self._orders:
                if o["id"] == order_id and o["status"] == "watching":
                    o["status"] = "cancelled"
                    o["cancelled_at"] = datetime.now().strftime("%H:%M:%S")
                    self._save()
                    return True
        return False

    def snapshot(self):
        with self._lock:
            return {
                "mk": "board_orders",
                "asof": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "orders": self._orders,
            }

    # ---------------- 后台盯盘 ----------------
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name="board-watch")
            self._thread.start()

    def _loop(self):
        while not self._stop:
            try:
                self._tick()
            except Exception as e:
                print(f"[board_watch] tick 异常(忽略): {type(e).__name__}: {e}")
            time.sleep(max(2, int(getattr(config, "BOARD_WATCH_INTERVAL", 5))))

    def _tick(self):
        with self._lock:
            watching = [o for o in self._orders if o["status"] == "watching"]
        if not watching:
            return
        for o in watching:
            q = _fetch_quote(o["code"])
            if not q:
                continue
            alerts, new_peak, _sc = evaluate_pressure(
                o, q, o.get("peak_seal_yi") or 0.0)
            now = time.time()
            with self._lock:
                o["price"] = q.get("price")
                o["seal_yi"] = _seal_yi(o, q)
                o["sellq_yi"] = round((q.get("sell1_vol_shou") or 0) * 100
                                      * (q.get("price") or 0) / 1e8, 2)
                o["peak_seal_yi"] = round(new_peak, 2)
                o["suggest_cancel"] = bool(alerts)
                cd = getattr(config, "BOARD_ALERT_COOLDOWN", 120)
                for rule, text, critical in alerts:
                    if now - self._last_alert.get((o["id"], rule), 0) < cd:
                        continue
                    self._last_alert[(o["id"], rule)] = now
                    o["alerts"].insert(0, {"ts": now,
                                           "t": datetime.now().strftime("%H:%M:%S"),
                                           "rule": rule, "text": text,
                                           "critical": critical})
                    o["alerts"] = o["alerts"][:20]
                    self._emit(o, text, rule=rule, critical=critical)
                # 收盘自动收尾：涨停价字段失效（跌停价>涨停价）或过 15:00
                hm = datetime.now().strftime("%H:%M")
                if hm >= "15:00":
                    o["status"] = "closed"
                    o["closed_at"] = hm
            self._save()

    def _emit(self, order, text, rule="info", critical=False):
        """提醒进精灵事件流（工作台语音 + 徽标），任何异常不拖垮盯盘。"""
        try:
            if sprite is None:
                return
            sprite.instance()._emit(
                "board_alert", time.time(), order.get("code", ""),
                order.get("name", ""), price=order.get("price"),
                text=text, level=1,
                extra={"rule": rule, "critical": bool(critical),
                       "zt_price": order.get("zt_price"),
                       "voice": text})
        except Exception as e:
            print(f"[board_watch] 事件发射失败(忽略): {e}")


def _seal_yi(order, quote):
    b1p = quote.get("buy1_price") or 0.0
    zt = float(order.get("zt_price") or 0)
    b1v = quote.get("buy1_vol_shou") or 0
    if b1p >= zt - 1e-6 and zt > 0:
        return round(b1v * 100 * b1p / 1e8, 2)
    return 0.0


def _fetch_quote(code):
    """腾讯单票快照：现价 / 买一价量（封单）/ 卖一量（委卖压）。失败返回 None。"""
    try:
        sym = _bs._qt_symbol(code)
        r = _bs._S.get("https://qt.gtimg.cn/q=" + sym, timeout=5)
        parts = r.text.split("~")
        if len(parts) < 50:
            return None
        return {
            "price": _bs._num(parts, 3),
            "buy1_price": _bs._num(parts, 9),
            "buy1_vol_shou": _bs._num(parts, 10),
            "sell1_price": _bs._num(parts, 19),
            "sell1_vol_shou": _bs._num(parts, 20),
            "mv_yi": _bs._num(parts, 44),      # 流通市值（亿）→ 封单过弱按市值百分比
        }
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 单例
# ---------------------------------------------------------------------------
_INSTANCE = None
_LOCK = threading.Lock()


def instance():
    global _INSTANCE
    if _INSTANCE is None:
        with _LOCK:
            if _INSTANCE is None:
                _INSTANCE = BoardWatch()
    return _INSTANCE
