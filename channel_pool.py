# -*- coding: utf-8 -*-
"""数据通道池：同一种数据配多条通道，一条断了立刻切下一条，恢复后自动回切。

2026-12-16 晚起因：东财 push2 的 /api 接口对本机出口 IP 整段封禁（根路径 404 可连、
/api 0 字节断连，三个边缘节点 × h1.1/h2 × 原生/curl/curl_cffi 全部一致）。
当时是各调用点各写一套 try/except 兜底，散的、重复的、没人知道当前哪条通。

池的做法（与「重试同一个源」不是一回事）：
  · 每条通道失败 2 次即熔断 cooldown 秒，期间直接跳过，不再浪费时间等超时；
  · 冷却结束自动半开重试，成功即恢复并回切到优先级最高的那条（东财一恢复就回到东财口径）；
  · 每次切换都落日志 + 写 data/channel_health.json，工作台 /api/channels 可查；
  · 全部通道都挂才抛 PoolExhausted，调用方按原样降级成「数据缺失」，绝不编数。

用法：
    from channel_pool import call, register

    @register("sector_flow", "east", priority=10)
    def _east():
        ...

    @register("sector_flow", "sina", priority=20)
    def _sina():
        ...

    data, channel = call("sector_flow")
"""
import json
import os
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_STATE = os.path.join(_HERE, "data", "channel_health.json")

FAIL_TRIP = 2          # 连续失败几次熔断
DEFAULT_COOLDOWN = 120  # 熔断冷却秒数：东财这种封禁不会 2 分钟内好，但也不该 1 小时不试


class PoolExhausted(RuntimeError):
    """所有通道都不可用。"""

    def __init__(self, cap, errors):
        self.cap = cap
        self.errors = errors
        super().__init__("%s 全部通道不可用：%s" % (
            cap, "; ".join("%s=%s" % (k, v) for k, v in errors.items())))


class _Channel(object):
    def __init__(self, cap, name, fn, priority, cooldown):
        self.cap = cap
        self.name = name
        self.fn = fn
        self.priority = priority
        self.cooldown = cooldown
        self.fails = 0
        self.open_until = 0.0     # 熔断到期时间戳
        self.last_ok = 0.0
        self.last_err = ""
        self.calls = 0
        self.ok_calls = 0


_CHANNELS = {}      # cap -> {name: _Channel}
_LOCK = threading.RLock()
_EVENTS = []        # 最近切换事件（环形，最多 200 条）
_ACTIVE = {}        # cap -> 当前生效通道名


def register(cap, name, priority=10, cooldown=DEFAULT_COOLDOWN):
    def deco(fn):
        with _LOCK:
            _CHANNELS.setdefault(cap, {})[name] = _Channel(
                cap, name, fn, priority, cooldown)
        return fn
    return deco


def _event(msg):
    _EVENTS.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "msg": msg})
    del _EVENTS[:-200]
    print("[通道] " + msg)


def call(cap, log_switch=True, **kw):
    """按优先级依次尝试通道，返回 (结果, 通道名)。全挂抛 PoolExhausted。"""
    with _LOCK:
        chans = sorted(_CHANNELS.get(cap, {}).values(), key=lambda c: c.priority)
    if not chans:
        raise PoolExhausted(cap, {"*": "未注册任何通道"})

    now = time.time()
    errors = {}
    for ch in chans:
        with _LOCK:
            if ch.open_until > now:
                errors[ch.name] = "熔断中（剩 %ds）" % int(ch.open_until - now)
                continue
            ch.calls += 1
        t0 = time.time()
        try:
            val = ch.fn(**kw)
        except Exception as e:
            dt = time.time() - t0
            with _LOCK:
                ch.fails += 1
                ch.last_err = "%s: %s" % (type(e).__name__, str(e)[:90])
                tripped = ch.fails >= FAIL_TRIP
                if tripped:
                    ch.open_until = time.time() + ch.cooldown
            errors[ch.name] = ch.last_err
            if tripped and log_switch:
                _event("%s 通道 %s 连续失败 %d 次 → 熔断 %ds（%s，%.1fs）"
                       % (cap, ch.name, ch.fails, ch.cooldown, ch.last_err, dt))
                _persist()
            continue

        dt = time.time() - t0
        with _LOCK:
            was_open = ch.open_until > 0
            ch.fails = 0
            ch.open_until = 0.0
            ch.last_ok = time.time()
            ch.ok_calls += 1
            prev = _ACTIVE.get(cap)
            _ACTIVE[cap] = ch.name
            changed = prev != ch.name
        if changed and log_switch:
            if was_open:
                _event("%s 通道 %s 已恢复 → 回切（%.1fs）" % (cap, ch.name, dt))
            elif prev:
                _event("%s 通道切换 %s → %s（%.1fs）" % (cap, prev, ch.name, dt))
        if changed:
            _persist()
        return val, ch.name

    _persist()
    if log_switch:
        _event("%s 全部通道不可用：%s" % (cap, ", ".join(errors)))
    raise PoolExhausted(cap, errors)


def status(cap=None):
    """给 /api/channels 与复盘页用：当前哪条通、哪条熔断、上次错误。"""
    now = time.time()
    with _LOCK:
        caps = [cap] if cap else sorted(_CHANNELS)
        out = {}
        for c in caps:
            rows = []
            for ch in sorted(_CHANNELS.get(c, {}).values(), key=lambda x: x.priority):
                rows.append({
                    "name": ch.name, "priority": ch.priority,
                    "active": _ACTIVE.get(c) == ch.name,
                    "available": ch.open_until <= now,
                    "fails": ch.fails,
                    "cool_down_sec": int(max(0, ch.open_until - now)),
                    "last_ok": (time.strftime("%H:%M:%S", time.localtime(ch.last_ok))
                                if ch.last_ok else ""),
                    "last_err": ch.last_err,
                    "calls": ch.calls, "ok_calls": ch.ok_calls,
                })
            out[c] = {"active": _ACTIVE.get(c), "channels": rows}
        return out


def events(limit=20):
    return _EVENTS[-limit:]


def reset(cap=None):
    """测试与人工复位用。"""
    with _LOCK:
        caps = [cap] if cap else list(_CHANNELS)
        for c in caps:
            for ch in _CHANNELS.get(c, {}).values():
                ch.fails = 0
                ch.open_until = 0.0
            _ACTIVE.pop(c, None)


def _persist():
    """落盘健康状态（失败只告警，不影响主流程）。"""
    try:
        os.makedirs(os.path.dirname(_STATE), exist_ok=True)
        payload = {"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "status": status(), "events": events(30)}
        tmp = _STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _STATE)
    except Exception as e:
        print("[通道] WARN 状态落盘失败：%s" % e)
