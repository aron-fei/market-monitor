#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V8 并发保险丝（py_mini_racer / libmini_racer）。

问题（可复现，实测必崩）：
    4 个线程同时 `py_mini_racer.MiniRacer()` →
    [FATAL:partition_address_space.cc(243)] Check failed: !IsConfigurablePoolInitialized()
    进程直接 SIGTRAP 死掉（launchd 看到 exit -5，然后无限重启）。

为什么会撞上：MiniRacer 不是线程安全的。akshare 里好几处（期货新浪主力、
东财解密、bond 系列）在各自线程里 `MiniRacer()`；本项目算同花顺 v cookie
也用它。只要两处在同一瞬间建上下文，整个工作台就没了 —— 不是抛异常，
是 fatal，catch 不住。

解决方式：进程内给 V8 的「建/用」套一把全局 RLock。创建和调用都很短，
串行的代价可以忽略，换来的是不再随机猝死。

用法：在 app.py 启动最早期（线程起来之前）调一次 `install()`；幂等。
"""
import functools
import threading

_LOCK = threading.RLock()
_INSTALLED = False


def install(verbose: bool = False) -> bool:
    """给 py_mini_racer.MiniRacer 的 __init__/eval/call/execute 套全局锁。

    没装 py_mini_racer 就静默跳过（很多环境不需要它）。返回是否生效。
    """
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        import py_mini_racer
    except Exception:
        return False

    cls = getattr(py_mini_racer, "MiniRacer", None)
    if cls is None:
        return False

    wrapped = []
    for name in ("__init__", "eval", "call", "execute", "eval_binary"):
        fn = getattr(cls, name, None)
        if fn is None or not callable(fn):
            continue
        if getattr(fn, "_v8_guarded", False):
            continue
        setattr(cls, name, _guard(fn))
        wrapped.append(name)

    _INSTALLED = True
    if verbose:
        print("[v8] 已加并发锁：%s" % ", ".join(wrapped))
    return True


def _guard(fn):
    @functools.wraps(fn)
    def inner(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)
    inner._v8_guarded = True
    return inner
